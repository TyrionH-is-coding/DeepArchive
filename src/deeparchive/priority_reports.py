"""可移动离线主科书架、逐册缺口和版本处理清单。旧版不再生成下载链接。"""

import re
from collections import Counter, defaultdict

from . import archive, impressions, pagecheck
from .adoption import MAIN, NUMS, subject
from .editions import template
from .export import csv_write
from .shelf import safe_url
from .storage import atomic, dump, local, parse

STAGES = ("小学", "初中", "高中")
LABELS = {"P0": "现行整册", "P1": "候选复核", "P2": "旧版隔离", "P3": "其他资料"}


def title(raw):
    value = re.sub(r"[（(]根据20\d\d年版课程标准修订[)）]", "", raw)
    return (
        re.sub(r"^(?:普通高中|义务教育)教科书[·• .]*", "", value).split("·统编版")[0].strip().lstrip(".")
    )


def scope(row):
    label = {
        "catalog": "目录",
        "local_selection": "选用",
        "school": "学校",
        "national_revision": "修订目录",
        "high_catalog": "高中课程目录",
        "province_list": "省级目录",
        "recommendation": "征订推荐",
    }.get(row["layer"], "依据")
    if row.get("term"):
        label = str(row["term"]).replace("-autumn", " 秋").replace("-spring", " 春") + " " + label
    name = " · ".join(
        str(x)
        for x in (
            row.get("region"),
            label,
            row["locator"],
            row.get("author"),
            row["unit"],
            row.get("difference"),
        )
        if x
    )
    return dict(name=name, url=safe_url(row["url"]))


def location(v, x):
    sha = x["hash"]
    if x["technical"] != "passed" or x["blocking"] or x["path"] != archive.object_path(sha, "pdf"):
        return ""
    try:
        path = v.file(x["path"])
        if path != v.home / x["path"] or path.stat().st_size != x["bytes"]:
            return ""
        if x["tier"] == "P0" and not pagecheck.cached(
            path, pagecheck.cache_path(v, sha), sha, x["pages"]
        ):
            # 恢复时缓存可以缺失，按原件和登记摘要重新确认。
            from .storage import digest

            if digest(path) != sha:
                return ""
    except (OSError, ValueError):
        return ""
    return "../" + x["path"] if x["tier"] in ("P0", "P1") else ""


def grade_name(level):
    return NUMS[level] + "年级" if isinstance(level, int) and 0 < level < len(NUMS) else level or ""


def csv(v, name, headers, rows):
    csv_write(
        v.file("reports/priority-" + name + ".csv"),
        headers,
        [dict(zip(headers, vals, strict=True)) for vals in rows],
    )


def data(v):
    build = v.one("SELECT * FROM priority_build WHERE id=?", (v.meta("priority.build"),))
    if not build:
        return {}
    stats = parse(build["stats"])
    items = []
    gone = set()
    other = Counter()
    all_titles = {}
    for row in v.sql("""SELECT p.*,a.path,a.technical,a.format,a.pages,a.bytes,a.blocking
          FROM priority_active p JOIN asset a ON a.hash=p.hash ORDER BY p.tier,p.subject,p.title,p.hash"""):
        r = dict(row)
        d = parse(r["detail"])
        sha = r["hash"]
        if r["tier"] == "P3":
            x = d["sources"][0]
            other[(x["source"], x["role"])] += 1
            continue
        ref = location(v, r)
        reasons = d["reasons"]
        if not ref and r["tier"] == "P0":
            gone.add(sha)
            r["tier"] = "P1"
            reasons = ["原件缺失、变化或尚未恢复，需完整性检查"]
        proof = d.get("proof", {})
        level = grade_name(d["grade"])
        name = title(r["title"])
        all_titles[sha] = name
        sources = [
            dict(name=x["source"], url=safe_url(x["url"]), rights=x["scope"]) for x in d["sources"]
        ]
        a = d["base"]
        edition = "高中现行课标书系" if d["stage"] == "高中" else "2022 课标修订版"
        marked = proof.get("edition")
        desc = edition if marked in ("2017", "2022") else "历史版" if r["tier"] == "P2" else "版次未定"
        stamp = impressions.stamp(proof)
        body = bool(
            ref and r["tier"] == "P1" and "正文齐，缺外封" in reasons and d.get("rendered") == r["pages"]
        )
        items.append(
            dict(
                id=sha,
                tab=r["tier"],
                state=r["state"],
                path=ref,
                name=name,
                subject=r["subject"],
                stage=d["stage"],
                grade=level,
                unit=d["volume"] if len(a) == 7 else a[2],
                pages=r["pages"],
                series=d["series"],
                publisher=d["publisher"],
                system=d["system"],
                origin=d.get("origin"),
                edition=desc,
                edition_note=d.get("edition_note", {}).get("edition") or "",
                bytes=r["bytes"],
                basis=(proof.get("basis") or "") + (d.get("publisher_basis") or ""),
                checks=proof.get("check") or "",
                personal_only=bool(d.get("personal_only")),
                source=sources,
                reason="。".join(reasons),
                official=d.get("official_title", ""),
                reader=safe_url(d.get("reader")),
                label=d.get("label"),
                card=d.get("card"),
                isbn=d.get("isbn", []),
                regions=list(map(scope, d["regions"])),
                national=list(map(scope, d.get("national", []))),
                rendered=d.get("rendered", 0),
                comparison=proof.get("comparison", ""),
                alternate=d.get("same_as"),
                url="",
                extra=bool(d.get("press_only") or d.get("revision_only")),
                extra_label="选用目录补收"
                if d.get("selection_only")
                else "国家修订目录补收"
                if d.get("revision_only")
                else "出版社补收"
                if d.get("press_only")
                else "",
                publisher_ref=d.get("revision_reference") or d.get("publisher_reference", {}),
                comparisons=[
                    dict(name=x["name"], url=safe_url(x["url"]))
                    for x in proof.get("comparison_refs", [])
                ],
                author=proof.get("author"),
                editor=d.get("editor"),
                printing=proof.get("printing"),
                binding=proof.get("binding"),
                print_confirmed=bool(stamp),
                print_month=stamp[0] if stamp else None,
                blank_imprint=bool(proof.get("blank_imprint")),
                visual_checks=d.get("visual_checks", []),
                cover_note="正文齐，缺外封" if body else "",
                imprint_note=(proof.get("digital_imprint") or {}).get("basis", ""),
                checked_differences=d.get("checked_differences", []),
                collation={**d["collation"], "url": safe_url(d["collation"]["url"])}
                if d.get("collation")
                else None,
                historical_reviews=d.get("prior_relations", 0),
            )
        )
    available = {x["id"] for x in items if x["tab"] != "P2"}
    goals = []
    for row in v.sql("SELECT * FROM priority_goal WHERE build=? ORDER BY card_id", (build["id"],)):
        d = parse(row["detail"])
        state = "review" if d["current"] in gone else row["state"]
        goals.append(
            dict(
                tab="gap",
                id=row["card_id"],
                state=state,
                subject=subject(d["subject"]),
                stage=d["stage"],
                publisher=d["publisher"],
                system=d["system"],
                name=title(d["title"]),
                grade=d["grade"],
                unit=d["volume"],
                label=d["label"],
                series=d.get("series", ""),
                reader=safe_url(d["source_ref"]),
                official=d["title"],
                editor=d.get("editor"),
                reading=d.get("reading") or {},
                spec=d.get("spec") or {},
                aliases=d.get("aliases") or [],
                regions=list(map(scope, d["regions"])),
                national=list(map(scope, d.get("national", []))),
                candidates=[x for x in d["candidates"] if x in available],
                current=d["current"] if state == "current" else "",
                basis=d.get("publisher_basis") or "",
                extra=False,
            )
        )
    platform_count = len(goals)
    by_card = {g["id"]: g for g in goals}
    for r in items:
        goal = by_card.get(r["card"])
        r["reading"] = goal["reading"] if goal and r["tab"] != "P2" else {}
        r["spec"] = sp = goal["spec"] if goal and r["tab"] != "P2" else {}
        r["menu_check"] = ""
        if sp:
            r["menu_check"] = (
                "同一公开下载原件"
                if sp.get("status") == "saved" and sp.get("sha") == r["id"]
                else "页数和长度相同，未比对字节"
                if sp["pages"] == r["pages"] and sp["size"] == r["bytes"]
                else "页数相同，字节数不同"
                if sp["pages"] == r["pages"]
                else "目录与本件页数不同"
            )
        if r["tab"] == "P0" and r["extra"]:
            goals.append(
                dict(
                    tab="gap",
                    id=r["publisher_ref"]["target"],
                    state="current",
                    subject=r["subject"],
                    stage=r["stage"],
                    publisher=r["publisher"],
                    system=r["system"],
                    name=r["name"],
                    grade=r["grade"],
                    unit=r["unit"],
                    label=r["label"],
                    series=r["series"],
                    reader=r["reader"],
                    official=r["official"],
                    regions=r["regions"],
                    national=r["national"],
                    candidates=[r["id"]],
                    current=r["id"],
                    extra=True,
                    extra_label=r["extra_label"],
                )
            )
    retired = []
    past = v.all("SELECT * FROM priority_retired WHERE state='removed' ORDER BY at DESC")
    next_id = {x["hash"]: x["replacement"] for x in past}
    next_id.update({i["id"]: i["alternate"] for i in items if i.get("alternate")})
    for x in past:
        d = parse(x["detail"])
        if len(d["base"]) == 4:
            sub, pub, unit, _ = d["base"]
            stage, system, grade = "高中", "", 0
        else:
            stage, sub, pub, system, grade, unit, _ = d["base"]
        changes = d.get("text_locations", [])
        pages = sorted({(i["before"], i["after"]) for i in changes})
        live = x["replacement"]
        seen = {x["hash"]}
        while live in next_id and live not in seen:
            seen.add(live)
            live = next_id[live]
        if live in seen:
            live = ""
        old_b = d.get("old_base", d["base"])
        retired.append(
            dict(
                tab="removed",
                state="removed",
                name=title(d["title"]),
                subject=sub,
                publisher=old_b[1 if len(old_b) == 4 else 2],
                successor_publisher=pub,
                first=x["replacement"],
                price=d.get("price", {}),
                visual_checks=d.get("visual_checks", []),
                alignment=d.get("alignment", {}),
                scope_basis=d["scope"],
                changes=len(changes),
                page_pairs="、".join(f"{i}→{j}" for i, j in pages),
                stage=stage,
                system=system,
                unit=unit,
                grade=grade_name(grade),
                id=x["hash"],
                bytes=d["bytes"],
                alternate=live,
                replacement=all_titles.get(live, title(d["replacement_title"])),
                reason=d["old"]["basis"],
                basis=d["new"]["basis"],
                scope=x["region"],
                at=x["at"],
                regions=list(map(scope, d["regional"])),
                national=list(map(scope, d.get("national_refs", [d["national"]]))),
                notices=[
                    dict(name=n["source"] + " · " + n["locator"], url=safe_url(n["url"]))
                    for n in d["notices"]
                ],
            )
        )
    stages = {s: i for i, s in enumerate(STAGES)}
    order = {s: i for i, s in enumerate(MAIN)}

    def key(r):
        name = r["name"].translate(str.maketrans("一二三四五六七八九上下", "12345678912"))
        grade = (r.get("grade") or "").translate(str.maketrans("一二三四五六七八九", "123456789"))
        return (
            order.get(r["subject"], 99),
            stages.get(r["stage"], 4),
            r["publisher"] or "",
            r.get("system") or "",
            grade,
            "选择性" in name,
            name,
            r["id"],
        )

    items.sort(key=key)
    goals.sort(key=key)
    counts = Counter(r["tab"] for r in items)
    counts.update(
        dict(
            gap=sum(r["state"] != "current" for r in goals), removed=len(retired), P3=sum(other.values())
        )
    )
    totals = defaultdict(Counter)
    for x in goals:
        totals[x["subject"]][x["state"]] += 1
    return dict(
        term=build["term"],
        date=local()[:10],
        build=build["id"],
        built=build["built"],
        items=items,
        subjects=MAIN,
        stages=STAGES,
        counts=counts,
        stats=stats,
        goals=goals,
        retired=retired,
        platform_count=platform_count,
        publisher_extra=sum(r.get("extra_label") == "出版社补收" for r in goals),
        located=sum(bool(r.get("reading")) for r in goals),
        located_gap=sum(r["state"] != "current" and bool(r.get("reading")) for r in goals),
        impressions=sum(r["print_confirmed"] for r in items if r["tab"] == "P0"),
        printed_this_year=sum(
            bool(r["print_month"] and str(r["print_month"])[:4] == build["term"][:4])
            for r in items
            if r["tab"] == "P0"
        ),
        missing_cover=sum(bool(r["cover_note"]) for r in items),
        menu_states=dict(
            Counter((g["spec"].get("status") or "untried") for g in goals if g.get("spec"))
        ),
        blank_imprint=sum(r["blank_imprint"] for r in items if r["tab"] == "P0"),
        no_print_line=sum(bool(r["imprint_note"]) for r in items if r["tab"] == "P0"),
        revision_extra=sum(r.get("extra_label") == "国家修订目录补收" for r in goals),
        selection_extra=sum(r.get("extra_label") == "选用目录补收" for r in goals),
        totals={s: dict(totals[s]) for s in MAIN},
        unavailable=len(gone),
        other=[dict(name=s, role=r, n=n) for (s, r), n in other.most_common()],
        pages=sum(r["pages"] for r in items if r["tab"] == "P0"),
        removed_size=sum(x["bytes"] for x in retired),
        extra=v.file("reports/pep-originals.html").is_file(),
        legacy=v.file("shelf/archive.html").is_file(),
    )


def write(v):
    from .editions import refresh_focus

    d = data(v)
    if not d:
        return {}
    refresh_focus(v)
    csv(
        v,
        "books",
        [
            "优先级",
            "学段",
            "学科",
            "题名",
            "学制",
            "出版社",
            "系列",
            "版本",
            "页数",
            "可读页",
            "判据",
            "未通过原因",
            "ISBN",
            "核对范围",
            "来源",
            "使用范围",
            "SHA-256",
            "本机路径",
            "书目入口",
            "书目类型",
            "主编",
            "版次",
            "装订情况",
            "正文比对",
            "较早文字命中数",
            "较晚文字命中数",
            "印次核对",
            "逐册阅读入口（可能需登录）",
            "国家平台内容编号",
            "公开目录页数",
            "标称字节",
            "目录更新时间",
            "与菜单原件比对",
            "外封缺失但正文已核",
            "已核印刷年月",
            "实物核对页",
        ],
        [
            (
                r["tab"],
                r["stage"],
                r["subject"],
                r["name"],
                r["system"],
                r["publisher"],
                r["series"],
                r["edition"],
                r["pages"],
                r["rendered"],
                r["basis"],
                r["reason"],
                ", ".join(r["isbn"]),
                " | ".join(x["name"] for x in r["national"] + r["regions"]),
                " | ".join(x["url"] for x in r["source"]),
                " | ".join(x["rights"] for x in r["source"] if x["rights"]),
                r["id"],
                r["path"].removeprefix("../"),
                r["reader"],
                r["extra_label"] if r["extra"] else "国家平台" if r["card"] else "",
                r["author"],
                r["printing"] or r["edition_note"],
                r["binding"],
                "逐项核对原页"
                if r["visual_checks"]
                else "较早命中经对页排除"
                if r["checked_differences"]
                else {
                    "later": "仅见较晚正文",
                    "earlier": "仅见较早正文",
                    "mixed": "新旧表述混合",
                    "unknown": "待核",
                }.get((r["collation"] or {}).get("state"), ""),
                (r["collation"] or {}).get("earlier"),
                (r["collation"] or {}).get("later"),
                "核过版权页印次"
                if r["print_confirmed"]
                else "印次栏留白"
                if r["blank_imprint"]
                else "电子本出版栏未列印次"
                if r["imprint_note"]
                else "未单独核定",
                r["reading"].get("url"),
                r["reading"].get("platform_id"),
                *[r["spec"].get(k) for k in ("pages", "size", "updated")],
                r["menu_check"],
                r["cover_note"],
                r["print_month"],
                " | ".join(f"p{x['page']} {x['basis']}" for x in r["visual_checks"]),
            )
            for r in d["items"]
        ],
    )
    csv(
        v,
        "goals",
        [
            "状态",
            "学段",
            "学科",
            "书目题名",
            "出版社",
            "版本标签",
            "学制",
            "书目号",
            "当前原件",
            "对应入口",
            "地区行",
            "书目类型",
            "逐册阅读入口（可能需登录）",
            "国家平台内容编号",
            "定位目录",
            "目录项序号",
            "快照SHA-256",
            "主编对照",
            "对照项序号",
            "主编对照SHA-256",
            "公开目录页数",
            "标称字节",
            "目录更新日期",
            "公开书目",
            "公开目录分组摘要",
            "下载情况",
        ],
        [
            (
                {"current": "已收整册", "review": "候选待核", "missing": "未收新版"}[r["state"]],
                r["stage"],
                r["subject"],
                r["official"],
                r["publisher"],
                r["label"],
                r["system"],
                r["id"],
                r["current"],
                r["reader"],
                " | ".join(x["name"] for x in r["regions"]),
                r["extra_label"] if r["extra"] else "国家平台",
                *[rd.get(k) for k in ("url", "platform_id", "reference", "line", "sha256")],
                *[(rd.get("cross") or {}).get(k) for k in ("reference", "line", "sha256")],
                *[r.get("spec", {}).get(k) for k in ("pages", "size", "updated", "page", "sha256")],
                {
                    "saved": "原件已交付",
                    "restricted": "该文件访问受限",
                    "superseded": "已替换",
                    "unavailable": "待巡检",
                    "": "未取此项",
                }.get(r.get("spec", {}).get("status"), ""),
            )
            for r in d["goals"]
            for rd in (r.get("reading", {}),)
        ],
    )
    csv(
        v,
        "retired",
        [
            "删除时间",
            "范围",
            "书名",
            "出版社",
            "旧版依据",
            "旧文件SHA-256",
            "替代新版",
            "新版SHA-256",
            "新版依据",
            "字节",
            "国家目录",
            "通知依据",
            "范围依据",
            "地区或学校记录",
            "两本均定位的修改处数",
            "PDF 页（旧→新）",
            "首次替代摘要",
            "当前替代出版社",
            "地区价格表原行",
            "印张",
            "有序对应页数",
            "对应页摘要",
            "实物复核记录",
        ],
        [
            (
                r["at"],
                r["scope"],
                r["name"],
                r["publisher"],
                r["reason"],
                r["id"],
                r["replacement"],
                r["alternate"],
                r["basis"],
                r["bytes"],
                " | ".join(n["name"] + " " + n["url"] for n in r["national"]),
                " | ".join(n["url"] for n in r["notices"]),
                r["scope_basis"],
                " | ".join(n["name"] + " " + n["url"] for n in r["regions"]),
                r["changes"] or "",
                r["page_pairs"],
                r["first"],
                r["successor_publisher"],
                r["price"].get("locator"),
                r["price"].get("sheets"),
                r["alignment"].get("pages"),
                r["alignment"].get("digest"),
                " | ".join(f"p{x['page']} {x['basis']}" for x in r["visual_checks"]),
            )
            for r in d["retired"]
        ],
    )
    payload = template("priority.html").render(d=d)
    atomic(v.file("reports/priority.html"), payload)
    atomic(v.file("shelf/index.html"), payload)
    summary = {
        k: d[k]
        for k in (
            "term",
            "build",
            "built",
            "counts",
            "unavailable",
            "removed_size",
            "totals",
            "pages",
            "platform_count",
            "publisher_extra",
            "revision_extra",
            "selection_extra",
            "located",
            "located_gap",
            "impressions",
            "blank_imprint",
            "no_print_line",
            "missing_cover",
            "printed_this_year",
            "menu_states",
        )
    }
    atomic(v.file("reports/priority-summary.json"), dump(summary))
    return summary
