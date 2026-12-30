"""合成目录和本机回执，测试不访问出版单位。"""

from zipfile import ZIP_STORED, ZipFile

import pytest
from test_discovery import TITLE, entry, event, make_trace

from deeparchive import (
    archive,
    audit,
    baseline,
    discovery,
    discovery_reports,
    engine,
    export,
    finding,
    jobs,
    query,
    readers,
    reports,
    school,
    shelf,
    sources,
    tariff,
)
from deeparchive.demo import TERM, fixture, pdf
from deeparchive.fetch import Response
from deeparchive.storage import MIB, ConfigurationError, atomic, digest, dump, now, parse, uid


def directory(v, file):
    page = "https://www.winshareyj.com/winshare-web-cscfront/dzjc/front/list"
    card = dict(
        title=TITLE,
        publisher="人民教育出版社",
        size=f"大小：{file.stat().st_size / MIB:.2f} M",
        stage="初中",
        system="初中",
        url="",
        platform_id="",
        anchors=1,
        subject="数学",
        download="下载",
    )
    page1 = event(
        1,
        [
            card,
            dict(card, subject="音乐", title="音乐七年级"),
            dict(card, download="预览", title="数学八年级"),
        ],
        url=page,
    )
    readers.merge_trace(v, make_trace(v, "wenxuan", [page1], mode="all"), TERM)
    return card


def delivery(v, file):
    jobs.start_run(v, TERM, dict(profile="discovery"))
    [unit] = school.plan(v, TERM, confirm=True)
    j = v.one("select * from job where id=?", (unit["job"],))
    jobs.claim(v, j)
    path = school.staged_path(v, unit)
    atomic(path, file.read_bytes())
    r = school.completed(unit, path)
    school.seal(v, unit, r)
    return unit, r


def finish(v):
    batch = jobs.Batches(v)
    engine.local_queue(v, TERM, engine.LOCAL, batch)
    batch.flush()
    jobs.close_run(v, TERM, {})
    assert not v.all("select error from job where state='failed'")
    audit.audit(v)
    finding.run(v, TERM)


def test_visible_button_school_only_with_sealed_receipt_and_no_cross_platform_claim(v, tmp_path):
    fixture(v)
    reports.report(v)
    base = baseline.freeze(v, TERM)
    file = pdf(v.file("cache/book.pdf"), TITLE, pages=13)
    directory(v, file)
    readers.merge_trace(v, make_trace(v, "pep", [event(1, [entry(TITLE, 1)])]), TERM)
    before = v.db.total_changes
    [candidate] = school.plan(v, TERM)
    assert "cid" not in candidate and v.db.total_changes == before
    with pytest.raises(ConfigurationError):
        school.copy(v, TERM)
    unit, r = delivery(v, file)
    assert not school.approved_delivery("https://forged.invalid/bad.pdf", {"delivery": []})
    with pytest.raises(ConfigurationError):
        school.submit(v, unit, Response("saved", "https://invalid.example/secret.pdf?signature=test"))
    reread = school.resume(v, unit)
    assert reread.sha == r.sha and reread.attempts == 0
    assert school.submit(v, unit, reread) == "saved"
    assert not school.receipt_path(v, unit).exists()
    assert not school.needed(v, unit)
    assert len(school.plan(v, TERM, confirm=True)) == 1
    assert v.scalar("select count(*) from job where source_id='WX-SC' and kind='download'") == 1
    finish(v)
    lib = query.Library(v)
    assert set(baseline.scope(lib, TERM)) == set(base["items"])
    assert v.scalar("select pdf_available from reader_card where id=?", (unit["ref"],)) == 1
    assert not v.scalar("select pdf_available from reader_card where source_id='PEP-READ'")
    assert not v.scalar("select count(*) from asset_link where hash=? and match='confirmed'", (r.sha,))
    item = next(item for item in lib.items.values() if any(f["hash"] == r.sha for f in item["files"]))
    assert shelf.compact_item(item)["use_scope"] == school.USE
    assert export.brief(item)["use_scope"] == school.USE
    dest = tmp_path / "local-books"
    export.with_files(v, dest, {}, ids=[item["id"]])
    assert school.USE in (dest / "原件使用范围.txt").read_text(encoding="utf8")
    data = discovery_reports.collect(v, lib, base)
    [row] = data["tables"]["school-focus"]
    assert row["whole"] and row["sha256"] == r.sha
    assert row["use_scope"] == school.USE
    reports.report(v)
    html = v.file("reports/latest/discovery.html").read_text(encoding="utf8")
    assert school.USE in html and "signature=test" not in html
    assert "signature=test" not in dump(v.all("select * from discovery_attempt"))


def test_button_zip_makes_ordered_chapters_not_a_whole(v):
    one = pdf(v.file("cache/one.pdf"), "单元甲")
    two = pdf(v.file("cache/two.pdf"), "单元乙")
    file = v.file("cache/book.zip")
    with ZipFile(file, "w", ZIP_STORED) as z:
        z.write(one, "上学期/Module 1.pdf")
        z.write(two, "上学期/Module 2.pdf")
        z.writestr("说明.txt", b"demo")
    directory(v, file)
    unit, r = delivery(v, file)
    assert school.submit(v, unit, r) == "saved"
    assert not school.needed(v, unit)
    finish(v)
    assert v.scalar("select count(*) from acquisition where role='chapter' and parent=?", (r.sha,)) == 2
    assert not v.scalar("select pdf_available from reader_card where id=?", (unit["ref"],))
    assert (
        v.scalar("select state from reader_search where card_id=?", (unit["ref"],)) == "chapter_bundle"
    )
    items = query.Library(v).items.values()
    [item] = [i for i in items if i["sections"]]
    assert item["sections"] == [dict(total=2, saved=2, missing=[])]
    assert not item["verified_pdf"] and not item["original_pdf"]
    assert all(f["use_scope"] == school.USE for f in item["files"])
    assert [f["part"] for f in sorted(item["files"], key=lambda x: x["part"])] == [1, 2]
    assert not v.all("PRAGMA foreign_key_check")


def test_misdelivered_or_unsealed_bytes_cannot_spill_to_next_button(v):
    file = pdf(v.file("cache/book.pdf"), TITLE, pages=15)
    directory(v, file)
    u, r = delivery(v, file)
    assert not school.size_fits(u, u["expected"] + 30000)
    wrong = school.receipt_path(v, u)
    receipt = parse(wrong.read_text("utf8"))
    receipt["card"] = "a different card"
    atomic(wrong, dump(receipt))
    assert school.resume(v, u) is None
    assert v.scalar("select hash from quarantine") == r.sha
    assert not v.scalar("select 1 from asset")
    assert not school.staged_path(v, u).exists()
    v.update("job", u["job"], state="restricted", next_check=now(days=2))
    assert school.last_restriction(v)
    with pytest.raises(ConfigurationError, match="访问限制"):
        school.copy(v, TERM, confirm=True)


def test_publication_link_rows_include_plain_urls_keep_scope_and_merged_publisher(v):
    p = sources.policy_for(v, "EOL-20")
    host = "https://www.gjs.cn/UploadFiles/xkzy/2020/2/"
    page = f"""<title>{p["title"]}</title>
    教育部教材局公布免费电子版教材，供学校下载使用
    <table><tr><th>学科</th><th>学段</th><th>年级</th><th>版本</th><th>网址</th></tr>
    <tr><td rowspan=3>物理</td><td rowspan=3>高中</td><td>必修1</td><td rowspan=3>演示出版社</td><td>{host}one.pdf</td></tr>
    <tr><td>必修2 前言</td><td><a href="{host}two.pdf">{host}two.pdf</a></td></tr>
    <tr><td>必修2 第一章</td><td><a href="https://malformed.invalid/a">{host}three.pdf</a></td></tr>
    <tr><td>数学</td><td>初中</td><td>七年级</td><td>演示出版社</td><td>https://other.invalid/c.pdf</td></tr>
    <tr><td>数学</td><td>初中</td><td>七年级</td><td>演示出版社</td><td>{host}a.pdf?token=bad</td></tr></table>"""
    info = sources.extract(p, p["url"], page.encode())
    assert len(info["press_rows"]) == 5 and "token=bad" not in dump(info)
    assert [a["role"] for a in info["links"]] == ["full", "chapter"]
    assert info["links"][1]["detail"]["book_publisher"] == "演示出版社"
    with pytest.raises(ValueError, match="通告"):
        sources.extract(p, p["url"], page.replace("免费电子版教材", "样书").encode())


def test_tariff_readback_requires_original_hash_location_and_six_fields(v):
    p = sources.policy_for(v, "JX-DN-PRICE")
    file = pdf(v.file("staging/original.pdf"), "演示价格文件")
    sha = digest(file)
    cid = sources.candidate(v, p["id"], p["url"], "合成表", "catalog", "price_catalog", TERM)
    archive.store(v, cid, Response("saved", p["url"], file, sha, file.stat().st_size))
    snap = v.scalar("select snapshot_id from acquisition where hash=?", (sha,))
    t = v.add(
        "tariff",
        id=uid(),
        snapshot_id=snap,
        region="甲省",
        term=TERM,
        sheet="测试",
        page=1,
        serial="",
        locator="p1/r1",
        title="=年级",
        publisher="测试",
        grade="",
        volume="三上",
        price="",
        cells="[]",
        state="待核",
    )
    v.db.commit()
    data = dict(
        serial="", title="合成数学三年级", publisher="测试", grade="三", volume="三上", price="7.00"
    )
    rec = dict(
        type="readback",
        tariff_id=t,
        hash=sha,
        locator="p1/r1",
        page=1,
        basis="已查看模拟表第1页",
        details=data,
    )
    path = v.file("cache/test.json")

    def apply(item):
        atomic(path, dump(dict(reviews=[item], term=TERM, reviewer="测试复核")))
        return discovery.manual(v, path, TERM)

    for bad in [
        dict(hash="0" * 64),
        dict(locator="p2/r9"),
        dict(page=2),
        dict(details={}),
        dict(details=data | dict(price="?")),
    ]:
        with pytest.raises(ConfigurationError):
            apply(rec | bad)
    assert apply(rec) == apply(rec) == dict(accepted=1, conflicts=0)
    assert apply(rec | dict(details=data | dict(price="8.00"))) == dict(accepted=0, conflicts=1)
    row = v.one("select t.*,m.fields readback from tariff t join tariff_readback m on m.tariff_id=t.id")
    assert row["title"] == "=年级" and not row["price"]
    checked = tariff.applied_row(row)
    assert checked["price"] == "7.00" and checked["state"] == "待核序号"
    assert not v.scalar("select count(*) from target")


def test_rar_school_delivery_retains_scope_and_orders_numeric_units(v, monkeypatch):
    from deeparchive import sections

    policy = sources.policy_for(v, school.SITE)
    prefix = "https://csc-upload.oss-cn-shanghai.aliyuncs.com/resource/sourceFile/"
    assert school.approved_delivery(prefix + "book.RAR", policy)
    assert not school.approved_delivery(prefix + "book.exe", policy)
    assert not school.approved_delivery(prefix.replace("/resource/", "/other/") + "book.rar", policy)
    file = v.file("cache/test.rar")
    atomic(file, b"Rar!\x1a\x07\x01\x00" + b"x" * 20480)
    directory(v, file)
    u, r = delivery(v, file)
    assert school.submit(v, u, r) == "saved"
    assert not school.needed(v, u)

    def isolated(v, path, directory):
        assert path.suffix == ".rar"
        rows = []
        for i, n in enumerate((10, 2, 1)):
            tmp = pdf(directory / f"{i:04d}.part", f"Unit {n}")
            rows.append(dict(index=i, name=f"Module {n}.pdf", state="pdf", bytes=tmp.stat().st_size))
        return rows + [dict(index=3, name="readme.txt", state="retained", bytes=26)]

    monkeypatch.setattr(archive, "_read_packed", isolated)
    finish(v)
    [item] = [t for t in query.Library(v).items.values() if t["sections"]]
    assert not item["verified_pdf"]
    assert all(x["use_scope"] == school.USE for x in item["files"])
    assert [x["part"] for x in shelf.compact_item(item)["files"]] == [3, 2, 1]
    rows = list(discovery_reports.school_records(v, TERM, []))
    assert rows[0]["bundle_sha256"] == r.sha
    assert [x["part"] for x in rows[0]["units"]] == [3, 2, 1]
    assert [
        x["part"]
        for x in sections.reading_order(
            [
                {"parent": "x", "part": 1, "title": "数学（第10-12章）"},
                {"parent": "x", "part": 2, "title": "数学（第2章）"},
            ]
        )
    ] == [2, 1]
    assert not v.scalar("select pdf_available from reader_card where id=?", (u["ref"],))


def test_button_wrong_grade_disqualifies_only_this_acquisition(v):
    file = pdf(v.file("cache/book.pdf"), "数学八年级下册", pages=18)
    directory(v, file)
    u, r = delivery(v, file)
    with pytest.raises(ConfigurationError):
        school.submit(v, u, Response("saved", u["page"]))
    assert school.submit(v, u, r) == "saved"
    finish(v)
    assert v.scalar("select pdf_available from reader_card where id=?", (u["ref"],))
    for _ in range(2):
        school.mismatch(v, u["cid"], r.sha, "书内为另一年级", "校内复核")
    assert not school.needed(v, u)
    finding.run(v, TERM)
    assert not v.scalar("select pdf_available from reader_card where id=?", (u["ref"],))
    assert v.scalar("select state from reader_search where card_id=?", (u["ref"],)) == "wrong_delivery"
    [row] = list(
        discovery_reports.school_records(v, TERM, [dict(sha256=r.sha, readable=True, whole=True)])
    )
    assert row["result"] == "交付错册" and not row["whole"]
    assert v.scalar("select role from acquisition where candidate_id=?", (u["cid"],)) == "excluded"
    assert digest(v.file(v.scalar("select path from asset where hash=?", (r.sha,)))) == r.sha


def test_only_announced_price_images_are_admitted(v):
    from PIL import Image

    from deeparchive.archive import InvalidAsset

    source = "MAP-ZJ-26"
    for k, marked in enumerate([True, False]):
        file = v.file(f"staging/{k}.png")
        Image.new("RGB", (21, 19), "white").save(file)
        cid = sources.candidate(
            v,
            source,
            f"https://example.test/{k}.png",
            "表格",
            "catalog",
            "price_catalog",
            TERM,
            detail=dict(price_image=marked),
        )
        sha = digest(file)
        answer = Response("saved", f"https://example.test/{k}.png", file, sha, file.stat().st_size)
        if marked:
            assert archive.store(v, cid, answer) == "saved"
            assert v.scalar("select format from asset where hash=?", (sha,)) == "png"
        else:
            with pytest.raises(InvalidAsset, match="核价公告"):
                archive.store(v, cid, answer)
    invalid = v.file("cache/bad.png")
    atomic(invalid, b"\x89PNG\r\n\x1a\ntruncated")
    with pytest.raises(InvalidAsset):
        archive.inspect_file(invalid, "png")


def test_five_four_stage_keeps_original_grade_spelling_and_does_not_infer_cross_stage(v):
    p = sources.policy_for(v, "EOL-20")
    groups = ["1-5年级", "6-9年级", "3-5年年级", "6-7年级", "8-9年级", "6-8年级"] * 3 + ["5-6年级"]
    page = f"<title>{p['title']}</title>教育部教材局公布免费电子版教材，供学校下载使用<table><tr><th>学科</th><th>学段</th><th>年级</th><th>版本</th><th>网址</th></tr>"
    for i, g in enumerate(groups):
        page += f"<tr><td>测试</td><td>五四学制</td><td>{g}</td><td>测试出版社</td><td>https://other.invalid/{i}</td></tr>"
    info = sources.extract(p, p["url"], (page + "</table>").encode())
    rows = info["press_rows"]
    assert len(rows) == 19 and [x["grade"] for x in rows] == groups
    assert [x["stage"] for x in rows] == ["小学", "初中", "小学", "初中", "初中", "初中"] * 3 + [""]
    assert all(x["stage_raw"] == "五四学制" and x["system"] == "五四" for x in rows)
    assert "待核" in rows[-1]["result"]
