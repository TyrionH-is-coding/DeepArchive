"""合成目录推断、文件访问边界及版本差异。"""

import httpx
import openpyxl
from conftest import site, title_row
from docx import Document

from deeparchive import catalog, jobs, sources, tables
from deeparchive.demo import TERM, add_doc, fake_catalog, pdf
from deeparchive.resolve import NEAR_BASIS, _module, edition_mismatch, reconcile_near
from deeparchive.review import link
from deeparchive.selection import periods, selection_rows
from deeparchive.storage import dump, key


def test_rollover_sparse_workbook_keeps_physical_row_and_named_term(tmp_path):
    p = tmp_path / "选用.xlsx"
    w = openpyxl.Workbook()
    s = w.active
    s.append(["星海区2024学年秋季学期教材选用清单"])
    s.append(["教材名称", "年级", "学段", "出版社"])
    s.append(["义务教育教科书·数学（一年级上册）", "一年级", "小学", "示例出版社"])
    s.cell(10, 1).value = "语文（八/一）"
    s.cell(10, 2).value = "八年级"
    s.cell(10, 3).value = "初中"
    s.cell(10, 4).value = "星海出版社"
    s.cell(1048576, 1).number_format = "0.00"
    w.save(p)
    assert [r.number for r in tables.xlsx_rows(p)] == list(range(1, 11))
    selected = list(selection_rows(p, {"agency": "示例区"}, "2024-autumn"))
    assert [r.number for r in selected] == [3, 10]
    assert selected[1].data["volume"] == "上册"
    assert periods("2024学年秋季学期选用目录") == {"2024-autumn"}
    assert all(r.issue and not r.data for r in selection_rows(p, {"agency": "示例区"}, "2026-autumn"))


def test_adoption_preserves_notes_does_not_forward_fill_missing_grade(tmp_path):
    p = tmp_path / "预订.docx"
    d = Document()
    d.add_paragraph("2030年秋季初中教学用书征订推荐目录")
    table = d.add_table(rows=4, cols=6)
    for row, values in zip(
        table.rows,
        [
            ["适用年级", "课程类型", "版别", "教材名", "配套信息", "备注"],
            ["六年级", "国家课程教材", "星海社", "语文（六年级上册）", "音频材料", "学校选一种"],
            ["", "", "星海社", "语文练习部分（六/一）（待审）", "", ""],
            ["", "", "甲社\n乙社", "民族文化读本（供初中使用）", "", ""],
        ],
        strict=True,
    ):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    table.cell(1, 0).merge(table.cell(2, 0))
    d.save(p)
    rows = list(selection_rows(p, {"agency": "星区"}, "2030-autumn"))
    assert len(rows) == 3
    a, b, c = [r.data for r in rows]
    assert a["counted"] == 0 and a["stage"] == "初中" and a["medium"] == "音频材料"
    assert b["grade"] == "六年级" and b["kind"] == "exercise" and b["approval"] == "待审"
    assert "grade" not in c and c["publisher"] == "甲社、乙社"
    assert catalog.classify_row(b, rows[1].section, "city")[2].startswith("待审")


def test_module_numbers_old_series_and_manual_review(v):
    assert _module("必修第一册") == _module("必修1")
    assert _module("必修第一册") != _module("选择性必修1")
    assert _module("选修1-1") != _module("选修1-2")
    assert edition_mismatch(
        {"title": "地理", "volume": "选修3", "module": None},
        {"title": "地理选修3", "detail": dump({"group": "示例旧版"})},
    )
    tid = fake_catalog(v, [title_row(title="高中地理必修第一册", volume="必修1")])["S1"]
    cid, sha, _ = add_doc(
        v, pdf(v.file("inbox/示例.pdf"), "地理选择性必修1"), "B", "地理选择性必修1", "student"
    )
    link(v, cid, sha, tid, basis=NEAR_BASIS)
    reconcile_near(v)
    assert (
        v.scalar("SELECT match FROM asset_link WHERE candidate_id=? AND target_id=?", (cid, tid))
        == "rejected"
    )
    link(v, cid, sha, tid, basis=NEAR_BASIS, manual=True)
    reconcile_near(v)
    assert (
        v.scalar("SELECT match FROM asset_link WHERE candidate_id=? AND target_id=?", (cid, tid))
        == "candidate"
    )


def test_metadata_only_avoids_protected_download_and_preserves_landing(v):
    p = site(
        v, adapter="college_books", level="school", access="metadata_only", access_note="示例验证页"
    )
    jobs.start_run(v, TERM, {})
    jobs_seen = []

    def respond(r):
        jobs_seen.append(str(r.url))
        return httpx.Response(
            200,
            text='<title>初中教材</title><a href="/download.jsp?id=1">七年级上册数学电子课本.pdf</a>',
        )

    v.enqueue("page", TERM, key(p["url"]), {"url": p["url"]}, source=p["id"])
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        jobs.drain(v, TERM, client=client)
    assert jobs_seen == [p["url"]]
    assert v.scalar("SELECT error FROM candidate WHERE state='restricted'") == "示例验证页"
    assert not v.scalar("SELECT count(*) FROM job WHERE kind='download'")


def test_real_pdf_is_required_even_for_successful_response(v):
    p = site(v)
    jobs.start_run(v, TERM, {})
    cid = sources.offer(v, p, "https://books.example/math.pdf", "示例数学", TERM, kind="student")

    def respond(r):
        return httpx.Response(200, text="<html>请输入验证码下载附件</html>")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        jobs.drain(v, TERM, client=client)
    assert v.scalar("SELECT state FROM candidate WHERE id=?", (cid,)) == "restricted"
    assert "验证码" in v.scalar("SELECT reason FROM quarantine WHERE candidate_id=?", (cid,))
    assert not v.scalar("SELECT count(*) FROM asset")


def test_one_physical_attachment_two_entrances_count_once(v):
    fake_catalog(v, [title_row()], name="公告甲")
    fake_catalog(v, [title_row()], name="公告乙")
    v.sql("UPDATE catalog SET scope='同一张表'")
    data = list(catalog.catalog_ledger(v, TERM))
    assert len(data) == 1 and data[0]["observed"] == 1 and len(data[0]["provenance"]) == 2
