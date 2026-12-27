"""技术验收、不可变对象、崩溃恢复和安全容器处理。"""

import os
import re
import stat
import zipfile
from pathlib import PurePosixPath

import pymupdf as fitz

from .fetch import Response
from .sources import EXT, candidate, classify, ext, policy_for, role_for, snapshot
from .storage import MIB, ConfigurationError, append, atomic, digest, dump, now, parse, uid


class InvalidAsset(ValueError):
    pass


def inspect_file(path, hint=""):
    with path.open("rb") as f:
        head = f.read(1024)
        f.seek(max(0, path.stat().st_size - 4096))
        end = f.read()
    if re.search(rb"(?i)<(?:!doctype\s+html|html|body|script)\b", head[:220]):
        raise InvalidAsset("返回 HTML，未取得附件")
    if head.lstrip().startswith(b"\x25PDF-"):
        if b"%%EOF" not in end:
            raise InvalidAsset("PDF 截断或缺少结束标记")
        try:
            with fitz.open(path, filetype="pdf") as doc:
                if not doc.is_pdf or doc.needs_pass or doc.is_encrypted:
                    raise InvalidAsset("PDF 加密或格式错误")
                if not doc.page_count:
                    raise InvalidAsset("空 PDF")
                if doc.is_repaired:
                    raise InvalidAsset("PDF 结构异常，需要修复")
                for p in (0, doc.page_count - 1):
                    page = doc[p]
                    if page.rect.is_empty or page.rect.is_infinite:
                        raise InvalidAsset("页面尺寸异常")
                    page.get_pixmap(matrix=fitz.Matrix(0.12, 0.12), alpha=False)
                return "pdf", doc.page_count
        except InvalidAsset:
            raise
        except Exception as e:
            raise InvalidAsset("PDF 无法解析 " + type(e).__name__) from e
    if hint == "pdf":
        raise InvalidAsset("缺少 PDF 文件头")
    if head.startswith(b"PK") and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            for prefix, kind in [
                ("word/document.xml", "docx"),
                ("xl/workbook.xml", "xlsx"),
                ("ppt/presentation.xml", "pptx"),
            ]:
                if prefix in names:
                    if len(names) > 20000 or sum(i.file_size for i in z.infolist()) > 1024 * MIB:
                        raise InvalidAsset("Office 展开量异常")
                    if any(name.endswith("vbaProject.bin") for name in names):
                        raise InvalidAsset("含宏文档")
                    return kind, None
            if "META-INF/container.xml" in names:
                return "epub", None
            return "zip", None
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") and hint in {"xls", "doc", "ppt"}:
        return hint, None
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar", None
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z", None
    if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return "mp3", None
    if head[4:8] == b"ftyp":
        return "mp4", None
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav", None
    if hint == "csv" and b"\0" not in head and not head.startswith(b"MZ"):
        return "csv", None
    raise InvalidAsset("未识别或不允许的文件类型")


def quarantine(v, path, cid, reason, sha=None):
    qid = uid()
    dest = v.file("quarantine/" + qid + ".blocked")
    if path and path.exists() and path.is_relative_to(v.home / "staging"):
        os.replace(path, dest)
    v.add(
        "quarantine",
        id=qid,
        at=now(),
        candidate_id=cid,
        path=dest.relative_to(v.home).as_posix() if dest.exists() else None,
        reason=reason,
        hash=sha,
    )
    v.issue("integrity", reason, candidate=cid, sha=sha, severity=1, quarantine=qid)
    v.event("file.quarantined", qid, reason=reason)
    return qid


def object_path(sha, fmt):
    if not re.fullmatch("[a-f0-9]{64}", sha) or fmt not in EXT:
        raise ConfigurationError("非法对象标识")
    return f"objects/sha256/{sha[:2]}/{sha[2:4]}/{sha}.{fmt}"


def store(
    v, cid, result, *, parent=None, member=None, part=1, total=1, version=None, original=True, depth=0
):
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    if not c:
        raise ConfigurationError("未知文件入口")
    path = result.path
    detail = parse(c["detail"])
    if c["role"] == "chapter" and detail.get("section_target"):
        part, total, version = detail["part"], detail["total"], detail["version"]
    hint = ext(member or c["url"])
    if not hint:
        hint = ext(parse(c["detail"]).get("filename", ""))
    try:
        if not path or not path.exists() or path.stat().st_size != result.size:
            raise InvalidAsset("长度不一致")
        fmt, pages = inspect_file(path, hint)
        if digest(path) != result.sha:
            raise InvalidAsset("哈希不一致")
    except InvalidAsset as e:
        quarantine(v, path, cid, str(e), result.sha)
        v.update("candidate", cid, state="quarantine", error=str(e), checked=now())
        v.db.commit()
        raise
    sha = result.sha
    rel = object_path(sha, fmt)
    dest = v.file(rel)
    dest.parent.mkdir(exist_ok=True, parents=True)
    before = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    if dest.exists() and digest(dest) != sha:
        damaged = v.file(f"quarantine/{uid()}.damaged")
        os.replace(dest, damaged)
        v.add(
            "quarantine",
            id=uid(),
            at=now(),
            candidate_id=cid,
            path=damaged.relative_to(v.home).as_posix(),
            reason="同路径损坏副本",
            hash=sha,
        )
    stamp = now()
    journal = v.file(f"staging/{sha}.pending")
    record = dict(
        id=before["id"] if before else uid(),
        hash=sha,
        path=rel,
        format=fmt,
        bytes=result.size,
        pages=pages,
        acquired=stamp,
        source_id=c["source_id"],
        candidate_id=cid,
        title=c["title"],
        kind=c["kind"],
        role=c["role"],
        version=version,
        part=part,
        total=total,
        original=int(original),
        parent=parent,
        member=member,
        term=c["term"],
        url=c["url"],
        final_url=result.url,
    )
    atomic(journal, dump(record))
    if path != dest:
        if not path.is_relative_to(v.home / "staging"):
            raise ConfigurationError("只能从暂存区提交对象")
        if dest.exists():
            path.unlink(missing_ok=True)
        else:
            os.replace(path, dest)
    result.path = dest
    sid, _ = snapshot(
        v,
        policy_for(v, c["source_id"]),
        c["url"],
        result,
        c["title"],
        {"parent": parent, "member": member},
    )
    if not before:
        v.add(
            "asset",
            **{k: record[k] for k in ("hash", "id", "path", "format", "bytes", "pages", "acquired")},
            technical="passed",
            checked=stamp,
        )
        v.event("asset.created", record["id"], sha256=sha, role=c["role"])
        append(v.file(f"manifests/{v.run_id or 'manual'}.jsonl"), record)
    elif before["technical"] == "failed":
        v.sql("UPDATE asset SET technical='passed',checked=? WHERE hash=?", (stamp, sha))
        v.event("asset.recovered", before["id"], sha256=sha)
    acquired = v.sql(
        """INSERT OR IGNORE INTO acquisition(id,candidate_id,hash,snapshot_id,acquired,original,role,parent,member,part,total,version)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (uid(), cid, sha, sid, stamp, int(original), c["role"], parent, member, part, total, version),
    )
    if acquired.rowcount:
        v.event("source.attached", record["id"], candidate=cid, sha256=sha, snapshot=sid)
    if (
        v.scalar("SELECT count(DISTINCT hash) FROM acquisition WHERE candidate_id=?", (cid,)) > 1
        and acquired.rowcount
    ):
        v.issue(
            "revision", "同一入口字节更新，保留历史文件并重新核验", candidate=cid, sha=sha, snapshot=sid
        )
    v.update("candidate", cid, state="local", checked=stamp, error=None)
    if c["role"] == "chapter":
        from .sections import after_store

        after_store(v, c, sha)
    if fmt == "pdf":
        v.enqueue("analyze", c["term"], sha, {"candidate": cid}, source=c["source_id"], priority=3)
    if c["kind"] == "catalog" and fmt in ("pdf", "docx", "xls", "xlsx", "csv"):
        v.enqueue(
            "catalog", c["term"], sid, {"candidate": cid, "hash": sha}, source=c["source_id"], priority=3
        )
    if fmt in {"doc", "rar", "7z", "ppt"}:
        v.issue("format", "原件已保留，该格式暂不自动解包或解析", candidate=cid, sha=sha, format=fmt)
    if fmt == "zip":
        v.enqueue(
            "unpack",
            c["term"],
            sha,
            {"candidate": cid, "depth": depth},
            source=c["source_id"],
            priority=2,
        )
    v.db.commit()
    journal.unlink(missing_ok=True)
    return "reused" if before else "saved"


def stage_copy(v, source, cid, *, expected=None, **kwargs):
    size = source.stat().st_size
    v.room(size)
    path = v.file(f"staging/{uid()}.part")
    with source.open("rb") as fin, path.open("xb") as fout:
        while block := fin.read(MIB):
            v.room(len(block))
            fout.write(block)
    sha = digest(path)
    if expected and sha != expected:
        quarantine(v, path, cid, "导入时源文件发生变化", sha)
        raise InvalidAsset("导入时源文件发生变化")
    result = Response("saved", v.scalar("SELECT url FROM candidate WHERE id=?", (cid,)), path, sha, size)
    return store(v, cid, result, **kwargs), sha


def recover(v):
    recovered = 0
    for f in sorted((v.home / "staging").glob("*.pending")):
        try:
            record = parse(f.read_text(encoding="utf-8"))
            path = v.file(object_path(record["hash"], record["format"]))
            if not path.exists():
                continue
            r = Response("saved", record["final_url"], path, record["hash"], record["bytes"])
            store(
                v,
                record["candidate_id"],
                r,
                **{k: record[k] for k in ("parent", "member", "part", "total", "version", "original")},
            )
            recovered += 1
        except (KeyError, ValueError, ConfigurationError) as e:
            v.issue("recovery", "未完成的入库记录需核对", filename=f.name, error=str(e))
    return recovered


def member_name(item):
    name = item.filename
    if not item.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("gb18030")
        except UnicodeError:
            pass
    return name.replace("\\", "/")


def unpack(v, sha, cid, depth=0):
    if depth >= 3:
        v.issue("zip", "嵌套超过三层", candidate=cid, sha=sha)
        return 0
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    path = v.file(v.scalar("SELECT path FROM asset WHERE hash=?", (sha,)))
    saved = 0
    size = 0
    with zipfile.ZipFile(path) as z:
        for index, item in enumerate(z.infolist()):
            if index >= 1500:
                v.issue("zip", "成员数量超限", candidate=cid, sha=sha)
                break
            if item.is_dir():
                continue
            name = member_name(item)
            member = PurePosixPath(name)
            if (
                member.is_absolute()
                or ".." in member.parts
                or ":" in name
                or "\0" in name
                or stat.S_ISLNK(item.external_attr >> 16)
                or item.flag_bits & 1
                or member.suffix.lower().lstrip(".") not in EXT
                or item.file_size > max(1, item.compress_size) * 250
                or item.file_size + size > 4096 * MIB
            ):
                quarantine(v, None, cid, "危险或不支持的压缩成员 " + name[:200], sha)
                continue
            size += item.file_size
            out = v.file(f"staging/{uid()}.part")
            try:
                v.room(item.file_size)
                with z.open(item) as src, out.open("xb") as dst:
                    count = 0
                    while block := src.read(MIB):
                        count += len(block)
                        if count > item.file_size:
                            raise ValueError("解包长度超出声明")
                        v.room(len(block))
                        dst.write(block)
                if count != item.file_size:
                    raise ValueError("解包长度不符")
                title = member.stem
                policy = policy_for(v, c["source_id"])
                fallback = "catalog" if c["kind"] == "catalog" else "other"
                if policy["adapter"] == "science_books" and member.suffix.lower() == ".pdf":
                    fallback = parse(c["detail"]).get("publication_kind", fallback)
                    if fallback in {"student", "teacher"} and "年级" not in title:
                        title = c["title"] + " · " + title
                kind = classify(title, fallback)
                url = f"archive:{sha}/{index}/{name}"
                child = candidate(
                    v,
                    c["source_id"],
                    url,
                    title,
                    kind,
                    role_for(title, kind),
                    c["term"],
                    page=c["page"],
                    snap=c["snapshot_id"],
                    access="local_import",
                    detail={"parent": sha, "member": name},
                )
                store(
                    v,
                    child,
                    Response("saved", url, out, digest(out), count),
                    parent=sha,
                    member=name,
                    depth=depth + 1,
                )
                saved += 1
            except InvalidAsset:
                continue
            except (ValueError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
                quarantine(v, out, cid, "解包异常 " + type(e).__name__ + " " + name[:180], sha)
    v.db.commit()
    return saved
