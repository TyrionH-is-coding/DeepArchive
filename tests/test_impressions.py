"""印次与撤版使用独立的两套证据，任何单独字段均不能决定删除。"""

from copy import deepcopy

import pymupdf as fitz
import pytest

from deeparchive import collation, impressions, retire


def specimen():
    isbn = "9780306406157"
    proof = dict(
        edition="2017",
        publisher="示例出版社",
        identity=True,
        cover=True,
        closing=True,
        complete=True,
        pages=30,
        author="甲、乙",
        ordered=True,
        isbn=isbn,
        comparison="核过版权页",
        print_confirmed=True,
        printing="2020年7月第1版，2021年8月第2次印刷",
        print_region="全国",
        scope_basis="同书系",
    )
    h, s = "a" * 64, "b" * 64
    refs = [dict(id=i, hash=i * 64, layer="high_catalog", author="甲乙") for i in ("a", "b")]
    a = dict(
        sha=h,
        base=["地理", "示例出版社", "必修1", ""],
        national=refs,
        regions=[],
        proof=proof,
        card="slot",
        pages=30,
        publisher="示例出版社",
        isbn=[isbn],
    )
    b = deepcopy(a)
    b["proof"].update(print_predecessors=[h], printing="2020年7月第1版、2026年6月第10次印刷")
    proof["print_pair"] = dict(
        before=h,
        after=s,
        basis="原件",
        catalog_ids=["a", "b"],
        locations=[],
        alignment=dict(before=30, after=30, pages=26, digest="c" * 64),
    )
    return dict(hash=h, tier="P2", detail=a), dict(hash=s, tier="P0", detail=b)


def test_stamp_independent_of_dates_and_missing_imprint():
    a, b = specimen()
    p, q = a["detail"]["proof"], b["detail"]["proof"]
    assert impressions.stamp(q) == (202606, 202007, 1, 10)
    assert impressions.stamp(dict(q, print_confirmed=False)) is None
    assert impressions.stamp(dict(q, printing="2020年7月第1版")) is None
    assert impressions.stamp(dict(q, printing="2020年7月第1版，2019年08月第2次印刷")) is None
    assert impressions.verified_pair(a, b)
    assert not impressions.supersedes(b["detail"], a["detail"])
    p["printing"] = "2020年7月第1版，2025年6月第11次印刷"
    assert not impressions.verified_pair(a, b)


@pytest.mark.parametrize(
    "field,value",
    [
        ("isbn", "9781861972712"),
        ("print_region", "甲省"),
        ("scope_basis", ""),
        ("identity", False),
        ("ordered", False),
        ("author", "乙"),
        ("print_predecessors", ["c" * 64]),
        ("edition", "historical"),
        ("cover", False),
        ("missing", True),
        ("conflict", True),
        ("complete", False),
        ("pages", 29),
    ],
)
def test_never_infer_interchangeability(field, value):
    a, b = specimen()
    b["detail"]["proof"][field] = value
    assert not impressions.verified_pair(a, b)


@pytest.mark.parametrize(
    "tamper",
    [
        {"after": 31},
        {"before": 31},
        {"pages": 20},
        {"pages": True},
        {"pages": 32},
        {"digest": "x"},
        {"method": "filedate"},
    ],
)
def test_alignment_needs_distinct_ordered_evidence(tamper):
    a, b = specimen()
    a["detail"]["proof"]["print_pair"]["alignment"].update(tamper)
    assert not impressions.verified_pair(a, b)


def test_scopes_refs_and_two_way_link():
    a, b = specimen()
    x = a["detail"]
    x["card"] = "other"
    assert not impressions.verified_pair(a, b)
    x["card"] = "slot"
    x["regions"] = [dict(region="另一个城市")]
    assert not impressions.verified_pair(a, b)
    x["regions"] = []
    assert not impressions.verified_pair(a, dict(b, hash="d" * 64))
    b["detail"]["national"][1]["hash"] = x["national"][0]["hash"]
    assert not impressions.verified_pair(a, b)


def test_pictured_page_alignment_excludes_ends_and_repeats(tmp_path):
    files = [tmp_path / (n + ".pdf") for n in ("before", "after")]
    for f in files:
        with fitz.open() as doc:
            for i in range(1, 18):
                p = doc.new_page(width=320, height=400)
                n = 6 if i == 7 else i
                if i != 9:
                    x, y = 36 + (n % 4) * 58, 32 + (n // 4) * 80
                    p.draw_rect((x, y, x + 47, y + 65), fill=(0, 0, 0))
            doc.save(f)
    result = collation.pictured_pages(*files)
    assert result["before"] == result["after"] == 17
    assert result["pages"] == 8
    assert result == collation.pictured_pages(*files)


def test_all_visual_rows_bound_to_snapshot_group_hash_and_book():
    import json

    class MockArchive:
        def scalar(self, *args):
            return json.dumps(
                dict(state="unknown", earlier=0, later=0, total=2, label="合成", observations=[])
            )

        def meta(self, k):
            return "ref"

    h = "a" * 64
    entry = dict(label="合成", groups=[(4, {"new_pages": [8]}), (7, {"new_pages": [12]})])
    mark = dict(
        state="unknown", snapshot="ref", label="合成", commit="c" * 40, earlier=0, later=0, total=2
    )
    p = specimen()[1]["detail"]["proof"]
    rows = [
        dict(side=side, group=group, page=page, change=i, compared=["b" * 64], basis="原件")
        for i, (side, group, page) in enumerate([("later", 4, 8), ("same", 7, 12)], 1)
    ]
    p["visible_review"] = dict(reference=mark["commit"], snapshot="ref", book_hash=h, rows=rows)

    def valid():
        return collation.full_review(MockArchive(), h, mark, p, entry, "2026-autumn")

    assert valid() == rows
    for key, bad in (
        ("change", 2),
        ("group", 7),
        ("page", 12),
        ("side", "earlier"),
        ("side", "same"),
        ("compared", [h]),
    ):
        original = rows[0][key]
        rows[0][key] = bad
        assert not valid()
        rows[0][key] = original
    mark["pending"] = True
    assert not valid()
    mark.pop("pending")
    p["visible_review"]["rows"] = rows[:1]
    assert not valid()
    assert not retire.recheck_pair(
        MockArchive(), dict(hash=h, detail={}), dict(hash=h, detail={}), "2026-autumn", {}, {}, {}, {}
    )
