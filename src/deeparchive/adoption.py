"""地方教材选用结果、学校实际用书和换版依据。按原表定位保存，不扩大到全市或全国。"""

import re
from collections import Counter, defaultdict

from . import archive, sources
from .catalog import pubname
from .fetch import Response, allowed
from .storage import ConfigurationError, atomic, digest, dump, key, parse
from .tables import html_rows
from .verify import norm

MAIN = ("语文", "数学", "英语", "物理", "化学", "生物学", "思想政治", "历史", "地理", "道德与法治")
NAMES = {
    "生物": "生物学",
    "政治": "思想政治",
    "中国历史": "历史",
    "世界历史": "历史",
    "道法": "道德与法治",
}
NUMS = "〇一二三四五六七八九"


def subject(value):
    s = norm(value)
    if re.search("图册|练习|实验册|教师|读本|书法|教辅|地图|假期|同步|习题集|手册|教参|活动册", s):
        return ""
    if s in NAMES:
        return NAMES[s]
    return next((item for item in MAIN if s.endswith(item) or s.startswith(item)), "")


def grades(text):
    cleaned = norm(text).translate(str.maketrans(NUMS, "0123456789"))
    cleaned = re.sub("年级", "", cleaned)
    if match := re.fullmatch(r"([1-9])(?:至|-|~)([1-9])", cleaned):
        return list(range(int(match[1]), int(match[2]) + 1))
    if re.fullmatch(r"[1-9](?:[、,][1-9])*", cleaned):
        return list(map(int, re.split(r"[、,]", cleaned)))
    return []


def agency(raw):
    value = norm(raw).removeprefix("教育部")
    if value == "人民教育":
        return "人民教育出版社"
    if value in ("北师大出版社", "北京师大"):
        return "北京师范大学出版社"
    if value in {"广东教育", "浙江教育", "湖南科技"}:
        return value.replace("科技", "科学技术") + "出版社"
    return pubname(value)


def table_cells(row):
    return [norm(c or row.merged.get(i)) for i, c in enumerate(row.cells)]


def high_rows(group, style):
    """按学校原表识别高中教科书。书名必须直接给出科目和必修模块。"""
    from .priority_jobs import module

    first = table_cells(group[0])
    second = table_cells(group[1]) if len(group) > 1 else []
    if style == "school_high" and first == ["学段", "年级", "书名", "出版社"]:
        columns = ("学段", "年级", "书名", "版别")
        start = 1
    elif (
        style == "school_high"
        and "高中教科书目录" in first[0]
        and "教辅" not in first[0]
        and second == ["版别", "书名"]
    ):
        columns = ("版别", "书名")
        start = 2
    elif (
        style == "school_high"
        and "普通高中教材使用目录" in first[0]
        and "教辅" not in first[0]
        and second == ["序号", "书名", "版别"]
    ):
        columns = ("序号", "书名", "版别")
        start = 2
    elif style == "school_spring" and re.search(r"年春.*教学用书公示目录", first[0]):
        columns = ("书名", "版别", "价格")
        start = 1
    else:
        return
    for row in group[start:]:
        cells = table_cells(row)
        text = "".join(cells)
        if (
            "目录" in text and ("教辅" in text or "秋" in text or "春" in text)
        ) or "配套练习目录" in text:
            break
        if len(cells) != len(columns):
            continue
        f = dict(zip(columns, cells, strict=True))
        name = f["书名"]
        if (
            f.get("学段", "高中") != "高中"
            or not f["版别"]
            or not f.get("序号", "1").isdigit()
            or re.search(
                "习题|练习|图册|地图|同步|试卷|练册|教师|实验册|学案|训练|教辅|活动册|读本", name
            )
        ):
            continue
        m = re.match(
            r"^(?:cj)?(?:\(统编\))?普通高中(?:教科书)?(思想政治|语文|数学|历史|英语|物理|化学|生物学?|地理)(?:[ab]版)?(?:选择性)?必修",
            name,
        )
        if not m or not module(name):
            continue
        course = m[1]
        yield dict(
            locator=row.locator,
            layer="school",
            stage="高中",
            subject=subject(course),
            publisher=agency(f["版别"]),
            detail=dump(
                dict(
                    cells=row.cells,
                    expanded=cells,
                    grade_numbers=[],
                    course=course,
                    edition="",
                    author="",
                    unit=name,
                    system="",
                    grade_label=f.get("年级") or "",
                    heading=first[0],
                )
            ),
        )


def parse_list(path, style):
    tables = defaultdict(list)
    for r in html_rows(path):
        if any(norm(c) for c in r.cells):
            tables[r.sheet].append(r)
    continuation = False
    for group in tables.values():
        first = table_cells(group[0])
        grade_map = []
        if style in ("school_high", "school_spring"):
            yield from high_rows(group, style)
            continue
        if style == "school_primary":
            if first == ["学段", "学科", "年级", "出版社"]:
                continuation = True
            elif continuation and len(first) == 4 and first[0] == "小学" and grades(first[2]):
                group = [None, *group]
                first = ["学段", "学科", "年级", "出版社"]
            else:
                continuation = False
                continue
        if style == "transition" and first == ["科目名称", "编写、出版单位", "教材主编"]:
            for row in group[1:]:
                for g in re.finditer(r"\(([\d,、至~-]+)年级\)", "".join(table_cells(row))):
                    grade_map.extend(grades(g[1]))
        if style == "school_subject":
            if not {"学段", "学科", "年级", "出版社"}.issubset(first):
                continue
            if any("同步练习" in "".join(table_cells(r)) for r in group):
                continue
        for r in group[1:]:
            cells = table_cells(r)
            stage = author = edition = unit = system = ""
            levels = []
            layer = "school" if style.startswith("school_") else "local_selection"
            if style == "selection" and set(first) == {
                "学段",
                "科目名称",
                "教材类别",
                "出版社",
                "主编",
                "册次",
                "适用年级",
                "备注",
            }:
                if len(cells) != len(first):
                    continue
                f = dict(zip(first, cells, strict=True))
                stage, course, company, author, unit, edition = (
                    f[k] for k in ("学段", "科目名称", "出版社", "主编", "册次", "备注")
                )
                levels = grades(f["适用年级"])
                if (
                    f["教材类别"] != "教科书"
                    or stage not in ("小学", "初中", "高中")
                    or (stage != "高中" and not levels)
                ):
                    continue
                system = (
                    "六三"
                    if stage != "高中" and ((stage == "初中" and min(levels) >= 7) or max(levels) == 6)
                    else ""
                )
            elif (
                style == "subject_selection" and first == ["学科", "出版社", "备注"] and len(cells) == 3
            ):
                stage = "小学"
                course, company, _ = cells
                company = re.sub(r"^(.+大学)\1出版社$", r"\1出版社", company)
                if "出版社" not in company:
                    continue
            elif style == "transition" and grade_map and len(cells) == 3:
                course, pub, author = cells
                stage = "小学" if max(grade_map) <= 6 else "初中" if min(grade_map) >= 7 else ""
                company = pub.split("(")[0]
                if match := re.search(r"\(([\d,、至~-]+)年级\)", pub):
                    levels = grades(match[1])
                elif "出版社" in pub and not course == "科目名称":
                    levels = []
                if not stage or not author or "出版社" not in company:
                    continue
            elif (
                style == "list"
                and "教育教学用书目录" in first[0]
                and len(cells) == 4
                and len(group) > 2
                and table_cells(group[1]) == ["序号", "学科", "版本", "书名"]
            ):
                stage = first[0][:2]
                _, course, company, unit = cells
                if "教师" in unit or "读本" in unit or not cells[0].isdigit():
                    continue
                if m := re.search(r"\((.*?)年级\)", unit):
                    levels = grades(m[1])
            elif (
                style == "school_list"
                and len(cells) == 4
                and first[0] == "教科书选用、使用目录"
                and len(group) > 2
                and table_cells(group[1])[:2] == ["书名", "版别"]
            ):
                title, company, _, g = cells
                if not (
                    m := re.fullmatch(
                        r"义务教育教科书([一-鿿]+)\(([一二三四五六七八九])年级([上下全])(?:一?册)?\)(?:统编|配有听力材料)?",
                        title,
                    )
                ):
                    continue
                course, unit = m[1], m[3] + "册"
                levels = grades(g)
                if levels != grades(m[2]):
                    continue
                stage = "小学" if levels[0] <= 6 else "初中"
            elif (
                style in ("school_subject", "school_primary")
                and len(cells) == 4
                and first == ["学段", "学科", "年级", "出版社"]
            ):
                stage, course, g, company = cells
                levels = grades(g)
                if not levels or stage not in ("初中", "小学"):
                    continue
                if m := re.fullmatch(r"(.+)\(([上下]册|全一册|第[一二三四五六]册)\)", course):
                    course, unit = m.groups()
                if style == "school_primary":
                    if stage != "小学" or max(levels) > 5:
                        continue
                    system = "五四"
                elif stage == "初中" and any(
                    table_cells(x)[0:1] == ["初中"] and "六年级" in table_cells(x) for x in group
                ):
                    system = "五四"
            else:
                continue
            sub = subject(course)
            if not sub or not company or "图册" in unit or "读本" in unit:
                continue
            yield dict(
                locator=r.locator,
                layer=layer,
                stage=stage,
                subject=sub,
                publisher=agency(company),
                detail=dump(
                    dict(
                        cells=r.cells,
                        expanded=cells,
                        grade_numbers=levels,
                        course=course,
                        edition=edition,
                        author=author,
                        unit=unit,
                        system=system,
                    )
                ),
            )


def accept(v, sid, path):
    """只接受通过下载器留有原 URL 和完整摘要的本地快照。"""
    p = sources.policy_for(v, sid)
    if p.get("selection_style") and p.get("level") == "school" and p.get("selection_title"):
        p = dict(
            p,
            adapter="edition_selection",
            style=p["selection_style"],
            title=p["selection_title"],
            region=p.get("selection_region", p["region"]),
        )
    url = p["url"]
    path = path.resolve()
    meta = parse(path.with_suffix(".resume").read_text("utf8"))
    if (
        p.get("adapter") != "edition_selection"
        or not allowed(url, p)
        or not path.is_relative_to(v.home)
        or meta.get("url") != url
        or digest(path) != meta.get("hash")
        or path.stat().st_size != meta.get("size")
    ):
        raise ConfigurationError("选用资料与来源、快照摘要或长度不符")
    sha = meta["hash"]
    if p["style"].startswith("reference"):
        if archive.inspect_file(path, "pdf")[0] != "pdf":
            raise ConfigurationError("附件类型不符")
        cid = sources.candidate(
            v,
            sid,
            url,
            p["title"],
            "catalog",
            "reference",
            p["term"],
            page=url,
            detail={"source_ref": p["agency"], "scope": "reference", "counted": 0},
        )
        if not v.scalar("SELECT 1 FROM acquisition WHERE hash=? AND candidate_id=?", (sha, cid)):
            archive.stage_copy(v, path, cid, expected=sha)
        result = {"reference": 1}
        if p["style"] != "reference" or (
            p["level"] == "national" and "义务教育国家课程教学用书目录" in p["title"]
        ):
            from .adoption_catalog import register

            snapshot = v.scalar(
                "SELECT id FROM snapshot WHERE hash=? AND source_id=? ORDER BY accessed DESC LIMIT 1",
                (sha, sid),
            )
            result.update(register(v, snapshot))
        return result
    body = path.read_bytes()
    document = sources.soup_of(body)
    title = sources.plain(document.title)
    if not title or norm(p["title"]) not in norm(title):
        raise ConfigurationError("公告标题变化，需核对栏目或访问限制")
    rows = list(parse_list(path, p["style"]))
    if not rows and p["style"] != "news":
        raise ConfigurationError("未识别学科、年级、出版者或选用表头")
    previous = v.one(
        "SELECT id,path FROM snapshot WHERE source_id=? AND url=? AND hash=? ORDER BY accessed DESC LIMIT 1",
        (sid, url, sha),
    )
    if previous and digest(v.file(previous["path"])) == sha:
        return register_rows(v, p, previous["id"], rows)
    dest = v.file("snapshots/selection/" + sha + ".data")
    if not dest.exists():
        atomic(dest, body)
    if digest(dest) != sha:
        raise ConfigurationError("快照哈希不符")
    response = Response("saved", url, dest, sha, len(body), headers=meta.get("headers") or {})
    snap, _ = sources.snapshot(v, p, url, response, title, {"rows": len(rows), "scope": p["style"]})
    return register_rows(v, p, snap, rows)


def register_rows(v, p, snap, rows):
    counts = Counter()
    for record in rows:
        ident = key(snap, record["locator"])
        item = dict(snapshot_id=snap, region=p["region"], term=p["term"], **record)
        previous = v.one("SELECT * FROM priority_region WHERE id=?", (ident,))
        if not previous:
            v.add("priority_region", id=ident, **item)
            counts["new"] += 1
        elif any(previous[k] != val for k, val in item.items()):
            v.issue(
                "conflict", "地区选用行和已保存的同定位结果冲突", snapshot=snap, locator=item["locator"]
            )
            counts["conflicts"] += 1
        else:
            counts["existing"] += 1
    if not rows:
        counts["notice"] += 1
    return dict(counts)
