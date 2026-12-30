"""静态目录跟踪、同名教材消歧。禁止让目录引导访问阅读器、脚本或教材。"""

import hashlib

import httpx
import pytest

from deeparchive import priority, priority_match, priority_reports, sources
from deeparchive import reading_links as rl
from deeparchive.demo import TERM
from deeparchive.storage import ConfigurationError, dump

GROUP = rl.HOME + "sannianji-shang/"
HTML = '<meta charset="utf-8"><h1>三年级上册电子课本</h1>'
MAIN = (
    HTML
    + '<a href="./sannianji-shang/">年级目录</a><a href="//foo.invalid/keben/sannianji-shang/">忽略</a>'
    + '<a href="/keben/gaozhong/xinxi-jishu/">其他科</a><a href="/keben/sannianji-shang/?x=1">参数</a>'
).encode()
X = "00000000-1111-2222-3333-444444444444"
Y = "00000000-1111-2222-3333-555555555555"
LABEL = "演示版"
T = "（根据2022年版课程标准修订）义务教育教科书·英语 三年级上册"
P = "演示出版社"


def detail(pid, sub="tchMaterial"):
    return (
        rl.DETAIL
        + "?contentType=assets_document&contentId="
        + pid
        + "&catalogType=tchMaterial&subCatalog="
        + sub
    )


def link(pid, *, title=T, press=P):
    return (
        "<li><p>"
        + title
        + "</p><p>"
        + LABEL
        + " · "
        + press
        + '</p><a href="'
        + detail(pid)
        + '">国家平台</a></li>'
    )


def ref(pid, editor):
    return {
        "subject": "english",
        "stage": "primary",
        "volume_label": "三年级上册",
        "source_url": detail(pid, "dzjc"),
        "publisher": P,
        "content_id": pid,
        "source_edition": LABEL + "（主编：" + editor + "）",
    }


def cards():
    return {
        1: [
            dict(
                id=str(i),
                title=T,
                publisher=P,
                label=LABEL + "（主编：" + x + "）",
                grade="三年级",
                editor=x,
                volume="上册",
                subject="英语",
                stage="小学",
                system="六三",
                book_key=dump([str(i)]),
                source_ref="https://example.invalid/",
            )
            for i, x in enumerate(("甲一", "乙二"))
        ]
    }


def encoded(items):
    return dump(dict(schema=1, provider="smartedu", books=items)).encode()


def test_non_unique_book_title_never_uses_order_or_spacing():
    items = rl.rows(GROUP, (HTML + link(Y, title=T.replace(" ", "")) + link(X) + link(X)).encode())
    assert not rl.resolve(cards(), items, {})
    data = encoded([ref(X, "甲一"), ref(Y, "乙二")])
    authors = rl.editors(
        data, {"url": "https://example.invalid/ref", "sha256": hashlib.sha256(data).hexdigest()}
    )
    result = rl.resolve(cards(), items, authors)
    assert result["0"]["platform_id"] == X and result["1"]["platform_id"] == Y
    assert result["0"]["line"] == 2 and result["1"]["cross"]["line"] == 2
    assert not rl.resolve(cards(), items[:1], {})
    authors[Y]["unit"] = "三年级下册"
    assert list(rl.resolve(cards(), items, authors)) == ["0"]
    with pytest.raises(ConfigurationError):
        rl.resolve(cards(), items + [dict(items[0], title=T.replace("英语", "日语"))], authors)
    with pytest.raises(ConfigurationError):
        rl.editors(
            data + b" ",
            {"url": "https://example.invalid/ref", "sha256": hashlib.sha256(data).hexdigest()},
        )
    with pytest.raises(ConfigurationError):
        body = encoded([ref(X, "甲一"), ref(X, "乙二")])
        rl.editors(
            body, {"url": "https://example.invalid/ref", "sha256": hashlib.sha256(body).hexdigest()}
        )


@pytest.mark.parametrize(
    "html",
    [
        "",
        HTML,
        HTML + link(X).replace("basic.smartedu.cn", "basic.smartedu.cn.example.invalid"),
        HTML + link(X).replace("tchMaterial&sub", "tchMaterial&contentId=" + X + "&sub"),
        HTML + link(X).replace("assets_document", "other"),
        HTML + link(X).replace("· " + P, ""),
        HTML + link(X).replace("https:", "http:"),
        HTML + "<input type=password>" + link(X),
        HTML + link(X).replace("<li>", "<div>"),
        "<h1>请登录</h1>" + link(X),
        HTML + link(X).replace(X, "bad"),
        HTML + link(X).replace(X, X + "#invalid"),
    ],
)
def test_changed_blocked_or_unsafe_page(html):
    with pytest.raises(ConfigurationError):
        rl.rows(GROUP, html.encode())


def fake(v, monkeypatch):
    v.setmeta("priority.enabled", "1")
    for c in cards()[1]:
        cid = sources.candidate(
            v, "NAT-01", c["source_ref"] + c["id"], T, "student", "full", TERM, access="metadata_only"
        )
        v.add(
            "reader_card",
            id=c["id"],
            term=TERM,
            source_id="NAT-01",
            entry_key=c["id"],
            candidate_id=cid,
            source_ref=c["source_ref"],
            title=T,
            publisher=P,
            stage="小学",
            subject="英语",
            volume="上册",
            system="六三",
            fields=dump(c),
        )
    v.db.commit()
    monkeypatch.setattr(priority_match, "goals", lambda *a: cards())
    policy = sources.policy_for(v, rl.CROSSWALK)
    body = encoded([ref(X, "甲一"), ref(Y, "乙二")])
    policy["sha256"] = hashlib.sha256(body).hexdigest()
    sources.register(v, policy)
    monkeypatch.setattr(sources, "seed", lambda v: None)
    payload = {rl.HOME: MAIN, GROUP: (HTML + link(Y) + link(X)).encode(), policy["url"]: body}
    calls = []

    def get(req):
        u = str(req.url)
        calls.append(u)
        val = payload[u]
        if isinstance(val, int):
            return httpx.Response(val)
        if isinstance(val, str):
            return httpx.Response(302, headers={"location": val})
        return httpx.Response(200, content=val)

    monkeypatch.setattr(rl, "make_client", lambda *_: httpx.Client(transport=httpx.MockTransport(get)))
    return calls, payload


def test_read_only_repeat_refresh_relative_links_no_download(v, monkeypatch):
    calls, data = fake(v, monkeypatch)
    assert rl.discover(MAIN) == [GROUP]
    assert rl.workflow(v, TERM)[1] == 2 and not calls
    for _ in range(2):
        report, code = rl.workflow(v, TERM, refresh=True)
        assert code == 0 and report["located"] == report["by_editor"] == 2
        assert rl.workflow(v, TERM)[0]["network_bytes"] == 0
    assert calls == list(data) * 2
    assert v.scalar("SELECT count(*) FROM snapshot WHERE source_id IN ('INDEX-EG','INDEX-61')") == 3
    assert not v.scalar("select count(*) from asset")
    report = priority_reports.data(v)
    assert report["located_gap"] == 2 and not report["counts"]["P0"]
    assert set(g["reading"]["platform_id"] for g in report["goals"]) == {X, Y}
    assert X in v.file("reports/priority-goals.csv").read_text("utf-8-sig")
    saved = v.meta("reading:" + TERM)
    data[GROUP] = (HTML + link(X)).encode()
    with pytest.raises(ConfigurationError):
        rl.workflow(v, TERM, refresh=True)
    assert v.meta("reading:" + TERM) == saved and rl.workflow(v, TERM)[0]["located"] == 2
    path = v.file(v.scalar("SELECT path FROM snapshot WHERE url=?", (GROUP,)))
    path.write_bytes(b"changed")
    with pytest.raises(ConfigurationError):
        rl.workflow(v, TERM)
    stats = priority.rebuild(v, TERM)
    assert stats["reading_links"] == 0 and stats["reading_error"] and stats["goals"] == 2


@pytest.mark.parametrize(
    "value", [403, "https://example.invalid/page", "https://61me.com/keben/gaozhong/wuli/"]
)
def test_access_limits_and_redirect_do_not_replace_prior_evidence(v, monkeypatch, value):
    calls, data = fake(v, monkeypatch)
    data[GROUP] = value
    _, code = rl.workflow(v, TERM, refresh=True)
    assert code in (2, 4) and calls == [rl.HOME, GROUP]
    assert not v.meta("reading:" + TERM)
