"""上海教材数据书目。不跟随 JSON 里的地址，只核对当前提交中已有的完整文件。"""

import re
from collections import defaultdict

from . import community_index as ci
from .verify import isbn_valid, norm

# 用于候选分组。书内的出版者、ISBN、印次另查，不能按号段直接定版。
HOUSES = {
    "97875720": ("沪教版", "上海教育出版社"),
    "97875444": ("沪教版", "上海教育出版社"),
    "97875446": ("上外版", "上海外语教育出版社"),
    "97875478": ("沪科技版", "上海科学技术出版社"),
    "97875588": ("中华地图版", "中华地图学社"),
}
COURSES = {
    "数学": "数学",
    "英语": "英语",
    "化学": "化学",
    "生物": "生物学",
    "物理": "物理",
    "地理": "地理",
    "语文": "语文",
    "道德与法治": "道德与法治",
    "思想政治": "思想政治",
    "历史": "历史",
}
GRADES = "一二三四五六七八九"
REJECT = re.compile(
    "图册|练习|实验部分|试用本|手册|活动部分|活动册|读本|教辅|参考|教学用书|教师|学习指导|听力|音频|艺术|综合实践"
)


def objects(files):
    by_id = defaultdict(dict)
    for name, part in files.items():
        m = re.fullmatch(r"books/([a-f0-9]{2})/([a-f0-9]{32})\.pdf(?:\.([1-9][0-9]?))?", name)
        if not m:
            continue
        if m[1] != m[2][:2] or not part["size"] or part["size"] > 105 * 1024**2:
            raise ci.CatalogError("上海目录的 PDF 路径或长度异常")
        by_id[m[2]][int(m[3] or 0)] = part
    return by_id


def identity(row):
    course = COURSES.get(row.get("subject_str"))
    if not course or row.get("use_type") != "XSYS" or row.get("status") != "1":
        return None
    title = norm(row["title"]).replace("·", "").replace("•", "")
    if ci.MEDIA.search(title) or REJECT.search(title):
        return None
    isbn = row.get("isbn")
    if not isinstance(isbn, str) or not isbn_valid(isbn) or isbn[:8] not in HOUSES:
        return None
    label, press = HOUSES[isbn[:8]]
    grade = unit = system = ""
    if title.startswith("义务教育教科书(五四学制)"):
        m = re.fullmatch(
            "义务教育教科书" + r"\(五四学制\)(.+?)([一二三四五六七八九])年级(上册|下册|全一册)", title
        )
        if not m or COURSES.get(m[1], m[1]) != course:
            return None
        grade = m[2] + "年级"
        unit = m[3]
        stage = "小学" if GRADES.index(m[2]) < 5 else "初中"
        system = "五四"
    elif title.startswith("普通高中教科书"):
        m = re.match(
            r"普通高中教科书(.+?)((?:选择性)?必修(?:第[一二三四五六七八九]册|[1-9上下中]))", title
        )
        if not m or COURSES.get(m[1], m[1]) != course:
            return None
        stage = "高中"
        unit = m[2]
    else:
        return None
    if course == "地理" and press == "中华地图学社":
        if stage == "高中":
            label, press = "中图中华地图版", "中国地图出版社、中华地图学社"
        elif stage == "初中":
            label, press = "中华中图版", "中华地图学社、中国地图出版社"
    return stage, course, press, label, grade, unit, system


def bookcase(commit, files, raw):
    """按学段、科目、版本线、册别取最新使用年候选，使用年不作印次凭据。"""
    ci.revision(commit)
    if len(raw) > 16 * 1024**2:
        raise ci.CatalogError("上海书目过大")
    records = ci.checked_json(raw, expected=list)
    available = objects(files)
    seen = set()
    selected = {}
    for row in records:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str)
            for k in ("uuid", "title", "subject_str", "use_type", "use_year", "update_time", "status")
        ):
            raise ci.CatalogError("上海数据字段变化")
        ident = row["uuid"]
        if not re.fullmatch("[a-f0-9]{32}", ident) or ident in seen:
            raise ci.CatalogError("上海书目编号异常或重复")
        seen.add(ident)
        if row["use_year"].isdigit() and int(row["use_year"]) < 2024:
            continue
        if not re.fullmatch("20[0-9]{2}", row["use_year"]):
            raise ci.CatalogError("使用年格式变化")
        b = identity(row)
        if not b:
            continue
        if (
            not ci.path_ok("item/" + row["title"] + ".pdf")
            or "/" in row["title"]
            or len(row["title"]) > 160
            or not re.fullmatch(r"20\d{2}-[01]\d-[0-3]\d [0-2]\d:\d\d:\d\d", row["update_time"])
        ):
            raise ci.CatalogError("上海书名或更新时间异常")
        if b not in selected or (row["use_year"], row["update_time"]) > (
            selected[b]["use_year"],
            selected[b]["update_time"],
        ):
            selected[b] = row
        elif (row["use_year"], row["update_time"]) == (
            selected[b]["use_year"],
            selected[b]["update_time"],
        ):
            raise ci.CatalogError("同年同册最新候选无法区分")
    results = []
    for b, row in sorted(selected.items()):
        stage, course, press, label, grade, unit, system = b
        ident = row["uuid"]
        data = available.get(ident, {})
        if set(data) != {0} and (len(data) < 2 or sorted(data) != list(range(1, len(data) + 1))):
            raise ci.CatalogError("清单缺文件、缺卷或同时有整卷和分片")
        parts = [data[n] for n in sorted(data)]
        d = dict(
            via="community",
            repository=ci.REPOS[ci.SHANGHAI][0],
            commit=commit,
            git_path=parts[0]["path"].split(".pdf")[0] + ".pdf",
            parts=parts,
            expected_bytes=sum(x["size"] for x in parts),
            expected_pages=None,
            expected_hash=None,
            filename=row["title"] + ".pdf",
            stage=stage,
            subject=course,
            grade=grade,
            volume=unit,
            system=system,
            book_publisher=press,
            series_label=label,
            upstream_claim=ident,
            upstream_status="第三方目录登记，印次待核",
            upstream_platform_id=None,
            listed_isbn=row["isbn"],
            use_year=row["use_year"],
            listed_update=row["update_time"],
            use_scope=ci.USE,
            rights=ci.source_url(ci.SHANGHAI, commit, "README.md"),
            focus=False,
            exclusion="",
        )
        results.append(
            dict(
                source=ci.SHANGHAI,
                title=row["title"],
                kind="student",
                role="full",
                detail=d,
                url=ci.source_url(ci.SHANGHAI, commit, parts[0]["path"]),
                priority=1,
            )
        )
    if not results:
        raise ci.CatalogError("上海书目没有可辨识的主科整册")
    return results
