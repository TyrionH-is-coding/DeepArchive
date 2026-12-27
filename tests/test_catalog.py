import openpyxl
import pymupdf as fitz
import pytest
import xlwt
from conftest import title_row

from deeparchive import archive, catalog, query, review, tables
from deeparchive.demo import TERM, add_doc, expected, fake_catalog, fake_isbn, fake_source, fixture, pdf
from deeparchive.reports import report
from deeparchive.sources import candidate
from deeparchive.storage import parse


def test_A02_replay_demo_pair_and_history(v):
    for _i in range(2):
        ids, c = fixture(v)
        assert expected(c) == (6, 5, 3, 3, 2, 2, 2, 0, 1)
        assert v.scalar("SELECT count(*) FROM asset") == 4
        assert v.scalar("SELECT count(*) FROM acquisition") == 5
        assert v.scalar("SELECT count(*) FROM target_evidence") == 7
        assert v.scalar("SELECT count(*) FROM relation") == 2
        assert v.scalar("SELECT count(*) FROM review") == 2
        s = query.Library(v).items
        assert s[ids["S2"]]["missing_parts"] == [2]
        assert s[ids["S3"]]["arrived"] and not s[ids["S3"]]["verified"]
        assert s[ids["T1"]]["access"] == "restricted" and s[ids["T2"]]["access"] == "missing"
        report(v, history=True)
    before = v.file("reports/runs/" + v.run_id + "/coverage.json")
    for _i in range(2):
        ids, c = fixture(v, True)
        assert expected(c, True) == (6, 5, 4, 4, 3, 3, 2, 1, 1)
        assert v.scalar("SELECT count(*) FROM asset") == 5
        assert v.scalar("SELECT count(*) FROM decision") == 1
        report(v, history=True)
    assert parse(before.read_text("utf-8"))["arrived"] == 3
    assert parse(v.file("reports/latest/coverage.json").read_text("utf-8"))["arrived"] == 4


def crosspage(path):
    with fitz.open() as doc:
        for part in (
            (["书名", "征订代码", "出版社"], ["数学（", "前卷", "示例社"]),
            (["书名", "征订代码", "出版社"], ["上册）", "", ""]),
        ):
            p = doc.new_page()
            for i in range(4):
                p.draw_line((32 + 150 * i, 40), (32 + 150 * i, 120))
            for i in range(3):
                p.draw_line((32, 40 + i * 40), (482, 40 + i * 40))
            for i, row in enumerate(part):
                for j, x in enumerate(row):
                    if x:
                        p.insert_text((40 + j * 150, 65 + i * 40), x, fontname="china-s", fontsize=11)
        doc.save(path)


def test_A03_tables_merged_edges_crosspage_and_ranges(tmp_path, v):
    html = tmp_path / "示例.html"
    html.write_text(
        '<meta charset="utf-8"><table><tr><th>学科</th><th>书名</th><th>出版社</th></tr>'
        '<tr><td rowspan="2">数学</td><td>数学一年级上册至六年级下册</td><td>星野社</td></tr>'
        "<tr><td>数学二年级下册</td><td>星野社</td></tr><tr><td>缺题名</td><td></td><td>星野社</td></tr></table>",
        encoding="utf-8",
    )
    rows = list(tables.parse_file(html))
    assert rows[1].data["subject"] == "数学" and rows[2].issue
    expanded = list(catalog.expand(rows[0]))
    assert len(expanded) == 12 and expanded[-1].data["grade"] == "六年级"
    assert len({x.locator for x in expanded}) == 1
    wb = openpyxl.Workbook()
    sh = wb.active
    sh.title = "秋季正版"
    for line in (
        ["书名", "出版社", "征订代码"],
        ["数学甲", "星野社", "00034"],
        ["数学乙", None, "00035"],
    ):
        sh.append(line)
    sh.merge_cells("B2:B3")
    x = tmp_path / "书目.xlsx"
    wb.save(x)
    parsed = list(tables.parse_file(x))
    assert parsed[1].data["publisher"] == "星野社" and parsed[1].data["code"] == "00035"
    assert "秋季正版" in parsed[1].locator and not parsed[1].cells[1]
    work = xlwt.Workbook()
    sheet = work.add_sheet("合成")
    for j, h in enumerate(("书名", "出版社")):
        sheet.write(0, j, h)
    for n in (1, 2):
        sheet.write(n, 0, "数学" + str(n))
    sheet.write_merge(1, 2, 1, 1, "星野社")
    old = tmp_path / "书目.xls"
    work.save(str(old))
    assert list(tables.parse_file(old))[1].data["publisher"] == "星野社"
    path = tmp_path / "跨页.pdf"
    crosspage(path)
    split = list(tables.parse_file(path))
    assert len(split) == 1 and split[0].data["title_raw"] == "数学（上册）"
    assert split[0].end == 2 and split[0].locator.endswith("/p1-2/r2") and len(split[0].cells) == 2
    row = title_row(title="数学一年级上册至六年级下册", notes="均有配套教师用书", isbn=None)
    fake_catalog(v, [row])
    assert v.scalar("SELECT count(*) FROM target_evidence") == 12
    assert v.scalar("SELECT count(DISTINCT row_id) FROM target_evidence") == 1
    assert v.scalar("SELECT count(*) FROM job WHERE kind='companion'") == 12


def test_A04_identity_axes_and_code_separation(v):
    names = [
        "数学 六三制 六年级上册",
        "数学 五四制 六年级上册",
        "数学 大字版",
        "数学 小字版",
        "数学 A版",
        "数学 B版",
        "数学全一册",
        "数学必修第一册",
        "数学选择性必修第一册",
    ]
    fields = [catalog.metadata({"title_raw": x}) for x in names]
    assert [x["system"] for x in fields[:2]] == ["六三", "五四"]
    assert [x["stage"] for x in fields[:2]] == ["小学", "初中"]
    assert fields[2]["variant"] != fields[3]["variant"] and fields[4]["series"] != fields[5]["series"]
    assert (
        fields[6]["volume"] == "全一册"
        and fields[-1]["course"] == "选择性必修"
        and fields[-2]["course"] == "必修"
    )
    assorted = [
        {"title_raw": "数学", "variant": "普通", k: x}
        for k in ["series", "system", "edition", "printing", "language", "variant", "course"]
        for x in ("甲", "乙")
    ]
    assert len({catalog.edition_id(v, x, "student") for x in assorted}) == len(assorted)
    assert not catalog.metadata({"title_raw": "数学", "code": "003541", "isbn": "003541"})["isbn"]
    ids = fake_catalog(v, [title_row(1, code="000123"), title_row(2, edition="2029年第1版")])
    _, sha, _ = add_doc(
        v,
        pdf(v.file("inbox/旧版.pdf"), "学生数学甲", isbn=fake_isbn(2), edition="2029年第1版"),
        "DEMO",
        "学生数学甲",
        "student",
    )
    review.match_asset(v, sha)
    lib = query.Library(v)
    assert lib.items[ids["S2"]]["verified_pdf"] and not lib.items[ids["000123"]]["verified_pdf"]
    assert lib.items[ids["000123"]]["evidence"][0]["code"] == "000123"
    assert lib.search({"edition": "2021年第1版"})["total"] == 0


def test_A05_invalid_encrypted_scan_missing_volume_and_continue(v):
    fake_source(v, "DEMO")
    bad = [v.file("inbox/伪装.pdf"), v.file("inbox/截断.pdf"), v.file("inbox/加密.pdf")]
    bad[0].write_bytes(b"<html>unauthorized</html>")
    bad[1].write_bytes(b"%" + b"PDF-1.6" + b"a" * 24)
    pdf(bad[2], "数学", password="demo")
    for path in bad:
        cid = candidate(
            v,
            "DEMO",
            "demo://source/" + path.name,
            path.name,
            "student",
            "full",
            TERM,
            access="local_import",
        )
        with pytest.raises(archive.InvalidAsset):
            archive.stage_copy(v, path, cid)
        assert path.is_file()
    assert (
        v.scalar("SELECT count(*) FROM quarantine") == 3 and v.scalar("SELECT count(*) FROM asset") == 0
    )
    scan = v.file("inbox/扫描.pdf")
    with fitz.open() as doc:
        for _i in range(5):
            doc.new_page().draw_rect((50, 50, 205, 150), fill=(0.3, 0.2, 0.1))
        doc.save(scan)
    _, sha, _ = add_doc(v, scan, "DEMO", "扫描", "student")
    ev = parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)))
    assert (
        ev["type"] == "scan"
        and ev["ocr_error"]
        and v.scalar("SELECT count(*) FROM job WHERE kind='ocr'") == 1
    )
    ids, c = fixture(v)
    assert c["verified_pdf"] == 2 and query.Library(v).items[ids["S2"]]["missing_parts"] == [2]


def test_A09_denominator_unknown_one_book_two_regions_empty_alert(v):
    for region in ("示例东", "示例西"):
        fake_catalog(v, [title_row(region=region)], name=region)
    fake_catalog(v, [], name="空表")
    lib = query.Library(v)
    c = lib.coverage()
    assert c["denominator"] == 1 and c["national_rate"] is None and c["confidence"] == "分母未确认"
    for region in ("示例东", "示例西"):
        assert lib.coverage(region=region)["denominator"] == 1
    assert len(next(iter(lib.items.values()))["evidence"]) == 2
    assert v.scalar("SELECT count(*) FROM review WHERE category='catalog' AND reason LIKE '%零行%'")


def test_school_parallel_paragraphs_keep_vertical_grade_and_flag_misalignment(tmp_path):
    path = tmp_path / "学校.html"
    path.write_text(
        """<meta charset="utf-8"><table><tr><td>首页</td><td>当前位置</td></tr></table>
        <table><tr><th>年级</th><th>书名</th><th>册次</th><th>版次</th></tr>
        <tr><td><p>三</p><p>年</p><p>级</p></td><td>甲<br>乙<br>丙</td>
        <td>上册<br>上册<br>全一册</td><td>示例甲社<br>示例乙社<br>示例丙社</td></tr>
        <tr><td>四年级<br>五年级</td><td>甲<br>乙</td>
        <td>上册<br>下册</td><td>示例甲社<br>示例乙社</td></tr>
        <tr><td>六年级</td><td>丁<br>戊</td><td>上册</td><td>示例丁社<br>示例戊社</td></tr></table>""",
        encoding="utf8",
    )
    rows = list(tables.school_rows(path))
    assert len(rows) == 6 and rows[-1].issue
    assert [r.data["grade"] for r in rows[:-1]] == ["三年级"] * 3 + ["四年级", "五年级"]
    assert rows[2].data["publisher"] == "示例丙社" and rows[2].data["volume"] == "全一册"
    assert len({r.locator for r in rows}) == len(rows)
    assert catalog.classify_row({"title_raw": "暑假生活指导"}, "table1", "school")[:2] == (
        "exercise",
        "supplement",
    )


def test_modules_keep_hyphenated_numbers_distinct():
    assert catalog.metadata({"title_raw": "高中数学 选修1-1"})["module"] == "选修1-1"
    assert catalog.metadata({"title_raw": "高中数学 选修1-2"})["module"] == "选修1-2"


def test_in_progress_report_refreshes_shelf_from_same_snapshot(v):
    import json

    from bs4 import BeautifulSoup

    def snapshot(path):
        page = BeautifulSoup(v.file(path).read_text("utf8"), "html.parser")
        return json.loads(page.select_one("#data").string)

    for extra, expected_files in ((False, 4), (True, 5)):
        fixture(v, extra)
        report(v, light=True)
        shelf = snapshot("shelf/index.html")
        current = snapshot("reports/latest/index.html")
        assert shelf["status"] == current["status"]
        assert shelf["items"] == current["items"]
        assert "reviews" not in shelf and "reviews" in current
        assert shelf["status"]["library"]["pdf"] == expected_files
        hashes = {f["hash"] for item in shelf["items"] for f in item["files"] if f.get("other_pdf")}
        assert len(hashes) == shelf["status"]["library"]["other_pdf"]


def test_A03_bulletins_keep_applied_version_publisher_and_count_separate(tmp_path):
    from deeparchive.bulletins import bulletin_rows

    path = tmp_path / "征订.html"
    path.write_text(
        """<table>
    <tr><th colspan="8">初中教辅目录</th></tr>
    <tr><th rowspan="2">征订号</th><th rowspan="2">年级</th><th rowspan="2">教辅名称</th>
    <th colspan="3">征订数</th><th rowspan="2">出版单位</th><th rowspan="2">版本</th></tr>
    <tr><th>学生用书</th><th>教师用书</th><th>合计</th></tr>
    <tr><td>00218</td><td>七年级</td><td>数学同步测评</td><td>3127</td><td>57</td>
    <td>3184</td><td>星星教育出版社</td><td>示例版</td></tr></table>""",
        encoding="utf8",
    )
    p = {"agency": "星城教育局", "title": "教辅目录"}
    rows = list(bulletin_rows(path, p))
    assert len(rows) == 1 and rows[0].cells[5] == "3184"
    row = rows[0].data
    assert row["kind"] == "exercise" and row["scope"] == "supplement" and row["counted"] == 0
    assert row["publisher"] == "星星教育出版社" and row["paired_version"] == "示例版"
    assert row["code"] == "00218" and "isbn" not in row and "total" not in row


def test_A03_bulletin_swapped_headers_require_consistent_column_evidence(tmp_path):
    from deeparchive.bulletins import bulletin_rows

    path = tmp_path / "使用目录.html"
    p = {"agency": "星城中学", "title": "使用目录"}
    header = "<tr><th>书名</th><th>版别</th><th>定价</th><th>年级</th></tr>"
    lines = "<tr><td>数学</td><td>8.90</td><td>星星教育</td><td>初一</td></tr>" * 3
    path.write_text("<table>" + header + lines + "</table>", encoding="utf8")
    result = list(bulletin_rows(path, p))
    assert len(result) == 3 and result[0].data["publisher"] == "星星教育"
    assert result[0].data["grade"] == "七年级" and result[0].cells[1] == "8.90"
    assert (
        result[0].data["price"] == "8.90"
        and result[0].data["column_check"] == "price_publisher_reversed"
    )
    mixed = lines.replace("<td>8.90</td><td>星星教育</td>", "<td>星星教育</td><td>8.90</td>", 1)
    path.write_text("<table>" + header + mixed + "</table>", encoding="utf8")
    result = list(bulletin_rows(path, p))
    assert not result[0].issue and result[1].issue and result[2].issue


def test_A03_docx_carries_only_documented_merged_fields(tmp_path):
    from docx import Document

    path = tmp_path / "合并表.docx"
    doc = Document()
    table = doc.add_table(rows=3, cols=4)
    for n, items in enumerate(
        [
            ["科目", "书名", "出版单位", "征订号"],
            ["数学", "数学甲", "星星教育出版社", "002"],
            ["", "数学乙", "", ""],
        ]
    ):
        for col, val in enumerate(items):
            table.cell(n, col).text = val
    for j in (0, 2, 3):
        table.cell(1, j).merge(table.cell(2, j))
    doc.save(path)
    rows = list(tables.parse_file(path))
    assert len(rows) == 2
    assert rows[-1].data["publisher"] == "星星教育出版社" and rows[-1].data["subject"] == "数学"
    assert rows[-1].data.get("code") is None and rows[-1].cells[3] is None
