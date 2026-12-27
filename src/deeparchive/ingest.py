"""显式本地导入、bootstrap 清单和书目模板。输入始终只读。"""

import json
import os
import re
import shutil
import zipfile
from collections import Counter
from pathlib import Path

from .archive import inspect_file, stage_copy
from .catalog import KINDS, parse_catalog
from .fetch import Response, allowed
from .sources import EXT, candidate, classify, policy_for, role_for, snapshot
from .storage import MIB, ConfigurationError, atomic, digest, dump, inside, key, now, safe_root, uid
from .tables import parse_file
from .verify import isbn_valid

TEMPLATES = {"csv", "xlsx", "jsonl"}


def _link(p):
    return p.is_symlink() or p.is_junction()


def _safe_input(base, name):
    if not isinstance(name, str) or not name or ":" in name:
        raise ConfigurationError("无效的相对文件名")
    path = inside(base, name)
    if not path.is_file():
        raise ConfigurationError("原件不存在")
    return path


def _walk(root, errors):
    for folder, dirs, files in os.walk(root, followlinks=False):
        base = Path(folder)
        for sub in list(dirs):
            p = base / sub
            if _link(p) or not p.resolve().is_relative_to(root):
                dirs.remove(sub)
                errors.append(dict(path=str(p.relative_to(root)), error="跳过目录链接"))
        for file in sorted(files):
            p = base / file
            if _link(p) or not p.resolve().is_relative_to(root):
                errors.append(dict(path=str(p.relative_to(root)), error="跳过文件链接"))
            elif p.suffix.lower().lstrip(".") in EXT | TEMPLATES:
                yield p


def _save_template(v, path, sha, term, rows):
    rel = f"snapshots/{sha}{path.suffix.lower()}"
    dest = v.file(rel)
    if not dest.exists():
        v.room(path.stat().st_size)
        tmp = v.file(f"staging/{uid()}.table")
        with path.open("rb") as src, tmp.open("xb") as out:
            shutil.copyfileobj(src, out, MIB)
        if digest(tmp) != sha:
            raise ConfigurationError("导入中源文件变更")
        os.rename(tmp, dest)
    if digest(dest) != sha:
        raise ConfigurationError("模板快照校验失败")
    url = "local://table/" + key(path.name, term)
    snap, _ = snapshot(
        v, policy_for(v, "LOCAL"), url, Response("saved", url, dest, sha, dest.stat().st_size), path.name
    )
    targets = parse_catalog(v, snap, term, template=True, rows=rows)
    return snap, targets


def _validate(row, base):
    if row.issue:
        raise ConfigurationError(row.issue)
    d = row.data
    if not all(isinstance(d.get(k), str) and d[k].strip() for k in ("title_raw", "kind", "source_ref")):
        raise ConfigurationError("缺必填 title_raw、kind 或 source_ref")
    if d["kind"] not in KINDS:
        raise ConfigurationError("资料类型未知")
    if any(isinstance(x, (dict, list)) for x in d.values()):
        raise ConfigurationError("不支持嵌套字段")
    if d.get("isbn") and not isbn_valid(d["isbn"]):
        raise ConfigurationError("ISBN 校验位不符")
    if d.get("term") and not re.fullmatch(r"\d{4}-(?:spring|autumn)|unknown", str(d["term"])):
        raise ConfigurationError("学期无效")
    if not 1 <= int(d.get("part") or 1) <= int(d.get("total") or 1) <= 10000:
        raise ConfigurationError("卷号无效")
    if not d.get("counted"):
        d["counted"] = "0"
    file = d.get("relative_path") or d.get("file") or d.get("path")
    if file:
        path = _safe_input(base, file)
        if path.suffix.lower().lstrip(".") not in EXT:
            raise ConfigurationError("不支持的原件类型")
        return path
    return None


def _bootstrap(v, root, file, term, save, counts, errors):
    inbox = v.file("inbox")
    with file.open("r", encoding="utf-8-sig") as lines:
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
                if not isinstance(d, dict):
                    raise ValueError("需要字典记录")
                state = d.get("status")
                sid = d.get("source_id")
                if not isinstance(sid, str):
                    raise ValueError("来源编号缺失")
                p = policy_for(v, sid)
                url = d.get("url") or d.get("source_page")
                approved = bool(p and isinstance(url, str) and allowed(url, p))
                if state in ("failed", "discovery_failed"):
                    if not approved or p["access"] != "direct_file":
                        if save:
                            v.issue("source", "先行脚本失败，尚无白名单授权", source=sid, line=n)
                        raise ValueError("来源未登记或不允许自动请求")
                    if save:
                        if state == "discovery_failed":
                            v.enqueue("page", term, key(url), {"url": url}, source=sid, priority=2)
                        else:
                            from .sources import offer

                            offer(
                                v,
                                p,
                                url,
                                d.get("title") or "先行脚本待补原件",
                                term,
                                page=d.get("source_page") or p["url"],
                            )
                    counts["retry"] += 1
                    continue
                if state not in ("downloaded", "skipped"):
                    raise ValueError("未知清单状态")
                path = _safe_input(v.home, d["relative_path"])
                if not path.is_relative_to(inbox) or not path.is_relative_to(root):
                    raise ConfigurationError("路径越出收件箱")
                if path.stat().st_size != int(d["bytes"]) or digest(path) != str(d["sha256"]).lower():
                    raise ValueError("长度或 SHA-256 不符")
                if not approved:
                    sid = "LOCAL"
                    url = "local://bootstrap/" + key(d["relative_path"])
                yield path, {**d, "source_id": sid, "url": url, "manifest": True}
            except (ValueError, ConfigurationError, TypeError, KeyError, OSError) as exc:
                errors.append(dict(path="bootstrap/manifest.jsonl", line=n, error=str(exc)))


def ingest(v, source, term, *, dry=False):
    root = safe_root(source)
    if not root.exists():
        raise ConfigurationError("指定导入位置不存在")
    just = root if root.is_file() else None
    if just:
        root = root.parent
    inbox = v.file("inbox")
    if root.is_relative_to(v.home) and not root.is_relative_to(inbox) or v.home.is_relative_to(root):
        raise ConfigurationError("禁止扫描资料库本身或其上级目录")
    do = not dry
    errors = []
    counts = Counter()
    sources = []
    templates = []
    excluded = set()
    manifest = inbox / "bootstrap/manifest.jsonl"
    if (
        (root == inbox or root == manifest.parent)
        and (not just or just == manifest)
        and manifest.is_file()
    ):
        if _link(manifest) or manifest.resolve() != manifest:
            raise ConfigurationError("清单路径含链接")
        sources.extend(_bootstrap(v, inbox, manifest, term, do, counts, errors))
        excluded.add(manifest.parent)
    paths = [just] if just else list(_walk(root, errors))
    referenced = set()
    for path in paths:
        if any(path.is_relative_to(x) for x in excluded) or path.name in (
            "delegations.csv",
            "search-results.csv",
        ):
            continue
        ext = path.suffix.lower().lstrip(".")
        if ext in TEMPLATES:
            templates.append(path)
    for path in templates:
        rel = path.relative_to(root).as_posix()
        try:
            if path.suffix.lower() == ".xlsx":
                inspect_file(path, "xlsx")
            sha = digest(path)
            marker = key("template", term, sha)
            rows = []
            files = []
            for row in parse_file(path, template=True):
                try:
                    file = _validate(row, root)
                    if file:
                        files.append((file, row))
                        referenced.add(file)
                    rows.append(row)
                    counts["valid_rows"] += 1
                except (ConfigurationError, ValueError, TypeError) as e:
                    errors.append(dict(path=rel, line=row.locator, error=str(e)))
            if not rows:
                errors.append(dict(path=rel, error="未识别有效模板行"))
                continue
            snap = None
            if do:
                if v.scalar("SELECT 1 FROM import_log WHERE key=? AND status='ok'", (marker,)):
                    snap = v.scalar("SELECT message FROM import_log WHERE key=?", (marker,))
                    counts["reused_tables"] += 1
                else:
                    snap, targets = _save_template(v, path, sha, term, rows)
                    counts["targets"] += len(targets)
                    v.sql(
                        "INSERT OR REPLACE INTO import_log VALUES(?,?,?,?)", (marker, now(), "ok", snap)
                    )
                    v.db.commit()
            for file, row in files:
                sources.append(
                    (
                        file,
                        {
                            **row.data,
                            "title": row.data["title_raw"],
                            "row": row.locator,
                            "snapshot": snap,
                        },
                    )
                )
        except (
            ValueError,
            ConfigurationError,
            KeyError,
            zipfile.BadZipFile,
            OSError,
            UnicodeError,
        ) as exc:
            errors.append(dict(path=rel, error=str(exc)))
    for p in paths:
        if p in referenced or p in templates or any(p.is_relative_to(b) for b in excluded):
            continue
        if p.suffix.lower().lstrip(".") in EXT:
            sources.append((p, {}))
    for path, d in sources:
        rel = path.relative_to(root).as_posix()
        try:
            sha = digest(path)
            sid = d.get("source_id", "LOCAL") if d.get("manifest") else "LOCAL"
            url = (
                d["url"]
                if d.get("manifest")
                else "local://file/" + key(str(root), rel, d.get("row")) + path.suffix.lower()
            )
            ident = key("file", url, sid, sha, d.get("row"))
            if v.scalar("SELECT 1 FROM import_log WHERE key=? AND status='ok'", (ident,)) and v.scalar(
                "SELECT 1 FROM asset WHERE hash=? AND technical='passed'", (sha,)
            ):
                counts["skipped"] += 1
                continue
            title = d.get("title") or path.stem
            kind = d.get("kind") or classify(title, "other")
            role = d.get("role") or role_for(title, kind)
            if role not in ("full", "part", "catalog", "sample", "chapter", "companion", "errata"):
                raise ConfigurationError("文件角色无效")
            if d.get("manifest") and sid == "ECNU-01" and kind == "other":
                kind = "student"
            if not do:
                inspect_file(path, path.suffix.lstrip(".").lower())
                counts["would_import"] += 1
                counts["bytes"] += path.stat().st_size
                continue
            cid = candidate(
                v,
                sid,
                url,
                title,
                kind,
                role,
                term,
                page=d.get("source_page") or "",
                access="local_import",
                snap=d.get("snapshot"),
                detail={
                    "filename": path.name,
                    "bootstrap": {
                        k: d.get(k) for k in ("source_id", "final_url", "timestamp", "status", "url")
                    }
                    if d.get("manifest")
                    else None,
                },
            )
            outcome, stored = stage_copy(
                v,
                path,
                cid,
                version=d.get("version"),
                part=int(d.get("part") or 1),
                total=int(d.get("total") or 1),
                original=str(d.get("original", "1")).lower() not in ("0", "false"),
                expected=sha,
            )
            counts[outcome] += 1
            if d.get("row"):
                from .review import link

                for target in v.all(
                    """SELECT te.target_id FROM target_evidence te JOIN catalog_row r ON te.row_id=r.id JOIN catalog c ON r.catalog_id=c.id WHERE r.locator=? AND c.snapshot_id=?""",
                    (d["row"], d["snapshot"]),
                ):
                    link(
                        v,
                        cid,
                        stored,
                        target["target_id"],
                        "candidate",
                        "本地书目路径指向，版本待核",
                        part=int(d.get("part") or 1),
                        total=int(d.get("total") or 1),
                        role=role,
                        version=d.get("version"),
                    )
            if d.get("manifest"):
                v.sql(
                    "UPDATE job SET state='done',next_check=?,error=NULL WHERE ref=? AND kind='download' AND state!='running'",
                    (now(days=30), cid),
                )
            v.sql("INSERT OR REPLACE INTO import_log VALUES(?,?,?,?)", (ident, now(), "ok", stored))
            v.db.commit()
        except (ValueError, ConfigurationError, TypeError, OSError) as exc:
            errors.append(dict(path=rel, error=str(exc)))
    if do:
        if root == inbox and not just:
            v.setmeta("inbox_bytes", sum(p.stat().st_size for p in paths if p.is_file()))
        if errors:
            atomic(v.file("exports/import-errors.jsonl"), "".join(dump(x) + "\n" for x in errors))
            for x in errors:
                v.issue("import", "本地导入跳过", **x)
        if counts["saved"] or counts["targets"] or counts["reused"]:
            v.setmeta("rematch", "1")
        v.db.commit()
    return {"dry_run": dry, **counts, "errors": errors}
