"""私有可重放清单、Excel 友好视图与显式的匿名汇总。"""

import csv
import io
import os
import re
import tempfile
from pathlib import Path

from .backup import _copy
from .catalog import catalog_ledger, publisher_ledger
from .gitcheck import public_ok
from .query import Library
from .storage import (
    ROOT,
    ConfigurationError,
    Pause,
    atomic,
    dump,
    inside,
    local,
    safe_root,
    space,
)
from .survey import jurisdictions

FIELDS = "id title kind stage grade subject volume module course publisher series edition printing isbn variant system medium scope terms regions codes approvals total missing_parts sections access check match arrived original_pdf verified verified_pdf companion pending next_check hashes use_scope rights".split()


def excel(value):
    if value is None:
        return ""
    value = dump(value) if isinstance(value, (dict, list, tuple)) else str(value)
    value = value.replace("\0", "")
    if value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) or value.startswith(
        ("\t", "\r", "\n")
    ):
        return "'" + value
    if re.fullmatch(r"[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}", value) or (
        re.fullmatch(r"[0-9a-f]{64}", value) and re.search("[a-df]", value)
    ):
        return value
    if re.match(r"^(?:0\d|\d{11,}|\d+[-/]\d+)", value):
        return "\u200b" + value
    return value


def csv_write(path, fields, rows):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, quoting=csv.QUOTE_ALL)
    writer.writerow(fields)
    for row in rows:
        writer.writerow([excel(row.get(k)) for k in fields])
    atomic(path, buf.getvalue().encode("utf-8-sig"))


def json_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".__da_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            for r in rows:
                out.write(dump({"schema_version": 1, **r}) + "\n")
            out.flush()
            os.fsync(out.fileno())
        from .storage import atomic_replace

        atomic_replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def brief(row):
    out = {k: row[k] for k in FIELDS if k in row}
    for field, col in [
        ("term", "terms"),
        ("region", "regions"),
        ("code", "codes"),
        ("approval", "approvals"),
    ]:
        out[col] = " | ".join(dict.fromkeys(str(x[field]) for x in row["evidence"] if x.get(field)))
    dates = [x["next_check"] for x in row["attempts"] + row["files"] if x.get("next_check")]
    out["next_check"] = local(min(dates)) if dates else None
    out["hashes"] = " | ".join(dict.fromkeys(f["hash"] for f in row["files"] if f.get("hash")))
    return out


def inventory(v, items):
    for row in items:
        item = {k: x for k, x in row.items() if k != "keywords"}
        yield {"record": "item", **item}
    for t in (
        "source",
        "snapshot",
        "acquisition",
        "target_evidence",
        "catalog",
        "catalog_row",
        "relation",
        "assessment",
        "decision",
        "review",
        "change_event",
    ):
        for raw in v.sql("SELECT * FROM " + t):
            d = dict(raw)
            if t == "snapshot":
                d.pop("info", None)
            if t == "source":
                d.pop("policy", None)
            if t == "catalog_row" and d["state"] == "superseded":
                continue
            yield {"record": t, "value": d}


def term_changes(v, term):
    previous = v.scalar(
        "SELECT term FROM run WHERE term!=? AND ended IS NOT NULL AND term IN (SELECT term FROM target_evidence) ORDER BY ended DESC LIMIT 1",
        (term,),
    )

    def collect(t):
        return {
            r["id"]: dict(r)
            for r in v.sql(
                """SELECT DISTINCT t.id,t.kind,e.subject,e.grade,e.publisher,e.volume,e.system,e.title,e.edition
         FROM target t JOIN target_evidence te ON t.id=te.target_id JOIN edition e ON e.id=t.edition_id WHERE te.term=? AND te.counted=1""",
                (t,),
            )
        }

    old = collect(previous) if previous else {}
    current = collect(term)
    added = current.keys() - old.keys()
    removed = old.keys() - current.keys()

    def signature(r):
        return tuple(r[k] for k in ("publisher", "kind", "subject", "grade", "volume", "system"))

    group = {}
    for i in removed:
        if old[i]["publisher"] and old[i]["subject"]:
            group.setdefault(signature(old[i]), []).append(i)
    return {
        "schema_version": 1,
        "term": term,
        "previous": previous,
        "added": sorted(added),
        "not_relisted": sorted(removed),
        "possible_revisions": [
            {"new": i, "old": group[signature(current[i])]}
            for i in sorted(added)
            if signature(current[i]) in group
        ],
        "unconfirmed": [
            r[0]
            for r in v.sql(
                "SELECT target_id FROM target_evidence WHERE term=? GROUP BY target_id HAVING max(counted)=0",
                (term,),
            )
        ],
        "notice": "目录不全时，未再次列出不等于已停用。换版关系仅待核。",
    }


def exports(v, folder, lib, status, *, detailed=True):
    folder.mkdir(exist_ok=True, parents=True)
    term = status["term"]
    cov = {
        **status["coverage"],
        "library": status["library"],
        "sources": status["sources"],
        "initial": status["initial"],
    }
    atomic(folder / "coverage.json", dump(cov))
    if not detailed:
        return
    items = lib.items.values()
    csv_write(folder / "targets.csv", FIELDS, [brief(r) for r in items])
    csv_write(
        folder / "missing.csv",
        FIELDS,
        (brief(r) for r in items if not r["verified_pdf"] and r["scope"] != "unassigned"),
    )
    csv_write(
        folder / "review.csv",
        "id category severity state reason target_id candidate_id hash evidence updated".split(),
        v.all("SELECT * FROM review WHERE state IN ('open','deferred') ORDER BY severity,created"),
    )
    csv_write(
        folder / "survey.csv",
        "id term region stage layer parent query outcome checked next_check entry evidence".split(),
        v.all("SELECT * FROM survey WHERE term=? ORDER BY region,stage", (term,)),
    )
    csv_write(
        folder / "catalogs.csv",
        "term region level kind scope state expected observed parsed pending excluded issue hash provenance".split(),
        catalog_ledger(v),
    )
    csv_write(
        folder / "publishers.csv",
        "name outcome url basis checked next_check source_id website_basis aliases".split(),
        ({**row, "aliases": dump(row["aliases"])} for row in publisher_ledger(v)),
    )
    csv_write(
        folder / "sources.csv",
        "id agency region level access status success checked error next_check url".split(),
        v.all("SELECT * FROM source ORDER BY id"),
    )
    csv_write(
        folder / "tasks.csv",
        "id term kind source_id ref state attempts updated error next_check".split(),
        v.all("SELECT * FROM job ORDER BY created"),
    )
    csv_write(
        folder / "pdf-tasks.csv",
        "source_id year candidate_id title state outcome requested bytes error next_check use_scope rights".split(),
        v.all(
            """SELECT c.source_id,substr(c.term,1,4) year,c.id candidate_id,c.title,c.state,
                json_extract(c.detail,'$.use_scope') use_scope,json_extract(c.detail,'$.rights') rights,
                coalesce(r.outcome,CASE WHEN c.state='local' THEN 'cached' WHEN j.state='queued' THEN 'not_run' ELSE j.state END) outcome,coalesce(r.requested,0) requested,r.bytes,coalesce(r.error,c.error) error,c.next_check
               FROM candidate c LEFT JOIN job j ON j.ref=c.id AND j.term=? AND j.kind='download'
               LEFT JOIN run_file r ON r.candidate_id=c.id AND r.run_id=?
               WHERE c.role!='excluded' AND (lower(c.url) LIKE '%.pdf%' OR lower(json_extract(c.detail,'$.filename')) LIKE '%.pdf'
               OR EXISTS(SELECT 1 FROM acquisition ac JOIN asset a ON ac.hash=a.hash WHERE ac.candidate_id=c.id AND a.format='pdf')) ORDER BY c.source_id,c.discovered""",
            (term, status["run"].get("id")),
        ),
    )
    csv_write(
        folder / "objects.csv",
        "id hash format path bytes pages acquired technical blocking in_scope use_scope rights".split(),
        ({**r, "in_scope": int(r["hash"] in lib.active)} for r in lib.objects.values()),
    )
    json_lines(folder / "inventory.jsonl", inventory(v, items))
    atomic(folder / "term-changes.json", dump(term_changes(v, term)))


def safe_name(name, limit=74):
    text = (
        re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip().rstrip(". ")[:limit].rstrip(". ")
        or "资料"
    )
    if re.match(r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", text, re.I):
        text = "_" + text
    return text


def with_files(v, dest, filters, ids=None):
    if not filters and not ids:
        raise ConfigurationError("带原件导出请指定 --id 或筛选范围")
    root = safe_root(dest, outside=(v.home,))
    if root.exists():
        raise ConfigurationError("导出到新的目录，不覆盖已有文件")
    lib = Library(v)
    items = [r for r in lib.select(**filters) if not ids or r["id"] in ids]
    if not items:
        raise ConfigurationError("没有符合条件的资料")
    selected = {}
    for row in items:
        for f in row["files"]:
            if f["technical"] != "passed" or f["match"] == "rejected":
                continue
            rec = selected.setdefault(
                f["hash"],
                dict(
                    hash=f["hash"],
                    bytes=f["bytes"],
                    original_path=f["path"],
                    use_scope=f.get("use_scope"),
                    rights=f.get("rights"),
                    name=safe_name(row["title"])
                    + "-"
                    + str(f["part"])
                    + "-"
                    + f["hash"][:16]
                    + "."
                    + f["format"],
                    items=[],
                ),
            )
            rec["items"].append(
                {"id": row["id"], "part": f["part"], "role": f["role"], "match": f["match"]}
            )
    if not selected:
        raise ConfigurationError("指定范围没有可读原件")
    if sum(x["bytes"] for x in selected.values()) > space(root, v.cfg)["available"]:
        raise Pause("导出盘空间不足")
    root.mkdir(parents=True)
    for x in selected.values():
        _copy(v.file(x["original_path"]), inside(root, x["name"]), x["hash"])
    json_lines(root / "manifest.jsonl", selected.values())
    if restricted := [x for x in selected.values() if x["use_scope"]]:
        atomic(
            root / "原件使用范围.txt",
            "\n".join(f"{x['name']}　{x['use_scope']}　{x['rights'] or ''}" for x in restricted),
        )
    return {"objects": len(selected), "folder": str(root)}


def public(v, term, root=ROOT):
    lib = Library(v)
    c = lib.coverage(term=term)
    regions = {r["region"] for r in jurisdictions()} | {"地市及其他"}
    data = dict(
        schema_version=1,
        date=local()[:10],
        term=term,
        kinds={k: x["denominator"] for k, x in c["by_kind"].items()},
        regions={k: 0 for k in sorted(regions)},
        denominator_complete=c["confidence"] == "已核定",
    )
    for row in lib.select(term=term):
        seen = set()
        for e in row["evidence"]:
            if e.get("counted") and e["term"] == term:
                seen.add(e["region"] if e["region"] in regions else "地市及其他")
        for region in seen:
            data["regions"][region] += 1
    if not public_ok(dump(data)):
        raise ConfigurationError("公开汇总字段不符")
    path = inside(root, "public/coverage-summary.json")
    atomic(path, dump(data))
    return str(path)
