"""公开目录只接收同源、已发布的整册。数据为合成文件。"""

import hashlib

import httpx
import pytest

from deeparchive import archive, book_index, community, personal, priority_jobs
from deeparchive import sun_library as lib
from deeparchive.demo import TERM, pdf
from deeparchive.fetch import allowed
from deeparchive.storage import ConfigurationError, atomic, digest, dump, parse

CODE = "a0000000-1234-4456-ba98-123456789012"


def sample(body=b"demo"):
    target = dict(
        title="普通高中教科书·数学必修第一册",
        label="某版",
        subject="数学",
        stage="高中",
        publisher="示例出版社",
        state="missing",
        system="普通高中",
        volume="必修第一册",
        grade="",
        id="demo",
    )
    prefix = hashlib.sha256(body).hexdigest()[:12]
    ed = "cn-" + CODE + "-" + prefix
    book = dict(
        edition_id=ed,
        region="CN",
        edition_label=target["label"],
        status="active",
        platform_current=True,
        provenance="platform-current",
        holding="sun",
        pages=12,
        bytes=len(body),
        **{k: target[k] for k in ("title", "publisher", "subject", "stage")},
    )
    local = dict(
        kind="vps",
        label="本站",
        same_origin=True,
        available=True,
        previewable=True,
        url=f"/files/pdf/{ed}/{prefix}/demo.pdf?download=1",
        **{k: book[k] for k in ("edition_id", "edition_label", "platform_current", "pages", "bytes")},
    )
    row = dict(
        book,
        row_id=ed,
        source_id=CODE,
        previewable=True,
        size_bytes=len(body),
        sources=[dict(kind="external", label="在线阅读", url="https://example.invalid/"), local],
    )
    downloads = lib.download_url("高中", "数学", 0)
    data = {
        lib.RELEASE: dict(schema="sun-catalog-v1", available=True, counts=dict(preview_cards=1)),
        lib.edition_url(0): dict(editions=[book], offset=0, total=1, limit=lib.BROWSE),
        downloads: dict(downloads=[row], offset=0, total=1, limit=lib.BATCH),
    }
    for value in data.values():
        value["release_id"] = "mock-release"
    return data, book, row, local, {CODE: target}


def read(data, goals):
    return lib.catalog(lambda u: dump(data[u]).encode(), goals)


def test_follow_each_page_only_with_matching_release():
    data, b, row, s, goals = sample()
    data[lib.RELEASE]["counts"]["preview_cards"] = lib.BROWSE + 1
    first = data[lib.edition_url(0)]
    first.update(editions=[dict(edition_id=str(i)) for i in range(lib.BROWSE)], total=lib.BROWSE + 1)
    data[lib.edition_url(lib.BROWSE)] = dict(first, editions=[b], offset=lib.BROWSE)
    url = lib.download_url("高中", "数学", 0)
    data[url].update(downloads=[dict(row_id=str(i)) for i in range(lib.BATCH)], total=lib.BATCH + 1)
    last = lib.download_url("高中", "数学", lib.BATCH)
    data[last] = dict(data[url], downloads=[row], offset=lib.BATCH)
    offer = read(data, goals)["demo"]
    assert offer["url"] == lib.HOME + s["url"] and offer["directory_url"] == last
    assert offer["line"] == 1 and offer["index_url"] == lib.edition_url(lib.BROWSE)
    data[last]["release_id"] = "later"
    with pytest.raises(ConfigurationError):
        read(data, goals)


@pytest.mark.parametrize(
    "change",
    [
        "empty",
        "duplicate",
        "stale",
        "buttons",
        "changed",
        "not-current",
        "external",
        "preview",
        "label",
        "publisher",
        "number",
        "wrong-pages",
        "different-size",
        "unavailable",
        "proxy",
        "pending",
        "version",
    ],
)
def test_fail_closed_on_drift_and_unavailable_download(change):
    data, b, row, s, goals = sample()
    d = data[lib.edition_url(0)]
    if change == "empty":
        d.update(total=0, editions=[])
    if change == "duplicate":
        d.update(total=2, editions=[b, b])
    if change == "stale":
        b["newer_edition_id"] = "x"
    if change == "buttons":
        row["sources"].append(s)
    if change == "changed":
        d["offset"] = 1
    if change == "not-current":
        s["platform_current"] = False
    if change == "external":
        s["same_origin"] = False
    if change == "preview":
        b["provenance"] = "derived"
    if change == "label":
        b["edition_label"] = "其他版"
    if change == "publisher":
        goals[CODE]["publisher"] = "其他出版者"
    if change == "number":
        row["source_id"] = "other"
    if change == "wrong-pages":
        s["pages"] = 11
    if change == "different-size":
        row["size_bytes"] += 1
    if change == "unavailable":
        s["available"] = False
    if change == "proxy":
        s["kind"] = "proxy"
    if change == "pending":
        data[lib.RELEASE]["pending_error"] = "blocked"
    if change == "version":
        data[lib.RELEASE]["schema"] = "renamed"
    with pytest.raises(ConfigurationError):
        read(data, goals)


@pytest.mark.parametrize(
    "name",
    [
        "foo/bar.pdf",
        "..%2fb.pdf",
        "%252fabc.pdf",
        "%5cout.pdf",
        "a?url=.pdf",
        "abc.pdf#x.pdf",
        "%2e%2e.pdf",
        "foo.exe",
        "a%00b.pdf",
        "%ff.pdf",
    ],
)
def test_filename_not_derived(name):
    _, b, row, s, _ = sample()
    s["url"] = s["url"].replace("demo.pdf", name)
    with pytest.raises(ConfigurationError):
        lib.pair(b, row)


def install(v, monkeypatch):
    body = pdf(v.file("cache/demo.pdf"), "合成整册", pages=12).read_bytes()
    data, b, row, s, goals = sample(body)
    mapping = {u: dump(x).encode() for u, x in data.items()}
    url = lib.HOME + s["url"]
    mapping[url] = body
    calls = []

    def respond(req):
        u = str(req.url)
        calls.append(u)
        result = mapping[u]
        if isinstance(result, int):
            return httpx.Response(result)
        if isinstance(result, str):
            return httpx.Response(302, headers={"location": result})
        return httpx.Response(200, content=result)

    monkeypatch.setattr(lib, "goals", lambda v, t: goals)
    monkeypatch.setattr(
        lib, "make_client", lambda cfg: httpx.Client(transport=httpx.MockTransport(respond))
    )
    monkeypatch.setattr(
        priority_jobs, "workflow", lambda *a, **kw: (dict(path="test", analysis={}, index={}), 0)
    )
    return calls, mapping, url, goals[CODE]


def test_collect_skip_existing_and_readback(v, monkeypatch):
    calls, mapping, url, goal = install(v, monkeypatch)
    goal["state"] = "current"
    r, rc = lib.workflow(v, TERM, refresh=True, collect=True)
    assert rc == 0 and url not in calls and r["states"] == {"alternative": 1}
    assert not allowed(url + "0", lib.rule(lib.policy_for(v), url))
    calls.clear()
    r, rc = lib.workflow(v, TERM, updates=True, offline=True)
    assert rc == 0 and not calls and r["selected"] == 1
    r, rc = lib.workflow(v, TERM, updates=True, collect=True)
    h = hashlib.sha256(mapping[url]).hexdigest()
    assert rc == 0 and r["saved"] == [h] and calls == [url]
    assert digest(v.file(archive.object_path(h, "pdf"))) == h and not book_index.cache(v, url).exists()
    r, rc = lib.workflow(v, TERM, collect=True, updates=True)
    assert r["states"] == {"known": 1} and not rc and calls == [url]
    assert v.scalar("SELECT count(*) FROM acquisition WHERE hash=?", (h,)) == 1
    item = lib.saved(v, TERM)["demo"]
    with pytest.raises(ConfigurationError):
        lib.store_one(v, TERM, dict(item, size=2), v.file("cache/demo.pdf"))
    p = v.file(v.scalar("SELECT path FROM snapshot WHERE source_id=? LIMIT 1", (lib.SOURCE,)))
    atomic(p, b"changed")
    with pytest.raises(ConfigurationError):
        lib.saved(v, TERM)


@pytest.mark.parametrize("response", [403, 429, "https://example.invalid/other", b"<html>login</html>"])
def test_bad_response_never_archived(v, monkeypatch, response):
    calls, mapping, url, _ = install(v, monkeypatch)
    mapping[url] = response
    result, rc = lib.workflow(v, TERM, refresh=True, collect=True)
    assert rc in (2, 4) and result["errors"] and calls[-1] == url
    if response in (403, 429):
        assert rc == 4
    assert not v.scalar("SELECT count(*) FROM acquisition")


def test_watermark_requires_personal_use_keeps_scope(v, monkeypatch):
    calls, mapping, url, _ = install(v, monkeypatch)
    monkeypatch.setattr(community, "internal_notice", lambda _: [2, 4])
    r, rc = lib.workflow(v, TERM, refresh=True, collect=True)
    assert rc == 4 and r["errors"] and not r["saved"] and not book_index.cache(v, url).exists()
    calls.clear()
    r, rc = lib.workflow(v, TERM, collect=True)
    assert not calls and r["states"] == {"restricted": 1}
    personal.enable(v, TERM, "本人学习，不外传")
    r, rc = lib.workflow(v, TERM, collect=True)
    assert rc == 0 and len(r["saved"]) == 1 and calls == [url]
    info = parse(v.scalar("SELECT detail FROM candidate WHERE source_id=?", (lib.SOURCE,)))
    assert (
        info["personal_only"]
        and info["internal_pages"] == [2, 4]
        and personal.SCOPE in info["use_scope"]
    )
    assert parse(v.meta("personal:object:" + r["saved"][0]))["pages"] == [2, 4]
