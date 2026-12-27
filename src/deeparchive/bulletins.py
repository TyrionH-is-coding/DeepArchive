"""公示表的书目列与配套、价格、征订数量分开。原始行仍完整保留。"""

import re
from collections import defaultdict

from .sources import classify
from .tables import clean_cell, header_field, html_rows
from .verify import isbn_valid, norm


def _header(cells):
    names = [norm(x) for x in cells]
    fields = []
    for name in names:
        if name == "版本" and any(x in names for x in ("出版社", "出版单位", "出版者")):
            f = "paired_version"
        elif name == "配套教材":
            f = "paired_version"
        elif name == "书号":
            f = "book_number"
        elif re.fullmatch(r"(?:定价|价格|零售价)(?:\(元\))?", name):
            f = "price"
        else:
            f = header_field(name)
        fields.append(f)
    return fields if "title_raw" in fields and "publisher" in fields else None


def _money(text):
    return bool(re.fullmatch(r"\d+(?:\.\d{1,3})?元?", norm(text)))


def _swap(cols, rows):
    """Only reverse visibly misplaced columns when all comparable rows agree."""
    if "price" not in cols:
        return False
    a, b = cols.index("publisher"), cols.index("price")
    pairs = [
        (norm(r.cells[a]), norm(r.cells[b]))
        for r in rows
        if len(r.cells) == len(cols)
        and r.cells[a]
        and r.cells[b]
        and not _header(r.cells)
        and not any(norm(x) in ("合计", "小计", "总计") for x in r.cells)
    ]
    return len(pairs) >= 3 and all(
        _money(x) and re.search("[一-鿿]{2,}", y) and not _money(y) for x, y in pairs
    )


def bulletin_rows(path, policy):
    groups = defaultdict(list)
    for row in html_rows(path):
        groups[row.sheet].append(row)
    for sheet, rows in groups.items():
        heading = next((i for i, r in enumerate(rows) if _header(r.cells)), None)
        if heading is None:
            # Do not feed navigation bars or layout cells into textbook identity.
            text = norm("".join(clean_cell(c) for r in rows for c in r.cells))
            if text.startswith(("当前位置", "索引号:")) or ("分享到" in text and "字体" in text):
                continue
            if len(rows) >= 2 or any(sum(bool(c) for c in r.cells) >= 3 for r in rows):
                for row in rows:
                    row.issue = "公示表未识别书名及出版单位列"
                    yield row
            continue
        header = rows[heading]
        cols = _header(header.cells)
        label = next(
            (
                clean_cell(r.cells[0])
                for r in rows[:heading]
                if r.cells and r.cells[0] and re.search(r"目录|征订|价格表", str(r.cells[0]))
            ),
            "",
        )
        label = re.sub(r"\s+", "", label) or policy["title"] + " · " + sheet
        swapped = _swap(cols, rows[heading + 1 :])
        if swapped:
            a, b = cols.index("publisher"), cols.index("price")
            cols[a], cols[b] = cols[b], cols[a]
        auxiliary = any(re.search("教辅名称|教辅书名", norm(x)) for x in header.cells)
        for r in rows[heading + 1 :]:
            cells = [clean_cell(c) for c in r.cells]
            r.section = label
            keys = _header(cells)
            if keys and _header(header.cells) == keys:
                continue
            if keys or len(cols) != len(cells):
                r.issue = "公示表列数或列序改变，需核对原表"
                yield r
                continue
            if {norm(c) for c in cells if c} <= {
                "合计",
                "学生用书",
                "教师用书",
                "教师用书数",
                "学生用书数",
            }:
                continue
            info = {}
            for j, field in enumerate(cols):
                if not field:
                    continue
                value = cells[j]
                if not value and field in ("grade", "publisher", "subject"):
                    value = clean_cell(r.merged.get(j))
                if value:
                    info[field] = value
            title = info.get("title_raw", "")
            if not title or title in ("合计", "总计", "小计"):
                r.issue = "非单册行或缺题名，需核对小计、注释或字段错位"
                yield r
                continue
            r.data = info
            info.update(counted=0, source_ref=f"{policy['agency']} · {label} · {r.locator}")
            if swapped:
                info["source_ref"] += "（全表数据与价格及版别表头次序相反，按列内容核对）"
                info["column_check"] = "price_publisher_reversed"
            if _money(info.get("publisher")) or not info.get("publisher"):
                r.issue = "出版者列为空或数值，拒绝将价格作为出版单位"
                yield r
                continue
            publisher = re.sub(r"\s+", "", info["publisher"])
            info["publisher"] = re.sub(r"(出版社|公司)(?=[一-鿿]+出版社)", r"\1、", publisher)
            num = info.get("book_number", "")
            if isbn_valid(num):
                info["isbn"] = num
            if auxiliary or "同步练习" in title:
                info.update(kind="exercise", scope="supplement")
            elif policy.get("price_table"):
                info.update(kind=classify(title, "student"), scope="price_listing")
                if "高中" in title:
                    info["stage"] = "普通高中"
            grade = norm(info.get("grade"))
            if re.fullmatch("初[一二三]", grade):
                info.update(stage="初中", grade="七八九"["一二三".index(grade[-1])] + "年级")
            elif grade.startswith("高") or "高中" in label:
                info["stage"] = "普通高中"
            elif "初中" in label:
                info["stage"] = "初中"
            elif "小学" in label and "中小学" not in label:
                info["stage"] = "小学"
            if info.get("grade") and "年级" in grade:
                info["grade"] = re.sub(r"(年级)[(（]初[一二三][)）]$", r"\1", grade)
            yield r
