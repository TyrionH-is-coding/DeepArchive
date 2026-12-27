import os
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
from conftest import native

from deeparchive import api, gitcheck, reports
from deeparchive.demo import fixture
from deeparchive.storage import Vault, dump, uid


def test_A11_git_isolation_worktree_index_and_removed_history(tmp_path):
    repo = tmp_path / "测试仓库 空格"
    repo.mkdir()

    def git(*cmd):
        return native(
            [
                "git",
                "-c",
                "user.email=synthetic@example.invalid",
                "-c",
                "user.name=Example",
                "-c",
                "commit.gpgsign=false",
                *cmd,
            ],
            cwd=repo,
        )

    git("init", "-b", "main")
    code = repo / "正常 程序.py"
    code.write_text("print('demo')\n", encoding="utf-8")
    git("add", "--", code.name)
    assert gitcheck.check(repo)["passed"]
    git("commit", "-m", "initial")
    secret = "gh" + "p_" + "z" * 35
    banned = {
        "空 格.pdf": b"simulated",
        "改名.txt": b"%" + b"PDF-1.6",
        "secret-data.tmp": b"no",
        "测试配置.py": secret.encode(),
        "db.txt": b"SQLite format 3\0",
        "记录.sqlite-wal": b"1",
        "large.txt": b"a" * 1100000,
        ".env.demo": b"bad",
    }
    for n, b in banned.items():
        (repo / n).write_bytes(b)
    git("add", "-f", "--", *banned)
    staged = gitcheck.check(repo, max_mib=1)
    assert not staged["passed"] and set(banned) == {x["path"] for x in staged["errors"]}
    assert secret not in dump(staged)
    git("commit", "-m", "synthetic leak")
    bad = git("rev-parse", "HEAD").strip()
    git("rm", "--", *banned)
    git("commit", "-m", "undo leak")
    assert gitcheck.check(repo)["passed"]
    result = gitcheck.check(repo, history="HEAD", max_mib=1)
    assert result["commits"] == 3 and not result["passed"]
    assert {bad} == {x["commit"] for x in result["errors"]}
    code.write_bytes(b"SQLite format 3\0")
    assert not gitcheck.check(repo)["passed"]
    assert git("remote", "-v").strip() == ""


@contextmanager
def online(home):
    with api.LocalServer(home, 0, offline=True) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(5)


def wait_result(client, admin, action):
    r = client.post("/admin/actions", headers=admin, json=action)
    assert r.status_code == 202, r.text
    key = r.json()["queued"]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        response = client.get("/admin/results/" + key, headers=admin).json()
        if not response.get("pending"):
            assert response.get("ok"), response
            return response["result"]
        time.sleep(0.08)
    pytest.fail("队列未返回结果")


def test_A20_reader_contract_admin_queue_and_byte_guard(home, tmp_path):
    with Vault(home) as v:
        ids, _ = fixture(v)
        rid = v.scalar("SELECT id FROM review WHERE target_id=?", (ids["S3"],))
    with online(home) as server, httpx.Client(base_url=server.origin, trust_env=False, timeout=15) as c:
        read = {"Authorization": "Bearer " + server.reader}
        admin = {"X-Archive-Token": server.admin, "Origin": server.origin}
        assert server.server_address[0] == "127.0.0.1"
        assert c.get("/v1/search").status_code == 401
        assert (
            c.get("/v1/search", headers={"Origin": "https://offsite.example", **read}).status_code == 403
        )
        assert c.get("/v1/search", headers={"Host": "elsewhere.example", **read}).status_code == 403
        assert c.options("/v1/search").status_code == 405
        assert c.get("/v1/search?stage=a&stage=b", headers=read).status_code == 400
        assert c.get("/v1/search?limit=500", headers=read).status_code == 400
        assert c.get("/v1/search?kind=bad", headers=read).status_code == 400
        assert c.get("/v1/items/" + uid(), headers=read).status_code == 404
        assert c.get("/v1/items/invalid", headers=read).status_code == 400
        ret = c.get(
            "/v1/search",
            params={"q": "学生 数学", "term": "2030-autumn", "has_pdf": "true", "limit": 1},
            headers=read,
        )
        assert ret.status_code == 200 and "Access-Control-Allow-Origin" not in ret.headers
        assert ret.json()["total"] == 3
        cursor = ret.json()["cursor"]
        second = c.get(
            "/v1/search",
            params={
                "q": "学生 数学",
                "term": "2030-autumn",
                "has_pdf": "true",
                "limit": 1,
                "cursor": cursor,
            },
            headers=read,
        )
        assert second.json()["items"][0]["id"] != ret.json()["items"][0]["id"]
        item = c.get("/v1/items/" + ids["S1"], headers=read).json()
        assert item["verified_pdf"] and item["evidence"][0]["code"] == "S1"
        assert not any(
            s in dump(item)
            for s in ("demo://", "sha256/", "https://", "/inbox", "sample", "url", "path")
        )
        assert (
            c.get("/v1/items/" + ids["S1"] + "/relations", headers=read).json()["relations"][0]["kind"]
            == "companion"
        )
        cov = c.get("/v1/coverage", params={"kind": "student"}, headers=read).json()
        assert cov["denominator"] == 3 and cov["national_rate"] is None
        assert c.get("/v1/search", params={"edition": "1994年第3版"}, headers=read).json()["message"]
        changes = c.get("/v1/changes?after=0&limit=2", headers=read).json()
        assert (
            len(changes["changes"]) == 2
            and changes == c.get("/v1/changes?after=0&limit=2", headers=read).json()
        )
        seq = changes["cursor"]
        assert c.get(f"/v1/changes?after={seq}", headers=read).json()["changes"][0]["seq"] > seq
        assert c.get("/v1/changes?after=9999999", headers=read).status_code == 410
        assert c.get("/admin/data", headers=read).status_code == 403
        assert (
            c.post(
                "/admin/actions", headers={"X-Archive-Token": server.admin}, json={"action": "pause"}
            ).status_code
            == 403
        )
        assert (
            c.post("/admin/actions", headers=admin, json={"action": "open", "path": "tmp"}).status_code
            == 400
        )
        obj = "/admin/pdf/" + item["files"][0]["id"]
        assert c.get(obj, headers=read).status_code == 403
        assert c.get("/admin/data", headers=admin).status_code == 200
        assert c.get(obj, headers={"Range": "bytes=0-3"}).content == b"%PDF"
        assert c.get(obj, headers={"Range": "bytes=999999-"}).status_code == 416
        assert c.get("/admin/pdf/%2e%2e%2fdata").status_code == 400
        assert c.get(obj + "?path=arbitrary").status_code == 400
        assert c.get("/admin/pdf/" + uid()).status_code in (400, 404)
        assert wait_result(c, admin, {"action": "pause"})["paused"]
        assert c.get("/admin/progress", headers=admin).json()["paused"]
        assert (
            c.get(
                "/v1/search",
                params={
                    "q": "学生 数学",
                    "term": "2030-autumn",
                    "has_pdf": "true",
                    "limit": 1,
                    "cursor": cursor,
                },
                headers=read,
            ).status_code
            == 410
        )
        assert c.get("/admin/review/" + rid, headers=admin).json()["pages"]
        decided = wait_result(
            c, admin, {"action": "decide", "id": rid, "choice": "reject", "reason": "原件版次不同"}
        )
        assert c.get("/admin/review/" + rid, headers=admin).json()["state"] == "resolved"
        wait_result(c, admin, {"action": "undo", "id": decided["decision"], "reason": "演示复原"})
        assert c.get("/admin/review/" + rid, headers=admin).json()["state"] == "open"
        assert not wait_result(c, admin, {"action": "resume"})["paused"]
        worker = server.worker
        if worker:
            worker.join(15)
        assert c.get("/admin/progress", headers=admin).json()["run"]["state"] == "offline"
    with Vault(home, True) as v:
        assert v.scalar("SELECT count(*) FROM decision") == 2


@pytest.mark.skipif(os.name != "nt", reason="Windows Edge 实机")
def test_A20_offline_static_shelf_and_live_review(home):
    from playwright.sync_api import expect, sync_playwright

    with Vault(home) as v:
        ids, _ = fixture(v)
        rid = v.scalar("SELECT id FROM review WHERE target_id=?", (ids["S3"],))
        reports.report(v)
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel=None if os.environ.get("DEEPARCHIVE_TEST_BROWSER") == "chromium" else "msedge",
            headless=True,
            args=[
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--no-first-run",
            ],
        )
        page = browser.new_page(offline=True, viewport={"width": 1280, "height": 800})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        for path in ("reports/latest/index.html", "shelf/index.html"):
            page.goto((home / path).as_uri())
            expect(page.locator("#demo")).to_be_visible()
            page.locator('[data-tab="books"]').click()
            page.locator("#scopeStats summary").click()
            expect(page.locator("#scopeData")).to_contain_text("合计")
            page.locator("#types .stat").nth(1).click()
            expect(page.locator("#f_status")).to_have_value("verified")
            expect(page.locator("#f_kind")).to_have_value("student")
            expect(page.locator("#found")).to_contain_text("去重 PDF 1 份")
            page.locator("#scopeStats summary").click()
            page.locator("#reset").click()
            page.locator("#q").fill("学生 数学甲")
            page.check("#hasPdf")
            expect(page.locator("#results .booktitle")).to_have_count(1)
            page.locator("#results .booktitle").click()
            expect(page.locator("#drawerBody")).to_contain_text("星野模拟出版社")
            assert "objects/sha256/" in page.locator('#drawerBody a[href$=".pdf"]').first.get_attribute(
                "href"
            )
        page.close()
        with online(home) as server:
            page = browser.new_page(viewport={"width": 1260, "height": 840})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(7000)
            page.goto(server.entry)
            expect(page.locator("#liveControls")).to_be_visible(timeout=12000)
            assert "#" not in page.url
            page.locator('[data-tab="reviews"]').click()
            page.locator("#reviewQuery").fill(rid)
            page.get_by_text("核对证据", exact=True).first.click()
            page.get_by_label("决定", exact=True).select_option("defer")
            page.get_by_placeholder("填写依据与理由").fill("核对示例版权页")
            page.get_by_text("记录决定", exact=True).click()
            expect(page.locator("#drawer")).not_to_be_visible()
            with Vault(home, True) as reader:
                assert reader.scalar("SELECT state FROM review WHERE id=?", (rid,)) == "deferred"
            page.locator("#ingest").click()
            page.locator("#localPath").fill(str(home / "inbox"))
            page.locator("#tryImport").click()
            expect(page.locator("#preview")).to_contain_text("dry_run")
            page.close()
        browser.close()
    assert not errors, errors


def test_reader_responses_and_inventory_match_published_schemas(home, tmp_path):
    import json

    from jsonschema import Draft202012Validator

    from deeparchive import export, query
    from deeparchive.storage import RES

    doc = json.loads((RES / "schemas/openapi.json").read_text("utf8"))
    line_schema = json.loads((RES / "schemas/inventory.json").read_text("utf8"))
    Draft202012Validator.check_schema(line_schema)
    check_line = Draft202012Validator(line_schema)
    inventory = tmp_path / "示例.jsonl"
    with Vault(home) as v:
        ids, _ = fixture(v)
        lib = query.Library(v)
        export.json_lines(inventory, export.inventory(v, lib.items.values()))
    lines = inventory.read_text("utf8").splitlines()
    assert len(lines) > len(lib.items)
    for line in lines:
        check_line.validate(json.loads(line))
    with (
        online(home) as server,
        httpx.Client(base_url=server.origin, trust_env=False, timeout=15) as client,
    ):
        for suffix, name, expected in [
            ("search?limit=2", "Search", 200),
            ("items/" + ids["S1"], "ItemDetail", 200),
            ("items/" + ids["S1"] + "/relations", "Relations", 200),
            ("coverage", "Coverage", 200),
            ("changes?after=0&limit=10", "Changes", 200),
            ("items/" + uid(), "Error", 404),
        ]:
            response = client.get("/v1/" + suffix, headers={"Authorization": "Bearer " + server.reader})
            assert response.status_code == expected
            root = {"components": doc["components"], "$ref": "#/components/schemas/" + name}
            Draft202012Validator(root).validate(response.json())


def test_reader_cache_rechecks_disk_and_committed_changes(home, monkeypatch):
    from deeparchive.query import Library

    with Vault(home) as v:
        ids, _ = fixture(v)
        f = v.file(
            v.scalar(
                "SELECT a.path FROM asset_link l JOIN asset a ON l.hash=a.hash WHERE l.target_id=? LIMIT 1",
                (ids["S1"],),
            )
        )
    original = Library._load
    loads = []

    def count_load(lib):
        loads.append(lib.seq)
        original(lib)

    monkeypatch.setattr(Library, "_load", count_load)
    with online(home) as server, httpx.Client(base_url=server.origin, trust_env=False) as c:
        c.headers["Authorization"] = "Bearer " + server.reader
        route = "/v1/items/" + ids["S1"]
        cursor = c.get("/v1/search?limit=1").json()["cursor"]
        assert c.get(route).json()["verified_pdf"]
        assert c.get("/v1/coverage").json()["denominator"] == 6
        assert len(loads) == 1
        with Vault(home) as v:
            v.sql(
                "UPDATE edition SET title=? WHERE id=(SELECT edition_id FROM target WHERE id=?)",
                ("示例校订", ids["S1"]),
            )
        assert c.get(route).json()["title"] == "示例校订"
        assert len(loads) == 2 and len(set(loads)) == 1
        gone = f.with_name("暂缺.tmp")
        f.rename(gone)
        assert c.get("/v1/search", params={"cursor": cursor, "limit": 1}).status_code == 410
        assert not c.get(route).json()["verified_pdf"]
        gone.rename(f)
        assert c.get(route).json()["verified_pdf"]
        assert len(loads) == 4


def test_empty_reader_token_is_invalid(home):
    from deeparchive.storage import ConfigurationError

    with Vault(home) as v:
        v.file("state/reader.token").write_text("", "ascii")
    with pytest.raises(ConfigurationError, match="令牌"):
        api.LocalServer(home, 0, offline=True)
