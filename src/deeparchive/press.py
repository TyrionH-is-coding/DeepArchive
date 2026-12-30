"""历史教材通告。只把明示的、已纳入来源策略的出版社附件作为直接下载。"""

import re
from urllib.parse import unquote, urlsplit

from .fetch import allowed
from .tables import html_table_rows
from .verify import norm

COLUMNS = ("学科", "学段", "年级", "版本", "网址")


def publications(policy, url, soup, info):
    if urlsplit(url).path != urlsplit(policy["url"]).path or not allowed(url, policy):
        raise ValueError("历史通告地址有变化")
    content = norm(soup.get_text(" ", strip=True))
    if not all(
        norm(x) in content for x in (policy["title"], "免费电子版教材", "下载使用", "教育部教材局")
    ):
        raise ValueError("通告标题、发布者或下载说明未核对")
    info["press_rows"] = []
    headers = {}
    seen = set()
    anchors = {
        (f"table{t}", i): {unquote(a["href"].strip()) for a in tr.select("a[href]")}
        for t, table in enumerate(soup.find_all("table"), 1)
        for i, tr in enumerate(table.select("tr"), 1)
    }
    for row in html_table_rows(soup):
        values = [(cell or row.merged.get(i) or "").strip() for i, cell in enumerate(row.cells)]
        cols = list(map(norm, values))
        if all(s in cols for s in COLUMNS):
            headers[row.sheet] = [cols.index(s) for s in COLUMNS]
            continue
        columns = headers.get(row.sheet)
        if not columns or max(columns) >= len(values):
            continue
        subject, stage_raw, grade, publisher, link = (values[k] for k in columns)
        if not subject or not publisher:
            continue
        system = "五四" if stage_raw == "五四学制" else ""
        stage = stage_raw
        if system:
            # 仅在年级范围明确且没有跨学段时归类。保留原栏的五四学制以及原表错字。
            group = re.fullmatch(r"([1-9])[-—~至]([1-9])年{1,2}级", norm(grade))
            stage = ""
            if group and group[1] <= group[2]:
                stage = "小学" if group[2] <= "5" else "初中" if group[1] >= "6" else ""
        line = dict(
            locator=row.locator,
            stage=stage,
            stage_raw=stage_raw,
            system=system,
            subject=subject,
            grade=grade,
            book_publisher=publisher,
        )
        info["press_rows"].append(line)
        if stage not in {"小学", "初中", "高中"}:
            line["result"] = "学段待核，仅回查原表"
            continue
        if (
            not link.startswith(("http://", "https://"))
            or re.search(r"\s", link)
            or any(c in link for c in ("?", "#", "@"))
        ):
            line["result"] = "地址不明确或含参数，仅回查原表"
            continue
        q = urlsplit(link)
        if q.hostname in {"pan.baidu.com", "yun.baidu.com", "mp.weixin.qq.com"}:
            line["result"] = "网盘或推文，仅留原表定位"
            continue
        if not allowed(link, {"allow": [str(q.hostname) + "/"]}):
            line["result"] = "未登记的入口类型"
            continue
        line["url"] = link
        if not q.path.lower().endswith(".pdf") or not allowed(link, policy):
            line["result"] = "外部入口待查"
            continue
        targets = anchors.get((row.sheet, row.number), set())
        if targets and unquote(link) not in targets:
            line["result"] = "表内网址与可点击链接不符"
            continue
        line["link_type"] = "网址栏明文" if not targets else "网址栏链接"
        if link in seen:
            line["result"] = "同址复用，文件仅登记一次"
            continue
        seen.add(link)
        title = " ".join((stage, subject, grade)).replace("高中年级", "").strip()
        kind = "exercise" if "练习" in subject else "student"
        role = (
            "companion"
            if kind == "exercise"
            else "chapter"
            if re.search("前言|第.{1,5}[章单元节]", grade)
            else "full"
        )
        line.update(title=title, result="已登记附件")
        info["links"].append(
            dict(
                url=link,
                title=title,
                kind=kind,
                role=role,
                detail=dict(
                    line, filename=unquote(q.path.split("/")[-1]), section=policy["title"], anchor=title
                ),
            )
        )
    if not info["press_rows"]:
        raise ValueError("未找到学科、年级、版本、网址齐备的表格")
    return info


def check_art(v, link):
    """只给明确排除了音乐内容的艺术模块安排下载，沿用历史目录的全标题。"""
    d = link["detail"]
    if d.get("subject") != "艺术":
        return True
    part = re.search(r"(?:选修|必修)\d+-\d+$", norm(d.get("grade")))
    year = re.search(r"(\d{4})年版", d["grade"])
    if not part or not year:
        return False
    rows = v.all(
        """SELECT DISTINCT e.title,s.source_id,r.locator FROM edition e JOIN target t ON t.edition_id=e.id
        JOIN target_evidence te ON te.target_id=t.id JOIN catalog_row r ON r.id=te.row_id
        JOIN catalog cat ON cat.id=r.catalog_id JOIN snapshot s ON s.id=cat.snapshot_id
        WHERE e.subject=? AND e.publisher=? AND e.title LIKE ? AND r.sheet LIKE ? AND s.source_id LIKE 'MOE-%'
        ORDER BY s.source_id,r.locator""",
        (d["subject"], d["book_publisher"], "%" + part[0], "%" + year[0] + "%"),
    )
    if len({r["title"] for r in rows}) != 1:
        return False
    d["historical_title"] = rows[0]["title"]
    d["history_evidence"] = rows
    return bool(
        re.search("戏剧|美术|设计|摄影|影视|造型|视觉|绘画|书法", d["historical_title"])
    ) and not re.search("乐|歌|唱", d["historical_title"])
