"""从国家课程修订目录读取明确的出版者、主编、适用学制和年级。"""

import contextlib
import io
import re

import pymupdf as fitz

from . import adoption, catalog, sources
from .storage import ConfigurationError, digest, dump, parse
from .verify import norm

HEADER = ["学科", "主编", "编写、出版单位", "书名", "册次", "使用年级", "备注"]


def joint_house(raw):
    """多行格可能先列编写机构，再列合出单位。只认末尾有明确分隔符的出版者。"""
    known = {x["name"] for x in catalog.publishers().values()}
    lines = str(raw or "").splitlines()
    for suffix in range(len(lines) - 1, -1, -1):
        fragment = norm("".join(lines[suffix:]))
        units = fragment.split("、")
        if (
            len(units) >= 2
            and len(set(units)) == len(units)
            and all(
                unit in known or re.fullmatch(r"[\u4e00-\u9fff]{2,10}出版传媒有限公司", unit)
                for unit in units
            )
        ):
            return fragment
    return ""


def house(raw):
    clean = norm(raw)
    if not clean or "盲文" in clean:
        return ""
    if "、" in clean and (joint := joint_house(raw)):
        return joint
    if clean.endswith("中华地图学社、中国地图出版社"):
        return "中华地图学社、中国地图出版社"
    possible = {s["name"] for s in catalog.publishers().values() if clean.endswith(s["name"])}
    if possible:
        match = max(possible, key=len)
        prefix = clean.removesuffix(match)
        # 前行可能含同一出版社和受托编写单位，末行才是单独出版署名。
        if (
            norm(str(raw).splitlines()[-1]) == match
            and prefix.startswith(match + "、")
            and re.fullmatch(
                r"[\u4e00-\u9fff]{2,25}(?:研究院|研究所|大学|教研室)", prefix.removeprefix(match + "、")
            )
            and "出版社" not in prefix.removeprefix(match + "、")
        ):
            return match
        if ("出版社" in prefix and not prefix.rstrip("、").endswith(match)) or prefix.endswith("、"):
            return ""
        return match
    single = adoption.agency(clean)
    return single if single and single.endswith("出版社") and single.count("出版社") == 1 else ""


def parse_table(table, page, number, year):
    if not table or list(map(norm, table[0])) != HEADER:
        return
    course = ""
    previous = None
    for line, row in enumerate(table[1:], 2):
        prior, previous = previous, None
        if len(row) != len(HEADER):
            course = ""
            continue
        label, author, pub, title, unit, scope, remarks = map(norm, row)
        if label:
            course = label
        sub = adoption.subject(course)
        # 原表中两组历史分册共用主编、编写出版单位和年级。仅承接紧邻且书名前缀相同的合并格。
        if (
            sub == "历史"
            and prior
            and title.endswith("世界历史")
            and title.removesuffix("世界历史") == prior[0]
            and all(row[i] is None for i in (0, 1, 2, 5))
        ):
            _, author, pub, scope = prior
        levels = adoption.grades(scope)
        publisher = house(row[2] if row[2] else pub)
        if (
            not publisher
            or not sub
            or not author
            or not unit
            or not levels
            or not title.startswith("义务教育教科书")
            or re.search("大字|盲文|图册|训练|教师|实验部分|习题|练习|手册|活动册|低视力", title)
        ):
            continue
        system = "五四" if re.search("五[•·.・-]?四", title) else "六三"
        boundary = 5 if system == "五四" else 6
        if min(levels) <= boundary < max(levels):
            continue
        stage = "小学" if max(levels) <= boundary else "初中"
        if sub == "历史" and system == "五四" and title.endswith("中国历史"):
            previous = (title.removesuffix("中国历史"), author, pub, scope)
        yield dict(
            locator=f"pdf{number}/p{page}/r{line}",
            layer="national_revision",
            stage=stage,
            subject=sub,
            publisher=publisher,
            detail=dump(
                dict(
                    cells=row,
                    grade_numbers=levels,
                    course=course,
                    title=title,
                    unit=unit,
                    author=author,
                    system=system,
                    edition=year,
                    remarks=remarks,
                )
            ),
        )


def revised_rows(path):
    with fitz.open(path, filetype="pdf") as doc:
        title = norm(doc[0].get_text())
        header = re.search(r"义务教育国家课程教学用书目录\(根据(20\d\d)年版课程标准修订\)", title)
        if not header:
            raise ConfigurationError("附件缺少国家修订目录的正式标题")
        year = header[1]
        for i, page in enumerate(doc, 1):
            body = norm(page.get_text())
            if not all(x in body for x in ("国家课程教学用书目录", "使用年级", "出版单位")):
                continue
            with contextlib.redirect_stdout(io.StringIO()):
                tables = page.find_tables().tables
            for j, table in enumerate(tables, 1):
                yield from parse_table(table.extract(), i, j, year)


def register(v, sid, sha):
    p = sources.policy_for(v, sid)
    snap = v.one("SELECT id,path FROM snapshot WHERE hash=? AND source_id=?", (sha, sid))
    if not snap or p["level"] != "national" or digest(v.file(snap["path"])) != sha:
        raise ConfigurationError("修订目录来源或附件摘要不符")
    rows = list(revised_rows(v.file(snap["path"])))
    if not rows:
        raise ConfigurationError("修订目录未识别出有效单册范围")
    return adoption.register_rows(v, p, snap["id"], rows)


def indexes(v):
    from collections import defaultdict

    from .priority_jobs import key_high

    result = defaultdict(list)
    for row in v.all("""SELECT r.*,s.url,s.source_id,s.hash FROM priority_region r JOIN snapshot s
                         ON s.id=r.snapshot_id WHERE r.layer IN ('national_revision','high_catalog') ORDER BY r.term DESC"""):
        info = parse(row["detail"])
        if row["layer"] == "high_catalog":
            base = key_high(dict(row, title=info["unit"], series=info["course"]))
            if not base[2]:
                continue
            result[base].append(
                dict(
                    id=row["id"],
                    source=row["source_id"],
                    locator=row["locator"],
                    url=row["url"],
                    term=row["term"],
                    hash=row["hash"],
                    author=info["author"],
                    unit=info["unit"],
                    title=info["title"],
                    year="2017",
                    layer=row["layer"],
                )
            )
            continue
        if info["edition"] != "2022":
            continue
        if row["subject"] == "历史" and info["system"] == "五四":
            course = next((s for s in ("中国历史", "世界历史") if info["title"].endswith(s)), None)
            bounds = re.fullmatch(
                r"第([一二三四五六七八九])册至第([一二三四五六七八九])册", norm(info["unit"])
            )
            if course and bounds:
                for ordinal in range(adoption.NUMS.index(bounds[1]), adoption.NUMS.index(bounds[2]) + 1):
                    base = (
                        row["stage"],
                        row["subject"],
                        row["publisher"],
                        info["system"],
                        0,
                        "第" + adoption.NUMS[ordinal] + "册",
                        course,
                    )
                    result[base].append(
                        dict(
                            id=row["id"],
                            source=row["source_id"],
                            locator=row["locator"],
                            url=row["url"],
                            term=row["term"],
                            hash=row["hash"],
                            author=info["author"],
                            unit=info["unit"],
                            title=info["title"],
                            year=info["edition"],
                            layer=row["layer"],
                        )
                    )
                continue
        for level in info["grade_numbers"]:
            base = (row["stage"], row["subject"], row["publisher"], info["system"], level)
            result[base].append(
                dict(
                    id=row["id"],
                    source=row["source_id"],
                    locator=row["locator"],
                    url=row["url"],
                    term=row["term"],
                    hash=row["hash"],
                    author=info["author"],
                    unit=info["unit"],
                    title=info["title"],
                    year=info["edition"],
                    layer=row["layer"],
                )
            )
    return result


def volumes(unit, level):
    """一行可先列连续年级的上下册，再列末年级的全一册。无法还原时不作推断。"""
    unit = norm(unit)
    num = r"([一二三四五六七八九])年级"
    parts = re.compile(num + "(?:上册至" + num + "下册|(上下册|全一册|上册|下册))")
    cursor = 0
    out = set()
    while cursor < len(unit):
        m = parts.match(unit, cursor)
        if not m:
            return set()
        begin = adoption.NUMS.index(m[1])
        end = adoption.NUMS.index(m[2]) if m[2] else begin
        if begin > end:
            return set()
        if begin <= level <= end:
            if not m[3] or m[3] == "上下册":
                out.update(("上册", "下册"))
            else:
                out.add(m[3])
        cursor = m.end()
    return out


def match(index, base, editor=""):
    if len(base) == 4 or (len(base) == 7 and not base[4] and base[6] in ("中国历史", "世界历史")):
        return [r for r in index.get(tuple(base), []) if not editor or norm(editor) in norm(r["author"])]
    if len(base) != 7 or not base[4] or not base[5]:
        return []
    matches = []
    for r in index.get(tuple(base[:5]), []):
        if editor and norm(editor) not in norm(r["author"]):
            continue
        if base[5] not in volumes(r["unit"], base[4]):
            continue
        matches.append(r)
    return matches
