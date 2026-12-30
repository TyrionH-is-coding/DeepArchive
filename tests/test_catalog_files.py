"""公开单册清单模拟。独立构造元数据、单册原件、限制和错误附件。"""

import hashlib

import httpx
import pytest

from deeparchive import archive, community, personal, priority_jobs
from deeparchive import catalog_files as cf
from deeparchive.demo import TERM, pdf
from deeparchive.storage import ConfigurationError, atomic, digest, dump, parse

VERSION = "abc012da01"
CODE = "22110000-1010-2020-3030-444444444444"
HOME = (
    '<meta charset="utf-8"><meta name="textbook-data" content="' + VERSION + '">'
    '<script src="https://example.invalid/bad.js"></script>'
).encode()
GROUP = cf.chunk(VERSION, CODE)
TITLE = "义务教育教科书•数学三年级上册"
PUBLISHER = "演示出版社"
NAME = "sample.pdf"
BASE = cf.PREFIX + CODE + ".pkg/"
URL = cf.PUBLIC + BASE + NAME


def entry(size=15000):
    return dict(
        kind="book",
        title=TITLE,
        viewer=dict(
            id=CODE,
            title=TITLE,
            publisher=PUBLISHER,
            tags=dict(stage="小学", subject="数学", version="演示版"),
            updated="2026-07-01T00:00:03Z",
            pdf=dict(fileName=NAME, path=BASE + NAME, size=size),
            pages=dict(count=12),
        ),
    )


def goal():
    return dict(
        id="key",
        title=TITLE,
        publisher=PUBLISHER,
        stage="小学",
        subject="数学",
        system="六三",
        grade="三年级",
        volume="上册",
        label="演示版",
        reading=dict(platform_id=CODE, publisher=PUBLISHER),
        current="",
    )


def install(v, monkeypatch):
    obj = pdf(v.file("cache/demo.pdf"), TITLE, pages=12).read_bytes()
    mapping = {cf.HOME: HOME, GROUP: dump({CODE: entry(len(obj))}).encode(), URL: obj}
    attempts = []

    def serve(req):
        url = str(req.url)
        attempts.append(url)
        payload = mapping[url]
        if isinstance(payload, int):
            return httpx.Response(payload)
        if isinstance(payload, str):
            return httpx.Response(302, headers={"location": payload})
        return httpx.Response(200, content=payload)

    g = goal()
    monkeypatch.setattr(cf.sun_library, "goals", lambda *_: {CODE: g})
    monkeypatch.setattr(cf, "make_client", lambda *_: httpx.Client(transport=httpx.MockTransport(serve)))
    monkeypatch.setattr(priority_jobs, "workflow", lambda *a, **kw: (dict(path="test", index={}), 0))
    return attempts, mapping, g


def test_menu_collect_with_receipt_and_offline_readback(v, monkeypatch):
    calls, mapping, g = install(v, monkeypatch)
    result, rc = cf.workflow(v, TERM, refresh=True)
    assert calls == [cf.HOME, GROUP] and not rc and result["plan"][0]["pages"] == 12
    g["current"] = "prior"
    assert cf.workflow(v, TERM, collect=True)[0]["states"] == {"on_shelf": 1}
    assert cf.workflow(v, TERM, offline=True, updates=True)[0]["selected"] == 1
    with pytest.raises(ConfigurationError):
        cf.workflow(v, TERM, selected=["missing"])
    assert calls == [cf.HOME, GROUP]
    result, rc = cf.workflow(v, TERM, updates=True, collect=True, selected=[CODE])
    sha = hashlib.sha256(mapping[URL]).hexdigest()
    assert result["saved"] == [sha] and not rc
    assert digest(v.file(archive.object_path(sha, "pdf"))) == sha
    item = cf.saved(v, TERM)["key"]
    assert cf.accept(v, TERM, item, cf.book_index.cache(v, URL)) == sha
    assert cf.workflow(v, TERM, collect=True, updates=True)[0]["states"] == {"saved": 1}
    assert calls == [cf.HOME, GROUP, URL] and v.scalar("SELECT count(*) FROM acquisition") == 1
    with pytest.raises(ConfigurationError):
        cf.accept(v, TERM, dict(item, size=10), v.file("cache/demo.pdf"))
    atomic(
        v.file(v.scalar("SELECT path FROM snapshot WHERE source_id=? AND url=?", (cf.SOURCE, GROUP))),
        b"bad",
    )
    with pytest.raises(ConfigurationError):
        cf.saved(v, TERM)


@pytest.mark.parametrize(
    "bad", [403, 401, 429, cf.PUBLIC + BASE + "another.pdf", "https://example.invalid/file", b"login"]
)
def test_denied_or_redirect_never_changes_files(v, monkeypatch, bad):
    calls, mapping, g = install(v, monkeypatch)
    mapping[URL] = bad
    out, code = cf.workflow(v, TERM, refresh=True, collect=True)
    assert out["errors"] and code in (2, 4) and not out["saved"]
    assert not v.scalar("SELECT 1 FROM acquisition")
    if bad in (401, 403):
        assert code == 4
        before = calls[:]
        assert cf.workflow(v, TERM, collect=True)[0]["states"] == {"restricted": 1} and calls == before
    assert set(calls) == {cf.HOME, GROUP, URL}


def test_stale_or_partial_index_cannot_replace_valid_data(v, monkeypatch):
    calls, mapping, g = install(v, monkeypatch)
    cf.workflow(v, TERM, refresh=True)
    ref = v.meta("catalog-files:" + TERM)
    for data in (
        b"{}",
        b'{"id":1,"id":2}',
        b"not json",
        dump({CODE: dict(entry(), kind="parent")}).encode(),
    ):
        mapping[GROUP] = data
        with pytest.raises(ConfigurationError):
            cf.workflow(v, TERM, refresh=True)
        assert v.meta("catalog-files:" + TERM) == ref and cf.saved(v, TERM)
    assert URL not in calls


@pytest.mark.parametrize(
    "link",
    [
        "../x.pdf",
        "a%2fb.pdf",
        "x%3F.pdf",
        "x#bad.pdf",
        "%252e.pdf",
        "not-a-pdf",
        "foo.exe",
        "a%FF.pdf",
        "a.pdf?view=1",
        "a.pdf/same.pdf",
        "a%5cb.pdf",
        "...pdf",
        "http://example.invalid/b.pdf",
    ],
)
def test_relative_file_links_are_scoped_to_public_menu(link):
    with pytest.raises(ConfigurationError):
        cf.delivery(dict(fileName=link, path=BASE + link))
    good = "数学教材.pdf"
    assert (
        cf.delivery(dict(fileName=good, path=BASE + "%E6%95%B0%E5%AD%A6%E6%95%99%E6%9D%90.pdf"))[1]
        == CODE
    )


def test_page_changed_missing_public_notice_and_wrong_title():
    for raw in (
        b"",
        HOME + HOME,
        HOME + "登录后".encode(),
        HOME.replace(VERSION.encode(), b"../test"),
        b"<form>login</form>",
    ):
        with pytest.raises(ConfigurationError):
            cf.version(raw)
    for other in (
        dict(id="wrong"),
        dict(title="同类教辅"),
        dict(tags={"subject": "音乐"}),
        dict(pages={"count": 0}),
        dict(publisher="其他"),
        dict(updated="not-a-date"),
        dict(pdf={}),
    ):
        rec = entry()
        rec["viewer"].update(other)
        with pytest.raises(ConfigurationError):
            cf.entry(CODE, goal(), rec, GROUP, "abc")


def test_watermarked_public_menu_opt_in_and_recheck(v, monkeypatch):
    calls, mapping, g = install(v, monkeypatch)
    monkeypatch.setattr(community, "internal_notice", lambda _: [1, 2])
    result, code = cf.workflow(v, TERM, refresh=True, collect=True)
    assert code == 4 and not result["saved"] and not v.scalar("select 1 from acquisition")
    personal.enable(v, TERM, "个人学习，禁止外传")
    out, rc = cf.workflow(v, TERM, offline=True, collect=True)
    assert not rc and len(out["saved"]) == 1 and calls.count(URL) == 1
    a = parse(v.scalar("SELECT detail FROM candidate WHERE source_id=?", (cf.SOURCE,)))
    assert a["personal_only"] and personal.SCOPE in a["use_scope"]


def test_site_hold_does_not_mark_untried_menu_attachment_restricted(v, monkeypatch):
    from deeparchive import jobs
    from deeparchive.fetch import Response

    calls, mapping, g = install(v, monkeypatch)
    cf.workflow(v, TERM, refresh=True)
    item = cf.saved(v, TERM)["key"]
    before = calls[:]
    jobs.remember_hold(
        v,
        "other",
        URL + "other",
        Response("restricted", URL + "other", status_code=403, host_limited=True, error="HTTP 403"),
        "challenge",
        stop_source=True,
    )
    out, rc = cf.workflow(v, TERM, collect=True)
    assert rc == 4 and calls == before and not out["saved"]
    assert out["deferred"]["reference"] == "challenge"
    assert cf.status(v, TERM, item) == ""


def test_lacks_cover_is_not_a_complete_paper_edition():
    from deeparchive import priority

    body = dict(
        identity=True,
        closing=True,
        cover=False,
        complete=False,
        text_complete=True,
        missing=True,
        physical_cover=False,
        ordered=True,
        binding="题名页、正文、末页完整",
    )
    data = dict(issues=[], pages=32, rendered=32, repaired=False, sequence={})
    assert priority.page_quality(data, body) == ["正文齐，缺外封"]
    assert not priority.lacks_cover(dict(body, text_complete=False))
    assert not priority.lacks_cover(dict(body, conflict=True))
    assert priority.page_quality(dict(data, rendered=30), body) == ["有页面无法渲染"]
