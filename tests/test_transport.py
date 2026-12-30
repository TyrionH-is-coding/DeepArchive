import httpx
import pytest
from conftest import site, title_row

from deeparchive import engine, fetch, jobs, query, sources, survey
from deeparchive.demo import TERM, fake_catalog, pdf
from deeparchive.storage import MIB, Pause, now, parse


def mock(dispatch):
    return httpx.Client(transport=httpx.MockTransport(dispatch), trust_env=False)


def test_A06_source_outcomes_cache_change_and_restart(v):
    p = site(v)
    u = "https://books.example/math.pdf"
    old = pdf(v.file("inbox/甲.pdf"), "数学甲").read_bytes()
    new = pdf(v.file("inbox/乙.pdf"), "数学乙").read_bytes()
    j = sources.offer(v, p, u, "数学甲", TERM, kind="student")
    jobs.start_run(v, TERM, {})

    def request(fn):
        v.sql("UPDATE job SET state='queued' WHERE ref=? AND kind='download'", (j,))
        with mock(fn) as client:
            jobs.drain(v, TERM, client=client)
        return v.one("SELECT * FROM job WHERE kind='download' AND ref=?", (j,))

    def saved(r):
        return httpx.Response(200, content=old, headers={"etag": '"a"', "accept-ranges": "bytes"})

    assert request(saved)["state"] == "done"
    logs = []

    def cached(r):
        logs.append(r.headers.get("if-none-match"))
        return httpx.Response(304)

    assert request(cached)["state"] == "done" and logs == ['"a"']
    assert v.scalar("SELECT count(*) FROM asset") == 1
    err = request(lambda r: httpx.Response(429, headers={"retry-after": "3700"}))
    assert err["state"] == "failed" and err["next_check"] > now(seconds=3600)

    def timeout(r):
        raise httpx.ReadTimeout("模拟")

    assert request(timeout)["error"] == "ReadTimeout"
    assert request(lambda r: httpx.Response(403))["state"] == "restricted"
    assert request(lambda r: httpx.Response(200, content=b"<html>login</html>"))["state"] == "quarantine"
    assert (
        request(lambda r: httpx.Response(200, content=new, headers={"etag": '"b"'}))["state"] == "done"
    )
    assert v.scalar("SELECT count(*) FROM asset") == 2
    assert v.scalar("SELECT count(*) FROM snapshot WHERE previous IS NOT NULL") == 1
    assert v.scalar("SELECT count(*) FROM review WHERE category='revision'") == 1
    assert request(lambda r: httpx.Response(410))["state"] == "gone"
    assert v.scalar("SELECT state FROM candidate WHERE id=?", (j,)) == "local"
    data = {v.file(x["path"]).read_bytes() for x in v.all("SELECT path FROM asset")}
    assert data == {old, new}
    part = v.file("staging/interrupted.part")
    with mock(saved) as c:
        stopped = fetch.transfer(c, u, p, part, fetch.Traffic(v.home, v.cfg, 32))
    assert stopped.status == "paused" and part.read_bytes() == old[:32]
    sent = []

    def wrong(r):
        sent.append(r.headers.get("range"))
        if len(sent) == 1:
            return httpx.Response(
                206, content=b"bad", headers={"etag": '"b"', "content-range": "bytes 32-34/35"}
            )
        return httpx.Response(200, content=new, headers={"etag": '"b"'})

    v.cfg["network"]["retries"] = 2
    with mock(wrong) as c:
        result = fetch.transfer(c, u, p, part, fetch.Traffic(v.home, v.cfg))
    assert sent == ["bytes=32-", None] and result.status == "saved" and part.read_bytes() == new
    assert not fetch.allowed("http://127.0.0.1/file.pdf", p)
    assert not fetch.allowed("https://books.example.evil.example/file.pdf", p)


def synthetic_index(adapter, n, remove=None, heading="教材目录"):
    links = []
    for i in range(n):
        if i == remove:
            continue
        label = (
            ("数学" if i < 16 else "体育教师用书")
            if adapter == "ecnu"
            else ("课程方案" if i == 0 else "数学课程标准")
            if adapter == "moe"
            else "用书目录"
        )
        links.append(f'<a href="/{i}.pdf">{label} {i}</a>')
    return '<meta charset="utf-8"><title>' + heading + "</title><ul>" + "".join(links) + "</ul>"


def test_A13_dynamic_link_counts_and_one_source_down(v):
    pages = {}
    policies = {}
    for i, (sid, adapter, n) in enumerate(
        [
            ("ECNU-01", "ecnu", 29),
            ("CN-01", "moe", 17),
            ("SH-01", "sh", 1),
            ("QD-01", "qd", 1),
            ("FAIL", "index", 0),
        ]
    ):
        p = site(v, sid, f"site{i}.example", adapter=adapter, baseline=n)
        policies[sid] = p
        pages[p["url"]] = synthetic_index(adapter, n)
        v.enqueue("page", TERM, sid, {"url": p["url"]}, source=sid)
    data = pdf(v.file("inbox/仿真.pdf"), "合成数据").read_bytes()

    def serve(r):
        if str(r.url) == policies["FAIL"]["url"]:
            return httpx.Response(503)
        return httpx.Response(200, content=pages.get(str(r.url), data))

    jobs.start_run(v, TERM, {})
    with mock(serve) as c:
        jobs.drain(v, TERM, client=c)
    by = query.reconciliation(v, TERM)
    assert [by[k]["candidates"] for k in query.INITIAL] == [29, 17, 1, 1]
    assert by["ECNU-01"]["kinds"] == {"student": 16, "teacher": 13}
    assert by["CN-01"]["kinds"] == {"standard": 16, "plan": 1}
    assert sum(r["requested"] for r in by.values()) == 48 and sum(r["local"] for r in by.values()) == 48
    assert v.scalar("SELECT status FROM source WHERE id='FAIL'") == "failed"
    p = policies["ECNU-01"]
    pages[p["url"]] = synthetic_index("ecnu", 31, remove=5)
    v.enqueue("page", TERM, "ECNU-01", {"url": p["url"]}, source="ECNU-01", reopen=True)
    with mock(serve) as c:
        jobs.drain(v, TERM, client=c)
    delta = parse(
        v.scalar("SELECT detail FROM change_event WHERE kind='index.diff' ORDER BY seq DESC LIMIT 1")
    )
    assert len(delta["added"]) == 2 and len(delta["removed"]) == 1
    assert query.reconciliation(v, TERM)["ECNU-01"]["local"] == 31
    assert v.scalar("SELECT count(*) FROM review WHERE category='index' AND reason LIKE '%基线%'")


def test_A15_aliases_website_changes_and_missing_publisher_evidence(v, monkeypatch):
    from deeparchive import catalog

    jobs.start_run(v, TERM, {})
    name, alias = "星河教育出版社", "星河版"
    v.add("publisher", name=alias, basis="row:1", checked=now(), outcome="旧记录")
    v.add("publisher", name=name, basis="row:2", checked=now(), outcome="未核官网")
    old = v.enqueue("publisher_lookup", TERM, alias)
    p = {"name": name, "entry": "https://books.example/a/", "evidence": "https://books.example/about"}
    registry = {alias: p, name: p}
    monkeypatch.setattr(catalog, "publishers", lambda: registry)
    monkeypatch.setattr(survey, "publishers", lambda: registry)
    survey.plan_publishers(v, TERM)
    assert v.scalar("SELECT state FROM job WHERE id=?", (old,)) == "superseded"
    rows = list(catalog.publisher_ledger(v))
    assert len(rows) == 1 and rows[0]["aliases"] == {alias: "row:1"}
    assert rows[0]["basis"] == "row:2" and rows[0]["website_basis"] == p["evidence"]
    assert rows[0]["checked"] is None
    seen = []

    def dispatch(r):
        seen.append(str(r.url))
        return httpx.Response(200, text='<meta charset="utf-8"><title>星河教育出版社</title>')

    with mock(dispatch) as c:
        jobs.drain(v, TERM, client=c)
        survey.plan_publishers(v, TERM)
        jobs.drain(v, TERM, client=c)
        assert seen == ["https://books.example/a/"]
        assert next(catalog.publisher_ledger(v))["checked"]
        p["entry"] = "https://books.example/b/"
        survey.plan_publishers(v, TERM)
        assert not next(catalog.publisher_ledger(v))["checked"]
        jobs.drain(v, TERM, client=c)
    assert seen == ["https://books.example/a/", "https://books.example/b/"]
    assert v.scalar("SELECT count(*) FROM publisher") == 2
    assert query.status(v)["publishers"] == {"planned": 1, "attempted": 1, "unknown": 0}


def test_A15_national_actual_probes_delegations_and_publishers(v):
    jobs.start_run(v, TERM, {})
    survey.plan_regions(v, TERM)
    assert v.scalar("SELECT count(*) FROM survey") == 66
    assert not v.scalar("SELECT count(*) FROM survey WHERE checked IS NOT NULL")
    parent = v.one("SELECT * FROM survey WHERE layer='province' LIMIT 1")
    v.file("inbox/delegations.csv").write_text(
        "parent,region,agency,entry,basis\n"
        + parent["region"]
        + ",星海市,示例教育局,https://city.example/books/,上级文件第2页\n",
        encoding="utf-8",
    )
    queried = []

    def dispatch(r):
        queried.append(str(r.url))
        body = '<meta charset="utf-8"><title>公开入口</title>'
        if str(r.url) == parent["entry"]:
            body += "2030年中小学教材由各市自行公布"
        return httpx.Response(200, text=body)

    fake_catalog(v, [title_row(publisher="新发现的星海出版社")])
    survey.plan_publishers(v, TERM)
    batch = jobs.Batches(v)
    with mock(dispatch) as c:
        for _step in range(2):
            jobs.drain(v, TERM, client=c)
            engine.local_queue(v, TERM, engine.SURVEY, batch)
    assert len(queried) >= 34
    assert v.scalar("SELECT count(*) FROM survey WHERE parent IS NULL AND checked IS NOT NULL") == 66
    assert (
        v.scalar(
            "SELECT count(*) FROM survey WHERE parent IS NOT NULL AND checked IS NOT NULL AND region='星海市'"
        )
        == 2
    )
    assert v.scalar("SELECT count(*) FROM discovery_attempt WHERE scope='survey'") == 68
    assert v.scalar("SELECT checked FROM publisher WHERE name='新发现的星海出版社'")
    assert v.scalar("SELECT count(*) FROM publisher WHERE checked IS NULL") == 0
    assert query.Library(v).coverage()["national_rate"] is None


def test_A16_continuous_batches_budget_over_500_mib_and_restart(v, monkeypatch):
    p = site(v)
    jobs.start_run(v, TERM, {})
    sample = pdf(v.file("inbox/样本.pdf"), "星海试读").read_bytes()
    for i in range(125):
        sources.offer(v, p, f"https://books.example/{i}.pdf", f"示例教材{i}", TERM, kind="student")

    def handler(r):
        if r.url.path == "/37.pdf":
            return httpx.Response(403)
        return httpx.Response(200, content=sample, headers={"etag": '"one"', "accept-ranges": "bytes"})

    with mock(handler) as client:
        result = jobs.drain(v, TERM, client=client)
    assert sum(result.values()) == 125 and result["restricted"] == 1
    counts = [
        sum(parse(r["detail"])["counts"].values())
        for r in v.all("SELECT detail FROM change_event WHERE kind='batch.closed' ORDER BY seq")
    ]
    assert counts == [50, 50, 25]
    assert (
        v.scalar(
            "SELECT count(*) FROM job WHERE state='restricted' AND error IS NOT NULL AND next_check IS NOT NULL"
        )
        == 1
    )
    t = fetch.Traffic(v.home, v.cfg)
    chunk = bytes(4 * MIB)
    for _ in range(130):
        assert t.claim("big", chunk) == len(chunk)
    assert t.total == 520 * MIB and t.max_bytes is None
    with pytest.raises(Pause):
        t.reserve("huge", 10**18)
    t.release("big")
    u = "https://books.example/new.pdf"
    part = v.file("staging/big.part")
    with mock(handler) as c:
        assert fetch.transfer(c, u, p, part, fetch.Traffic(v.home, v.cfg, 150)).status == "paused"
    assert part.stat().st_size == 150
    ranges = []

    def resume(r):
        ranges.append((r.headers.get("if-range"), r.headers.get("range")))
        return httpx.Response(
            206,
            content=sample[150:],
            headers={"etag": '"one"', "content-range": f"bytes 150-{len(sample) - 1}/{len(sample)}"},
        )

    with mock(resume) as c:
        assert fetch.transfer(c, u, p, part, fetch.Traffic(v.home, v.cfg)).status == "saved"
    assert ranges == [('"one"', "bytes=150-")] and part.read_bytes() == sample
    for n in (1, 2):
        pdf(v.file(f"inbox/{n}.pdf"), "预算" + str(n))
        sources.offer(v, p, f"https://books.example/limited{n}.pdf", f"预算{n}", TERM, kind="student")

    def limited(r):
        name = r.url.path.removeprefix("/limited")
        return httpx.Response(200, content=v.file("inbox/" + name).read_bytes())

    with mock(limited) as c, pytest.raises(Pause):
        jobs.drain(v, TERM, client=c, max_files=1)
    assert len(jobs.due(v, TERM, jobs.NETWORK)) == 1
    with mock(limited) as c:
        jobs.drain(v, TERM, client=c)
    assert not jobs.due(v, TERM, jobs.NETWORK)


def test_A23_interrupt_reports_and_requeue_no_false_success(v, monkeypatch):
    p = site(v)
    for func, owner in (
        ("queue_seed", sources),
        ("plan_regions", survey),
        ("plan_publishers", survey),
        ("plan_search", engine),
    ):
        monkeypatch.setattr(owner, func, lambda *args: None)
    for i in range(2):
        sources.offer(v, p, f"https://books.example/{i}.pdf", f"模拟教材{i}", TERM, kind="student")
    data = [pdf(v.file(f"cache/{i}.pdf"), "模拟教材" + str(i)).read_bytes() for i in range(2)]

    def respond(r):
        return httpx.Response(200, content=data[int(r.url.path[1])])

    with mock(respond) as client:
        assert engine.pipeline(v, TERM, client=client, max_files=1) == 4
        run = v.run_id
        interrupted = parse(v.file("reports/latest/acceptance.json").read_text("utf-8"))
        assert interrupted["exit_code"] == 4 and interrupted["run_id"] == run
        assert interrupted["results"]["cycle"]["status"] == "partial"
        assert (
            v.scalar("SELECT state FROM run WHERE id=?", (run,)) == "paused"
            and query.status(v)["due"] > 0
        )
        assert "paused" in v.file("reports/latest/run-summary.md").read_text("utf-8")
        assert v.file("state/handoff.md").exists() and not v.scalar(
            "SELECT count(*) FROM job WHERE state='running'"
        )
        assert engine.pipeline(v, TERM, client=client) == 0
        assert v.scalar("SELECT count(*) FROM asset") == 2 and query.status(v)["due"] == 0
        assert parse(v.file("reports/latest/acceptance.json").read_text("utf-8"))["exit_code"] == 0
        assert parse(v.file(f"reports/runs/{run}/acceptance.json").read_text("utf-8"))["exit_code"] == 4


def test_large_item_paused_but_fitting_download_continues(v):
    p = site(v)
    jobs.start_run(v, TERM, {})
    for name in ("large", "small"):
        sources.offer(v, p, f"https://books.example/{name}.pdf", name, TERM, kind="student")
    sample = pdf(v.file("cache/小册.pdf"), "示例").read_bytes()

    def response(r):
        if "large" in str(r.url):
            return httpx.Response(200, content=b"placeholder", headers={"Content-Length": str(10**18)})
        return httpx.Response(200, content=sample)

    with mock(response) as c, pytest.raises(Pause):
        jobs.drain(v, TERM, client=c)
    assert v.scalar("SELECT count(*) FROM asset") == 1
    assert v.scalar("SELECT count(*) FROM job WHERE state='paused' AND kind='download'") == 1


def test_exact_file_url_reused_across_sources_until_due(v):
    url = "https://books.example/math.pdf"
    content = pdf(v.file("inbox/甲.pdf"), "数学甲").read_bytes()
    calls = []

    def serve(req):
        calls.append(req.url)
        return httpx.Response(200, content=content, headers={"etag": '"a"'})

    jobs.start_run(v, TERM, {})
    with mock(serve) as client:
        for sid in ("A", "B"):
            sources.offer(v, site(v, sid), url, "数学", TERM, kind="student")
            jobs.drain(v, TERM, client=client)
        assert len(calls) == 1
        assert v.scalar("SELECT count(*) FROM asset") == 1
        assert v.scalar("SELECT count(*) FROM acquisition") == 2
        assert v.scalar("SELECT requested FROM run_file WHERE source_id='B'") == 0
        v.sql("UPDATE discovery_attempt SET next_check=?", (now(seconds=-20),))
        sources.offer(v, site(v, "C"), url, "数学", TERM, kind="student")
        jobs.drain(v, TERM, client=client)
        assert len(calls) == 2


def test_nested_book_indexes_and_visible_permission(v):
    p = site(v, adapter="xsc", nav_paths=["/Resource/show/id/"])
    index = (
        '\ufeff\ufeff\ufeff<a href="/Resource/show/id/6"><img></a>'
        '<a href="/Resource/show/id/6">义务教育课程标准实验教科书·语文教学参考书 一年级上册</a>'
        '<a href="/Resource/show/id/9">音乐教科书 六年级下册</a>'
    ).encode()
    info = sources.extract(p, p["url"], index)
    assert len(info["nav"]) == 1
    label, url = info["nav"][0]
    body = f'资源名称：{label} 资源年级：一年级 <a href="/Resource/dlr?id=6&amp;file=Public/Uploads/demo.pdf">下载该资源</a><a href="/abc.pdf">全屏</a>'
    result = sources.extract(p, url, body)
    with pytest.raises(ValueError, match="章节"):
        sources.extract(p, url + "/zid/978", body)
    assert len(result["links"]) == 1 and result["links"][0]["kind"] == "teacher"
    for altered in (
        body.replace("id=6", "id=7"),
        body.replace("下载该资源", "阅读"),
        body + "登录后下载",
    ):
        with pytest.raises(PermissionError):
            sources.extract(p, url, altered)
    p = site(v, adapter="sflep")
    raw = '<h3>义务教育教科书 英语</h3><a href="a.pdf">七年级下册·学生用书</a><a href="b.pdf">七年级下册·一课一练</a>'
    assert [(x["kind"], x["role"]) for x in sources.extract(p, p["url"], raw)["links"]] == [
        ("student", "full"),
        ("exercise", "companion"),
    ]


def test_official_chapters_are_never_a_whole_book(v):
    p = site(v, adapter="xsc", book_index=True, depth=2)
    base = "https://books.example/Resource/show/id/32"
    actual = base + "/zid/9"
    listing = '<a href="/Resource/show/id/32/zid/9">第一单元</a><a href="/Resource/show/id/32/zid/12">第二单元</a>'

    def html(n):
        return (
            f"资源名称：义务教育教科书 数学一年级上册 资源年级：一年级 {listing}"
            f'<a href="/Resource/dlr?id=32&amp;file=Public/Uploads/lesson{n}.pdf">下载该资源</a>'
        )

    calls = []

    def send(r):
        calls.append(str(r.url))
        if str(r.url) == base:
            return httpx.Response(302, headers={"location": actual})
        if "/zid/" in r.url.path:
            return httpx.Response(200, text=html(r.url.path.split("/")[-1]))
        return httpx.Response(
            200, content=pdf(v.file("inbox/" + str(len(calls)) + ".pdf"), str(r.url)).read_bytes()
        )

    v.enqueue("page", TERM, "book", {"url": base, "depth": 1}, source=p["id"])
    jobs.start_run(v, TERM, {})
    with mock(send) as c:
        jobs.drain(v, TERM, client=c)
    assert len(calls) == 5
    assert v.scalar("SELECT count(*) FROM target") == 1
    assert v.scalar("SELECT count(*) FROM acquisition WHERE role='chapter'") == 2
    library = query.Library(v)
    row = next(iter(library.items.values()))
    assert row["sections"] == [{"total": 2, "saved": 2, "missing": []}]
    assert row["has_pdf"] and not row["arrived"] and not row["verified_pdf"]
    assert not library.totals()["student"]
    v.sql("UPDATE asset SET technical='failed' WHERE hash=(SELECT hash FROM acquisition WHERE part=1)")
    assert query.Library(v).items[row["id"]]["sections"][0]["missing"] == [1]


def test_teaching_sets_use_visible_caption_and_group_not_random_object_id():
    url = "https://press.example/read/"
    p = dict(
        adapter="teaching_sets",
        title="课堂电子教材",
        agency="示例社",
        allow=["press.example/read/", "files.example/open/"],
    )
    body = """<meta charset="utf-8"><title>课堂电子教材</title><div class="article-mails">
    <p>示例社</p><p>一、各年级电子教材</p><p>初中 数学新版：</p>
    <p><a title="name.pdf" href="https://files.example/open/token.pdf">初中数学七年级下.pdf</a></p>
    <p><a href="https://files.example/open/token.pdf">重复数学.pdf</a></p>
    <p><a href="https://files.example/private/hidden.pdf">小学英语.pdf</a></p>
    <p>二、各年级配套资源</p><p>初中数学：</p>
    <p><a href="a.pdf">数学教学用书 七下.pdf</a></p>
    <p><a href="b.pdf">数学学生训练手册.pdf</a></p>
    <p>三、其他活动</p><p><a href="c.pdf">无关数学会议.pdf</a></p></div>"""
    links = sources.extract(p, url, body.encode())["links"]
    assert [(a["kind"], a["role"]) for a in links] == [
        ("student", "full"),
        ("teacher", "full"),
        ("exercise", "companion"),
    ]
    assert links[0]["title"] == "初中数学七年级下" and links[0]["detail"]["group"] == "初中数学新版"
    assert links[1]["url"] == url + "a.pdf"
    with pytest.raises(ValueError, match="标题变化"):
        sources.extract(p, url, body.replace("示例社", "无关机构").encode())


def test_science_resource_labels_and_package_identity():
    url = "https://press.example/teaching/"
    policy = dict(
        adapter="science_books", agency="示例社", title="科学教材", allow=["press.example/teaching/"]
    )
    doc = """<meta charset="utf-8"><title>示例社</title>科学教材
    <a href="科学四年级上册.pdf">官网</a>
    <a href="科学学生活动手册二年级上册.pdf">官网</a>
    <a href="科学四年级上册教参.zip">压缩下载</a>
    <a href="科学会议.pdf">无关附件</a>"""
    links = sources.extract(policy, url, doc.encode())["links"]
    assert [a["kind"] for a in links] == ["student", "exercise", "bundle"]
    assert links[2]["detail"]["publication_kind"] == "teacher"
    assert links[0]["title"] == "科学四年级上册"


def test_delegation_requires_fetched_term_notice_and_preserves_stage(v):
    import hashlib

    term = "2026-autumn"
    jobs.start_run(v, term, {})
    sources.seed(v)
    p = sources.policy_for(v, "SH-01")
    survey.plan_regions(v, term)
    assert v.scalar("SELECT count(*) FROM survey WHERE parent IS NOT NULL") == 0

    def notice(excerpt):
        doc = excerpt.encode()
        sha = hashlib.sha256(doc).hexdigest()
        path = v.file(f"snapshots/{sha}.html")
        path.write_bytes(doc)
        response = fetch.Response("done", p["url"], path, sha, len(doc))
        return sources.snapshot(v, p, p["url"], response, "测试用通知", {"excerpt": excerpt})[0]

    notice("2026年秋季，未见教材选用分工")
    survey.plan_regions(v, term)
    assert v.scalar("SELECT count(*) FROM survey") == 66
    snap = notice("2026年秋季 各区教育局应当组织成立 教材选用委员会")
    survey.plan_regions(v, term)
    survey.plan_regions(v, term)
    assert v.scalar("SELECT count(*) FROM survey") == 98
    assert v.scalar("SELECT count(*) FROM job WHERE kind='portal' AND parent IS NOT NULL") == 16
    assert not v.scalar("SELECT count(*) FROM survey WHERE checked IS NOT NULL")
    child = v.one("SELECT * FROM survey WHERE region='上海青浦' AND stage='普通高中'")
    assert sources.policy_for(v, child["source_id"])["proof"]["parent_snapshot"] == snap
    assert v.scalar("SELECT stage FROM survey WHERE id=?", (child["parent"],)) == child["stage"]
    survey.plan_regions(v, "2027-spring")
    assert v.scalar("SELECT count(*) FROM survey WHERE term='2027-spring'") == 66


def test_request_limit_shared_across_aliases_encoded_urls_and_redirects(v):
    p = site(v)
    u = "https://books.example/示例.pdf"
    alias = "https://books.example/second"
    visits = []

    def respond(req):
        visits.append(str(req.url))
        if str(req.url) == alias:
            return httpx.Response(302, headers={"Location": str(httpx.URL(u))})
        return httpx.Response(404)

    traffic = fetch.Traffic(v.home, v.cfg)
    with mock(respond) as c:
        for i, url in enumerate((u, str(httpx.URL(u)), alias)):
            r = fetch.transfer(c, url, p, v.file(f"staging/book-{i}.part"), traffic)
            assert r.status == "gone"
        r = fetch.transfer(c, u, p, v.file("staging/book-4.part"), traffic)
        assert r.status == "failed" and r.attempts == 0 and "三次" in r.error
        assert visits.count(str(httpx.URL(u))) == 3
        fresh = fetch.transfer(c, u, p, v.file("staging/book-5.part"), fetch.Traffic(v.home, v.cfg))
        assert fresh.status == "gone"


def test_failed_alias_reuses_later_verified_response_without_request(v):
    p = site(v, "ALPHA")
    other = site(v, "BETA")
    jobs.start_run(v, TERM, {})
    url = "https://books.example/one.pdf"
    first = sources.offer(v, p, url, "示例数学", TERM, kind="student")
    payload = pdf(v.file("inbox/模拟.pdf"), "示例数学").read_bytes()
    calls = []

    def respond(req):
        calls.append(str(req.url))
        if len(calls) == 1:
            return httpx.Response(400)
        return httpx.Response(200, content=payload)

    with mock(respond) as c:
        jobs.drain(v, TERM, client=c)
        assert v.scalar("select state from candidate where id=?", (first,)) == "failed"
        assert jobs.reuse_failed(v, TERM) == 0
        sources.offer(v, other, url, "同一书目", TERM, kind="student")
        jobs.drain(v, TERM, client=c)
        assert jobs.reuse_failed(v, TERM) == 1
        assert jobs.reuse_failed(v, TERM) == 0
    assert len(calls) == 2
    assert v.scalar("SELECT count(*) FROM asset") == 1
    assert v.scalar("SELECT count(*) FROM acquisition") == 2
    assert v.scalar("select state from candidate where id=?", (first,)) == "local"
    assert v.scalar("select requested from run_file where candidate_id=?", (first,)) == 1
    assert (
        v.scalar("""select json_extract(evidence,'$.attempts') from discovery_attempt
                     where source_id='ALPHA' and outcome='reused'""")
        == 0
    )
    assert v.scalar("select count(*) from discovery_attempt where outcome='failed'") == 1


@pytest.mark.parametrize(
    "status,headers,text,expected",
    [
        (403, {}, b"Access Denied", False),
        (403, {"retry-after": "67"}, b"", True),
        (403, {"WWW-Authenticate": "Basic realm=protected"}, b"", True),
        (403, {"cf-mitigated": "challenge"}, b"", True),
        (403, {}, b"captcha", True),
        (403, {}, "访问过于频繁".encode(), True),
        (401, {}, b"", True),
        (451, {}, b"", True),
    ],
)
def test_source_and_host_restrictions_are_distinct(v, status, headers, text, expected):
    url = "https://download.example.invalid/source/files/vol1.pdf"
    other = url.replace("vol1", "vol2")
    result = fetch.refused(httpx.Response(status, headers=headers, content=text), url)
    assert result.host_limited is expected and not result.headers
    assert result.retry == int(headers.get("retry-after", "0"))
    jobs.remember_hold(v, "first", url, result, "ref", stop_source=True)
    assert jobs.delivery_hold(v, "second", url)["scope"] == "url"
    assert jobs.delivery_hold(v, "first", other)
    assert bool(jobs.delivery_hold(v, "second", other)) is expected
    assert not jobs.delivery_hold(v, "first", url.replace("download.", "other."))


def test_legacy_gate_without_new_evidence_remains_in_force(v):
    from deeparchive.storage import dump

    url = "https://example.invalid/files/book.pdf"
    gate = dict(until=now(days=1), job="absent", evidence="HTTP 403")
    v.setmeta("restricted_host:example.invalid", dump(gate))
    assert jobs.delivery_hold(v, "other", url) == gate
    gate["until"] = now(days=-1)
    v.setmeta("restricted_host:example.invalid", dump(gate))
    assert not jobs.delivery_hold(v, "other", url)
