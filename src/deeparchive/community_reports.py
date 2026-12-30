"""独立记录每条社区出处与本机文件。相同题名、出版单位和模块仅作对应线索。"""

import re
from collections import Counter, defaultdict

from .readers import title_key
from .storage import parse


def title_identity(title):
    return re.sub(r"^(?:普通高中|义务教育)教科书", "", title_key(title))


def records(v, review):
    files = {r["sha256"]: r for r in review}
    active = {}
    for row in v.sql("""SELECT c.*,j.id jid,j.state job_state,j.checkpoint,
                ac.hash,ac.acquired,ac.role acquired_role,
                (SELECT outcome FROM discovery_attempt WHERE job_id=j.id
                 AND outcome IN ('saved','reused') ORDER BY checked LIMIT 1) first_result
                FROM candidate c JOIN source s ON s.id=c.source_id
                LEFT JOIN acquisition ac ON ac.candidate_id=c.id
                LEFT JOIN job j ON j.ref=c.id AND j.kind='download' AND j.source_id=c.source_id AND j.term=c.term
                WHERE s.adapter='community' AND json_extract(c.detail,'$.via')='community'
                ORDER BY c.discovered,c.id"""):
        d = parse(row["detail"])
        sid = row["source_id"]
        if sid not in active:
            active[sid] = parse(v.meta("community:" + sid)).get("commit")
        sha = row["hash"]
        file = files.get(sha, {})
        ok = bool(sha and file.get("readable") and row["acquired_role"] != "excluded")
        established = bool(file.get("printed_title") and file.get("copyright"))
        result = d["exclusion"] or (
            ("复用馆藏" if row["first_result"] == "reused" else "新增原件")
            if ok
            else "文件待检查"
            if sha
            else {
                "quarantine": "已隔离",
                "failed": "获取未成功",
                "gone": "来源撤下",
                "blocked": "需专用采集阶段",
                "paused": "已暂停",
                "restricted": "访问受限",
                "running": "传输中",
            }.get(row["job_state"], "待下载")
        )
        yield dict(
            source_id=sid,
            repository=d["repository"],
            commit=d["commit"],
            latest=active[sid] == d["commit"],
            candidate_id=row["id"],
            job_id=row["jid"],
            job_state=row["job_state"],
            result=result,
            outcome=row["first_result"],
            title=file.get("printed_title") or row["title"],
            source_title=row["title"],
            series_label=d["series_label"],
            stage=d["stage"],
            system=d["system"],
            subject=d["subject"],
            kind=row["kind"],
            role=row["role"],
            publisher=file.get("publisher") or d["book_publisher"],
            publisher_label=d["book_publisher"],
            focus=d["focus"],
            eligible=not d["exclusion"],
            reviewed=established,
            upstream_claim=d["upstream_claim"],
            upstream_status=d["upstream_status"],
            upstream_platform_id=d["upstream_platform_id"],
            git_path=d["git_path"],
            part_count=len(d["parts"]),
            git_parts=d["parts"],
            expected_hash=d["expected_hash"],
            expected_pages=d["expected_pages"],
            expected_bytes=d["expected_bytes"],
            sha256=sha,
            readable=ok,
            whole=bool(ok and file.get("whole") and row["role"] == "full"),
            checked=row["checked"],
            next_check=row["next_check"],
            acquired=row["acquired"],
            error=row["error"],
            bytes=file.get("bytes"),
            pages=file.get("pages"),
            path=file.get("path"),
            source_ref=row["url"],
            source_page=row["page"],
            evidence_snapshots=d["indexes"],
            use_scope=d["use_scope"],
            rights=d["rights"],
            blocking=file.get("blocking"),
            **{
                k: file.get(k)
                for k in (
                    "cover",
                    "copyright",
                    "edition",
                    "isbn",
                    "standard",
                    "printing",
                    "regional_basis",
                    "conclusion",
                    "conflict",
                    "action",
                )
            },
        )


def crosswalk(diff, files):
    """只按明确的同社、同学段、同学科、同册、同学制分组。地区及当季版次另核。"""
    indexed = defaultdict(list)
    for x in files:
        if not x["latest"] or not x["focus"] or x["kind"] != "student" or x["system"] == "五四制":
            continue
        title = x["source_title"]
        suffix = "·" + x["series_label"]
        if title.endswith(suffix):
            title = title[: -len(suffix)]
        indexed[(x["stage"], x["subject"], x["publisher"], title_identity(title))].append(x)
    results = []
    for c in diff:
        slug = c["stage"], c["subject"], c["publisher"], title_identity(c["title"])
        hits = indexed[slug]
        c["community_files"] = []
        for f in hits:
            visible = c.get("displayed_pages") or c.get("seed_pages")
            same_pages = int(visible) == f["pages"] if str(visible).isdigit() and f["pages"] else None
            reviewed = f["reviewed"] and title_identity(f["title"]) == slug[-1]
            item = dict(
                **f,
                platform_id=c["platform_id"],
                official_title=c["title"],
                reader_url=c.get("reader_url"),
                displayed_pages=visible,
                pages_agree=same_pages,
                official_pdf=c.get("pdf_available"),
                smartedu_standard=c.get("smartedu_standard"),
                price_page=c.get("price_page"),
                price_row=c.get("price_row"),
                same_printed_title=reviewed,
                comparison="封面题名同册，待核阅读版" if reviewed else "目录同名，待核书内信息",
            )
            results.append(item)
            if f["readable"]:
                c["community_files"].append(
                    {
                        k: item[k]
                        for k in (
                            "repository",
                            "sha256",
                            "title",
                            "source_title",
                            "pages",
                            "isbn",
                            "edition",
                            "standard",
                            "conclusion",
                            "use_scope",
                            "comparison",
                            "pages_agree",
                            "whole",
                            "conflict",
                            "source_ref",
                        )
                    }
                )
        c["community_copies"] = len({x["sha256"] for x in c["community_files"]})
    return results


def counts(records, focus):
    current = [x for x in records if x["latest"]]
    total = [x for x in current if x["eligible"]]
    success = [x for x in total if x["readable"]]
    hashes = {x["sha256"]: x["bytes"] for x in success}
    return dict(
        entries=len(current),
        eligible=len(total),
        excluded=len(current) - len(total),
        transferred=sum(x["outcome"] == "saved" for x in success),
        reused=sum(x["outcome"] == "reused" for x in success),
        local=len(success),
        unique=len(hashes),
        bytes=sum(hashes.values()),
        waiting=len(total) - len(success),
        parts=sum(x["part_count"] > 1 for x in success),
        whole=len({x["sha256"] for x in success if x["whole"]}),
        focus_titles=len({x["platform_id"] for x in focus if x["readable"]}),
        focus_reviewed=len(
            {x["platform_id"] for x in focus if x["readable"] and x["same_printed_title"]}
        ),
        focus_files=len({x["sha256"] for x in focus if x["readable"]}),
        sources={
            k: dict(Counter(r["result"] for r in current if r["repository"] == k))
            for k in sorted({x["repository"] for x in current})
        },
    )


def summary(stats):
    if not stats["entries"]:
        return []
    return [
        f"**社区书库**　{stats['entries']} 条记录，{stats['excluded']} 条只登记书目。"
        f"可收的 {stats['eligible']} 条中，{stats['local']} 条已对应本地可读文件，"
        f"其中首次新增 {stats['transferred']}、复用 {stats['reused']}，另有 {stats['waiting']} 条待处理。"
        f"按完整 SHA-256 去重后共 {stats['unique']} 份，{stats['bytes'] / 1024**3:.2f} GiB。"
        f"已核对分片交付 {stats['parts']} 条。",
        "",
        f"五组入口中 {stats['focus_titles']} 册有同名同社的本地文件，涉及 {stats['focus_files']} 份不同字节，"
        f"其中 {stats['focus_reviewed']} 册已回看书内题名。各版并存。人教社在线阅读、国家平台和地方选用独立记录。",
        "",
        "[社区逐册核对](community-files.csv)　[对应人教社入口](community-focus.csv)。"
        "仅限本机个人学习，教材权利归原权利人，遵守书内声明。第三方所列课标和上游来源待独立核实。",
        "",
    ]
