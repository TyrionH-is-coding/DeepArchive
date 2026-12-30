"""合成的逐册清单、离线快照、价格行和同季范围。"""

import csv
import json
import sqlite3
from collections import Counter
from urllib.parse import urlencode

import pytest
from conftest import title_row

from deeparchive import (
    audit,
    baseline,
    catalog,
    cli,
    discovery,
    finding,
    ledger,
    portal,
    query,
    readers,
    reports,
    tariff,
)
from deeparchive import discovery_reports as output
from deeparchive.demo import TERM, fake_catalog, fixture
from deeparchive.storage import ConfigurationError, atomic, digest, dump, now, parse, uid

PEP = "人民教育出版社"
TITLE = "义务教育教科书·数学七年级上册"
URL = "https://jc.pep.com.cn/?" + urlencode({"filed": "初中", "subject": "数学"})
PRICE = "https://books.example/table.pdf"


def seed_line(n=1, **overrides):
    code = f"000{n}"
    item = dict(
        title_raw=TITLE,
        kind="student_textbook",
        source_ref=URL,
        stage="初中",
        subject="数学",
        publisher=PEP,
        seed_id="PEP-" + code,
        reader_url=f"https://book.pep.com.cn/{code}/",
        volume="七年级上册",
        school_system_view="义务教育（六三学制）",
        reader_check="listed_only",
        import_as="candidate_only",
        affects_denominator="false",
        pdf_url="",
        edition_match="unverified",
        price_source=PRICE,
        price_appendix="1",
        price_row=str(n),
        price_pdf_page="1",
        publisher_list_page="2",
    )
    item.update(overrides)
    return item


def seed_file(v, *items):
    p = v.file("cache/合成书目.csv")
    with p.open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, fieldnames=items[0].keys())
        out.writeheader()
        out.writerows(items)
    return p


def make_trace(v, site, pages, *, term=TERM, mode="focus", seed_reads=0):
    trace = uid()
    path = v.file("state/discovery/" + trace + ".jsonl")
    events = [
        dict(
            event="start",
            site=site,
            term=term,
            scope=mode,
            seeds_read=seed_reads,
            index_rows_before=0,
            trace=trace,
        ),
        *pages,
    ]
    events.append(dict(event="end", counts=dict(Counter(x["event"] for x in events))))
    atomic(path, "\n".join(dump(dict(x, checked=now())) for x in events))
    atomic(path.with_suffix(".sha256"), digest(path))
    return trace


def entry(title, n):
    return dict(
        url=f"https://book.pep.com.cn/000{n}/",
        title=title,
        platform_id="000" + str(n),
        stage=portal.stage_of(title, "义务教育（六三学制）"),
        subject="数学",
        publisher=PEP,
        system="义务教育（六三学制）",
        anchors=2,
    )


def event(n, cards, **kw):
    rec = dict(
        event="page",
        url=URL,
        requested="初中",
        subject="数学",
        cards=cards,
        number=n,
        anchors=2 * len(cards),
        selected=["义务教育（六三学制）", "数学", "全部"],
    )
    rec.update(kw)
    return rec


def test_seed_preview_apply_repeat_new_term_and_untrusted_identifier(v):
    p = seed_file(
        v, seed_line(), seed_line(2, title_raw="数学七年级下册", volume="七年级下册", price_source="")
    )
    cur = v.db.total_changes
    result = readers.import_seed(v, p, TERM)
    assert result["new_cards"] == 2 and result["price_files"] == 1 and v.db.total_changes == cur
    with pytest.raises(ConfigurationError):
        readers.import_seed(v, p, TERM, apply=True, expected="1" * 64)
    applied = readers.import_seed(v, p, TERM, apply=True, expected=result["sha256"])
    assert applied["added"] == 2
    assert readers.import_seed(v, p, TERM, apply=True)["duplicate"]
    assert readers.import_seed(v, p, "2031-spring", apply=True)["added"] == 2
    assert v.scalar("SELECT count(*) FROM reader_card") == 4
    assert v.scalar("SELECT count(*) FROM candidate") == 2
    assert v.scalar("SELECT count(*) FROM reader_search") == 4
    assert not v.scalar(
        "SELECT 1 FROM reader_card WHERE viewer_available IS NOT NULL OR pdf_available IS NOT NULL OR affects_denominator"
    )
    for table in ("target", "job", "asset", "asset_link"):
        assert not v.scalar("SELECT 1 FROM " + table)
    assert not v.all("PRAGMA foreign_key_check")


@pytest.mark.parametrize(
    "bad",
    [
        {"affects_denominator": "1"},
        {"pdf_url": "https://books.example/forged.pdf"},
        {"reader_url": "https://book.pep.com.cn.evil.invalid/0002/"},
        {"reader_url": "https://book.pep.com.cn/0002/?secret=yes"},
        {"publisher_list_page": "第2页"},
        {"publisher_list_page": "-2"},
        {"source_ref": "https://jc.pep.com.cn/?field=初中&subject=数学"},
        {"edition_match": "confirmed"},
        {"publisher": "另一出版社"},
        {"price_row": "l5"},
        {"seed_id": "PEP-0001", "reader_url": "https://book.pep.com.cn/0001/"},
    ],
)
def test_invalid_seed_never_partially_imported(v, bad):
    p = seed_file(v, seed_line(), seed_line(2, **bad))
    with pytest.raises(ConfigurationError):
        readers.import_seed(v, p, TERM, apply=True)
    assert not v.scalar("SELECT 1 FROM reader_evidence")
    assert not v.scalar("SELECT 1 FROM candidate")


def test_interrupt_inside_batch_rolls_back_candidates_and_followup(v, monkeypatch):
    p = seed_file(v, seed_line(), seed_line(2))
    v.db.commit()
    write = readers.write_card

    def interrupted(*args):
        write(*args)
        if args[5] == 3:
            raise sqlite3.IntegrityError("模拟中止")

    monkeypatch.setattr(readers, "write_card", interrupted)
    with pytest.raises(sqlite3.IntegrityError):
        readers.import_seed(v, p, TERM, apply=True)
    for table in (
        "reader_card",
        "reader_search",
        "discovery_batch",
        "candidate",
        "reader_evidence",
        "snapshot",
    ):
        assert v.scalar(f"SELECT count(*) FROM {table}") == 0


def test_empty_index_discovers_last_page_ignores_duplicates_then_can_diff(v):
    one = event(1, [entry("小学数学一年级上册", 7)])
    two = event(2, [entry(TITLE, 1), entry("数学八年级上册", 3)])
    trace = make_trace(
        v, "pep", [one, two, event(3, [entry("数学九年级上册", 9)], reason="整页内容重复")]
    )
    summary = readers.merge_trace(v, trace, TERM)
    assert summary["added"] == summary["distinct"] == 2
    assert summary["turns"] == 1 and summary["warnings"] == 1 and summary["seed_reads"] == 0
    assert all(x["result"] == "新发现" for x in readers.diff(v, TERM))
    p = seed_file(v, seed_line(), seed_line(2))
    assert readers.import_seed(v, p, TERM, apply=True)["added"] == 1
    diff = {r["platform_id"]: r for r in readers.diff(v, TERM)}
    assert diff["0001"]["result"] == "自动发现" and diff["0001"]["catalog_page"] == 2
    assert diff["0002"]["result"] == "未能访问" and "重复" in diff["0002"]["reason"]
    assert diff["0003"]["result"] == "新发现"
    readers.merge_trace(v, make_trace(v, "pep", [one, two]), TERM)
    assert next(r for r in readers.diff(v, TERM) if r["platform_id"] == "0002")["result"] == "仅种子可见"
    assert readers.merge_trace(v, trace, TERM)["duplicate"]
    second = make_trace(v, "pep", [event(1, [entry("数学七年级下册", 1)])])
    readers.merge_trace(v, second, TERM)
    assert next(readers.diff(v, TERM))["result"] == "来源变化"
    assert v.scalar("select count(*) from review where category='identity'") > 0
    assert v.scalar("select count(*) from job where kind='download'") == 0


def test_independent_capture_requires_seal_term_and_no_seeds(v):
    trace = make_trace(v, "pep", [event(2, [entry(TITLE, 1)])])
    with pytest.raises(ConfigurationError):
        readers.merge_trace(v, trace, "2020-autumn")
    with pytest.raises(ConfigurationError):
        readers.merge_trace(v, make_trace(v, "pep", [], seed_reads=1), TERM)
    with pytest.raises(ConfigurationError):
        readers.merge_trace(v, make_trace(v, "pep", [], mode="seed"), TERM)
    bad = entry(TITLE, 1) | {"url": "https://fake.invalid/0001/"}
    with pytest.raises(ConfigurationError):
        readers.merge_trace(v, make_trace(v, "pep", [event(2, [bad])]), TERM)
    path = v.file("state/discovery/" + trace + ".jsonl")
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ConfigurationError):
        readers.merge_trace(v, trace, TERM)
    assert not v.scalar("select 1 from discovery_batch")


def test_same_title_different_publisher_and_school_system_do_not_link(v):
    p = seed_file(v, seed_line())
    readers.import_seed(v, p, TERM, apply=True)
    for i, (pub, system, term) in enumerate(
        [
            (PEP, "六三", TERM),
            ("示例出版社", "六三", TERM),
            (PEP, "五四", TERM),
            (PEP, "六三", "2024-autumn"),
        ],
        1,
    ):
        fake_catalog(
            v,
            [
                title_row(
                    i,
                    title=TITLE,
                    isbn="",
                    edition="",
                    grade="七年级",
                    volume="上册",
                    stage="初中",
                    system=system,
                    subject="数学",
                    publisher=pub,
                )
            ],
            term=term,
            name="学校甲" + str(i),
        )
    assert readers.link_index(v, TERM) == 1
    assert readers.link_index(v, TERM) == 0
    lib = query.Library(v)
    t = lib.lookup(v.scalar("select target_id from reader_target"))
    assert t["publisher"] == PEP and t["system"] == "六三"
    a = catalog.metadata(dict(title="普通高中教科书地理必修第一册", publisher=PEP))
    assert not readers.compatible(a, a | {"publisher": "山东教育出版社"})
    assert not readers.compatible(
        a, catalog.metadata(dict(title="普通高中教科书地理选择性必修1", publisher=PEP))
    )
    assert not readers.compatible(a, a | {"title": "普通高中课程标准实验教科书地理必修第一册"})
    assert not readers.compatible(a | {"standard_year": "2022"}, a | {"standard_year": "2017"})


def test_prices_one_snapshot_multiple_candidates_no_counting(v):
    p = seed_file(v, seed_line(), seed_line(2, title_raw="数学八年级上册", volume="八年级上册"))
    readers.import_seed(v, p, TERM, apply=True)
    snap = v.scalar("select snapshot_id from discovery_batch")
    ids = []
    for i, g in enumerate("七八", 1):
        ids.append(uid())
        v.add(
            "tariff",
            id=ids[-1],
            snapshot_id=snap,
            region="甲省",
            term=TERM,
            sheet="附件1",
            page=1,
            serial=str(i),
            locator="表行" + str(i),
            title="数学",
            publisher=PEP,
            grade=g,
            volume=g + "上",
            price="11.00",
            cells="[]",
            state="书目线索",
        )
    assert tariff.propose(v, TERM)["new"] == 2
    assert tariff.propose(v, TERM)["new"] == 0
    for r in v.all("select * from tariff_link"):
        data = parse(v.scalar("select fields from reader_card where id=?", (r["card_id"],)))
        data.update(checked_by="例", price="11.00")
        with pytest.raises(ConfigurationError):
            tariff.review_price(
                v, r["card_id"], r["tariff_id"], data | {"publisher": "山东教育出版社"}, "不符"
            )
        assert tariff.review_price(v, r["card_id"], r["tariff_id"], data, "已看原表")
        assert not tariff.review_price(
            v, r["card_id"], r["tariff_id"], data | {"price": "10.00"}, "价格冲突"
        )
    assert tariff.propose(v, TERM)["also_raw"] == 2
    assert not v.scalar("select 1 from target")
    assert not v.scalar("select 1 from asset")
    assert not v.scalar("select 1 from job")
    # 别的核价表的同名记录，不能当作指定清单那一页的证据。
    assert all(x["price_check"] == "待核" for x in readers.diff(v, TERM))


def test_audit_cohort_recheck_report_and_manual_integrity(v):
    fixture(v)
    reports.report(v)
    old = baseline.freeze(v, TERM)
    assert baseline.freeze(v, TERM)["index"] == old["index"]
    keep = v.scalar("select count(*) from decision")
    p = seed_file(v, seed_line())
    readers.import_seed(v, p, TERM, apply=True)
    summary = discovery.close_index(v, TERM, fresh=True)
    assert summary["audit"]["passed"] >= 1 and summary["search"]["reader"] == 1
    assert audit.audit(v, since=old["at"])["already"] == summary["audit"]["passed"]
    current = query.Library(v)
    data = output.collect(v, current, old)
    c, items = ledger.cohort(current, old)
    assert c["added"] == 0 and c["before"] == c["after"]
    assert set(finding.latest(v, TERM, "target")) >= items.keys()
    assert len(data["tables"]["edition-review"]) == summary["audit"]["passed"]
    assert keep == v.scalar("select count(*) from decision")
    reports.report(v)
    dir = v.file("reports/latest")
    for f in [
        "discovery.html",
        "run-summary.md",
        "pep-discovery-diff.csv",
        "asset-reconciliation.csv",
        "edition-review.csv",
        "pdf-gaps.csv",
    ]:
        assert (dir / f).stat().st_size
    assert "discovery.html" in (dir / "index.html").read_text("utf8")
    assert json.loads((dir / "discovery.json").read_text("utf8"))["unsearched"] == 0
    h = v.scalar("select hash from asset where format='pdf'")
    with pytest.raises(ConfigurationError):
        audit.annotate(v, h, {}, "合成人员")
    # 索引仍有旧的成功记录时，挂载的对象文件若已消失必须重新检查。
    location = v.file(v.scalar("SELECT path FROM asset WHERE hash=?", (h,)))
    temp = location.with_suffix(".moved")
    location.rename(temp)
    try:
        assert audit.audit(v, since=old["at"])["failed"] == 1
        assert audit.audits(v)[h]["error"] == "路径失效"
    finally:
        temp.rename(location)
    assert audit.audit(v, since=old["at"])["passed"] == 1
    atomic(v.file(f"reports/baseline/{TERM}/pdf-tasks.csv"), "损坏的快照")
    with pytest.raises(ConfigurationError):
        baseline.read_baseline(v, TERM, verify=True)


def test_cli_dry_run_and_offline_do_not_send_requests(v):
    p = seed_file(v, seed_line())
    a = cli.arguments(["investigate", "--phase", "seed", "--offline", "--seed", str(p)])
    assert cli.run_in_vault(v, a)[0]["preview"]
    assert not v.scalar("select 1 from reader_card")
    a = cli.arguments(["investigate", "--offline", "--phase", "expand"])
    with pytest.raises(ConfigurationError):
        cli.run_in_vault(v, a)
    assert output.cell(" =W1").startswith("\u200b")
    assert output.cell("0" * 64) == "0" * 64


def test_product_clue_does_not_transfer_an_older_isbn(v):
    from deeparchive.demo import fake_isbn
    from deeparchive.sources import product_fields
    from deeparchive.verify import isbn_valid

    example = fake_isbn(12)
    assert isbn_valid(example)
    text = f"书名：{TITLE} 编著：某人 出版社：{PEP} 出版时间：2014-01-12 丛书：旧课本 开本：16开 ISBN：{example}"
    fields = product_fields(text)
    assert fields["book_series"] == "旧课本" and fields["book_edition"] == "2014-01-12"
    assert "book_edition" not in product_fields(text.replace("2014-01-12", ""))
    readers.import_seed(v, seed_file(v, seed_line()), TERM, apply=True)
    c = v.one("select * from reader_card")
    book = dict(fields, id="item", title=TITLE, url="https://books.example/not-a-pdf", kind="student")
    options = [
        book,
        book | {"book_edition": None},
        book | {"book_publisher": "不同出版社", "isbn": fake_isbn(13)},
    ]
    found = output.compare_products(c, "2022", options)
    assert len(found) == 1 and "早于" in found[0]["reason"] and found[0]["isbn"] == example
    assert not parse(v.scalar("select fields from reader_card"))["isbn"]
    assert not v.scalar("select 1 from job")


def test_recheck_only_enabled_overdue_directories(v, monkeypatch):
    invoked = []

    def observe(v, term, site, scope, **kwargs):
        invoked.append((site, scope))
        return {"pages": 1}

    monkeypatch.setattr(discovery, "observe", observe)
    readers.import_seed(v, seed_file(v, seed_line()), TERM, apply=True)
    assert not list(discovery.revisit_plan(v, TERM))
    trace = make_trace(v, "pep", [event(1, [entry(TITLE, 1)])])
    readers.merge_trace(v, trace, TERM)

    def check():
        pass

    assert not discovery.ordinary_recheck(v, TERM, check, check)
    v.update("discovery_batch", trace, checked=now(days=-40))
    assert discovery.ordinary_recheck(v, TERM, check, check)["pep_focus"]["pages"] == 1
    assert invoked == [("pep", "focus")]
    assert not list(discovery.revisit_plan(v, "2000-autumn"))


def test_group_scope_and_static_filename_evidence(v):
    from conftest import site

    from deeparchive import sources

    choices = [("a", "校本机构", "national_course"), ("b", PEP, "special"), ("c", PEP, "sports_school")]
    items = {
        key: dict(stage="初中", subject="数学", kind="student", publisher=pub, scope=scope)
        for key, pub, scope in choices
    }
    row = dict(
        seed=True,
        stage="初中",
        subject="数学",
        publisher=PEP,
        auto=True,
        price_check="待核",
        platform_id="0001",
        targets=[],
        smartedu_title=TITLE,
    )
    result = next(ledger.focus_cohort(dict(items=items), [row]))
    assert result["fixed_same_publisher"] == 0 and result["non_regular_same_publisher"] == 2
    assert result["regular_ids"] == ["a"] and result["fixed_linked_cards"] == 0
    fixture(v)
    reports.report(v)
    base = baseline.freeze(v, TERM)
    p = site(v, term=TERM)
    cid = sources.offer(
        v,
        p,
        "https://books.example/download.jsp?id=5",
        TITLE,
        TERM,
        kind="student",
        role="full",
        detail={"filename": "unit.PDF"},
    )
    reports.report(v)
    for name in ("asset-reconciliation.csv", "pdf-tasks.csv"):
        with v.file("reports/latest/" + name).open(encoding="utf-8-sig") as f:
            records = [r for r in csv.DictReader(f) if r["candidate_id"] == cid]
        assert len(records) == 1 and records[0]["state"] == "located"
    assert cid not in audit.old_tasks(v, base)


def test_equal_isbn_cannot_override_known_grade_volume_or_module():
    a = dict(
        title=TITLE, publisher=PEP, subject="数学", grade="七年级", volume="上册", isbn="9780306406157"
    )
    assert readers.compatible(a, a.copy())
    assert not readers.compatible(a, a | {"grade": "八年级"})
    assert not readers.compatible(a, a | {"volume": "下册"})
    b = dict(title="地理必修第一册", publisher=PEP, subject="地理", isbn=a["isbn"])
    assert not readers.compatible(b, b | {"title": "地理选择性必修第一册"})
    assert readers.compatible(b, b | {"title": "地理必修1"})


def test_frozen_candidate_retains_reviewed_hash_after_link_withdrawal():
    class Empty:
        def lookup(self, tid):
            return None

    a, b = "a" * 64, "b" * 64
    old = dict(title=TITLE, kind="student", original_pdf=True, hashes=a + "|" + b)
    base = dict(term=TERM, items={"T": old, "S": old | {"hashes": b}})
    rev = [dict(sha256=a, reviewed_targets=["T"])]
    rows = list(ledger.original_candidates(base, Empty(), rev))
    assert [r["sha256"] for r in rows] == [a, b]
    assert rows[0]["excluded_hashes"] == [b]
    assert not rows[0]["verified_pdf"]
