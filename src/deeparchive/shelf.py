"""同一组资料视图服务于双击可读书架、离线报告和本地管理页。"""

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .archive import inspect_file
from .catalog import publisher_ledger
from .export import safe_name
from .query import LABELS, Library
from .storage import PACKAGE, ConfigurationError, atomic, digest, dump, inside, local


def launch(path):
    path = Path(path)
    if not path.is_file():
        raise ConfigurationError("文件不存在")
    if os.name == "nt":
        os.startfile(str(path))
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def pdf_path(v, ident, *, check=True):
    a = v.one(
        """SELECT a.* FROM asset a WHERE id=? AND technical='passed' AND format='pdf'
        AND EXISTS(SELECT 1 FROM acquisition ac WHERE ac.hash=a.hash AND ac.role!='excluded')""",
        (ident,),
    )
    if not a:
        raise ConfigurationError("该对象不存在或未通过 PDF 技术检查")
    from .archive import object_path

    if a["path"] != object_path(a["hash"], "pdf"):
        raise ConfigurationError("对象路径异常")
    p = v.file(a["path"])
    if not p.is_file() or p.stat().st_size != a["bytes"] or check and digest(p) != a["hash"]:
        raise ConfigurationError("原件变化，请运行 verify --all")
    if check:
        inspect_file(p, "pdf")
    return p


def open_item(v, ident, *, dry=False, launcher=None):
    from .archive import InvalidAsset

    if v.scalar("SELECT 1 FROM asset WHERE id=?", (ident,)):
        docs = [ident]
    else:
        row = Library(v).lookup(ident)
        if not row:
            raise ConfigurationError("资料 ID 不存在")
        files = [
            f
            for f in row["files"]
            if f["technical"] == "passed" and f["format"] == "pdf" and f["match"] != "rejected"
        ]
        if len(files) > 1 and any(f["role"] == "chapter" for f in files) and not dry:
            raise ConfigurationError("该记录有多个单元，请用 search 查询后指定章节文件 ID")
        if len({f["version"] for f in files}) > 1 or len({(f["id"], f["part"]) for f in files}) > len(
            {f["part"] for f in files}
        ):
            raise ConfigurationError(
                "存在多个版本，请使用明确的文件 ID " + ", ".join(dict.fromkeys(f["id"] for f in files))
            )
        docs = list(dict.fromkeys(f["id"] for f in files))
    if not docs:
        raise ConfigurationError("没有可读本地 PDF")
    result = []
    for id_ in docs:
        try:
            p = pdf_path(v, id_)
        except InvalidAsset as e:
            raise ConfigurationError(str(e)) from e
        if not dry:
            (launcher or launch)(p)
        result.append({"id": id_, "path": str(p), "sha256": p.stem, "opened": not dry})
    return result


def safe_url(value):
    if not isinstance(value, str) or not re.match(r"^https?://", value, re.I):
        return ""
    try:
        parts = urlsplit(value)
        if (
            not parts.hostname
            or parts.username
            or parts.password
            or re.search(r"(?i)[?&](?:signature|token|x-amz-|secret|auth|access_token)", value)
        ):
            return ""
    except ValueError:
        return ""
    return value


def compact_item(row, verified=frozenset()):
    d = {
        k: row[k]
        for k in (
            "id",
            "title",
            "kind",
            "scope",
            "grade",
            "stage",
            "volume",
            "subject",
            "publisher",
            "isbn",
            "edition",
            "printing",
            "module",
            "series",
            "standard_year",
            "revision_year",
            "variant",
            "system",
            "medium",
            "total",
            "missing_parts",
            "sections",
            "companion",
            "verified_pdf",
            "has_pdf",
            "located",
            "arrived",
            "verified",
            "original_pdf",
            "set_complete",
            "access",
            "check",
            "match",
            "pending",
            "use_scope",
            "keywords",
        )
        if row.get(k)
    }
    d["refs"] = [
        {
            "term": e["term"],
            "region": e["region"],
            "source": e["source_id"],
            "code": e.get("code") or e.get("approval"),
            "locator": e.get("locator"),
            "counted": int(e["counted"]),
            "url": safe_url(e.get("url")),
        }
        for e in row["evidence"]
    ]
    d["files"] = []
    from .sections import reading_order

    for f in reading_order(row["files"]) if row.get("sections") else row["files"]:
        x = {
            k: f.get(k)
            for k in (
                "id",
                "role",
                "part",
                "total",
                "hash",
                "name",
                "format",
                "pages",
                "technical",
                "access",
                "match",
                "basis",
                "source_id",
                "style",
                "integrity",
                "bytes",
                "error",
                "original",
                "blocking",
                "version",
                "parent",
                "member",
                "use_scope",
            )
        }
        if f["technical"] == "passed" and f["format"] == "pdf":
            x["path"] = f["path"]
            if f["hash"] not in verified:
                x["other_pdf"] = True
        x["source"] = safe_url(f["page"] or f["url"])
        if f.get("rights"):
            x["rights"] = safe_url(f["rights"])
        x["date"] = local(f["acquired"])[:10] if f["acquired"] else None
        d["files"].append(x)
    if row["reviews"]:
        d["issues"] = [r["id"] for r in row["reviews"]]
    if row["relations"]:
        d["relations"] = row["relations"]
    if row["attempts"]:
        d["tried"] = [
            {
                "date": local(j["updated"]),
                "error": j["error"],
                "next": local(j["next_check"]) if j["next_check"] else None,
                "hits": j["evidence"].get("hit_count"),
                "scope": j["evidence"].get("method"),
                "sources": [len(group["sources"]) for group in j["evidence"].get("rounds", [])],
                "examples": [
                    h["title"]
                    for group in j["evidence"].get("rounds", [])
                    for h in group.get("hits", [])
                ][:3],
            }
            for j in row["attempts"][:3]
        ]
    return d


def display(v, lib, status, *, shelf=False):
    _, verified = lib.verified_holdings()
    data = {
        "labels": LABELS,
        "priority": bool(v.meta("priority.build")) and v.meta("priority.enabled") == "1",
        "demo": v.meta("demo") == "1",
        "discovery": v.file("reports/latest/discovery.html").is_file(),
        "items": [compact_item(r, verified) for r in lib.items.values()],
        "status": {k: x for k, x in status.items() if k not in ("run",)},
    }
    data["status"]["run"] = {
        k: status["run"].get(k) for k in ("id", "state", "started", "ended", "exit_code")
    }
    if not shelf:
        data["surveys"] = v.all(
            "SELECT region,stage,layer,outcome,entry,checked,next_check FROM survey WHERE term=? ORDER BY layer,region,stage",
            (status["term"],),
        )
        data["sources"] = v.all(
            "SELECT id,agency,url,level,status,error,access,checked,success,next_check FROM source WHERE access!='local_import' ORDER BY level,id"
        )
        data["publishers"] = list(publisher_ledger(v))
        data["catalogs"] = (
            v.all("""SELECT c.scope,c.state,c.parsed,c.pending,c.excluded,c.issue,c.term,s.source_id,s.title
            FROM catalog c JOIN snapshot s ON c.snapshot_id=s.id WHERE c.kind NOT IN ('publication','superseded') ORDER BY c.term DESC,c.scope""")
        )
        data["reviews"] = (
            v.all("""SELECT r.id,r.category,r.reason,r.target_id,r.candidate_id,r.hash,r.state,r.severity,r.evidence,c.source_id,c.title candidate_title,e.title target_title
              FROM review r LEFT JOIN candidate c ON r.candidate_id=c.id LEFT JOIN target t ON t.id=r.target_id LEFT JOIN edition e ON t.edition_id=e.id
              WHERE r.state IN ('open','deferred') ORDER BY r.severity,r.created""")
        )
        data["history"] = v.all(
            "SELECT id,term,state,started,ended,exit_code FROM run ORDER BY started DESC LIMIT 60"
        )
        data["events"] = v.all(
            "SELECT kind,ref,at,detail FROM change_event WHERE kind IN ('index.diff','snapshot.changed','match.reopened','decision.created','decision.undone','edition.corrected','asset.repaired','asset.damaged') ORDER BY seq DESC LIMIT 100"
        )
        data["decisions"] = v.all(
            "SELECT id,review_id,action,decided,operator,reason,undo_of FROM decision ORDER BY decided DESC LIMIT 150"
        )
        data["batches"] = v.all(
            "SELECT detail FROM change_event WHERE kind='batch.closed' ORDER BY seq DESC LIMIT 80"
        )
    return data


def template(data, mode, prefix):
    from jinja2 import Environment, FileSystemLoader

    engine = Environment(loader=FileSystemLoader(PACKAGE / "web"), autoescape=True)
    return engine.get_template("index.html").render(
        mode=mode,
        prefix=prefix,
        demo=data.get("demo"),
        priority=data.get("priority"),
        discovery=data.get("discovery"),
        data=dump(data)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029"),
    )


def rebuild(v, lib, status, shortcuts=False, *, projection=None):
    data = (
        {
            k: projection[k]
            for k in ("labels", "demo", "items", "status", "discovery", "priority")
            if k in projection
        }
        if projection is not None
        else display(v, lib, status, shelf=True)
    )
    path = v.file("shelf/index.html")
    main = None
    if data.get("priority"):
        from . import priority_reports

        atomic(v.file("shelf/archive.html"), template(data, "shelf", "../"))
        if not priority_reports.write(v):
            raise ValueError("主科索引尚未建立，请先执行 priority")
        if shortcuts:
            main = {r["hash"] for r in v.sql("SELECT hash FROM priority_books")}
    else:
        atomic(path, template(data, "shelf", "../"))
    if shortcuts:
        for row in data["items"]:
            for f in row["files"]:
                if (
                    not f.get("path")
                    or f["match"] == "rejected"
                    or (main is not None and f["hash"] not in main)
                ):
                    continue
                name = safe_name(row["title"], 54) + "-" + str(f["part"]) + "-" + f["hash"][:10] + ".url"
                target = inside(v.file("shelf/files"), name)
                if len(str(target)) > 245:
                    continue
                content = "[InternetShortcut]\r\nURL=" + v.file(f["path"]).as_uri() + "\r\n"
                atomic(target, content.encode("utf-8-sig"))
    return path
