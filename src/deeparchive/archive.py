"""技术验收、不可变对象、崩溃恢复和安全容器处理。"""

import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

import psutil
import pymupdf as fitz

from . import packed
from .fetch import Response
from .sources import EXT, candidate, classify, ext, plain, policy_for, role_for, snapshot, soup_of
from .storage import MIB, ConfigurationError, Pause, append, atomic, digest, dump, now, parse, uid


class InvalidAsset(ValueError):
    pass


class RestrictedAsset(InvalidAsset):
    """保留服务器返回的访问限制页，但不能当作正文或普通格式错误。"""


def restriction(path):
    with path.open("rb") as f:
        sample = f.read(64 * 1024)
    message = plain(soup_of(sample))[:450]
    for pattern, reason in (
        ("验证码|验证您是人类|安全验证", "需要验证码"),
        ("云防护|访问过于频繁|访问被拒绝", "网站访问防护"),
        ("请先登录|登录后下载|需要登录", "需要登录"),
        ("购买后下载|付费后下载", "需要付费"),
    ):
        if re.search(pattern, message):
            return f"返回 HTML，{reason}，未取得附件"


def reconcile_restrictions(v):
    """按隔离记录重新识别限制页，不改写原响应和历次访问结果。"""
    for row in v.all("""SELECT q.id,q.path,q.hash,c.id cid,c.source_id FROM quarantine q
                JOIN candidate c ON c.id=q.candidate_id WHERE q.reason='返回 HTML，未取得附件'
                AND c.state='quarantine' AND q.path IS NOT NULL AND q.id=(
                SELECT id FROM quarantine WHERE candidate_id=c.id ORDER BY at DESC LIMIT 1)"""):
        path = v.file(row["path"])
        if not path.is_file() or digest(path) != row["hash"]:
            continue
        reason = restriction(path)
        if reason:
            v.update("candidate", row["cid"], state="restricted", error=reason)
            v.sql(
                """UPDATE job SET state='restricted',error=? WHERE ref=? AND kind IN ('download','media')
                     AND state='quarantine'""",
                (reason, row["cid"]),
            )
            v.event(
                "restriction.identified",
                row["cid"],
                reason=reason,
                quarantine=row["id"],
                source=row["source_id"],
            )


class PackedUnavailable(ValueError):
    """主容器仍可保留，成员需要另行核实。"""


def inspect_file(path, hint=""):
    with path.open("rb") as f:
        head = f.read(1024)
        f.seek(max(0, path.stat().st_size - 4096))
        end = f.read()
    if re.search(rb"(?i)<(?:!doctype\s+html|html|body|script)\b", head[:220]):
        reason = restriction(path)
        if reason:
            raise RestrictedAsset(reason)
        raise InvalidAsset("返回 HTML，未取得附件")
    if hint in {"jpg", "jpeg", "png"}:
        import warnings

        from PIL import Image

        is_png = hint == "png"
        start, finish = (
            (b"\x89PNG\r\n\x1a\n", b"IEND\xaeB\x60\x82") if is_png else (b"\xff\xd8\xff", b"\xff\xd9")
        )
        if not head.startswith(start) or not end.rstrip().endswith(finish):
            raise InvalidAsset("公示原图文件头或结束标记异常")
        try:
            with warnings.catch_warnings():
                # 限定单通道、非渐进 JPEG 的解码内存。仍由 Pillow 拦截双倍像素上限以上的异常文件。
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(path, formats=["PNG" if is_png else "JPEG"]) as im:
                    gray_scan = im.format == "JPEG" and im.mode == "L" and not im.info.get("progressive")
                    limit = 144 * 1024**2 if gray_scan else Image.MAX_IMAGE_PIXELS
                    if im.width * im.height > limit or getattr(im, "n_frames", 1) != 1:
                        raise InvalidAsset("原图过大，需另行复核")
                    im.load()
                    return "png" if is_png else "jpg", 1
        except (OSError, Image.DecompressionBombError) as exc:
            raise InvalidAsset("公示原图无法解码") from exc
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
    if hint == "ofd":
        from .folio import documents

        try:
            with zipfile.ZipFile(path) as z:
                return "ofd", len(documents(z))
        except Exception as exc:
            raise InvalidAsset("OFD 的结构或页索引无效") from exc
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
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") and hint == "et":
        # WPS 表格扩展名并不保证内容是 BIFF。先用只读解析器确认 Workbook 流，
        # 保留原下载字节和附件名，不调用桌面办公软件，也不执行宏和链接。
        import xlrd

        try:
            book = xlrd.open_workbook(path, on_demand=True, formatting_info=True)
            try:
                if not book.nsheets or not book.biff_version:
                    raise InvalidAsset("未找到可读的工作表")
            finally:
                book.release_resources()
        except Exception as exc:
            raise InvalidAsset("WPS 表格没有通过只读 BIFF 结构核对") from exc
        return "xls", None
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
    if (
        path is None
        and sha
        and v.scalar(
            "SELECT 1 FROM quarantine WHERE hash=? AND candidate_id=? AND reason=? AND path IS NULL",
            (sha, cid, reason),
        )
    ):
        return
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
    if not re.fullmatch("[a-f0-9]{64}", sha) or fmt not in EXT | {"ofd", "jpg", "png"}:
        raise ConfigurationError("非法对象标识")
    return f"objects/sha256/{sha[:2]}/{sha[2:4]}/{sha}.{fmt}"


def seal_object(v, sha, fmt):
    """只对校验通过的对象设置只读。禁止沿链接更改外部文件或收件箱属性。"""
    rel = object_path(sha, fmt)
    dest = v.file(rel)
    info = dest.lstat()
    if dest != v.home / rel or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ConfigurationError("原件位置存在链接，未更改文件属性")
    write = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
    if info.st_mode & write:
        dest.chmod(stat.S_IMODE(info.st_mode) & ~write)
        if dest.stat().st_mode & write:
            raise ConfigurationError("无法确认原件的只读属性")
        return True
    return False


def store(
    v,
    cid,
    result,
    *,
    parent=None,
    member=None,
    part=1,
    total=1,
    version=None,
    original=True,
    depth=0,
    restore_personal=False,
):
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    if not c:
        raise ConfigurationError("未知文件入口")
    path = result.path
    detail = parse(c["detail"])
    if c["role"] == "chapter" and detail.get("section_target"):
        part, total, version = detail["part"], detail["total"], detail["version"]
    hint = ext(member or c["url"])
    if (
        not hint
        or hint in {"jsp", "asp", "aspx", "php"}
        or detail.get("public_button")
        or detail.get("via") == "community"
    ):
        hint = ext(detail.get("filename", "")) or hint
    try:
        if not path or not path.exists() or path.stat().st_size != result.size:
            raise InvalidAsset("长度不一致")
        if hint == "et" and not (c["role"] == "price_catalog" and detail.get("price_table")):
            raise InvalidAsset("只接收已登记核价表的 WPS 附件")
        if hint in {"jpg", "jpeg", "png"} and not (
            c["role"] == "price_catalog" and detail.get("price_image")
        ):
            raise InvalidAsset("仅接收核价公告明确标注的原表照片")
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
    recovered = []
    if restore_personal:
        from . import personal

        recovered = personal.withdrawn(v, c, before, path)
        if not recovered or parent or member or not original or part != 1 or total != 1:
            raise InvalidAsset("个人学习原件恢复依据不足")
        detail = personal.marked(detail, recovered)
    if (before and before["technical"] == "retired" and not recovered) or v.scalar(
        "SELECT 1 FROM priority_retired WHERE hash=?", (sha,)
    ):
        raise InvalidAsset("已由同书系新版替换，不重新加入旧原件")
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
    if detail.get("school_only"):
        record.update(use_scope=detail["use_scope"], rights=detail["rights"], card_id=detail["card_id"])
    if detail.get("via") == "community":
        record.update(
            {k: detail[k] for k in ("use_scope", "rights", "repository", "commit", "git_path", "parts")}
        )
    atomic(journal, dump(record))
    if path != dest:
        if not path.is_relative_to(v.home / "staging"):
            raise ConfigurationError("只能从暂存区提交对象")
        if dest.exists():
            path.unlink(missing_ok=True)
        else:
            os.replace(path, dest)
    seal_object(v, sha, fmt)
    result.path = dest
    sid, _ = snapshot(
        v,
        policy_for(v, c["source_id"]),
        c["url"],
        result,
        c["title"],
        {
            "parent": parent,
            "member": member,
            **(
                {
                    k: record[k]
                    for k in ("use_scope", "rights", "repository", "commit", "git_path", "parts")
                }
                if detail.get("via") == "community"
                else {}
            ),
            **(
                {k: record[k] for k in ("use_scope", "rights", "card_id")}
                if detail.get("school_only")
                else {}
            ),
        },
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
    elif before["technical"] == "failed" or recovered:
        if recovered:
            personal.reinstate(v, c, sha, recovered)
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
        if acquired.rowcount and before and before.get("evidence"):
            # An earlier job for the same bytes and site may already be complete.
            # Refresh provenance and matching without re-reading the same PDF.
            v.setmeta("rematch", 1)
        v.enqueue(
            "analyze",
            c["term"],
            sha,
            {"candidate": cid},
            source=c["source_id"],
            priority=3,
            reopen=bool(recovered),
        )
    if c["kind"] == "catalog" and fmt in ("pdf", "docx", "xls", "xlsx", "csv"):
        v.enqueue(
            "catalog", c["term"], sid, {"candidate": cid, "hash": sha}, source=c["source_id"], priority=3
        )
    if fmt in {"doc", "ppt"}:
        v.issue("format", "原件已保留，该格式暂不自动解包或解析", candidate=cid, sha=sha, format=fmt)
    if fmt in {"zip", "rar", "7z"}:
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
    # 在支持新格式的版本中首次启动时，补查上个版本已保存的独立容器。
    for obj in v.all("""SELECT a.hash,ac.candidate_id,c.term,c.source_id FROM asset a
       JOIN acquisition ac ON a.hash=ac.hash JOIN candidate c ON c.id=ac.candidate_id
       WHERE a.format IN ('rar','7z') AND ac.parent IS NULL AND ac.role!='excluded'
       AND a.technical='passed' AND NOT EXISTS(SELECT 1 FROM job j WHERE j.ref=a.hash AND j.kind='unpack')"""):
        v.enqueue(
            "unpack",
            obj["term"],
            obj["hash"],
            {"candidate": obj["candidate_id"], "depth": 0},
            source=obj["source_id"],
            priority=2,
        )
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


def _register_member(v, sha, c, depth, index, name, out, *, section=None):
    member = PurePosixPath(name)
    title = member.stem
    policy = policy_for(v, c["source_id"])
    fallback = "catalog" if c["kind"] == "catalog" else "other"
    if policy["adapter"] == "science_books" and member.suffix.lower() == ".pdf":
        fallback = parse(c["detail"]).get("publication_kind", fallback)
        if fallback in {"student", "teacher"} and "年级" not in title:
            title = c["title"] + " · " + title
    kind = classify(title, fallback)
    url = f"archive:{sha}/{index}/{name}"
    detail = {"parent": sha, "member": name}
    access = "local_import"
    role = role_for(title, kind)
    if section:
        detail.update(
            section, unit=title, filename=member.name, via=section["delivered_format"] + "_member"
        )
        kind = c["kind"]
        access = "school_only"
        role = "chapter"
    child = candidate(
        v,
        c["source_id"],
        url,
        title,
        kind,
        role,
        c["term"],
        page=c["page"],
        snap=c["snapshot_id"],
        access=access,
        detail=detail,
    )
    store(
        v,
        child,
        Response("saved", url, out, digest(out), out.stat().st_size),
        parent=sha,
        member=name,
        depth=depth + 1,
    )


def _read_packed(v, path, directory):
    floor = v.room()["floor"]
    args = [sys.executable, "-I", str(Path(packed.__file__).resolve()), str(path), str(floor)]
    with subprocess.Popen(
        args,
        cwd=directory,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as worker:
        start = time.monotonic()
        try:
            while worker.poll() is None:
                try:
                    if (
                        psutil.Process(worker.pid).memory_info().rss > 768 * MIB
                        or time.monotonic() - start > 90
                    ):
                        raise PackedUnavailable("压缩包读取超过内存或时间限制")
                    worker.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    continue
                except psutil.NoSuchProcess:
                    break
            code = worker.wait()
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    if code == 4:
        raise Pause("解包期间磁盘空间不足")
    if code == 5:
        raise PackedUnavailable("本系统没有可用的 RAR 或 7z 读取组件")
    manifest = directory / "members.json"
    if code or not manifest.is_file() or manifest.is_symlink() or manifest.stat().st_size > 5 * MIB:
        raise PackedUnavailable("容器受限、损坏或成员超出读取范围")
    rows = parse(manifest.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or len(rows) > packed.MAX_FILES:
        raise PackedUnavailable("未得到合法的压缩包清单")
    return rows


def _packed_pdfs(v, sha, c, path, depth):
    saved = 0
    cid = c["id"]
    with tempfile.TemporaryDirectory(dir=v.file("staging"), prefix="packed-") as tmp:
        directory = Path(tmp)
        rows = _read_packed(v, path, directory)
        units = {}
        if parse(c["detail"]).get("school_only"):
            from .sections import school_sections

            units = school_sections(v, c, sha, [i for i, r in enumerate(rows) if r["state"] == "pdf"])
        for i, r in enumerate(rows):
            name = r["name"]
            if r["state"] == "unsafe":
                quarantine(
                    v, None, cid, "未提取链接、加密、路径异常或可执行的压缩成员 " + name[:180], sha
                )
            if r["state"] != "pdf":
                continue
            out = directory / f"{i:04d}.part"
            if (
                r["index"] != i
                or not packed.safe_name(name)
                or not name.lower().endswith(".pdf")
                or not out.is_file()
                or out.is_symlink()
                or out.resolve().parent != directory.resolve()
                or out.stat().st_size != r["bytes"]
                or out.stat().st_nlink != 1
            ):
                raise PackedUnavailable("压缩成员与已核清单不一致")
            try:
                _register_member(v, sha, c, depth, i, name, out, section=units.get(i))
                saved += 1
            except InvalidAsset:
                r["state"] = "quarantine"
        manifest = v.file(f"manifests/members-{sha}.json")
        atomic(manifest, dump({"parent": sha, "members": rows, "saved": saved, "at": now()}))
        counts = dict(Counter(x["state"] for x in rows))
        v.event("container.checked", sha, counts=counts, saved=saved)
        for old in v.all(
            """SELECT id FROM review WHERE category='format' AND state='open'
            AND hash=? AND candidate_id=? AND NOT EXISTS (SELECT 1 FROM decision WHERE review_id=review.id)""",
            (sha, cid),
        ):
            v.update("review", old["id"], state="superseded", updated=now())
            v.event(
                "review.superseded",
                old["id"],
                reason="系统组件已完成成员清点，非 PDF 继续保存在容器内",
                counts=counts,
            )
        v.db.commit()
    return saved


def unpack(v, sha, cid, depth=0):
    if depth >= 3:
        v.issue("zip", "嵌套超过三层", candidate=cid, sha=sha)
        return 0
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    asset = v.one("SELECT path,format FROM asset WHERE hash=?", (sha,))
    if not asset or asset["path"] != object_path(sha, asset["format"]):
        raise PackedUnavailable("压缩包登记路径异常")
    path = v.file(asset["path"])
    if digest(path) != sha:
        raise PackedUnavailable("压缩包校验不符，请先巡检原件")
    if asset["format"] in ("rar", "7z"):
        return _packed_pdfs(v, sha, c, path, depth)
    saved = 0
    size = 0
    with zipfile.ZipFile(path) as z:
        school = parse(c["detail"]).get("school_only")
        if school:
            from .sections import school_sections

            units = school_sections(
                v,
                c,
                sha,
                [
                    i
                    for i, m in enumerate(z.infolist())
                    if not m.is_dir() and m.filename.lower().endswith(".pdf")
                ],
            )
        for index, item in enumerate(z.infolist()):
            if index >= 1500:
                v.issue("zip", "成员数量超限", candidate=cid, sha=sha)
                break
            if item.is_dir():
                continue
            if school and index not in units:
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
                _register_member(
                    v, sha, c, depth, index, name, out, section=units[index] if school else None
                )
                saved += 1
            except InvalidAsset:
                continue
            except (ValueError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
                quarantine(v, out, cid, "解包异常 " + type(e).__name__ + " " + name[:180], sha)
    v.db.commit()
    return saved
