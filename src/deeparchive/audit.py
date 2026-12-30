"""逐对象重算字节、回看关键页。状态报告使用候选、取得记录、任务三个层级。"""

import csv
import re
from collections import Counter, defaultdict

import pymupdf as fitz

from .archive import inspect_file
from .storage import ConfigurationError, digest, dump, now, parse, uid
from .verify import EDITION, illegible_text, isbns, norm, ocr_pages

PAGE_HINT = re.compile(
    r"第[一二三四五六七八九十0-9]+版|版权|图书在版编目|出版发行|编目数据|isbn|第\d+次印刷", re.I
)
REVISION = re.compile(
    r"(?:19|20)\d{2}年(?:版|修订|审定|秋季|春季)|(?:19|20)\d{2}年\d{1,2}月第\d+次印刷|(?:19|20)\d{2}年版课程标准"
)
MARKERS = re.compile(
    "义务教育.{0,6}教科书|普通高中教科书|教师教学用书|教师用书|教学参考书|课程标准|课程方案|同步练习|实验册|助学读本|教师指导用书|活动手册|教材目录|教学用书目录|零售价格|样章|样书|试读"
)


def unique(values):
    return list(dict.fromkeys(x for x in values if x))


def key_pages(v, a, path):
    prev = parse(a.get("evidence"))
    samples = prev.get("sample") or {}
    checked = {}
    ocr = set(prev.get("ocr_pages", []))
    absent = []
    with fitz.open(path) as doc:
        if len(doc) != a["pages"]:
            raise ValueError("页数变化")
        # 逐份复看封面、前置页和末尾版权位置；原有 OCR 只在字节复核后复用。
        pages = sorted(set(range(min(6, len(doc)))) | set(range(max(0, len(doc) - 3), len(doc))))
        for i in pages:
            page = doc[i]
            current = norm(page.get_text("text", sort=True))
            prior = norm(samples.get(str(i + 1)))
            if i + 1 in ocr and prior:
                current = prior
            if i + 1 not in ocr and (illegible_text(current) or illegible_text(prior)):
                current = prior = ""
                absent.append(i)
            elif not current and not prior and i == 0 and i + 1 not in ocr:
                absent.append(i)
            checked[i + 1] = current or prior
        if absent:
            more = ocr_pages(doc, absent, v.file("cache"), v.cfg["verify"])
            for i in absent:
                recovered = norm(more.get(i, ""))
                if recovered:
                    checked[i + 1] = recovered
                    ocr.add(i + 1)
        middle = doc[len(doc) // 2]
        middle.get_pixmap(matrix=fitz.Matrix(0.1, 0.1), alpha=False)
    text = "\n".join(checked.values())
    imprint = {n: s for n, s in checked.items() if PAGE_HINT.search(s)}
    cut = []
    for n, s in imprint.items():
        m = PAGE_HINT.search(s)
        cut.append(f"p{n} " + s[max(0, m.start() - 30) : m.end() + 64])
    return dict(
        pages_checked=list(checked),
        ocr=sorted(ocr.intersection(checked)),
        ocr_missing=not checked.get(1),
        middle=a["pages"] // 2 + 1,
        cover=checked.get(1, "")[:170],
        imprint=cut[:4],
        imprint_lines=prev.get("imprint_lines") or {},
        editions=unique([*(prev.get("edition") or []), *EDITION.findall(text)]),
        isbn=unique([*(prev.get("isbn") or []), *isbns(text)]),
        revision=unique(REVISION.findall(text)),
        markers=unique(MARKERS.findall(text)),
        sample_type=prev.get("type"),
        text_pages=prev.get("text_pages"),
        warnings=prev.get("completeness"),
        barcode=prev.get("barcode_isbn"),
    )


def inspect(v, a):
    result = {}
    try:
        path = v.file(a["path"])
        if not path.is_file():
            raise ValueError("路径失效")
        stat = path.stat()
        result.update(sha256=digest(path), size=stat.st_size, modified_ns=stat.st_mtime_ns)
        if result["size"] != a["bytes"] or result["sha256"] != a["hash"]:
            raise ValueError("字节或长度与原记录不符")
        fmt, pages = inspect_file(path, a["format"])
        result.update(format=fmt, pages=pages)
        if fmt != a["format"] or pages != a["pages"]:
            raise ValueError("格式或页数变化")
        result["readable"] = True
        if fmt == "pdf":
            result.update(key_pages(v, a, path))
    except (OSError, RuntimeError, ValueError, ConfigurationError) as exc:
        result["error"] = str(exc)[:180]
    return result


def cached_check(v, a, since):
    if not since:
        return False
    recent = v.one(
        "SELECT ok,evidence FROM asset_audit WHERE hash=? AND checked>=? ORDER BY checked DESC LIMIT 1",
        (a["hash"], since),
    )
    if not recent or not recent["ok"]:
        return False
    check = parse(recent["evidence"])
    try:
        stat = v.file(a["path"]).stat()
    except (OSError, ConfigurationError):
        return False
    return (
        not check.get("error")
        and check.get("sha256") == a["hash"]
        and check.get("modified_ns") == stat.st_mtime_ns
        and check.get("size") == stat.st_size == a["bytes"]
        and check.get("pages") == a["pages"]
    )


def audit(v, *, since=None, hook=None):
    summary = Counter()
    ids = v.all(
        "SELECT hash,path,bytes,pages FROM asset WHERE format='pdf' AND technical IS NOT 'retired' ORDER BY acquired"
    )
    for item in ids:
        if hook:
            hook()
        h = item["hash"]
        if cached_check(v, item, since):
            summary["already"] += 1
            continue
        a = v.one("SELECT * FROM asset WHERE hash=?", (h,))
        row = inspect(v, a)
        ok = bool(row.get("readable"))
        stamp = now()
        v.add("asset_audit", hash=h, checked=stamp, ok=int(ok), evidence=dump(row))
        if not ok or row.get("error"):
            v.issue(
                "integrity" if not ok else "ocr", row.get("error") or "读取未通过", sha=h, checked=stamp
            )
        else:
            for issue in v.all(
                """SELECT id FROM review WHERE state='open' AND category='ocr' AND hash=?
                    AND EXISTS (SELECT 1 FROM asset_audit a WHERE a.hash=review.hash
                    AND a.checked=json_extract(review.evidence,'$.checked')
                    AND json_extract(a.evidence,'$.error')=review.reason)""",
                (h,),
            ):
                v.update("review", issue["id"], state="superseded", updated=stamp)
                v.event("review.superseded", issue["id"], reason="关键页检查已成功重做", checked=stamp)
        summary["passed" if ok else "failed"] += 1
        if row.get("ocr"):
            summary["ocr"] += 1
        if row.get("ocr_missing"):
            summary["cover_unread"] += 1
        if sum(summary[k] for k in ("passed", "failed")) % 25 == 0:
            v.db.commit()
    v.event("audit.pdf", uid(), counts=dict(summary))
    return dict(summary)


def audits(v):
    return {
        r["hash"]: dict(checked=r["checked"], ok=bool(r["ok"]), **parse(r["evidence"]))
        for r in v.sql("""SELECT * FROM asset_audit a WHERE checked=(SELECT max(checked)
                    FROM asset_audit b WHERE a.hash=b.hash)""")
    }


def old_tasks(v, base):
    p = v.file(f"reports/baseline/{base['term']}/pdf-tasks.csv")
    if digest(p) != base["reports"]["pdf-tasks.csv"]:
        raise ConfigurationError("对照任务清单校验失败")
    with p.open(encoding="utf-8-sig", newline="") as f:
        return {r["candidate_id"].lstrip("\u200b"): r["state"] for r in csv.DictReader(f)}


def reconciliation(v, base, lib, inspections):
    old = old_tasks(v, base)
    rows = v.all("""SELECT c.id candidate_id, c.source_id,c.title,c.url,c.state,c.error,c.next_check,
              ac.id acquisition_id,ac.hash,ac.parent,ac.member,ac.acquired,coalesce(ac.role,c.role) role,
              ac.snapshot_id,ac.original,ac.total,ac.part,c.kind,c.page,a.path,a.bytes,a.format,a.pages,
              a.technical,a.blocking,c.access FROM candidate c LEFT JOIN acquisition ac ON ac.candidate_id=c.id
              LEFT JOIN asset a ON a.hash=ac.hash
              WHERE a.format='pdf' OR c.url LIKE '%.pdf%'
                 OR lower(json_extract(c.detail, '$.filename')) LIKE '%.pdf'
              ORDER BY ac.acquired,c.id""")
    jobs = defaultdict(list)
    attempts = defaultdict(list)
    for x in v.sql("""SELECT id,job_id,checked,outcome,reason,next_check,evidence FROM discovery_attempt
                     WHERE scope IN ('download','media') ORDER BY checked"""):
        attempts[x["job_id"]].append(dict(x, evidence=parse(x["evidence"])))
    for j in v.all("SELECT id,kind,ref FROM job WHERE kind IN ('download','unpack','media')"):
        jobs[(j["kind"], j["ref"])].append(j["id"])
    linked = set()
    for r in rows:
        if r["hash"]:
            linked.add(r["hash"])
    seen = {r["candidate_id"] for r in rows}
    for cid in old.keys() - seen:
        rows.append(dict(candidate_id=cid, hash=None, parent=None, state="未找到对应关系"))
    for h, a in lib.objects.items():
        if a["format"] == "pdf" and h not in linked:
            rows.append(dict(a, candidate_id=None, parent=None))
    local = defaultdict(list)
    history = defaultdict(set)
    for r in rows:
        cid, h = r["candidate_id"], r["hash"]
        if h:
            history[cid].add(h)
            if old.get(cid) == "local" and h in base["objects"]:
                local[h].append(r)
    for r in rows:
        cid, h = r["candidate_id"], r["hash"]
        test = inspections.get(h, {})
        origin = local[h]
        provenance = jobs["download", cid] + jobs["media", cid] + jobs["unpack", r["parent"]]
        checks = [x for job in provenance for x in attempts[job]]
        r.update(
            baseline=old.get(cid),
            in_scope=h in lib.active,
            baseline_object=h in base["objects"],
            job_id=" | ".join(provenance),
            attempt_history=checks,
            last_checked=checks[-1]["checked"] if checks else None,
            attempts=sum(x["evidence"].get("attempts", 0) or 0 for x in checks),
            last_http=checks[-1]["evidence"].get("http") if checks else None,
            task_route="压缩包成员"
            if r["parent"]
            else "独立文件"
            if provenance
            else "本地导入"
            if r.get("access") == "local_import"
            else "未建下载任务",
            reports=len(origin),
            sources=len(set(i["source_id"] for i in origin)),
            urls=len(set(i["url"] for i in origin)),
            versions=len(history[cid]),
            recovery="多来源同字节"
            if len(set(i["source_id"] for i in origin)) > 1
            else "同来源多入口"
            if len(origin) > 1
            else "唯一"
            if h
            else "未取得",
            result=("复核通过" if test.get("ok") else test.get("error", "尚未复核"))
            if h
            else "无对应原件",
            checked=test.get("checked"),
            checked_sha256=test.get("sha256"),
            path_on_disk=str(v.file(r["path"])) if r.get("path") else "",
        )
    return rows


def annotate(v, sha, details, operator, *, target=None):
    """把复核事实和分歧绑定到已检查的字节。另走复核流程才会改变配对。"""
    from .storage import key

    state = v.one("SELECT ok FROM asset_audit WHERE hash=? ORDER BY checked DESC LIMIT 1", (sha,))
    if (
        not operator
        or not state
        or not state["ok"]
        or not all(details.get(x) for x in ("cover", "copyright", "conclusion", "action"))
    ):
        raise ConfigurationError("请提供已核原件、复核人、封面、版权页、结论与待办")
    if target and not v.scalar("SELECT 1 FROM asset_link WHERE hash=? AND target_id=?", (sha, target)):
        raise ConfigurationError("该原件没有对应的候选关系")
    ident = key(sha, target, details, operator)
    if not v.scalar("SELECT 1 FROM edition_note WHERE id=?", (ident,)):
        v.add(
            "edition_note",
            id=ident,
            hash=sha,
            target_id=target,
            checked=now(),
            operator=operator,
            evidence=dump(details),
        )
        v.event("edition.reviewed", ident, sha256=sha, target=target, operator=operator)
    return ident


def reconcile_example(v, sha, cid, page, operator, reason):
    """复读后撤销把正文图表数据当成目录页码的告警。"""
    import unicodedata

    from . import pagecheck, verify

    a = v.one(
        """SELECT a.*,c.term,c.role FROM asset a JOIN acquisition ac ON a.hash=ac.hash
      JOIN candidate c ON c.id=ac.candidate_id WHERE a.hash=? AND c.id=? AND ac.parent IS NULL
      AND ac.original=1 AND c.access='community' AND c.kind='student' AND a.technical='passed'""",
        (sha, cid),
    )
    if not a or digest(v.file(a["path"])) != sha:
        raise ConfigurationError("无完整的社区来源凭据")
    ev = parse(a["evidence"])
    if ev.get("example_readback") and a["role"] == "full":
        return False
    entries = ev.get("toc_warnings") or []
    check = pagecheck.cached(v.file(a["path"]), pagecheck.cache_path(v, sha), sha, a["pages"])
    text = unicodedata.normalize("NFKC", ev.get("sample", {}).get(str(page), ""))
    if not (
        operator
        and reason
        and check
        and check["rendered"] == a["pages"]
        and not check["duplicates"]
        and not check["issues"]
        and not check["repaired"]
        and a["blocking"]
        and a["role"] == "excerpt"
        and len(entries) == 1
        and entries[0]["page"] == page
        and verify.example_values(text, entries[0]["printed"])
        and page not in ev["ocr_pages"]
        and not ev.get("visual_toc")
        and not ev.get("printed_conflict")
        and not ev.get("sizes")
        and not ev.get("blank")
        and not ev.get("duplicates")
        and not ev.get("ocr_error")
        and not verify.toc_warnings(ev)
        and not verify.printed_conflict(ev)
        and v.scalar("SELECT count(*) FROM acquisition WHERE hash=? OR candidate_id=?", (sha, cid)) == 1
        and not v.scalar(
            """SELECT 1 FROM asset_link WHERE (hash=? OR candidate_id=?)
                        AND (manual OR match IN ('confirmed','rejected') OR role!='excerpt')""",
            (sha, cid),
        )
    ):
        raise ConfigurationError("不符合正文数据误报单独更正条件")
    proof = dict(page=page, operator=operator, reason=reason, prior=ev.pop("toc_warnings"))
    ev["example_readback"] = proof
    return _restore_candidate(v, sha, cid, a, ev, proof)


def reconcile_ocr_contents(v, sha, cid, page, detected, printed, operator, reason):
    """核对一条由独立书籍目录 OCR 误读引起的节选警告。保留识别原文和旧判定。"""
    from . import verify

    a = v.one(
        """SELECT a.*,c.term,c.role,c.kind FROM asset a JOIN acquisition ac ON ac.hash=a.hash
      JOIN candidate c ON c.id=ac.candidate_id WHERE a.hash=? AND c.id=? AND ac.parent IS NULL
      AND c.access='school_only' AND c.kind='student' AND a.technical='passed'""",
        (sha, cid),
    )
    if not a or digest(v.file(a["path"])) != sha:
        raise ConfigurationError("原件或来源校验失败")
    ev = parse(a["evidence"])
    proof = dict(page=page, detected=detected, printed=printed, operator=operator, reason=reason)
    if proof in ev.get("toc_readback", []):
        return False
    if (
        not operator
        or not reason
        or page not in ev["ocr_pages"]
        or not printed
        or len(printed) != len(detected)
        or any(type(i) is not int or not 1 <= i <= a["pages"] for i in printed)
        or detected != sorted(set(detected))
        or len(detected) < 2
        or not a["blocking"]
        or a["role"] != "excerpt"
        or ev.get("toc_warnings") != [dict(page=page, printed=detected)]
        or ev.get("visual_toc")
        or ev.get("printed_conflict")
        or ev["sizes"]
        or ev.get("ocr_error")
        or len(ev["blank"]) >= max(3, a["pages"] // 8)
        or len(ev["duplicates"]) >= max(2, a["pages"] // 12)
        or v.scalar("SELECT count(*) FROM acquisition WHERE hash=? OR candidate_id=?", (sha, cid)) != 1
        or v.scalar(
            """SELECT count(*) FROM asset_link WHERE (hash=? OR candidate_id=?)
                       AND (manual OR match IN ('confirmed','rejected') OR role!='excerpt')""",
            (sha, cid),
        )
    ):
        raise ConfigurationError("限单份原件、仅目录误报且不存在已确认关系")
    ev.setdefault("toc_readback", []).append(proof)
    if verify.toc_warnings(ev) or verify.printed_conflict(ev):
        raise ConfigurationError("目录仍有其他异常")
    del ev["toc_warnings"]
    return _restore_candidate(v, sha, cid, a, ev, proof)


def _restore_candidate(v, sha, cid, a, ev, proof):
    from . import review, verify

    ev.update(blocking=False, completeness="复核目录页码，未发现阻断异常，完整性未独立证实")
    v.sql(
        "UPDATE acquisition SET role='full' WHERE hash=? AND candidate_id=? AND role='excerpt'",
        (sha, cid),
    )
    v.sql("UPDATE candidate SET role='full' WHERE id=?", (cid,))
    v.sql("UPDATE asset_link SET role='full' WHERE hash=? AND candidate_id=? AND manual=0", (sha, cid))
    v.sql(
        "UPDATE review SET state='superseded',updated=? WHERE hash=? AND category='excerpt' AND state='open'",
        (now(), sha),
    )
    verify.apply_analysis(v, sha, ev, a["term"])
    review.match_asset(v, sha)
    v.event("contents.readback", sha, candidate=cid, **proof)
    return True
