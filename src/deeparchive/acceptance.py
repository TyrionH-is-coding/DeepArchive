"""每次重新查询本库和原件。外部验证凭据仅对同一份代码有效。"""

import os
import sys
from collections import Counter

import pymupdf as fitz

from . import __version__
from .gitcheck import git, revision
from .query import Library, status
from .shelf import pdf_path
from .storage import ROOT, ConfigurationError, atomic, dump, key, local, now, parse

TITLES = {
    "software": "软件交付",
    "archive": "真实文件归档",
    "survey": "全国普查",
    "cycle": "当期可收任务",
    "complete": "全国资料齐全",
    "recovery": "本地可恢复性",
    "git": "Git 交付",
}
STATES = {
    "passed": "通过",
    "partial": "部分完成",
    "blocked": "受阻",
    "failed": "未通过",
    "not_run": "未执行",
}


def code_version(root=ROOT):
    paths = []
    for folder in ("src", "config", "migrations", "scripts", "schemas", "tests"):
        for p in (root / folder).rglob("*"):
            if p.is_file() and p.suffix.lower() in (
                ".py",
                ".ps1",
                ".sql",
                ".json",
                ".csv",
                ".toml",
                ".js",
                ".css",
                ".html",
            ):
                paths.append(p)
    paths.extend(p for p in (root / "uv.lock", root / "pyproject.toml") if p.exists())
    return key(
        [(str(p.relative_to(root)), p.read_bytes().replace(b"\r\n", b"\n").hex()) for p in sorted(paths)]
    )


def read_state(v, name):
    path = v.file("state/" + name + ".json")
    try:
        return parse(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def verified_delivery(head, delivery):
    """公开和私有仓库均可交付，缺失可见性记录时不能推断仓库已公开。"""
    return bool(
        head
        and isinstance(delivery, dict)
        and delivery.get("local") == head == delivery.get("remote")
        and isinstance(delivery.get("private"), bool)
        and delivery.get("repository")
        and delivery.get("at")
    )


def representatives(v, lib):
    items = []
    for kind in ("student", "teacher", "standard"):
        matches = sorted(
            (r for r in lib.items.values() if r["kind"] == kind and r["verified_pdf"]),
            key=lambda x: (
                "七年级上册" not in x["title"],
                "篮球" not in x["title"],
                "数学" not in x["title"],
                x["title"],
            ),
        )
        for row in matches:
            parts = []
            valid = {x["id"] for x in row["versions"] if x["verified_pdf"]}
            for f in row["files"]:
                if (
                    f["version"] not in valid
                    or f["match"] != "confirmed"
                    or f["format"] != "pdf"
                    or not f["original"]
                ):
                    continue
                try:
                    p = pdf_path(v, f["id"])
                    with fitz.open(p) as doc:
                        if len(doc) != f["pages"]:
                            continue
                        n = len(doc) // 2
                        b = doc[n].get_pixmap(matrix=fitz.Matrix(0.25, 0.25), colorspace=fitz.csGRAY)
                        if min(b.samples, default=255) > 247:
                            continue
                    parts.append(
                        dict(
                            kind=kind,
                            id=row["id"],
                            object_id=f["id"],
                            title=row["title"],
                            filename=p.name,
                            pages=f["pages"],
                            file=f["path"],
                            sha256=f["hash"],
                            edition=row["edition"],
                            isbn=row["isbn"],
                            source=f["source_id"],
                            date=f["acquired"],
                            basis=f["basis"],
                            rendered_page=n + 1,
                        )
                    )
                except (OSError, ValueError, RuntimeError, ConfigurationError):
                    continue
                if row["total"] == 1:
                    break
            if len(parts) >= row["total"]:
                items.extend(parts)
                break
    return items


def acceptance(v, lib=None, stats=None):
    lib = lib or Library(v)
    stats = stats or status(v, lib)
    term = stats["term"]
    measured = now()
    results = {}

    def add(k, st, evidence, counts, blockers=(), action=""):
        results[k] = {
            "title": TITLES[k],
            "status": st,
            "measured_at": measured,
            "evidence": evidence,
            "counts": counts,
            "blockers": list(blockers),
            "next_action": action,
        }

    receipt = read_state(v, "validation")
    current = code_version()
    valid = receipt.get("code_version") == current and not v.meta("demo")
    installed = valid and receipt.get("windows") and os.name == "nt"
    tests = receipt.get("cases", []) if valid else []
    required = {f"A{n:02d}" for n in range(1, 25)}
    ready = (
        installed
        and not (required - set(tests))
        and receipt.get("passed")
        and receipt.get("clean_install")
        and receipt.get("offline_report")
        and receipt.get("scripts")
        and receipt.get("api")
    )
    add(
        "software",
        "passed"
        if ready
        else "failed"
        if valid and receipt.get("failed")
        else "partial"
        if valid
        else "not_run",
        {
            "version": __version__,
            "python": sys.version.split()[0],
            "code_version": current,
            "validation": receipt if valid else None,
        },
        {"cases": len(required.intersection(tests)), "required": 24},
        []
        if ready
        else [
            receipt.get("reason", "尚无当前代码的完整 Windows 验证记录")
            if valid
            else "尚无当前代码的验证记录"
        ],
        "运行 .\\scripts\\Verify.ps1 -Real",
    )
    real = not v.meta("demo")
    samples = representatives(v, lib)
    classes = {x["kind"] for x in samples}
    first = stats["initial"]
    first_done = all(x["candidates"] and not x["unattempted"] for x in first.values())
    ok = real and len(classes) == 3 and first_done
    add(
        "archive",
        "passed" if ok else "not_run" if not real else "partial" if classes else "failed",
        {
            "initial": first,
            "opened": samples,
            "check": "逐件核对代表性整册的 SHA-256、页数并离线渲染正文中页",
        },
        stats["library"],
        ([] if real else ["演示数据不参加真实验收"])
        + ([] if first_done else ["首批入口尚未处理完"])
        + [k + " 缺少可打开的核验样本" for k in sorted({"student", "teacher", "standard"} - classes)],
        "从书架核对所列原件的版权页与来源",
    )
    survey = v.all("SELECT * FROM survey WHERE term=?", (term,))
    basis = [x for x in survey if not x["parent"]]
    attempted = {
        x["id"]
        for x in survey
        if x["checked"]
        and v.scalar(
            """SELECT 1 FROM discovery_attempt d JOIN job j ON j.id=d.job_id WHERE j.ref=? AND j.kind='survey'""",
            (x["id"],),
        )
    }
    counter = Counter(x["outcome"] for x in survey)
    unknowns = stats["publishers"]
    delegate_gap = sum(
        x["outcome"] == "委托地市发布" and not any(y["parent"] == x["id"] for y in survey)
        for x in survey
    )
    from .catalog import catalog_ledger

    unparsed = sum(1 for c in catalog_ledger(v, term) if c["kind"] == "catalog" and not c["parsed"])
    survey_ok = (
        len(basis) >= 66
        and len(attempted) == len(survey)
        and not delegate_gap
        and unknowns["planned"] > 0
        and unknowns["planned"] == unknowns["attempted"]
    )
    counts = {
        "minimum": 66,
        "planned": len(survey),
        "base": len(basis),
        "delegated": len(survey) - len(basis),
        "attempted": len(attempted),
        "not_attempted": max(66, len(survey)) - len(attempted),
        "unparsed": unparsed,
        "publishers": unknowns,
        "outcomes": dict(counter),
    }
    add(
        "survey",
        "passed" if survey_ok else "partial" if attempted else "not_run",
        ["survey.csv", "catalogs.csv", "publishers.csv", "sources.csv"],
        counts,
        [] if survey_ok else ["基础任务、地市或出版单位尚未核查完"],
        "对缺失和仅通知的入口补录正式目录",
    )
    unavailable = dict(
        v.sql(
            "SELECT state,count(*) FROM job WHERE term=? AND state IN ('failed','gone','quarantine','blocked','restricted') GROUP BY state",
            (term,),
        )
    )
    overdue = v.scalar(
        """SELECT count(*) FROM candidate c WHERE role!='excluded' AND c.access='direct_file' AND c.state='located'
             AND c.term=? AND NOT EXISTS(SELECT 1 FROM job WHERE ref=c.id AND (state='done' OR next_check IS NOT NULL))""",
        (term,),
    )
    current_run = stats["run"].get("state")
    cycle_ok = bool(
        real
        and survey_ok
        and first_done
        and not stats["due"]
        and not overdue
        and current_run in ("done", "partial")
        and not stats["paused"]
    )
    cycle_blocks = []
    if not cycle_ok:
        cycle_blocks.append("仍有到期任务、周期中断或普查尚未完成")
    add(
        "cycle",
        "passed" if cycle_ok else "partial" if current_run else "not_run",
        ["tasks.csv", "pdf-tasks.csv", "manifests/"],
        {
            "due": stats["due"],
            "unhandled_candidates": overdue,
            "external_or_pending": unavailable,
            "state": current_run,
        },
        cycle_blocks,
        "按 tasks.csv 中登记的时间续跑",
    )
    c = stats["coverage"]
    complete = bool(
        real
        and c["denominator"]
        and c["confidence"] == "已核定"
        and not c["unconfirmed"]
        and not c["unresolved"]
        and not c["catalogs"]["pending"]
        and c["verified"] == c["denominator"]
        and not c["inactive_medium"]
    )
    blockers = []
    if c["confidence"] != "已核定":
        blockers.append("分母未确认，国家两类目录或部分地区正式表尚未核实")
    if c["denominator"] > c["verified"]:
        blockers.append("已确认的应收项仍有未核验原件或缺卷")
    if c["catalogs"]["pending"]:
        blockers.append("目录还有待核行")
    add(
        "complete",
        "passed" if complete else "blocked" if c["confidence"] != "已核定" else "partial",
        ["coverage.json", "missing.csv", "review.csv"],
        {
            "known": c["denominator"],
            "verified": c["verified"],
            "verified_pdf": c["verified_pdf"],
            "confidence": c["confidence"],
            "unknown_scopes": len(c["unresolved"]),
            "pdf_complete": bool(complete and c["verified_pdf"] == c["denominator"]),
        },
        blockers,
        "取得对应学期义教、高中原表，核验分母后补齐各卷",
    )

    def last_backup(kind, extra=""):
        return v.one(
            "SELECT at,location,count,verified,independent FROM backup_set WHERE kind=? AND verified IS NOT NULL "
            + extra
            + " ORDER BY at DESC LIMIT 1",
            (kind,),
        )

    index = last_backup("index")
    full = last_backup("full")
    independent = last_backup("full", " AND independent=1")
    drill = receipt.get("restore_test") if valid else None
    offline = read_state(v, "offline-check")
    tested = bool(offline.get("uuid") == v.uuid and offline.get("success") and not v.meta("demo"))
    protected = not stats["library"]["unprotected_objects"] and independent
    safe = index and drill and tested and protected
    recover_gaps = []
    if not tested:
        recover_gaps.append("尚需离线检索和打开实测")
    if not drill:
        recover_gaps.append("尚无当前版本的隔离恢复演练")
    if not protected:
        recover_gaps.append(
            "仅本机一份，硬盘损坏可能丢失" if not full else "独立物理盘副本未覆盖全部对象"
        )
    add(
        "recovery",
        "passed" if safe else "partial" if samples or index or full else "not_run",
        {
            "index": index,
            "full": full,
            "independent": independent,
            "last_restore_test": drill,
            "offline": offline if tested else None,
        },
        {"unprotected": stats["library"]["unprotected_objects"]},
        recover_gaps,
        "指定独立本地备份目录后执行 backup --full --to，再执行 backup verify",
    )
    delivery = read_state(v, "delivery")
    head = revision(ROOT) if (ROOT / ".git").exists() else None
    dirty = bool(git(ROOT, "status", "--porcelain", ok=False)) if head else True
    checked = bool(valid and receipt.get("git_check"))
    clean = checked and head and not dirty
    remote = bool(clean and verified_delivery(head, delivery))
    add(
        "git",
        "passed" if remote else "partial" if checked or head else "not_run",
        {
            "head": head,
            "repository": delivery.get("repository") if remote else None,
            "private": delivery.get("private") if remote else None,
            "checked_at": delivery.get("at") if remote else None,
        },
        {
            "local_ready": checked,
            "committed": bool(head),
            "clean": not dirty,
            "pushed": remote,
            "remote_verified": remote,
        },
        [] if remote else ["尚未通过本地检查或缺少与当前提交一致的远端核对记录"],
        "检查拟推送历史与远端分支提交 ID",
    )
    return {
        "schema_version": 1,
        "measured_at": measured,
        "term": term,
        "run_id": stats["run"].get("id"),
        "exit_code": stats["run"].get("exit_code"),
        "results": results,
    }


def write_acceptance(folder, record):
    atomic(folder / "acceptance.json", dump(record))
    lines = ["# DeepArchive 验收记录", f"{record['term']} · {local(record['measured_at'])}"]
    for d in record["results"].values():
        lines.extend(
            [
                "",
                f"## {d['title']} · {STATES[d['status']]}",
                "",
                f"核对时间 {local(d['measured_at'])}",
                "",
                "阻塞原因　" + ("，".join(d["blockers"]) or "无"),
                "",
                "下一步　" + d["next_action"],
                "",
                "计数和证据",
                "",
                "```json",
                dump({"counts": d["counts"], "evidence": d["evidence"]}),
                "```",
            ]
        )
    atomic(folder / "acceptance.md", "\n".join(lines) + "\n")
