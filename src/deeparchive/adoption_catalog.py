"""按原表登记普通高中课程目录和明确写出学制的义教目录。"""

import re

import pymupdf as fitz

from . import adoption, sources
from .priority_jobs import module
from .storage import ConfigurationError, digest, dump
from .tables import pdf_rows
from .verify import norm


def high_publisher(company):
    # PDF 表中编写单位和出版者常在一个单元格重复。保留联合出版者，不能只取末一社。
    text = norm(company).removeprefix("教育部")
    repeated = re.search(r"([^、，,]+?出版社(?:、中华地图学社)?)\1$", text)
    if repeated:
        text = repeated[1]
    elif "、" in text and text.endswith("出版社") and text.count("出版社") > 1:
        first = text.split("、")[0]
        if text.endswith(first) and first.endswith("出版社"):
            text = first
    if text.endswith("出版社") or text.endswith("出版社、中华地图学社") or text.endswith("书局"):
        return adoption.agency(text)
    return ""


def high_rows(rows):
    page = None
    for r in rows:
        cells = adoption.table_cells(r)
        if cells[:6] == ["学科", "主编", "编写、出版单位", "书名", "册次", "使用年级"]:
            page = r.locator.rsplit("/", 1)[0]
            continue
        if len(cells) < 6 or r.locator.rsplit("/", 1)[0] != page:
            continue
        course, author, company, title, unit, grade = cells[:6]
        sub = adoption.subject(course)
        if (
            not sub
            or not author
            or not title.startswith("普通高中教科书")
            or not module(unit)
            or not unit.startswith(("必修", "选择性必修"))
            or not grade.startswith("高")
            or sub not in title
            or re.search("图册|手册|练习|教师|教辅|读本", title + unit)
        ):
            continue
        publisher = high_publisher(company)
        if not publisher:
            continue
        yield dict(
            locator=r.locator,
            layer="high_catalog",
            stage="高中",
            subject=sub,
            publisher=publisher,
            detail=dump(
                dict(
                    cells=r.cells,
                    expanded=cells,
                    title=title,
                    course=title,
                    grade_numbers=[],
                    grade_label=grade,
                    unit=unit,
                    author=author,
                    edition="",
                    system="",
                )
            ),
        )


def high_pages(doc, year):
    """地方附录和正文有相同的列名，按小节标题划分章节。"""
    found = {}
    area = ""
    for page in doc:
        text = norm(page.get_text())[:200]
        if re.match(r"^(?:附件\d+[:：]?)?" + str(year) + r"年普通高中国家课程教学用书目录", text):
            area = "全国"
        elif m := re.match(
            r"^([一-鿿]{2,8}(?:省|市|自治区))" + str(year) + r"年普通高中国家课程教科书目录", text
        ):
            area = m[1]
        elif re.match(r"^(?:附件\d+[:：]?)?(?:[一-鿿]{2,10})?\d{4}年.{0,28}目录", text):
            area = ""
        if area:
            found["p" + str(page.number + 1)] = area
    return found


def four_rows(rows):
    page = None
    for r in rows:
        cells = adoption.table_cells(r)
        if cells == ["年级", "书名", "版别"]:
            page = r.locator.rsplit("/", 1)[0]
            continue
        if len(cells) != 3 or r.locator.rsplit("/", 1)[0] != page:
            continue
        grade, title, company = cells
        levels = adoption.grades(grade)
        if len(levels) != 1 or levels[0] not in range(6, 10) or not company:
            continue
        match = re.fullmatch(
            r"义务教育教科书四年制初中(道德与法治|语文|英语|数学|物理|化学|生物学?|地理|中国历史|世界历史)"
            r"\((?:([六七八九]年级|初[一二三四])([上下全])(?:一?册)?|(第[一二三四]册))\)(?:统编|\(配有听力材料\))?",
            title,
        )
        if not match:
            continue
        course, level, band, ordinal = match.groups()
        if level:
            check = (
                5 + adoption.NUMS.index(level[1])
                if level.startswith("初")
                else adoption.NUMS.index(level[0])
            )
            if check != levels[0]:
                continue
        if bool(ordinal) != (course in ("中国历史", "世界历史")):
            continue
        unit = ordinal or ("全一册" if band == "全" else band + "册")
        yield dict(
            locator=r.locator,
            layer="province_list",
            stage="初中",
            subject=adoption.subject(course),
            publisher=adoption.agency(company),
            detail=dump(
                dict(
                    cells=r.cells,
                    expanded=cells,
                    title=title,
                    course=course,
                    grade_numbers=levels,
                    unit=unit,
                    author="",
                    edition="",
                    system="五四",
                )
            ),
        )


def register(v, snapshot):
    r = v.one("SELECT * FROM snapshot WHERE id=?", (snapshot,))
    if not r:
        raise ConfigurationError("没有教材目录快照")
    p = sources.policy_for(v, r["source_id"])
    if p.get("adapter") != "edition_selection" or r["url"] != p["url"]:
        raise ConfigurationError("教材目录来源不符")
    path = v.file(r["path"])
    if digest(path) != r["hash"]:
        raise ConfigurationError("目录附件摘要发生变化")
    if (
        p.get("style") == "reference"
        and p["level"] == "national"
        and "义务教育国家课程教学用书目录" in p["title"]
    ):
        from .revision import register as revised

        return revised(v, r["source_id"], r["hash"])
    if p.get("style") == "reference_high" and p["level"] == "national":
        parser = high_rows
        heading = "普通高中国家课程教学用书目录"
    elif p.get("style") == "reference_four" and p["level"] == "province":
        parser = four_rows
        heading = p["title"]
    else:
        raise ConfigurationError("尚未配置对应的目录用途")
    with fitz.open(path, filetype="pdf") as f:
        if not any(norm(heading) in norm(page.get_text()) for page in f):
            raise ConfigurationError("目录标题不符，需查明是否为其他附件")
        scopes = high_pages(f, p["term"][:4]) if parser is high_rows else {}
    rows = list(parser(pdf_rows(path)))
    local = []
    if parser is high_rows:
        definite = []
        for row in rows:
            area = scopes.get(row["locator"].split("/")[1])
            if area == "全国":
                definite.append(row)
            elif area:
                local.append((area, dict(row, layer="province_list")))
        rows = definite
    if not rows:
        raise ConfigurationError("未核到匹配的教材目录原行")
    result = adoption.register_rows(v, p, snapshot, rows)
    for area in sorted({a for a, _ in local}):
        appendix = [item for a, item in local if a == area]
        result[area] = adoption.register_rows(v, dict(p, region=area), snapshot, appendix)
    return result
