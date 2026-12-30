"""以基线 ID 和实际文件为两条独立线索，生成可复算的对账结果。"""

from collections import Counter, defaultdict

from . import audit, baseline, finding
from .query import CORE
from .storage import parse


def counts(items):
    rows = list(items)
    return {
        "denominator": len(rows),
        **{k: sum(bool(r and r.get(k)) for r in rows) for k in ("original_pdf", "verified_pdf")},
    }


def cohort(lib, base):
    """冻结集仍按原始 ID 逐条核对，消失和重定向均不能默默缩小分母。"""
    term = base["term"]
    before = base["items"]
    current = baseline.scope(lib, term)
    fixed = {k: r for k, r in before.items() if r["kind"] == "student"}
    after = {k: lib.lookup(k) for k in fixed}
    # 一个目标有多条地方证据时，在每个独立计入的地区各记一次。
    regions = Counter()
    for item in after.values():
        if item:
            regions.update({x["region"] for x in evidence(item, term) if x["counted"] and x["region"]})
    new = current.keys() - before.keys()
    retired = before.keys() - current.keys()
    return dict(
        before=counts(fixed.values()),
        fixed_scope=dict(Counter(x["scope"] for x in fixed.values())),
        fixed_regions=dict(regions),
        after=counts(after.values()),
        current=counts(current.values()),
        student=counts(r for r in current.values() if r["kind"] == "student"),
        added=len(new),
        added_student=sum(current[k]["kind"] == "student" for k in new),
        retired=len(retired),
        retired_student=len(retired & fixed.keys()),
        unresolved=sum(t is None for t in after.values()),
        redirected=sum(t is not None and k != t["id"] for k, t in after.items()),
    ), current


def focus_cohort(base, diff):
    groups = defaultdict(list)
    for r in diff:
        if r["seed"]:
            groups[r["stage"], r["subject"], r["publisher"]].append(r)
    fixed = {i: x for i, x in base["items"].items() if x["kind"] == "student"}
    for (stage, subject, publisher), rows in groups.items():
        same = {
            i: x
            for i, x in fixed.items()
            if (x["stage"] or "").removeprefix("普通") == stage.removeprefix("普通")
            and x["subject"] == subject
        }
        general = {i: x for i, x in same.items() if x["scope"] == "national_course"}
        excluded = {i: x for i, x in same.items() if x["scope"] != "national_course"}
        pub = dict(Counter(x["publisher"] or "待核" for x in general.values()))
        yield dict(
            stage=stage,
            subject=subject,
            publisher=publisher,
            books=len(rows),
            automatic=sum(x["auto"] for x in rows),
            peer_titles=sum(bool(x["smartedu_title"]) for x in rows),
            verified_price_rows=sum(x["price_check"] == "verified_row" for x in rows),
            fixed_regular=len(general),
            regular_publishers=pub,
            fixed_same_publisher=pub.get(publisher, 0),
            other_scopes=dict(Counter(x["scope"] for x in excluded.values())),
            non_regular_same_publisher=sum(x["publisher"] == publisher for x in excluded.values()),
            fixed_linked_cards=sum(bool(set(x["targets"]) & fixed.keys()) for x in rows),
            current_linked_cards=sum(bool(x.get("current_targets")) for x in rows),
            other_leads=sum(bool(x.get("other_catalogs")) for x in rows),
            regular_ids=sorted(general),
            other_ids=sorted(excluded),
            entries=[x["platform_id"] for x in rows],
        )


def evidence(t, term):
    keep = (
        "source_id region layer counted code approval locator page url basis row_id snapshot_id".split()
    )
    return [{k: r.get(k) for k in keep} for r in t.get("evidence", []) if r["term"] == term]


def items(lib, base, current, searched):
    for tid in sorted(base["items"].keys() | current.keys()):
        old = base["items"].get(tid)
        t = current.get(tid) or lib.lookup(tid) or {}
        x = t or old
        r = searched.get(tid) or searched.get(t.get("id")) or {}
        ev = r.get("ev", {})
        now_evidence = evidence(t, base["term"])
        selected = [a for a in now_evidence if a["counted"]]
        yield dict(
            target_id=tid,
            current_id=t.get("id"),
            title=x["title"],
            kind=x["kind"],
            publisher=x.get("publisher"),
            stage=x.get("stage"),
            system=x.get("system"),
            subject=x.get("subject"),
            grade=x.get("grade"),
            scope=x.get("scope"),
            volume=x.get("volume"),
            module=x.get("module"),
            isbn=x.get("isbn"),
            edition=x.get("edition"),
            regions=audit.unique(a["region"] for a in selected),
            codes=audit.unique(a["code"] for a in selected),
            fixed_student=bool(old and old["kind"] == "student"),
            added=old is None,
            current=tid in current,
            before_pdf=old and old.get("original_pdf"),
            before_verified=old and old.get("verified_pdf"),
            original_pdf=t.get("original_pdf"),
            verified_pdf=t.get("verified_pdf"),
            assets=audit.unique(
                f.get("hash")
                for f in t.get("files", [])
                if f["role"] in CORE
                and f["format"] == "pdf"
                and f["match"] != "rejected"
                and f.get("original")
                and f.get("hash") in lib.active
            ),
            record=r.get("id"),
            checked=r.get("checked"),
            index_id=r.get("scope"),
            query=r.get("query"),
            result=r.get("result", "unsearched"),
            reason=r.get("reason", "尚未查找"),
            action=ev.get("action", "核对目标后查找"),
            next_check=r.get("next_check"),
            reader_ids=ev.get("readers", []),
            hits=ev.get("hits", []),
            excluded=ev.get("excluded", {}),
            examples=ev.get("sample", []),
            regional_evidence=now_evidence,
        )


def repair_rows(rows, inspections):
    same = defaultdict(list)
    for r in rows:
        if r.get("hash") and inspections.get(r["hash"], {}).get("ok") and r.get("in_scope"):
            same[r["title"], r["role"]].append(
                {k: r.get(k) for k in ("source_id", "hash", "path", "url")}
            )
    for r in rows:
        if r["baseline"] in (None, "local"):
            continue
        state = r["state"]
        actions = {
            "restricted": "保留访问限制，等待公开替代入口或合法本地导出",
            "failed": "按记录的复查日再核对来源和网络连接",
            "gone": "查更新公告或同名正式转载，原地址保留失效记录",
            "local": "核对教材身份、完整性和选用范围",
        }
        alt = [s for s in same[r.get("title"), r.get("role")] if s["source_id"] != r.get("source_id")]
        yield dict(
            r,
            alternative=alt,
            action=actions.get(state, "人工复核任务状态"),
            note="同名已收资料需比对原表，无法证明失效地址的字节相同" if alt else "",
        )


def task_stats(rows, base, inspections):
    out = [r for r in rows if r.get("baseline") == "local"]
    pairs = {(r["candidate_id"], r["hash"]): r for r in out}
    indexed = {r["hash"]: r for r in out if r["hash"] in base["objects"]}
    active = {
        h
        for h, a in base["objects"].items()
        if a["active"] and a["format"] == "pdf" and a["technical"] == "passed"
    }
    copies = Counter(r["recovery"] for r in indexed.values())
    groups = Counter((r["reports"], r["sources"], r["urls"]) for r in indexed.values())
    return dict(
        tasks=len({r["candidate_id"] for r in out}),
        objects=len(indexed),
        independent=sum(r["task_route"] == "独立文件" for r in pairs.values()),
        member=sum(r["task_route"] == "压缩包成员" for r in pairs.values()),
        counts=dict(copies),
        groups=[
            dict(entries=k[0], sources=k[1], urls=k[2], objects=n) for k, n in sorted(groups.items())
        ],
        history=len({r["candidate_id"] for r in out if r["versions"] > 1}),
        not_linked=len({r["candidate_id"] for r in out if not r["hash"]}),
        no_task=sum(not r["job_id"] for r in pairs.values()),
        orphan=len(active - indexed.keys()),
        outside=len(indexed.keys() - active),
        unread=sum(not inspections.get(h, {}).get("ok") for h in indexed),
        inconsistent=sum(
            a.get("sha256") != h or a.get("format") != "pdf"
            for h in indexed
            if (a := inspections.get(h, {}))
        ),
        lost_path=sum(inspections.get(h, {}).get("error") == "路径失效" for h in indexed),
        passed=sum(inspections.get(h, {}).get("ok", False) for h in indexed),
    )


def link_map(lib):
    links = defaultdict(list)
    for t in lib.items.values():
        for f in t["files"]:
            if f.get("hash") and f["format"] == "pdf" and f.get("match") in {"confirmed", "candidate"}:
                links[f["hash"]].append((t, f))
    return links


def reuse(t, targets, detail=None):
    """按实际批准关系复查可能重用的历史资料。不会把近似命中写成资产关系。"""
    reasons = Counter()
    possible = []
    offered = dict(fields=t, kind=t["kind"], role="full", title=t["title"], detail=detail)
    for other in targets:
        if t["kind"] != other["kind"] or not finding.matches_volume(t, other):
            continue
        problem = finding.reject(other, offered)
        if problem:
            reasons[problem] += 1
        else:
            possible.append(other["id"])
    return list(dict.fromkeys(possible)), dict(reasons)


def category(role, kind, identity, held):
    if identity:
        return identity
    names = {
        "student": "学生书",
        "teacher": "教师用书",
        "standard": "课标",
        "plan": "课程方案",
        "exam": "考试资料",
        "guidance": "指导资料",
    }
    if held:
        return "、".join(names.get(k, k) for k in held)
    return {
        "chapter": "单章",
        "excerpt": "节选",
        "sample": "样张",
        "catalog": "目录",
        "price_catalog": "核价表",
        "companion": "配套材料",
        "errata": "勘误",
    }.get(role, names.get(kind, kind or "待辨别"))


def reviews(v, base, lib, current, recon, inspections):
    links = link_map(lib)
    context = {
        r["id"]: r["detail"] for r in v.sql("SELECT id,detail FROM candidate WHERE state='local'")
    }
    manual = defaultdict(list)
    for n in v.sql("SELECT * FROM edition_note ORDER BY checked DESC"):
        manual[n["hash"]].append(dict(n, details=parse(n["evidence"])))
    refs = defaultdict(list)
    for r in recon:
        if r.get("hash"):
            refs[r["hash"]].append(r)
    held = baseline.holding_roles(lib)
    buckets = defaultdict(list)
    for t in current.values():
        buckets[t["subject"]].append(t)
    for h, a in lib.objects.items():
        if a["format"] != "pdf":
            continue
        check = inspections.get(h, {})
        obs = manual[h]
        doc = obs[0]["details"] if obs else {}
        prior = base["objects"].get(h)
        base_role = (
            "新增"
            if not prior
            else "范围外"
            if not prior["active"]
            else "|".join(prior["roles"])
            if prior["roles"]
            else "other"
        )
        sources = [r for r in refs[h] if r.get("role") != "excluded"] or refs[h]
        main = next(
            (r for r in sources if r.get("role") == "full" and r.get("kind") in ("student", "teacher")),
            sources[0] if sources else {},
        )
        role = main.get("role")
        kind = main.get("kind")
        candidates = []
        confirmed = []
        fields = []
        matches = []
        rejected = Counter()
        for target, f in links[h]:
            tid = target["id"]
            if tid in current:
                candidates.append(tid)
            if f["match"] != "confirmed":
                continue
            confirmed.append(tid)
            if target["kind"] not in ("student", "teacher", "standard"):
                continue
            if tid in {x["id"] for x in fields}:
                continue
            fields.append(
                {
                    k: target[k]
                    for k in (
                        "id",
                        "scope",
                        "title",
                        "publisher",
                        "grade",
                        "subject",
                        "volume",
                        "module",
                        "isbn",
                        "edition",
                        "printing",
                        "standard_year",
                        "revision_year",
                    )
                }
                | {"basis": f["basis"]}
            )
            plausible, others = reuse(target, buckets[target["subject"]], context.get(f["candidate_id"]))
            matches.extend(plausible)
            rejected.update(others)
        whole = bool(
            h in lib.active
            and role == "full"
            and main.get("original")
            and main.get("total") == 1
            and kind in ("student", "teacher")
            and check.get("ok")
            and a["technical"] == "passed"
            and not a["blocking"]
        )
        applicable = [tid for tid in candidates if current[tid]["verified_pdf"] and tid in confirmed]
        if applicable:
            verdict = "已有当季版次关系"
        elif candidates:
            verdict = "当季候选，仍待核版"
        elif matches:
            verdict = "出现同册线索，需复核"
        elif h in held:
            verdict = "可复用馆藏证据，未对齐当季目标"
        elif role in ("chapter", "companion", "excerpt", "catalog", "price_catalog", "sample", "errata"):
            verdict = "保留原角色，不计为整册正文"
        elif whole or kind in ("student", "teacher"):
            verdict = "教材或教参线索，需独立确认身份和版本"
        else:
            verdict = "未找到转为整册学生书的依据"
        if not check.get("ok"):
            verdict = "待复查本地字节"
        label = main.get("title") or (fields[0]["title"] if fields else "")
        detail = parse(context.get(main.get("candidate_id")))
        title = doc.get("printed_title") or label
        if doc.get("not_whole"):
            whole = False
            verdict = "经核读排除整册身份"
        yield dict(
            sha256=h,
            baseline=base_role,
            title=title,
            source_title=label,
            printed_title=doc.get("printed_title"),
            publisher=doc.get("publisher")
            or detail.get("book_publisher")
            or (fields[0]["publisher"] if fields else None),
            series_label=doc.get("series_label"),
            school_card=detail.get("card_id") if detail.get("school_only") else None,
            use_scope=a.get("use_scope"),
            rights=a.get("rights"),
            kind=kind,
            role=role,
            classification=category(role, kind, doc.get("identity"), held.get(h)),
            active=h in lib.active,
            whole=whole,
            new_whole=whole and not prior,
            readable=check.get("ok"),
            blocking=a["blocking"],
            pages=a["pages"],
            path=str(v.file(a["path"])),
            bytes=a["bytes"],
            checked=check.get("checked"),
            source_ids=audit.unique(r.get("source_id") for r in sources),
            urls=audit.unique(r.get("url") for r in sources),
            candidate_ids=audit.unique(r["candidate_id"] for r in sources),
            confirmed_target_ids=audit.unique(confirmed),
            current_targets=audit.unique(candidates),
            verified_current=audit.unique(applicable),
            possible_targets=audit.unique(matches),
            near_exclusions=dict(rejected),
            reuse=verdict,
            cover=doc.get("cover") or check.get("cover"),
            copyright=doc.get("copyright") or check.get("imprint"),
            isbn=doc.get("isbn") or check.get("isbn"),
            edition=doc.get("edition") or check.get("editions"),
            standard=doc.get("standard"),
            printing=doc.get("printing"),
            revision=check.get("revision"),
            regional_basis=doc.get("region"),
            conflict=doc.get("conflict"),
            conclusion=doc.get("conclusion") or verdict,
            action=doc.get("action")
            or ("另查版权页、书号和使用目录" if candidates or matches or whole else "保留原分类及证据"),
            warnings=check.get("warnings"),
            pages_checked=check.get("pages_checked"),
            ocr=check.get("ocr"),
            cover_text_missing=check.get("ocr_missing"),
            raw_markers=check.get("markers"),
            identified=fields,
            manual_evidence=[n["id"] for n in obs],
            reviewed_targets=audit.unique(n["target_id"] for n in obs if n.get("target_id")),
            reviewed=obs[0]["checked"] if obs else None,
            review_by=obs[0]["operator"] if obs else None,
            error=check.get("error"),
        )


def original_candidates(base, lib, review):
    """逐个保留冻结时已有的学生书候选，即使新匹配规则已经撤回它。"""
    by_hash = {r["sha256"]: r for r in review}
    for tid, old in base["items"].items():
        if old["kind"] != "student" or not old["original_pdf"]:
            continue
        t = lib.lookup(tid) or {}
        hashes = audit.unique(s.strip() for s in (old.get("hashes") or "").split("|"))
        related = {
            f["hash"]
            for f in t.get("files", [])
            if f["match"] in {"candidate", "confirmed"}
            and f["original"]
            and f["role"] in CORE
            and f["format"] == "pdf"
        }
        selected = [
            h
            for h in hashes
            if h in related
            or tid in by_hash.get(h, {}).get("current_targets", [])
            or tid in by_hash.get(h, {}).get("reviewed_targets", [])
        ]
        if not selected and len(hashes) == 1:
            selected = hashes
        for h in selected or [""]:
            item = by_hash.get(h, {"sha256": h, "conclusion": "原件定位待复核"})
            yield dict(
                target_id=tid,
                target=old["title"],
                grade=old.get("grade"),
                subject=old.get("subject"),
                module=old.get("module"),
                volume=old.get("volume"),
                target_publisher=old.get("publisher"),
                target_isbn=old.get("isbn"),
                codes=old.get("codes"),
                regional_evidence=evidence(t, base["term"]),
                original_pdf=t.get("original_pdf"),
                verified_pdf=t.get("verified_pdf"),
                excluded_hashes=[s for s in hashes if s not in selected],
                **item,
            )
