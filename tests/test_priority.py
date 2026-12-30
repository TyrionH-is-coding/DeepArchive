"""新版索引及按摘要清理。所有文件均在 pytest 隔离库中合成。"""

import copy
import stat

import pytest

from deeparchive import (
    adoption,
    archive,
    backup,
    community,
    pagecheck,
    pagination,
    priority,
    priority_match,
    query,
    retire,
    revision,
    sources,
    verify,
)
from deeparchive.demo import TERM, pdf
from deeparchive.fetch import Response
from deeparchive.storage import ConfigurationError, atomic, digest, dump, parse, uid

TITLE = "义务教育教科书·数学七年级上册"
HOUSE = "演示出版社"


def new_pdf(v, version="2022", *, title=TITLE, system="六三"):
    path = pdf(v.file(f"cache/{uid()}.pdf"), title, pages=15, edition=version + "年版")
    cid = sources.candidate(
        v,
        "GH-NEW",
        f"https://github.com/example/{uid()}.pdf",
        title,
        "student",
        "full",
        TERM,
        access="community",
        detail={
            "stage": "初中",
            "subject": "数学",
            "book_publisher": HOUSE,
            "system": system,
            "filename": "演示.pdf",
        },
    )
    _, sha = archive.stage_copy(v, path, cid)
    stored = v.file(archive.object_path(sha, "pdf"))
    if version == "2022":
        pagecheck.inspect(stored, pagecheck.cache_path(v, sha), sha, 15)
    proof = dict(
        edition=version,
        identity=True,
        pages=15,
        cover=True,
        closing=True,
        ordered=True,
        complete=True,
        publisher=HOUSE,
        basis="临时测试书名页及版次",
    )
    priority.record(v, sha, proof, "合成测试")
    assert priority.record(v, sha, proof, "合成测试")
    return sha, stored


def fake_catalog(v):
    url = "https://example.invalid/selection"
    cid = sources.candidate(v, "NAT-01", url, TITLE, "student", "full", TERM, access="metadata_only")
    card = dict(title=TITLE, subject="数学", publisher=HOUSE, volume="上册", system="六三", stage="初中")
    v.add(
        "reader_card",
        id=uid(),
        term=TERM,
        source_id="NAT-01",
        entry_key="mock",
        candidate_id=cid,
        source_ref=url,
        **card,
        fields=dump(dict(card, standard_year="2022", grade="七年级")),
    )
    sid = "FZ-REV"
    v.sql("UPDATE source SET term=? WHERE id=?", (TERM, sid))
    p = sources.policy_for(v, sid)
    path = v.file("snapshots/selection/" + uid() + ".data")
    atomic(
        path, "<html><head><meta charset='utf-8'></head><body>all regular volumes replaced</body></html>"
    )
    resp = Response("saved", p["url"], path, digest(path), path.stat().st_size, headers={})
    snap, _ = sources.snapshot(v, p, p["url"], resp, "合成目录")
    table = [
        revision.HEADER,
        ["数学", "李某", HOUSE, TITLE, "七年级上册至九年级下册", "七年级至九年级", ""],
    ]
    rows = list(revision.parse_table(table, 1, 1, "2022"))
    assert adoption.register_rows(v, p, snap, rows) == {"new": 1}
    assert adoption.register_rows(v, p, snap, rows) == {"existing": 1}
    return [retire.scope(v, sid, "正文", "all regular volumes replaced")]


def case(v):
    notices = fake_catalog(v)
    old, x = new_pdf(v, "historical")
    new, y = new_pdf(v)
    other, z = new_pdf(v, "historical", system="五四", title="义务教育教科书（五四学制）数学七年级上册")
    assert priority.rebuild(v, TERM)["tiers"] == {"P2": 2, "P0": 1}
    proposals = retire.plans(v, notices, basis="合成换版材料")
    assert len(proposals) == 1 and proposals[0]["hash"] == old and proposals[0]["replacement"] == new
    return proposals, notices, (x, y, z)


def test_delete_only_verified_replaced_copy_then_rebuild(v):
    plan, notices, (x, y, z) = case(v)
    bad = copy.deepcopy(plan)
    bad[0]["replacement"] = z.stem
    with pytest.raises(ConfigurationError):
        retire.execute(v, bad, notices, basis="合成换版材料")
    assert all(p.exists() for p in (x, y, z))
    assert retire.execute(v, plan, notices, basis="合成换版材料")["removed"] == 1
    assert not x.exists() and y.exists() and z.exists()
    assert v.scalar("select count(*) from priority_active") == 2
    assert not retire.plans(v, notices, basis="合成换版材料")
    assert priority.rebuild(v, TERM)["removed"] == 1
    assert verify.verify_all(v)["corrupt"] == 0
    assert x.stem not in query.Library(v).objects
    assert v.scalar("SELECT COUNT(*) FROM acquisition WHERE hash=?", (x.stem,)) == 1
    assert v.scalar("SELECT technical FROM asset WHERE hash=?", (x.stem,)) == "retired"
    backup.backup(v)
    assert backup.verify_backup(v.file("backups/index"))
    assert not x.exists()


def test_stale_receipt_and_missing_or_writable_new_book(v):
    plan, notices, (x, y, _) = case(v)
    y.chmod(stat.S_IREAD | stat.S_IWRITE)
    with pytest.raises(ConfigurationError):
        retire.execute(v, plan, notices, basis="合成换版材料")
    assert x.exists()
    archive.seal_object(v, y.stem, "pdf")
    priority.rebuild(v, TERM)
    with pytest.raises(ConfigurationError):
        retire.execute(v, plan, notices, basis="合成换版材料")
    assert x.exists()
    with pytest.raises(ConfigurationError):
        retire.plans(v, [], basis="无文件")
    with pytest.raises(ConfigurationError):
        community.copy(v, TERM, [], None, None)


def test_edition_ambiguity_and_cross_region_guard(v):
    plan, notices, (x, y, _) = case(v)
    assert v.scalar("select count(*) from priority_proof") == 3
    a = v.one("select * from priority_active where hash=?", (x.stem,))
    b = v.one("select * from priority_books where hash=?", (y.stem,))
    for r in (a, b):
        r["detail"] = parse(r["detail"])
    assert retire.same(a, b)
    for name, other in [("origin", 3), ("editor", "未核主编"), ("reasons", ["页差"])]:
        value = copy.deepcopy(b)
        value["detail"][name] = other
        assert not retire.same(a, value)
    priority.record(v, y.stem, dict(b["detail"]["proof"], edition="historical"), "补录")
    assert v.scalar("select 1 from review where category='conflict' and hash=?", (y.stem,))
    assert not retire.plans(v, notices, basis="合成换版材料")
    with pytest.raises(ConfigurationError):
        retire.execute(v, plan, notices, basis="合成换版材料")
    assert x.exists()


def test_match_system_volume_and_editor():
    card = dict(title=TITLE, stage="初中", subject="数学", publisher=HOUSE, volume="上册", grade=7)
    base = priority_match.lower(card)
    assert base != priority_match.lower(dict(card, system="五•四学制"))
    assert base != priority_match.lower(dict(card, volume="下册"))
    assert priority_match.origin("一年级起点") == 1
    assert priority_match.origin("三年级起点") == 3
    a = dict(card, editor="朱某", origin=0)
    b = dict(card, editor="李某", origin=0)
    assert priority_match.select({base: [a, b]}, base, "主编朱某") == a
    assert priority_match.select({base: [a, b]}, base) is None
    assert priority.experimental("普通高中课程标准实验教科书 语文", {})
    assert not priority.experimental("普通高中教科书", {"4": "后记提及普通高中课程标准实验教科书"})
    assert not priority.experimental("数学", {"1": "普通高中教科书", "2": "普通高中课程标准实验教科书"})


def test_folio_counts_and_errors():
    rows = [[i] for i in range(1, 12)] + [[i] for i in range(13, 19)]
    assert pagecheck.sequence(rows)["other_runs"] == [[12, 17, -1]]
    assert not pagecheck.sequence([[1], [2], [3]])
    assert not pagination.bounded([[702 + i] for i in range(11)])
    boxes = [set(), set()]
    pagination.parse_boxes("20 10 1\n734 9 2\n5 321 34\nbad\n20 10 第三课", 0, boxes)
    assert boxes == [{1}, {2}]
    a = dict(
        pages=14,
        rendered=14,
        issues=[],
        sequence=pagecheck.sequence([[i] for i in range(1, 15)]),
        repaired=False,
        duplicates=[],
        blank=[],
    )
    complete = dict(cover=True, closing=True, complete=True)
    assert priority.page_quality(a, complete) == []
    assert priority.page_quality(a, dict(complete, page_diff="线上页差")) == ["线上页差"]
    assert priority.page_quality(dict(a, issues=[1]), dict(complete, ordered=True))
    assert priority.page_quality(dict(a, blank=[8]), complete)


def test_interrupted_delete_resumes_only_same_proof(v, monkeypatch):
    plan, notices, (x, y, z) = case(v)

    def stop(*args):
        raise OSError("模拟原件删除后索引事务中断")

    with monkeypatch.context() as m:
        m.setattr(retire, "finish", stop)
        with pytest.raises(OSError):
            retire.execute(v, plan, notices, basis="合成换版材料")
    assert not x.exists() and y.exists() and z.exists()
    assert v.scalar("select state from priority_retired where hash=?", (x.stem,)) == "planned"
    assert retire.execute(v, plan, notices, basis="合成换版材料")["removed"] == 1
    assert v.scalar("select state from priority_retired where hash=?", (x.stem,)) == "removed"


def test_partner_labels_need_a_single_joint_edition():
    from deeparchive import keben

    pub = "甲社、乙社"
    base = ("初中", "英语", pub, "五四", 6, "上册", "")
    a = dict(
        id="a",
        title="义务教育教科书（五•四学制）•英语六年级上册",
        publisher=pub,
        reported_publisher="甲社",
        publisher_basis="合出",
        label="甲版",
        source_ref="https://example.invalid/a",
        stage="初中",
        subject="英语",
        grade="六年级",
        volume="上册",
        system="五四",
        editor="",
        origin=0,
        fields=dump(dict(publisher="甲社", standard_year="2022")),
    )
    b = dict(
        a,
        id="b",
        title="义务教育教科书·英语（五四学制）六年级上册",
        reported_publisher="乙社",
        fields=dump(dict(publisher="乙社", standard_year="2022")),
        label="甲乙版",
        source_ref="https://example.invalid/b",
    )
    row = dict(author="李某", year="2022", unit="六年级上册至八年级下册")
    approvals = {base[:5]: [row]}
    combined = priority_match.joint_goal(base, [a, b], approvals)
    assert combined["label"] == "甲乙版"
    assert combined["aliases"][0]["id"] == "a"
    assert combined["aliases"][0]["source_ref"] == a["source_ref"]
    assert combined == priority_match.joint_goal(base, [b, a], approvals)
    book = dict(a, series="甲版", publisher="甲社", variant="", editors=["李某"])
    assert keben.card_for({base: [combined]}, book) == combined
    assert not keben.card_for({base: [combined]}, dict(book, label="其他版"))
    assert not priority_match.joint_goal(base, [a, b], {})
    assert not priority_match.joint_goal(base, [a, b], {base[:5]: [row, dict(row, author="钱某")]})
    for conflict in (
        dict(reported_publisher="甲社"),
        dict(origin=3),
        dict(editor="钱某"),
        dict(title=b["title"] + "（大字版）"),
        dict(fields=dump(dict(language="法语"))),
    ):
        assert not priority_match.joint_goal(base, [a, dict(b, **conflict)], approvals)


def test_invalid_origin_is_not_a_deletion_key(v):
    h, _ = new_pdf(v)
    for bad in (True, "3", -1, 2):
        with pytest.raises(ConfigurationError):
            priority.record(
                v,
                h,
                dict(edition="2022", pages=15, basis="合成记录", publisher=HOUSE, origin=bad),
                "测试",
            )


def test_printed_title_only_restores_matching_grade_and_volume():
    row = dict(
        subject="英语",
        stage="小学",
        title="演示版小学英语三下",
        grade=0,
        volume="",
        publisher="",
        system="六三",
    )
    proof = dict(identity=True, printed_title="英语（三年级起点）三年级下册", publisher=HOUSE)
    assert priority_match.printed_level(row, proof) == {"grade": 3, "volume": "下册"}
    for change in (
        dict(grade=4),
        dict(title="演示版小学英语三上"),
        dict(stage="初中"),
        dict(subject="语文"),
        dict(publisher="其他出版社"),
        dict(title="演示版小学英语三下配套"),
    ):
        assert not priority_match.printed_level(dict(row, **change), proof)
    for change in (dict(identity=False), dict(printed_title="英语三年级起点"), dict(publisher="")):
        assert not priority_match.printed_level(row, dict(proof, **change))
