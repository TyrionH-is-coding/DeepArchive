"""地区证据、异文及公开文件入口的离线回归。"""

import hashlib

import pytest

from deeparchive import (
    adoption,
    adoption_catalog,
    collation,
    jobs,
    open_directory,
    shanghai_index,
    sources,
    verify,
)
from deeparchive import community_index as ci
from deeparchive import priority_match as pm
from deeparchive.demo import TERM
from deeparchive.fetch import Response
from deeparchive.storage import ConfigurationError, atomic, digest, dump, parse
from deeparchive.tables import Row

COMMIT = "1" * 40
HOUSE = "演示出版社"


def cells(*lines):
    return [Row(line.split("|"), 1, "table", i) for i, line in enumerate(lines, 1)]


def test_separate_school_material():
    group = cells(
        "秋季普通高中教材使用目录||",
        "序号|书名|版别",
        "11|普通高中教科书数学a版选择性必修第一册|人民教育",
        "12|普通高中地理图册必修第二册|山东教育",
        "13|普通高中地理必修第一册习题集|山东教育",
        "秋季普通高中教辅使用目录||",
        "14|普通高中语文必修上册|人民教育",
    )
    [item] = adoption.high_rows(group, "school_high")
    assert item["publisher"] == "人民教育出版社"
    assert item["locator"] == "table/p1/r3"
    assert parse(item["detail"])["unit"].endswith("选择性必修第一册")
    assert not list(adoption.high_rows(group[1:], "school_high"))
    group = cells(
        "学段|年级|书名|出版社", "高中|高一|(统编)普通高中历史必修中外历史纲要(上)|人民教育出版社"
    )
    [item] = adoption.high_rows(group, "school_high")
    assert item["subject"] == "历史" and item["layer"] == "school"
    group = cells("高一高中教科书目录||", "版别|书名", "外研社|普通高中英语必修第三册")
    assert list(adoption.high_rows(group, "school_high"))[0]["publisher"] == "外语教学与研究出版社"
    group = cells("2000年春某校教学用书公示目录||", "普通高中教科书物理必修第一册|北京师大|8")
    assert not list(adoption.high_rows(group, "school_high"))
    assert len(list(adoption.high_rows(group, "school_spring"))) == 1


def test_school_units_and_continuation(v):
    path = v.file("cache/学校.html")

    def tab(*rows):
        return (
            "<table>"
            + "".join(
                "<tr>" + "".join("<td>" + c + "</td>" for c in r.split("|")) + "</tr>" for r in rows
            )
            + "</table>"
        )

    head = "学段|学科|年级|出版社"
    atomic(path, "<meta charset='utf-8'>" + tab(head, "初中|生物（上册）|六年级|上海教育出版社"))
    [r] = adoption.parse_list(path, "school_subject")
    d = parse(r["detail"])
    assert d["unit"] == "上册" and r["subject"] == "生物学" and d["system"] == "五四"
    base = ("初中", "生物学", "上海教育出版社", "五四", 6)
    mapping = {base: [dict(r, unit=d["unit"], source="校级", author="")]}
    assert pm.related(mapping, base + ("上册", ""))
    assert not pm.related(mapping, base + ("下册", ""))
    atomic(
        path,
        "<meta charset='utf-8'>"
        + tab(head, "小学|数学|三年级|青岛出版社")
        + tab("小学|语文|四年级|人民教育")
        + tab("教辅|版本|学段|出版者")
        + tab("小学|英语|四年级|外研社"),
    )
    assert [x["subject"] for x in adoption.parse_list(path, "school_primary")] == ["数学", "语文"]


def test_catalog_layers_and_publishers():
    rows = cells(
        "年级|书名|版别",
        "六年级|义务教育教科书四年制初中中国历史(第一册)统编|人民教育",
        "六年级|义务教育教科书四年制初中地理(七年级上)|山东教育",
        "七年级|义务教育教科书四年制初中生物(初二上)|山东科学",
        "七年级|义务教育教科书四年制初中地理图册(七年级上)|中国地图",
    )
    a, b = adoption_catalog.four_rows(rows)
    assert parse(a["detail"])["unit"] == "第一册" and parse(b["detail"])["unit"] == "上册"
    assert b["layer"] == "province_list"
    assert not list(adoption_catalog.four_rows(rows[1:]))
    rows = cells(
        "学科|主编|编写、出版单位|书名|册次|使用年级",
        "地理|某甲|大学、中国地图出版社、中华地图学社中国地图出版社、中华地图学社|普通高中教科书·地理|必修第一册|高一至高三",
        "地理图册|某乙|甲出版社|普通高中教科书·地理图册|必修第一册|高一年级",
    )
    [item] = adoption_catalog.high_rows(rows)
    assert item["publisher"] == "中国地图出版社、中华地图学社"
    assert parse(item["detail"])["author"] == "某甲"
    assert item["layer"] == "high_catalog"
    row = dict(stage="高中", subject="地理", publisher="中华地图学社", label="中图版")
    assert pm.publication(row)["publisher"] == "中国地图出版社"
    assert pm.publication(dict(row, label="中图中华地图版"))["publisher"] == item["publisher"]
    assert not pm.publication(dict(row, stage="初中"))


def test_scoped_jobs_and_false_page_references(v):
    v.setmeta("term", TERM)
    older = "2001-autumn"
    v.enqueue("ocr", older, "unrelated")
    run = jobs.start_run(v, older, dict(profile="priority"), scoped=True)
    assert jobs.close_run(v, older, {}, selected=["isolated"]) == 0
    assert v.meta("term") == TERM
    stats = parse(v.scalar("select stats from run where id=?", (run,)))
    assert stats["term_backlog"] == 1 and stats["remaining"] == 0
    numbers = [141, 155, 160, 173]
    lines = "141\n155\n160\n173\n"
    values = "测量值为 141, 155, 160, 173。"
    assert verify.example_values(lines + values, numbers)
    assert not verify.example_values(lines, numbers)
    assert not verify.example_values("目录\n" + lines + values, numbers)
    assert not verify.example_values(lines + "活动……155\n" + values, numbers)


def test_directory_exact_paths_and_supplied_hash(v):
    p = sources.policy_for(v, "CC-SHM")
    name = "普通高中教科书·数学选择性必修 第一册.pdf"
    head = "<meta charset='utf-8'><h1>目录: /textbook/HighSchool/数学/沪教版/</h1>"
    body = (
        head
        + "".join(
            '<a href="' + u + '">截短文件名</a>'
            for u in (
                name,
                name,
                "https://outside.example/" + name,
                "../" + name,
                name + "?unsafe=1",
                name + ".exe",
            )
        )
    ).encode()
    [item] = open_directory.entries(body, p).values()
    assert item["filename"] == name
    for invalid in ("<h1>用户登录</h1>", head, head + '<a href="https://example.org/book.pdf">下载</a>'):
        with pytest.raises(ConfigurationError):
            open_directory.entries(invalid.encode(), p)
    path = v.file("cache/unit.part")
    atomic(path, body)
    meta = dict(url=item["url"], hash=digest(path), size=len(body), expected=len(body) + 1)
    atomic(path.with_suffix(".resume"), dump(meta))
    with pytest.raises(ConfigurationError):
        open_directory.checked(v, path, item["url"])


def fake_isbn(code):
    digits = "97875720" + str(code).zfill(4)
    return digits + str(-sum(int(d) * (1, 3)[i % 2] for i, d in enumerate(digits)) % 10)


def test_shanghai_all_parts_only_newest_student_version():
    def record(n, year, subject="数学"):
        return dict(
            uuid=f"{n:032x}",
            subject_str=subject,
            title=f"义务教育教科书（五·四学制）{subject}六年级下册",
            use_year=str(year),
            update_time=f"{year}-08-10 10:10:10",
            use_type="XSYS",
            status="1",
            isbn=fake_isbn(n),
            file_path="https://other.example/ignored.jpg",
        )

    def raw(records):
        return dump(records).encode()

    chosen = record(2, 2025)
    records = [record(1, 2024), chosen, record(3, 2025, "音乐"), dict(record(4, 2026), use_type="JSYS")]
    filename = "books/00/" + chosen["uuid"] + ".pdf"
    parts = [dict(path=filename + "." + str(n), sha=f"{n:040x}", size=1600) for n in (1, 2)]
    files = {t["path"]: t for t in parts}
    [unit] = shanghai_index.bookcase(COMMIT, files, raw(records))
    assert unit["detail"]["parts"] == parts
    assert unit["detail"]["stage"] == "初中" and unit["detail"]["system"] == "五四"
    assert unit["url"].endswith(filename + ".1") and "other.example" not in dump(unit)
    with pytest.raises(ci.CatalogError):
        shanghai_index.bookcase(COMMIT, {parts[0]["path"]: parts[0]}, raw(records))
    for case in ([], records + records, [{}], [dict(chosen, uuid="../../x")], [records[2]]):
        with pytest.raises(ci.CatalogError):
            shanghai_index.bookcase(COMMIT, files, raw(case))
    assert unit == shanghai_index.bookcase(COMMIT, files, raw(records))[0]


def test_large_file_metadata_and_label():
    path = "数学/人教B版/普通高中教科书·数学选择性必修第一册.pdf"
    content = b"X" * 4096
    sha = hashlib.sha256(content).hexdigest()
    pointer = (
        f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha}\nsize {len(content)}\n".encode()
    )
    h = ci.git_hasher(len(pointer))
    h.update(pointer)
    f = {path: dict(path=path, sha=h.hexdigest(), size=len(pointer))}
    [row] = ci.senior(COMMIT, f, lambda path: pointer)
    assert row["detail"]["expected_hash"] == sha
    assert row["detail"]["series_label"] == "人教B版"
    assert row["detail"]["expected_bytes"] == len(content)
    with pytest.raises(ci.CatalogError):
        ci.senior(COMMIT, f, lambda path: pointer + b"wrong")


def variants():
    change = dict(
        type="修改",
        old="早期表述",
        new="后来表述",
        context="合成语境前文⟦⟧合成语境后文",
        old_pages=[2],
        new_pages=[3],
    )
    book = dict(name="必修第一册", groups=1, items=[dict(group=1, changes=[change])])
    return dump(dict(subjects=[dict(subject="数学·人教A版", books=[book])])).encode()


def test_variants_do_not_claim_uncertain_text_is_newer():
    entry = next(iter(collation.comparison_catalog(variants()).values()))
    old = "合成语境前文早期表述合成语境后文"
    new = old.replace("早期", "后来")
    assert collation.compare([old], entry)["state"] == "earlier"
    assert collation.compare([new], entry)["state"] == "later"
    assert collation.compare([old, new], entry)["state"] == "unknown"
    assert collation.compare([old, old], entry)["state"] == "unknown"
    assert collation.compare(["早期表述"], entry)["state"] == "unknown"
    with pytest.raises(ci.CatalogError):
        collation.comparison_catalog(b'{"subjects":[]}')


def test_recheck_collation_snapshot(v):
    data = variants()
    sha = hashlib.sha256(data).hexdigest()
    p = sources.policy_for(v, "GH-COLLATE")
    url = p["allow"][-1] + COMMIT + "/json/all.json"
    path = v.file("snapshots/community/" + sha + ".data")
    atomic(path, data)
    ref = "https://" + url
    snap, _ = sources.snapshot(
        v, p, ref, Response("saved", ref, path, sha, len(data)), info={"commit": COMMIT}
    )
    v.setmeta("priority.collation", snap)
    assert len(collation.catalog(v)) == 1
    atomic(path, data + b" ")
    with pytest.raises(ConfigurationError):
        collation.catalog(v)
