"""地区教材选用、预征订与配套表。期别取自原公告和表内标题。"""

import re

from .sources import classify
from .tables import clean_cell, docx_rows, header_field, xlsx_rows
from .verify import norm

PERIOD = re.compile(r"(20[0-9]{2})(?:学年|年)(春|秋)(?:季|学期)")
TABLES = (".docx", ".xlsx")


def periods(text):
    return {
        year + ("-autumn" if season == "秋" else "-spring")
        for year, season in PERIOD.findall(norm(text))
    }


def attachment_term(v, s):
    """抓取周期不能替代文件学期。沿确切下载候选回查公告。"""
    notices = v.all(
        """SELECT DISTINCT p.title FROM acquisition ac JOIN candidate c ON c.id=ac.candidate_id
           JOIN snapshot p ON p.id=c.snapshot_id WHERE ac.snapshot_id=?""",
        (s["id"],),
    )
    dates = periods(s["title"])
    for row in notices:
        dates.update(periods(row["title"]))
    return next(iter(dates)) if len(dates) == 1 else "unknown"


def _columns(cells):
    return [
        "medium"
        if name in ("教材配套品种", "配套信息")
        else "edition_note"
        if name == "出版情况"
        else header_field(name)
        for name in map(norm, cells)
    ]


def _subject_kind(title, group):
    if re.search("练习部分|活动册|任务单|记录册|实验册|练习册|作业本|[寒暑]假生活", title):
        return "exercise"
    if re.search("教学参考|教师(?:教学)?用书|教学指南", title):
        return "teacher"
    if re.search("图册|填充图", title):
        return "atlas"
    if re.search("教学基本要求|教学设计|教学指导|课程实施方案", title):
        return "guidance"
    if re.search("音带|录音带|光盘|录音制品", title):
        return "audio" if "带" in title else "other"
    return classify(title, "other" if "教学资料" in group else "student")


def selection_rows(path, policy, term):
    rows = docx_rows(path, with_sections=True) if path.suffix.lower() == ".docx" else xlsx_rows(path)
    key, label, fields = None, "", []
    for row in rows:
        if key != row.sheet:
            key, label, fields = row.sheet, row.section, []
        cells = [clean_cell(x) for x in row.cells]
        if not any(cells):
            continue
        names = _columns(cells)
        if "title_raw" in names and "publisher" in names:
            fields = names
            continue
        if (
            not fields
            and sum(bool(x) for x in cells) == 1
            and re.search("选用|教材|征订", "".join(cells))
        ):
            label = "".join(cells)
            continue
        row.section = label or f"{policy['title']} · {key}"
        if not fields or len(fields) != len(cells):
            row.issue = "选用表缺少书名或出版单位表头，或列数发生变化"
            yield row
            continue
        info = {}
        for j, field in enumerate(fields):
            if not field:
                continue
            value = row.cells[j]
            if (
                field in {"publisher", "category", "course", "grade", "stage", "subject", "notes"}
                and not value
            ):
                value = row.merged.get(j)
            if field == "publisher":
                value = "、".join(z.strip() for z in str(value or "").splitlines() if z.strip())
                value = re.sub(r"^(人民社|上教社|外教社)(人教社|地图社|外音社)$", r"\1、\2", value)
            if clean_cell(value):
                info[field] = clean_cell(value)
        title = info.get("title_raw", "")
        if not title or not info.get("publisher"):
            row.issue = "非单册行或缺少题名、出版单位"
            yield row
            continue
        if not label or periods(label) != {term} or term == "unknown":
            row.issue = "公告与表内学期无法相互确认，保留原行"
            yield row
            continue
        stage = info.get("stage") or next(
            (s for s in ("小学", "初中", "高中") if s in label and "中小学" not in label), None
        )
        info["stage"] = {"高中": "普通高中", "小学、初中": "义务教育", "初、高中": "初高中"}.get(
            stage, stage
        )
        group = info.pop("course", None) or info.get("category", "")
        info["category"] = group
        if m := re.fullmatch(r"高(?:中)?([一二三])(?:年级)?", norm(info.get("grade"))):
            info["grade"] = "高" + m[1]
        if not info.get("volume") and (
            m := re.search(r"(?:[一二三四五六七八九])/(一|二)\)", norm(title))
        ):
            info["volume"] = "上册" if m[1] == "一" else "下册"
        info["kind"] = _subject_kind(title, group)
        if "待审" in title or "待审" in info.get("notes", ""):
            info["approval"] = "待审"
        # 推荐项、可选项独立于已核准的全国与地方目录，不能推断每校均采用。
        info.update(
            counted=0, selection=True, source_ref=f"{policy['agency']} · {label} · {row.locator}"
        )
        row.data = info
        yield row
