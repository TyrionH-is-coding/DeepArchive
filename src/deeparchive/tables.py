"""保持原始单元格及定位符，只对结构明确的分组字段做继承。"""

import csv
import json
import re
import zipfile
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path

import openpyxl
import pymupdf as fitz
import xlrd
from defusedxml.ElementTree import iterparse
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl.utils.cell import range_boundaries

from .sources import soup_of
from .verify import norm


@dataclass
class Row:
    cells: list
    page: int
    sheet: str
    number: int
    section: str = ""
    data: dict = field(default_factory=dict)
    issue: str = ""
    end: int | None = None
    merged: dict = field(default_factory=dict)
    exclusion: str = ""

    @property
    def locator(self):
        span = f"-{self.end}" if self.end else ""
        return f"{self.sheet}/p{self.page}{span}/r{self.number}"


GROUP = {"grade", "category", "stage", "subject", "system", "course"}
ALIASES = {
    "title_raw": [
        "书名",
        "名称",
        "教材名称",
        "教材名",
        "书目名称",
        "用书名称",
        "课本名称",
        "教材书名",
        "教辅书名",
        "教辅名称",
        "教辅材料名称",
        "教材(教辅)名称",
        "书目",
        "图书名称",
        "教科书名称",
        "教学用书名称",
        "题名",
    ],
    "publisher": [
        "版别",
        "出版社",
        "出版单位",
        "出版者",
        "出版机构",
        "版本",
        "出版社名称",
        "出版单位名称",
        "编写、出版单位",
        "编写出版单位",
    ],
    "subject": ["科目", "科目名称", "学科", "学科名称", "课程名称"],
    "grade": ["年级", "适用年级", "使用年级"],
    "stage": ["学段", "阶段"],
    "volume": ["册次", "册别", "分册", "适用册次", "使用册次", "分册名称", "年级和册次"],
    "specification": ["规格", "开本", "纸张规格", "纸张规格(毫米)"],
    "usage": ["使用时间", "学期", "使用学期", "适用时间", "使用范围"],
    "category": ["类别", "种类", "教材类别", "类型", "课程类别"],
    "course": ["课程", "课程类型"],
    "system": ["学制"],
    "code": [
        "代码",
        "征订代号",
        "编号",
        "书号代码",
        "订购代码",
        "征订号",
        "征订序号",
        "书号",
        "目录号",
        "代号",
    ],
    "approval": ["准用号", "审定编号", "审定号", "批准号"],
    "isbn": ["isbn", "国际标准书号"],
    "author": ["主编", "作者", "编写单位", "编者", "编著者", "编写者"],
    "notes": ["说明", "备注", "附注"],
    "edition": ["版次", "出版版次"],
    "paired_version": ["配套教材版本"],
    "subject_version": ["学科及配套教材版本"],
    "group_size": ["册数"],
    "used_by": ["选用市", "选用地市", "选用地区"],
    "kind": ["资料类型"],
    "source_ref": ["来源", "来源引用", "来源编号"],
}


def header_field(label):
    h = norm(label).strip("（）：:()★*")
    if h.startswith(("征订代码", "征订编码", "用书代码")):
        return "code"
    if h.startswith("isbn"):
        return "isbn"
    for k, words in ALIASES.items():
        if h == k or h in words:
            return k
    return None


def html_rows(path, *, preserve_lines=False):
    soup = soup_of(path.read_bytes())
    yield from html_table_rows(soup, preserve_lines=preserve_lines)


def html_table_rows(soup, *, preserve_lines=False):
    for t, table in enumerate(soup.find_all("table"), 1):
        spans = {}
        for n, tr in enumerate(table.select("tr"), 1):
            if tr.find_parent("table") is not table:
                continue
            row = []
            inherited = {}

            def fill(n=n, row=row, spans=spans, inherited=inherited):
                while (n, len(row)) in spans:
                    inherited[len(row)] = spans.pop((n, len(row)))
                    row.append(None)

            for td in tr.find_all(["th", "td"], recursive=False):
                fill()
                if preserve_lines:
                    for br in td.find_all("br"):
                        br.replace_with("\n")
                    for block in td.find_all(["p", "div", "li"]):
                        block.insert_after("\n")
                    value = "\n".join(s.strip() for s in td.get_text().splitlines() if s.strip())
                else:
                    value = td.get_text(" ", strip=True)
                col = len(row)
                width = max(1, min(int(td.get("colspan", 1)), 128))
                height = max(1, min(int(td.get("rowspan", 1)), 5000))
                row.extend([value] + [None] * (width - 1))
                for i in range(n + 1, n + height):
                    for j in range(col, col + width):
                        spans[i, j] = value if width == 1 else None
            fill()
            if any(row):
                yield Row(row, 1, f"table{t}", n, merged=inherited)


def school_rows(path):
    """Split parallel paragraphs only when book and volume columns agree on the count."""
    headers = {}
    for r in html_rows(path, preserve_lines=True):
        fields = [header_field(clean_cell(v)) for v in r.cells]
        if "title_raw" in fields and "grade" in fields:
            headers[r.sheet] = fields
            continue
        cols = headers.get(r.sheet)
        if not cols and r.cells and clean_cell(r.cells[0]) in {"首页", "当前位置", "网站首页"}:
            continue
        if not cols or len(cols) != len(r.cells):
            if sum(bool(x) for x in r.cells) > 1:
                r.issue = "学校表头或列数变化"
                yield r
            continue
        parts = {
            k: (x or r.merged.get(j) or "").splitlines()
            for j, (k, x) in enumerate(zip(cols, r.cells, strict=True))
            if k
        }
        # 竖排“三 / 年 / 级”恰好有三个段落时，不能拆给三本不同的书。
        grade = re.sub(r"\s+", "", "".join(parts.get("grade", [])))
        if re.fullmatch(r"(?:[一二三四五六七八九十\d]+年级|[初高][一二三])", grade):
            parts["grade"] = [grade]
        titles = parts.get("title_raw", [])
        copies = len(titles)
        if (
            not copies
            or (copies > 1 and len(parts.get("volume", [])) != copies)
            or any(
                len(group) not in (0, copies) and not (k == "grade" and len(group) == 1)
                for k, group in parts.items()
            )
        ):
            r.issue = "同一行多本书，段落和册次无法一一对应"
            yield r
            continue
        for i in range(copies):
            data = {k: g[i if len(g) > 1 else 0] for k, g in parts.items() if g}
            if "grade" in data:
                data["grade"] = re.sub(r"\s+", "", data["grade"])
            if (
                not data.get("publisher")
                and "edition" in data
                and not re.search(r"\d|第[一二三四五六七八九十]", data["edition"])
            ):
                data["publisher"] = data.pop("edition")
            if data.get("volume", "").count("册") > 1:
                yield Row(
                    r.cells, r.page, r.sheet, f"{r.number}.{i + 1}", issue="单元格无换行，无法切分册次"
                )
                continue
            yield Row(
                r.cells, r.page, r.sheet, f"{r.number}.{i + 1}", r.sheet, data=data, merged=r.merged
            )


def _sheet_layout(path, sheet):
    """定位实际内容末行。格式刷可能把空行延伸到工作表最后一行。"""
    ranges = {}
    last = number = 0
    container = None
    with zipfile.ZipFile(path) as z, z.open(sheet._worksheet_path) as xml:
        for event, element in iterparse(xml, events=("start", "end")):
            tag = element.tag.rsplit("}", 1)[-1]
            if event == "start":
                if tag == "sheetData":
                    container = element
                elif tag == "row":
                    number = int(element.get("r", number + 1))
                continue
            if tag == "mergeCell":
                a, b, c, d = range_boundaries(element.attrib["ref"])
                if a == c and d > b:
                    ranges[(b, a - 1)] = d
            elif tag in {"v", "is", "f"} and container is not None:
                last = max(last, number)
            elif tag == "row" and container is not None:
                container.clear()
            elif tag == "sheetData":
                container = None
            element.clear()
    return ranges, last


def xlsx_rows(path):
    book = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in book:
            if (sheet.max_column or 1) > 1000:
                raise ValueError("表格列数异常")
            ranges, last = _sheet_layout(path, sheet)
            if not last:
                continue
            spans = {}
            for n, cells in enumerate(sheet.iter_rows(max_row=last, values_only=True), 1):
                for j, x in enumerate(cells):
                    if (n, j) in ranges:
                        spans[j] = (ranges[n, j], x)
                merged = {
                    j: x
                    for j, (end, x) in spans.items()
                    if n <= end and j < len(cells) and cells[j] is None
                }
                yield Row(list(cells), 1, sheet.title, n, merged=merged)
    finally:
        book.close()


def xls_rows(path):
    book = xlrd.open_workbook(path, on_demand=True, formatting_info=True)
    try:
        for sheet in book.sheets():
            begins = {}
            for r0, r1, c0, c1 in sheet.merged_cells:
                if c1 == c0 + 1 and r1 > r0 + 1:
                    begins.setdefault(r0, []).append((c0, r1, sheet.cell_value(r0, c0)))
            spans = {}
            for n in range(sheet.nrows):
                for j, end, value in begins.get(n, []):
                    spans[j] = (end, value)
                cells = sheet.row_values(n)
                inherited = {
                    j: value
                    for j, (end, value) in spans.items()
                    if n < end and j < len(cells) and cells[j] == ""
                }
                yield Row(cells, 1, sheet.name, n + 1, merged=inherited)
    finally:
        book.release_resources()


def docx_rows(path, *, with_sections=False):
    heading = ""
    t = 0
    for table in Document(path).iter_inner_content():
        if isinstance(table, Paragraph):
            line = re.sub(r"\s+", "", table.text)
            if with_sections and len(line) <= 100 and re.search("目录|清单|选用结果", line):
                heading = line
            continue
        if not isinstance(table, Table):
            continue
        t += 1
        above = set()
        for n, row in enumerate(table.rows, 1):
            cells = []
            current = set()
            inherited = {}
            for cell in row.cells:
                if cell._tc in above and cell._tc not in current:
                    inherited[len(cells)] = cell.text
                cells.append(None if cell._tc in current | above else cell.text)
                current.add(cell._tc)
            above = current
            yield Row(cells, 1, f"table{t}", n, section=heading, merged=inherited)
        heading = ""


def csv_rows(path):
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for n, row in enumerate(csv.reader(fh), 1):
            yield Row(row, 1, "csv", n)


def jsonl_rows(path):
    with path.open(encoding="utf-8-sig") as stream:
        for n, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise ValueError
                yield Row(list(data.values()), 1, "jsonl", n, data=data)
            except ValueError:
                yield Row([line[:300]], 1, "jsonl", n, issue="JSONL 行格式错误")


def pdf_rows(path, ocr=None, grids=None):
    section = ""
    with fitz.open(path) as doc:
        for n, page in enumerate(doc, 1):
            text = page.get_text()
            header = re.search(
                r"(?:^|\n)附件\s*([0-9一二三四五六七八九十]+)\s*\n\s*([^\n]{3,95})", text[:240]
            )
            if header:
                section = f"附件{header[1]} {header[2]}"
            # Some PyMuPDF releases print a one-time suggestion. Keep CLI JSON clean.
            with redirect_stdout(StringIO()):
                tables = page.find_tables().tables
            if not tables:
                if (grids or {}).get(str(n)):
                    table = grids[str(n)]
                    if table["label"]:
                        section = table["label"]
                    for index, cells in enumerate(table["rows"], 1):
                        yield Row(
                            cells,
                            n,
                            "ocr-grid",
                            index,
                            section,
                            merged={
                                int(k): v for k, v in table["merged"].get(str(index - 1), {}).items()
                            },
                        )
                elif (ocr or {}).get(str(n)) and len(norm(text)) < 12:
                    yield Row(
                        [ocr[str(n)]], n, "ocr", 1, section, issue="扫描页无可靠表格边界，请核对该页"
                    )
                elif re.search(r"书\s*名|征订\s*代码|准\s*用\s*号|^[0-9]{2}-[0-9]{1,4}\b", text, re.M):
                    yield Row([text], n, "pdf", 1, section, issue="文字可见但表格边界未识别")
                continue
            for t, table in enumerate(tables, 1):
                spans = {}
                for index, (cells, boxes) in enumerate(zip(table.extract(), table.rows, strict=True), 1):
                    # 只承认确实跨过当前横线的单元格。空白格本身不会延续前值。
                    merged = {}
                    for col, rect in enumerate(boxes.cells):
                        if rect is not None:
                            spans[col] = (rect[3], cells[col])
                        elif col in spans and spans[col][0] > boxes.bbox[1] + 0.5 and not cells[col]:
                            merged[col] = spans[col][1]
                    yield Row(cells, n, f"pdf{t}", index, section, merged=merged)


def read_rows(path, fmt=None, ocr=None, grids=None):
    path = Path(path)
    fmt = fmt or path.suffix.lstrip(".").lower()
    if fmt == "pdf":
        return pdf_rows(path, ocr, grids)
    fn = {
        "html": html_rows,
        "htm": html_rows,
        "xlsx": xlsx_rows,
        "xls": xls_rows,
        "docx": docx_rows,
        "csv": csv_rows,
        "jsonl": jsonl_rows,
    }.get(fmt)
    if not fn:
        raise ValueError(f"不支持表格格式 {fmt}")
    return fn(path)


def clean_cell(x):
    if x is None:
        return ""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return re.sub(r"[\r\n\t]+", "", str(x)).strip()


def logical(rows, *, template=False):
    headings = {}
    carry = {}
    pending = None
    before = []
    active = None
    for row in rows:
        context = (row.section, row.sheet if not row.sheet.startswith("pdf") else "pdf")
        if context != active:
            if pending:
                yield pending
            pending = None
            for prev in before:
                if len([c for c in prev.cells if clean_cell(c)]) >= 2:
                    prev.issue = "未识别表头"
                    yield prev
            before = []
            headings = {}
            carry = {}
            active = context
        if row.issue or row.data:
            yield row
            continue
        cells = [clean_cell(x) for x in row.cells]
        if not any(cells):
            continue
        header = [
            header_field(c) or (c if template and re.fullmatch("[a-z][a-z0-9_]*", c) else None)
            for c in cells
        ]
        if "title_raw" in header and sum(bool(a) for a in header) >= 2:
            headings[len(header)] = header
            before = []
            continue
        if not headings:
            before.append(row)
            continue
        if len(cells) not in headings:
            base = next(reversed(headings.values()))
            if (
                len(cells) == len(base) - 1
                and base.count(None)
                and "title_raw" in base
                and base.index("title_raw") + 1 < len(base)
                and base[base.index("title_raw") + 1] is None
            ):
                idx = base.index("title_raw") + 1
                headings[len(cells)] = base[:idx] + base[idx + 1 :]
            else:
                row.issue = "列数变化，无法确定映射"
                yield row
                continue
        keys = headings[len(cells)]
        data = {k: c or None for k, c in zip(keys, cells, strict=True) if k}
        if not template:
            for j, value in row.merged.items():
                if keys[j] in GROUP | {"publisher", "author", "title_raw", "notes", "used_by"} and value:
                    data[keys[j]] = clean_cell(value)
            for k in GROUP:
                if k not in data:
                    continue
                if data.get(k):
                    carry[k] = data[k]
                elif k in carry:
                    data[k] = carry[k]
        row.data = data
        if (
            pending
            and row.page == pending.page + 1
            and not data.get("code")
            and not data.get("approval")
            and not data.get("isbn")
            and not data.get("publisher")
            and not data.get("volume")
            and data.get("title_raw")
            and (
                str(pending.data.get("title_raw", "")).endswith(("（", "(", "、", "·", "-"))
                or (not pending.data.get("publisher") and not pending.data.get("volume"))
            )
        ):
            pending.data["title_raw"] = (pending.data.get("title_raw") or "") + data["title_raw"]
            pending.cells = [pending.cells, row.cells]
            pending.end = row.page
            continue
        if pending:
            yield pending
        if not data.get("title_raw"):
            row.issue = "缺题名或分隔行"
        pending = row
    if pending:
        yield pending
    for prev in before:
        prev.issue = "未识别表头"
        yield prev


def parse_file(path, fmt=None, *, template=False, ocr=None, grids=None):
    return logical(read_rows(path, fmt, ocr, grids), template=template)
