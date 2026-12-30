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
        elif name == "序号":
            f = "serial"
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
            if (
                text.startswith(("当前位置", "索引号:"))
                or ("分享到" in text and "字体" in text)
                or ("发布机构:" in text and "来源:" in text and "字体" in text and "打印" in text)
            ):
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
            if not title and len([c for c in cells if c]) == 1 and norm(cells[0]).startswith("说明:"):
                r.exclusion = "表后说明，非独立书目"
                r.data = {"notes": cells[0]}
                yield r
                continue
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
                if "price" in cols:
                    info["price_field"] = clean_cell(header.cells[cols.index("price")])
                if "高中" in title:
                    info["stage"] = "普通高中"
            grade = norm(info.get("grade"))
            if re.fullmatch("初[一二三]", grade):
                info.update(stage="初中", grade="七八九"["一二三".index(grade[-1])] + "年级")
            elif grade.startswith("高") or "高中" in label:
                info["stage"] = "普通高中"
                if not grade and (suffix := re.search(r"高[一二三]$", norm(label))):
                    info["grade"] = suffix[0]
            elif "初中" in label:
                info["stage"] = "初中"
            elif "小学" in label and "中小学" not in label:
                info["stage"] = "小学"
            if info.get("grade") and "年级" in grade:
                info["grade"] = re.sub(r"(年级)[(（]初[一二三][)）]$", r"\1", grade)
            yield r


def grouped_prices(path, policy):
    """A publisher heading applies only within its sheet, up to the next heading."""
    from .tables import read_rows

    sheet, header, group = None, None, None
    for r in read_rows(path):
        if r.sheet != sheet:
            sheet, header, group = r.sheet, None, None
        cells = [clean_cell(v) for v in r.cells]
        if not any(cells):
            continue
        r.section = policy["title"]
        labels = [norm(c) for c in cells]
        if "书名" in labels and "序号" in labels and "定价" in labels:
            header, group = labels, None
            continue
        if header is None:
            if sum(bool(c) for c in cells) > 1:
                r.issue = "分组价格表未识别表头"
                yield r
            continue
        if sum(bool(c) for c in cells) == 1:
            group = None
            label = next(value for value in labels if value)
            m = re.fullmatch(
                r"(?:[一二三四五六七八九十百\d]+[、.])?([^()]+?出版社(?:有限公司)?)(?:\(([^()]+)\))?",
                label,
            )
            if m:
                group = {"publisher": m[1], "group_label": label, "group_locator": r.locator}
                if m[2] in ("五四", "六三", "五四制", "六三制"):
                    group["system"] = m[2][:2]
                elif m[2] in ("高中", "普通高中"):
                    group["stage"] = "普通高中"
                r.data = dict(group)
                r.exclusion = "出版单位分组标题，不是单册"
            else:
                r.issue = "分组标题或附注待核，停止延用前一出版单位"
            yield r
            continue
        values = dict(zip(header, cells, strict=False))
        title = values.get("书名", "")
        if (
            len(header) != len(cells)
            or not group
            or not title
            or not re.fullmatch(r"\d+(?:\.0)?", values.get("序号", ""))
            or not _money(values.get("定价", ""))
        ):
            r.issue = "分组价格表缺出版单位、书名、序号或定价，需核对原行"
            if not re.fullmatch(r"\d+(?:\.0)?", values.get("序号", "")):
                group = None
            yield r
            continue
        info = dict(
            group,
            title_raw=title,
            serial=values["序号"],
            price_field="定价",
            price=values["定价"],
            paper=values.get("纸张规格"),
            specification=values.get("开本"),
            sheets=values.get("印张"),
            scope="price_listing",
            counted=0,
            source_ref=f"{r.section} · {group['group_label']}（{group['group_locator']}） · {r.locator}",
        )
        t = norm(title)
        if (
            "高中" not in t
            and "必修" not in t
            and info.get("stage") != "普通高中"
            and (
                suffix := re.search(
                    r"(?<!第)([一二三四五六七八九])(?:年级)?([上下全])(?:一?册)?(?:\)|$|\()", t
                )
            )
        ):
            info.update(
                grade=suffix[1] + "年级", volume={"上": "上册", "下": "下册", "全": "全一册"}[suffix[2]]
            )
        r.data = info
        yield r


def supplement_scopes(path, policy):
    """Keep subject/edition recommendations that do not name any individual book."""
    import pymupdf as fitz

    from .tables import Row

    heading = ""
    with fitz.open(path) as doc:
        for n, page in enumerate(doc, 1):
            header = None
            seen = False
            for index, b in enumerate(page.get_text("blocks"), 1):
                cells = [s.strip() for s in b[4].splitlines() if s.strip()]
                if not cells:
                    continue
                labels = [norm(s) for s in cells]
                if len(cells) == 1:
                    if re.fullmatch(r"[一二三四五六七八九十]+、.{2,14}类", labels[0]):
                        heading, header = labels[0], None
                        continue
                    if (
                        labels[0] == "附件"
                        or "教辅材料推荐选用目录" in labels[0]
                        or re.fullmatch(r"\(?20\d\d[-—]20\d\d学年\)?", labels[0])
                    ):
                        continue
                if (
                    labels[0] in ("学科", "学段")
                    and labels[-1] == "出版单位"
                    and set(labels) <= {"学科", "学段", "出版单位", "学制", "适用版本"}
                ):
                    header = labels
                    continue
                r = Row(cells, n, "text", index, section=policy["title"])
                values = list(cells)
                seen = True
                if header and "学制" in header and len(values) == len(header) + 1:
                    j = header.index("学制")
                    if re.fullmatch(r"\((五四|六三)制\)", labels[j + 1]):
                        values[j : j + 2] = ["".join(values[j : j + 2])]
                if not header or len(header) != len(values) or not heading:
                    r.issue = "教辅适用范围表未显示本页表头、分类或字段不全，需核对续表"
                else:
                    statement = dict(zip(header, values, strict=True))
                    r.data = {
                        "category": heading,
                        "applicability": statement,
                        "publisher": statement["出版单位"],
                        "counted": 0,
                    }
                    r.exclusion = "只列适用范围和出版单位，无单册题名"
                yield r
            if not seen:
                yield Row(
                    [], n, "text", 0, section=policy["title"], issue="未识别教辅适用范围，需核对页面"
                )


def publisher_column(value):
    """Keep a writing unit and a series label separate from the credited publisher."""
    info = {}
    if suffix := re.search(r"[（(]([AB]版)[）)]$", value):
        info["series"] = suffix[1]
        value = value[: suffix.start()]
    if unit := re.match(r"^(.+?(?:研究院|编写组|集团)|教育部)\s+(?=.+出版社)", value):
        info["credited_unit"] = unit[1]
        value = value[unit.end() :]
    names = re.split(r"、|(?<=出版社)\s+(?=\S+出版社)", value)
    if len(names) > 1 and "、" not in value:
        # Two names on separate lines may be alternatives or joint credits.
        # Keep the unresolved statement apart from explicit co-publications.
        info["unresolved_credit"] = value
    info["publisher"] = "、".join(dict.fromkeys(re.sub(r"\s+", "", s) for s in names if s.strip()))
    return info


def district_rows(path, policy):
    """A subject selection without an explicit title is a lead, never a confirmed volume."""
    cols = None
    stage = ""
    sheet = ""
    label = policy["title"]
    for r in html_rows(path):
        if r.sheet != sheet:
            cols = None
            stage = ""
            sheet = r.sheet
            label = policy["title"]
        cells = [clean_cell(c) for c in r.cells]
        active = [norm(c) for c in cells if c]
        if len(active) == 1 and (
            m := re.fullmatch(r"(小学|初中|(?:普通)?高中)(?:教育)?教学用书目录", active[0])
        ):
            stage = "普通高中" if "高中" in m[1] else m[1]
            label = active[0]
            cols = None
            continue
        r.section = label
        header = [header_field(x) for x in cells]
        if (
            "publisher" in header
            and "subject" in header
            and ("title_raw" in header or "volume" in header)
        ):
            cols = header
            continue
        if cols is None or len(cols) != len(cells):
            r.issue = "区级选用表未识别表头或列数变化"
            yield r
            continue
        info = {
            "scope": "selection_lead",
            "counted": 0,
            "source_ref": f"{policy['agency']} · {label} · {r.locator}",
        }
        if stage:
            info["stage"] = stage
        for i, k in enumerate(cols):
            value = cells[i] or clean_cell(r.merged.get(i))
            if value and k == "publisher":
                info.update(publisher_column(value))
            elif value and k:
                info[k] = re.sub(r"\s+", "", value)
        if info.get("stage") == "高中":
            info["stage"] = "普通高中"
        if "title_raw" not in cols and info.get("subject") and info.get("volume"):
            # Neither the category nor the publisher label is a bibliographic title.
            info["title_raw"] = info["subject"] + " · " + info["volume"]
            info["title_basis"] = "科目名称与册次组合显示，未提供独立书名字段"
        elif "title_raw" not in cols and "读本" in info.get("subject", ""):
            info["title_raw"] = info["subject"]
            info["title_basis"] = "科目名称栏为读本题名，未列册次"
        if not all(info.get(x) for x in ("publisher", "title_raw", "stage", "subject")):
            r.issue = "缺少出版社、书名线索、学段或科目，需核对原表"
        if note := info.get("notes"):
            if "地方教材" in note:
                info["scope"] = "local_course"
            if y := re.search(r"(20\d\d)年(?:新)?版", note):
                info["revision_year"] = y[1]
        r.data = info
        yield r


def _auxiliary_rows(path, policy, title):
    """Preserve school-year recommendation rows, separate from books and approval lists."""
    from .tables import read_rows

    header = None
    sheet = None
    for r in read_rows(path):
        if r.sheet != sheet:
            sheet = r.sheet
            header = None
        r.section = title + " · " + sheet
        cells = [clean_cell(v) for v in r.cells]
        if not any(cells):
            continue
        labels = [norm(c) for c in cells]
        fields = _header(cells)
        if fields:
            if "册数" in labels and "序号" in labels:
                fields[labels.index("序号")] = "group_serial"
            header = fields
            continue
        if header is None or len(header) != len(cells):
            if sum(bool(v) for v in cells) == 1 and any(
                "目录" in label or "公示" in label or label == norm(sheet) for label in labels
            ):
                r.exclusion = "教辅表标题，非单册"
            else:
                r.issue = "教辅表缺少可确认的题名、出版者表头或列数变化"
            yield r
            continue
        info = {
            "kind": "exercise",
            "scope": "supplement",
            "counted": 0,
            "source_ref": f"{policy['agency']} · {title} · {r.locator}",
        }
        for i, k in enumerate(header):
            if not k:
                continue
            value = cells[i] or clean_cell(r.merged.get(i))
            if value:
                info[k] = value
        if not info.get("title_raw") or not info.get("publisher") or _money(info["publisher"]):
            r.issue = "缺少教辅题名、出版单位或列错位"
        if combined := info.get("subject_version"):
            parts = re.split(r"[-－—]", combined, maxsplit=1)
            if len(parts) == 2 and all(s.strip() for s in parts):
                info["subject"], info["paired_version"] = [s.strip() for s in parts]
            else:
                r.issue = "学科与配套教材版本未能分开"
        if g := re.search(r"([一二三四五六七八九1-9])年级", norm(info.get("title_raw", ""))):
            if info.get("grade"):
                info["applicable_grades"] = info["grade"]
            info["grade"] = g[0]
        if "填充图册" in info.get("title_raw", ""):
            info["kind"] = "atlas"
        if "高中" in title:
            info["stage"] = "普通高中"
        r.data = info
        yield r


def auxiliary_register(path, policy, title):
    """Check a merged book count against distinct source lines before accepting its group."""
    batch = []
    serial = None

    def checked():
        expected = {r.data.get("group_size") for r in batch}
        observed = sum(bool(r.data.get("title_raw")) for r in batch)
        if expected != {str(observed)}:
            for r in batch:
                r.issue = r.issue or f"分组册数与题名行数不符，实际题名 {observed} 行"
        return batch

    for r in _auxiliary_rows(path, policy, title):
        code = r.data.get("group_serial")
        current = (r.sheet, code) if code and r.data.get("group_size") else None
        if serial != current and batch:
            yield from checked()
            batch = []
        serial = current
        if serial:
            batch.append(r)
        else:
            yield r
    if batch:
        yield from checked()
