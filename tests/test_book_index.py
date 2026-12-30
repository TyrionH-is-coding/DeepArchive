"""单册交付只用合成网页和 pytest 隔离库。"""

import hashlib
import html

import httpx
import pytest

from deeparchive import (
    archive,
    book_index,
    community,
    priority,
    priority_jobs,
    revision,
    sources,
)
from deeparchive import keben as kb
from deeparchive.demo import TERM, pdf
from deeparchive.fetch import allowed
from deeparchive.storage import ConfigurationError, Pause, atomic, digest, dump, uid

CODE = "90001"
SLUG = "shuxue"
TITLE = "数学 试验版 七年级 上册 2024版"
PUB = "演示出版社"
HEAD = "<meta charset='utf-8'>"
LINK = (
    f'<a href="/book/{CODE}"><span>六三制</span><span>试验版</span><img alt="{TITLE}"><b>{TITLE}</b></a>'
)
ADDRESS = kb.detail_url(CODE)
BUTTON = kb.SITE + "/api/download/" + CODE
CATALOG = kb.section_url(SLUG)


def encode(v):
    if isinstance(v, dict):
        return [0, {k: encode(x) for k, x in v.items()}]
    if isinstance(v, list):
        return [1, [encode(x) for x in v]]
    return [0, v]


def detail(**kwargs):
    base = dict(
        id=CODE,
        version="试验版",
        title=TITLE,
        stage="初中",
        subject="数学",
        revision=2024,
        grade="七年级",
        semester="上册",
        system="六三制",
        pages=12,
        editors=["某甲"],
        publishers=[PUB],
    )
    props = html.escape(dump({"book": encode(dict(base, **kwargs))}))
    return (
        HEAD
        + f"<h1>{TITLE}</h1><p>免费下载，无需注册</p><button>下载 PDF</button>"
        + f"<astro-island props='{props}'></astro-island><dl><dt>出版社</dt><dd>{PUB}</dd>"
        + "<dt>页数</dt><dd>12 页</dd></dl>"
    ).encode()


def seed(v):
    title = "义务教育教科书·数学七年级上册"
    url = "https://example.invalid/reader"
    cid = sources.candidate(v, "NAT-01", url, title, "student", "full", TERM, access="metadata_only")
    r = dict(stage="初中", subject="数学", publisher=PUB, volume="上册", system="六三", title=title)
    v.add(
        "reader_card",
        id=uid(),
        term=TERM,
        source_id="NAT-01",
        entry_key="mock",
        candidate_id=cid,
        source_ref=url,
        **r,
        fields=dump(dict(r, grade="七年级", standard_year="2022")),
    )
    v.setmeta("priority.enabled", "1")
    v.db.commit()


def local(v, url, body):
    p = book_index.cache(v, url)
    atomic(p, body)
    atomic(
        p.with_suffix(".resume"),
        dump(dict(url=url, headers={}, size=len(body), hash=digest(p), expected=len(body))),
    )
    return p


def mock(v, monkeypatch):
    seed(v)
    body = pdf(v.file("cache/合成.pdf"), TITLE, pages=12, edition="2022年版").read_bytes()
    url = "https://media.keben.app/" + hashlib.sha256(body).hexdigest() + ".pdf"
    mirror = url.replace("media.", "dl2.")
    data = {
        CATALOG: (HEAD + LINK * 2).encode(),
        ADDRESS: detail(),
        BUTTON: dump(dict(downloadUrl=url)).encode(),
        url: mirror,
        mirror: body,
    }
    calls = []

    def respond(req):
        u = str(req.url)
        calls.append(u)
        t = data[u]
        if isinstance(t, int):
            return httpx.Response(t)
        if isinstance(t, str):
            return httpx.Response(302, headers={"Location": t})
        return httpx.Response(200, content=t)

    monkeypatch.setattr(
        book_index, "make_client", lambda cfg: httpx.Client(transport=httpx.MockTransport(respond))
    )
    return data, calls, url, mirror


def test_list_read_seal_and_repeat_delivery(v, monkeypatch):
    data, calls, url, mirror = mock(v, monkeypatch)
    args = dict(sections=[SLUG])
    for _ in range(2):
        r, code = book_index.workflow(v, TERM, refresh=True, **args)
        assert not code and r["entries"] == 1
    assert calls == [CATALOG] * 2 and kb.readback(v, SLUG, TERM)[CODE]["line"] == 1
    assert (
        v.scalar(
            "select count(*) from candidate where source_id=? and access='viewer_only'", (kb.SOURCE,)
        )
        == 1
    )
    r, code = book_index.workflow(v, TERM, refresh=True, detail=CODE, **args)
    assert not code and r["detail"]["card"] and r["detail"]["offered"]
    assert calls[-1] == ADDRESS and BUTTON not in calls
    calls.clear()
    offline, code = book_index.workflow(v, TERM, detail=CODE, offline=True, **args)
    assert not code and offline == dict(r, network_bytes=0) and not calls
    monkeypatch.setattr(
        priority_jobs, "workflow", lambda *a, **kw: (dict(path="local", analysis={}, index={}), 0)
    )
    r, code = book_index.workflow(v, TERM, detail=CODE, receive_book=True, **args)
    assert not code and r["delivery"]["state"] == "saved" and calls == [ADDRESS, BUTTON, url, mirror]
    h = r["delivery"]["sha256"]
    path = v.file(archive.object_path(h, "pdf"))
    assert digest(path) == h and not book_index.cache(v, url).exists()
    assert v.scalar("select count(*) from acquisition where hash=?", (h,)) == 1
    assert v.scalar("select count(*) from candidate where source_id=?", (kb.SOURCE,)) == 2
    assert priority.rebuild(v, TERM)["tiers"] == {"P1": 1}
    calls.clear()
    r, code = book_index.workflow(v, TERM, offline=True, detail=CODE, receive_book=True, **args)
    assert not code and r["delivery"]["state"] == "existing" and not calls
    assert v.scalar("select count(*) from acquisition where hash=?", (h,)) == 1
    data[CATALOG] = b"<b>empty</b>"
    r, code = book_index.workflow(v, TERM, refresh=True, **args)
    assert code == 2 and r["errors"] and CODE in kb.readback(v, SLUG, TERM)
    v.setmeta("paused", "1")
    with pytest.raises(Pause):
        book_index.workflow(v, TERM, refresh=True, **args)


def test_page_changes_access_limits_and_redirects(v, monkeypatch):
    data, calls, url, mirror = mock(v, monkeypatch)
    args = dict(sections=[SLUG], detail=CODE, refresh=True, receive_book=True)
    data[CATALOG] = 403
    assert book_index.workflow(v, TERM, **args)[1] == 4
    assert calls == [CATALOG]
    data[CATALOG] = (HEAD + LINK).encode()
    data[ADDRESS] = detail().replace(b"<button>", b"<button disabled>")
    assert book_index.workflow(v, TERM, **args)[1] == 2 and BUTTON not in calls
    data[ADDRESS] = detail()
    data[url] = mirror + "?key=1"
    assert book_index.workflow(v, TERM, **args)[1] == 4 and calls[-1] == url
    data[url] = mirror
    data[mirror] = b"wrong file"
    assert book_index.workflow(v, TERM, **args)[1] == 2
    assert not v.scalar("select 1 from acquisition")
    data[BUTTON] = dump(dict(downloadUrl=mirror)).encode()
    assert book_index.workflow(v, TERM, **args)[1] == 2 and calls[-1] == BUTTON
    with pytest.raises(ConfigurationError):
        book_index.workflow(v, TERM, detail=CODE, receive_book=True)
    with pytest.raises(ConfigurationError):
        book_index.workflow(v, TERM, receive_book=True)
    with pytest.raises(ConfigurationError):
        book_index.workflow(v, TERM, sections=[SLUG], detail="../../state")


def test_restricted_pages_receipt_and_retired_book(v, monkeypatch):
    data, calls, url, mirror = mock(v, monkeypatch)
    args = dict(sections=[SLUG], detail=CODE, refresh=True, receive_book=True)
    monkeypatch.setattr(community, "internal_notice", lambda _: [2, 6])
    h = hashlib.sha256(data[mirror]).hexdigest()
    result, code = book_index.workflow(v, TERM, **args)
    assert code == 2 and "内部资料" in result["errors"][SLUG]
    assert kb.excluded(v, h) and not book_index.cache(v, url).exists()
    assert not v.scalar("select 1 from asset")
    assert book_index.workflow(v, TERM, **args)[1] == 2 and calls[-1] == BUTTON


def test_malformed_catalog_detail_and_external_file():
    for invalid in (
        "",
        LINK.replace("六三制", "xx"),
        LINK.replace("/book", "https://evil.example/book"),
        LINK.replace("/book", "../book"),
        LINK + "登录后访问",
        LINK.replace("img", "div"),
        LINK + LINK.replace("试验版", "演示版"),
    ):
        with pytest.raises(ConfigurationError):
            kb.listing(SLUG, (HEAD + invalid).encode())
    entry = kb.listing(SLUG, (HEAD + LINK).encode())[CODE]["entry"]
    original = kb.sheet(entry, detail())
    assert original["publisher"] == PUB and original["pages"] == 12
    changed = detail(publishers=None).replace(f"<dd>{PUB}".encode(), "<dd>未知".encode())
    assert kb.sheet(entry, changed)["publisher"] == ""
    for invalid in (
        detail(id="0000"),
        detail(subject="地理"),
        detail(publishers=None),
        detail(publishers=["甲社"]),
        detail(pages=15),
        detail(system="五四制"),
        detail(editors=[5]),
        detail() + detail(),
        detail() + "仅供预览".encode(),
    ):
        with pytest.raises((ValueError, ConfigurationError)):
            kb.sheet(entry, invalid)
    url = "https://media.keben.app/" + "1" * 64 + ".pdf"
    rule = kb.file_rule(url, dict(allow=["media.keben.app/", "dl2.keben.app/"]))
    mirror = url.replace("media.", "dl2.")
    assert allowed(mirror, rule)
    for address in (
        url + "?token=abc",
        url + "#x",
        url.replace(".pdf", ".html"),
        url + "/x",
        url.replace("https:", "http:"),
        url.replace("media.", "x."),
        url.replace("/1", "/%31"),
    ):
        assert not allowed(address, rule)
        with pytest.raises((ValueError, ConfigurationError)):
            kb.published(dump(dict(downloadUrl=address)).encode())
    with pytest.raises(ConfigurationError):
        kb.published(dump(dict(downloadUrl=url, primaryUrl=mirror)).encode())
    obs = dict(hash="1" * 64, basis="p2 书名页", unit="世界历史")
    with pytest.raises(ConfigurationError):
        kb.identified(original, obs)
    rec = dict(original, stage="初中", subject="历史", system="五四制", volume="第一册", title="历史")
    result = kb.identified(rec, obs)
    assert result["grade"] == "" and "世界历史" in result["title"] and rec["title"] == "历史"
    with pytest.raises(ConfigurationError):
        kb.identified(result, dict(obs, unit="中国历史"))


def test_split_inclusive_grade_ranges_and_copublishers():
    from deeparchive import priority_match as pm

    first = "甲出版社"
    second = "乙出版社"
    base = ("初中", "物理", first, "六三", 8)
    a = dict(unit="八年级上册至九年级下册", author="张某")
    b = dict(unit="八年级全一册九年级全一册", author="李某")
    assert revision.match({base: [a, b]}, (*base, "上册", "")) == [a]
    assert revision.match({base: [a, b]}, (*base, "全一册", "")) == [b]
    s = "六年级上册至八年级下册九年级全一册"
    assert revision.volumes(s, 7) == {"上册", "下册"}
    assert revision.volumes(s, 9) == {"全一册"}
    assert not revision.volumes(s + "错误", 7)
    assert not revision.volumes("八年级上册至六年级下册", 8)
    assert revision.house("教育科学出版社、某市教育研究院\n教育科学出版社") == "教育科学出版社"
    assert not revision.house("教育科学出版社、外语教学与研究出版社\n教育科学出版社")
    labels = {("初中", "物理", "六三", 8, "上册", first): {first + "、" + second: "p2"}}
    card = dict(
        title="物理八年级上册",
        publisher=first,
        subject="物理",
        stage="初中",
        grade="八年级",
        volume="上册",
    )
    assert pm.normalized_publisher(card, labels)["publisher"] == first + "、" + second
    assert not pm.normalized_publisher(dict(card, volume="全一册"), labels)
