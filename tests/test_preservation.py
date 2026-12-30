import json
import stat
import sys
import zipfile
from pathlib import Path

import pymupdf as fitz
import pytest
from conftest import native, site, title_row

from deeparchive import (
    archive,
    backup,
    engine,
    ingest,
    jobs,
    query,
    review,
    shelf,
    sources,
    storage,
    survey,
    verify,
)
from deeparchive.acceptance import acceptance, verified_delivery
from deeparchive.demo import TERM, add_doc, fake_catalog, fake_isbn, fake_source, fixture, pdf
from deeparchive.storage import ConfigurationError, Pause, Vault, digest, dump, now


@pytest.mark.parametrize("private", [False, True])
def test_delivery_requires_explicit_visibility_and_matching_commits(private):
    head = "a" * 40
    record = dict(local=head, remote=head, repository="example/project", private=private, at=now())
    assert verified_delivery(head, record)
    for field in record:
        assert not verified_delivery(head, {k: v for k, v in record.items() if k != field})
    assert not verified_delivery("b" * 40, record)
    assert not verified_delivery(head, record | {"remote": "c" * 40})
    assert not verified_delivery(head, record | {"private": "false"})
    assert not verified_delivery(None, {})


def test_A04_imprint_overlay_and_incomplete_revision_do_not_match_earlier_edition(v):
    with fitz.open() as doc:
        pg = doc.new_page()
        line = "2003年11月第1版2019年10月第2版第8次印刷"
        for overlay in (False, True):
            for i, c in enumerate(line):
                if (i in (14, 17, 23)) == overlay:
                    pg.insert_text(
                        (25 + i * 13, 100 + overlay * 0.2), c, fontname="china-s", fontsize=10
                    )
        assert verify.imprint_lines(pg) == [line]
    target = fake_catalog(v, [title_row(1)])["S1"]
    path = pdf(
        v.file("cache/多次出版.pdf"),
        "学生数学甲",
        isbn=fake_isbn(1),
        edition="2030年第1版 203年1月第2版第次印刷",
    )
    _, sha, _ = add_doc(v, path, "DEMO", "学生数学甲", "student")
    ev = json.loads(v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)))
    assert ev["edition"] == ["2030年第1版"] and verify.conflicting_edition(ev)
    review.match_asset(v, sha)
    assert not query.Library(v).items[target]["verified_pdf"]
    assert v.scalar("SELECT category FROM review WHERE target_id=?", (target,)) == "conflict"


def test_A05_repeated_watermark_does_not_hide_a_scan(v, monkeypatch):
    path = v.file("cache/只有短水印.pdf")
    with fitz.open() as doc:
        for n in range(16):
            pg = doc.new_page()
            pg.insert_text((56, 708), f"模拟出版有限公司资料网 {n}", fontname="china-s")
        doc.save(path)
    requested = []

    def ocr(doc, pages, folder, options, grids):
        requested.extend(pages)
        return {n: "这是一份合成扫描课本的页面文字 " + str(n) for n in pages}

    monkeypatch.setattr(verify, "ocr_pages", ocr)
    ev = verify.inspect_pdf(path, v.home / "cache", v.cfg)
    assert ev["watermark_only_pages"] == 16 and ev["type"] == "scan"
    assert requested == [*range(8), *range(12, 16)]
    assert "扫描课本" in ev["sample"]["1"]
    requested.clear()
    verify.inspect_pdf(path, v.home / "cache", v.cfg, catalog=True)
    assert requested == list(range(16))


def test_A14_reused_same_site_bytes_gain_new_evidence_without_rerunning_ocr(v):
    target = fake_catalog(v, [title_row(1)])["S1"]
    path = pdf(v.file("cache/甲.pdf"), "学生数学甲", isbn=fake_isbn(1))
    first, sha, _ = add_doc(v, path, "DEMO", "学生数学甲", "student")
    review.match_asset(v, sha)
    v.setmeta("rematch", 0)
    second, reused, outcome = add_doc(v, path, "DEMO", "学生数学甲", "student", tag="其他栏目.pdf")
    assert first != second and reused == sha and outcome == "reused"
    assert v.meta("rematch") == "1"
    engine.rematch(v)
    assert v.scalar("SELECT count(*) FROM asset") == 1
    assert v.scalar("SELECT count(*) FROM job WHERE kind='analyze'") == 1
    assert (
        v.scalar("SELECT count(*) FROM asset_link WHERE target_id=? AND match='confirmed'", (target,))
        == 2
    )
    assert query.Library(v).totals()["student"] == 1


def test_A07_crash_lease_and_drive_guard(home, tmp_path, monkeypatch):
    with Vault(home) as v:
        fake_source(v, "DEMO")
        v.remember()
        with pytest.raises(Pause), Vault(home):
            pass
        j = v.enqueue("resolve", TERM, "choice")
        run = jobs.start_run(v, TERM, {})
        jobs.claim(v, v.one("SELECT * FROM job WHERE id=?", (j,)))
        f = pdf(v.file("inbox/恢复.pdf"), "演示恢复")
        cid = sources.candidate(
            v, "DEMO", "demo://book/恢复.pdf", "演示恢复", "student", "full", TERM, access="local_import"
        )
        v.db.commit()

        def lost(*args, **kwargs):
            raise KeyboardInterrupt()

        with monkeypatch.context() as m:
            m.setattr(archive, "snapshot", lost)
            with pytest.raises(KeyboardInterrupt):
                archive.stage_copy(v, f, cid)
        assert list(v.file("staging").glob("*.pending"))
    with Vault(home) as v:
        jobs.start_run(v, TERM, {})
        assert v.scalar("SELECT state FROM run WHERE id=?", (run,)) == "interrupted"
        assert v.scalar("SELECT state FROM job WHERE id=?", (j,)) == "queued"
        assert archive.recover(v) == 1 and archive.recover(v) == 0
        assert v.scalar("SELECT count(*) FROM asset") == 1
        with monkeypatch.context() as m:
            m.setattr(storage, "space", lambda *args: {"available": 0, "floor": 100, "free": 10})
            with pytest.raises(Pause):
                v.room()
    storage.atomic(
        storage.settings(), f'home = {dump(str(tmp_path / "已断开的盘"))}\nuuid = "unknown"\n'
    )
    with pytest.raises(ConfigurationError):
        storage.location()
    assert not (tmp_path / "已断开的盘").exists()
    for path in (storage.ROOT / "vault", storage.ROOT.parent):
        with pytest.raises(ConfigurationError):
            storage.safe_root(path)
    with pytest.raises(ConfigurationError):
        storage.inside(home, "../另一本书")
    with pytest.raises(ConfigurationError):
        storage.inside(home, "file:other")
    if sys.platform == "win32":
        with pytest.raises(ConfigurationError):
            storage.safe_root(r"\\invalid.example\volume")
    storage.atomic(storage.settings(), f'home = {dump(str(home))}\nuuid = "unknown"\n')
    with pytest.raises(ConfigurationError):
        storage.location()


def test_A08_human_override_undo_and_new_evidence(v):
    ids, _ = fixture(v)
    r = v.one("SELECT * FROM review WHERE target_id=? AND category='conflict'", (ids["S3"],))
    rid = r["id"]
    original = review.show(v, rid)["links"]
    with pytest.raises(ConfigurationError):
        review.decide(v, rid, "confirm", " ")
    first = review.decide(
        v, rid, "confirm", "实查合成扉页", operator="examiner", correction={"edition": "2028年第1版"}
    )
    assert query.Library(v).items[ids["S3"]]["verified_pdf"]
    review.undo(v, first, "撤销示范")
    assert review.show(v, rid)["links"] == original
    assert query.Library(v).items[ids["S3"]]["edition"] == "2030年第1版"
    with pytest.raises(ConfigurationError):
        review.undo(v, first, "重复")
    rejection = review.decide(v, rid, "reject", "已知错版")
    review.link(v, r["candidate_id"], r["hash"], ids["S3"], "confirmed", "新目录断言同版")
    assert review.show(v, rid)["links"][0]["match"] == "rejected"
    assert v.scalar("SELECT count(*) FROM review WHERE severity=0 AND category='conflict'")
    review.undo(v, rejection, "重评")
    move = review.decide(v, rid, "reassign", "对照新版本", target=ids["S1"])
    links = {x["target_id"]: x["match"] for x in review.show(v, rid)["links"]}
    assert links == {ids["S3"]: "rejected", ids["S1"]: "confirmed"}
    review.undo(v, move, "实验恢复")
    assert review.show(v, rid)["links"] == original
    assert (
        v.scalar(
            "SELECT count(*) FROM decision WHERE prev IS NOT NULL AND current IS NOT NULL AND operator IS NOT NULL"
        )
        == 6
    )
    assert v.scalar("SELECT count(*) FROM decision WHERE undo_of IS NOT NULL") == 3
    v.sql("UPDATE asset SET technical='failed' WHERE hash=?", (r["hash"],))
    with pytest.raises(ConfigurationError):
        review.decide(v, rid, "confirm", "技术异常不能放行")


def test_A10_backup_incremental_restore_into_empty_folder(v, tmp_path):
    ids, c = fixture(v, True)
    dest = tmp_path / "完整 备份"
    snap = backup.backup(v, dest, True)
    assert snap["objects_copied"] == snap["objects"] == 5 and not snap["independent"]
    assert snap["snapshots_copied"] == 1 and snap["copied"] == 6
    assert backup.backup(v, dest, True)["copied"] == 0
    restored = tmp_path / "新库"
    outcome = backup.restore(dest, restored, snap["id"])
    assert not outcome["activated"] and outcome["objects"] == 5
    with pytest.raises(ConfigurationError):
        backup.restore(dest, restored)
    with Vault(restored, True) as new:
        assert new.scalar("PRAGMA integrity_check") == "ok" and new.uuid == v.uuid
        assert v.all("SELECT * FROM decision") == new.all("SELECT * FROM decision")
        for row in v.all("SELECT path,hash FROM asset"):
            assert digest(new.file(row["path"])) == digest(dest / row["path"]) == row["hash"]
            assert not (dest / row["path"]).samefile(v.file(row["path"]))
            with fitz.open(new.file(row["path"])) as book:
                assert len(book) == 6 and book[1].get_text()
        lib = query.Library(new)
        assert lib.coverage()["verified_pdf"] == c["verified_pdf"]
        assert lib.items[ids["T1"]]["verified_pdf"]
        assert lib.items[ids["S1"]]["companion"] == "paired"
        assert new.file("shelf/index.html").is_file()
        assert new.file("reports/latest/inventory.jsonl").is_file()


def test_A14_before_catalog_missing_parts_old_version_nonpdf_and_samples(v):
    files = []
    for n, name in enumerate(("学生数学甲", "学生数学乙", "学生数学试读"), 1):
        record = add_doc(
            v,
            pdf(v.file(f"cache/{n}.pdf"), name, isbn=fake_isbn(n)),
            "DEMO",
            name,
            "student",
            role="sample" if n == 3 else "full",
        )
        files.append(record)
        review.match_asset(v, record[1])
    lib = query.Library(v)
    assert lib.totals()["pdf"] == 3 and lib.coverage()["denominator"] == 0
    ids = fake_catalog(v, [title_row(), title_row(2, "学生数学乙")])
    v.setmeta("rematch", 1)
    engine.rematch(v)
    lib = query.Library(v)
    assert lib.coverage()["denominator"] == lib.coverage()["verified_pdf"] == 2
    assert lib.totals()["other_pdf"] == 1
    assert lib.search({"q": "学生数学", "has_pdf": True, "status": "verified"})["total"] == 2
    assert not v.scalar("SELECT count(*) FROM asset_link WHERE hash=?", (files[2][1],))
    v.sql("UPDATE candidate SET state='gone',error='模拟下架'")
    for tid in ids.values():
        assert shelf.open_item(v, tid, dry=True)[0]["sha256"] in {x[1] for x in files[:2]}
    ids = fake_catalog(
        v,
        [title_row(4, "学生数学丁", total=2), title_row(5, "学生数学戊"), title_row(6, "学生数学己")],
        name="后补目录",
    )
    for n, name in ((4, "学生数学丁"), (5, "学生数学戊")):
        _, sha, _ = add_doc(
            v,
            pdf(
                v.file(f"cache/{n}.pdf"),
                name,
                isbn=fake_isbn(n),
                edition="2021年第1版" if n == 5 else "2030年第1版",
            ),
            "DEMO",
            name,
            "student",
            role="part" if n == 4 else "full",
            total=2 if n == 4 else 1,
        )
        review.match_asset(v, sha)
    epub = v.file("cache/己.epub")
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("META-INF/container.xml", "<container/>")
    cid, sha, _ = add_doc(v, epub, "DEMO", "学生数学己", "student")
    review.link(v, cid, sha, ids["S6"], "confirmed", "例示同版其他格式", manual=True)
    lib = query.Library(v)
    assert lib.items[ids["S4"]]["missing_parts"] == [2]
    assert lib.items[ids["S6"]]["verified"] and not lib.items[ids["S6"]]["original_pdf"]
    assert lib.coverage()["verified_pdf"] == 2
    survey.schedule_gaps(v, TERM)
    engine.local_queue(v, TERM, engine.RESOLVE, jobs.Batches(v))
    assert {
        r["ref"]
        for r in v.all(
            "SELECT ref FROM job WHERE kind='resolve' AND state='blocked' AND next_check IS NOT NULL"
        )
    } == set(ids.values())


def test_A17_bootstrap_manifest_path_hash_and_csv_dry_run(v, tmp_path):
    p = site(v)
    root = v.file("inbox/bootstrap")
    root.mkdir()
    f = pdf(root / "书一.pdf", "学生数学甲")
    other = pdf(v.file("cache/不应导入.pdf"), "隔离")
    marker = dict(
        source_id=p["id"],
        source_page=p["url"],
        url="https://books.example/1.pdf",
        final_url="https://books.example/1.pdf",
        title="学生数学甲",
        relative_path="inbox/bootstrap/书一.pdf",
        sha256=digest(f),
        bytes=f.stat().st_size,
        timestamp=now(),
        status="downloaded",
        error=None,
    )
    invalid = [
        {**marker, "relative_path": x, "sha256": digest(other), "bytes": other.stat().st_size}
        for x in ("inbox/../cache/不应导入.pdf", "cache/不应导入.pdf", str(other))
    ]
    manifest = root / "manifest.jsonl"
    records = [
        marker,
        {**marker, "status": "skipped"},
        *invalid,
        {**marker, "sha256": "0" * 64},
        {**marker, "status": "failed", "url": "https://books.example/another.pdf"},
        {**marker, "status": "discovery_failed", "url": p["url"]},
    ]
    manifest.write_text("\n".join(map(dump, records)), encoding="utf-8-sig")
    before = [digest(f), digest(other), digest(manifest)]
    assert len(ingest.ingest(v, v.file("inbox"), TERM, dry=True)["errors"]) == 4
    assert not v.scalar("SELECT count(*) FROM asset")
    for _i in range(2):
        result = ingest.ingest(v, v.file("inbox"), TERM)
        assert len(result["errors"]) == 4 and result["retry"] == 2
        assert (
            v.scalar("SELECT count(*) FROM asset") == 1
            and v.scalar("SELECT count(*) FROM acquisition") == 1
        )
        assert v.scalar("SELECT count(*) FROM job WHERE kind IN ('download','page')") == 2
        assert v.scalar("SELECT hash FROM asset") == digest(f)
    assert [digest(f), digest(other), digest(manifest)] == before
    original = v.file(v.scalar("SELECT path FROM asset"))
    pdf(root / "替换.pdf", "另一本")
    f.write_bytes((root / "替换.pdf").read_bytes())
    assert len(ingest.ingest(v, v.file("inbox"), TERM)["errors"]) == 6
    assert digest(original) == before[0]
    user = tmp_path / "自有书目"
    user.mkdir()
    path = pdf(user / "教学研究.pdf", "教学研究")
    table = user / "书目.csv"
    table.write_text(
        "title_raw,kind,source_ref,relative_path,counted,term\n教学研究,teacher,资料说明,教学研究.pdf,1,2030-autumn\n错误,unknown,自带,,0,2030-spring\n",
        encoding="utf-8-sig",
    )
    trial = ingest.ingest(v, user, TERM, dry=True)
    assert trial["valid_rows"] == 1 and trial["would_import"] == 1 and len(trial["errors"]) == 1
    assert v.scalar("SELECT count(*) FROM target") == 0
    for _i in range(2):
        ingest.ingest(v, user, TERM)
    assert v.scalar("SELECT count(*) FROM target") == 1 and v.scalar("SELECT count(*) FROM asset") == 2
    assert digest(path) != digest(original)


def test_A18_offline_reattach_clock_source_gone(home, tmp_path, cli_exe):
    with Vault(home) as v:
        ids, c = fixture(v, True)
        tid = ids["S1"]
        v.sql("UPDATE candidate SET state='gone',error='HTTP 410',checked=?", (now(days=-300),))
        v.sql("UPDATE asset SET acquired=?", (now(days=-750),))
        sha = query.Library(v).items[tid]["files"][0]["hash"]
    # 只重命名本测试刚创建的专用目录。
    dest = tmp_path / "模拟移盘 新资料"
    assert home.resolve().parent == dest.resolve().parent == tmp_path.resolve()
    home.rename(dest)

    def cli(*cmd):
        return json.loads(native([cli_exe, *cmd, "--offline", "--home", dest, "--json"], cwd=tmp_path))

    result = cli("search", "学生数学甲", "--has-pdf")
    assert result["total"] == 1 and result["items"][0]["id"] == tid
    assert len(result["items"][0]["files"]) == 2
    saved = cli("open", "--id", tid, "--check")
    assert saved[0]["sha256"] == sha and digest(Path(saved[0]["path"])) == sha
    page = Path(cli("shelf", "rebuild")["path"]).read_text("utf-8")
    assert sha in page and str(home) not in page
    with Vault(dest, True) as r:
        opened = []
        shelf.open_item(r, tid, launcher=lambda path: opened.append(archive.inspect_file(path, "pdf")))
        assert opened == [("pdf", 6)]
        assert r.scalar("SELECT count(*) FROM candidate WHERE state='gone' AND error='HTTP 410'") >= 2


def test_A19_zip_members_version_collision_traversal_and_ratio(v):
    zpath = v.file("cache/多文件.zip")
    a = pdf(v.file("cache/原.pdf"), "课本甲").read_bytes()
    b = pdf(v.file("cache/新.pdf"), "课本乙").read_bytes()
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, content in [
            ("甲/同名.pdf", a),
            ("乙/同名.pdf", b),
            ("../escape.pdf", a),
            ("dir/../../out.pdf", b),
            ("C:/other.pdf", b),
            ("命令.exe", a),
            ("异常.pdf", b"0" * 1024 * 1024),
            ("空文件.pdf", b""),
        ]:
            z.writestr(name, content)
    cid, sha, _ = add_doc(v, zpath, "DEMO", "附件", "bundle")
    assert archive.unpack(v, sha, cid) == 2
    records = v.all("SELECT hash,member FROM acquisition WHERE parent=?", (sha,))
    assert len({x["hash"] for x in records}) == 2 and len({x["member"] for x in records}) == 2
    assert v.scalar("SELECT count(*) FROM quarantine") == 6
    assert not (v.home / "escape.pdf").exists() and not (v.home.parent / "out.pdf").exists()
    assert not list(v.home.rglob("*.exe"))


def test_A21_airgap_model_off_and_same_url_replacement(v, monkeypatch):
    def forbidden(*args, **kw):
        pytest.fail("离线不允许外部请求或模型")

    monkeypatch.setattr(jobs, "make_client", forbidden)
    monkeypatch.setattr(verify, "ocr_info", forbidden)
    monkeypatch.setattr(verify, "restricted_run", forbidden)
    v.cfg["ai"].update(enabled=True, command=[sys.executable, "-c", "raise SystemExit(3)"])
    f = v.file("inbox/同名数学.pdf")
    for year in (2023, 2026):
        pdf(f, "配对待查", edition=f"{year}年第1版")
        assert engine.pipeline(v, TERM, offline=True) == 0
    assert not v.cfg["ai"]["enabled"]
    items = query.Library(v).search({"q": "同名数学", "has_pdf": True})
    assert items["total"] == 2 and not any(x["verified"] for x in items["items"])
    assert v.scalar("SELECT count(*) FROM review WHERE category='revision'") == 1
    assert len({shelf.open_item(v, x["id"], dry=True)[0]["sha256"] for x in items["items"]}) == 2


def test_A22_corrupt_original_offline_backup_and_index_limits(v, tmp_path):
    fixture(v, True)
    v.sql("UPDATE candidate SET state='gone',error='HTTP 404'")
    index = backup.backup(v)
    with pytest.raises(ConfigurationError, match="无法恢复正文"):
        backup.restore(index["location"], tmp_path / "不可还原")
    dest = tmp_path / "副本"
    full = backup.backup(v, dest, True)
    asset = v.one("SELECT * FROM asset LIMIT 1")
    f = v.file(asset["path"])
    assert not f.stat().st_mode & stat.S_IWRITE
    f.chmod(stat.S_IREAD | stat.S_IWRITE)
    f.write_bytes(b"damaged")
    with pytest.raises(ConfigurationError):
        shelf.pdf_path(v, asset["id"])
    result = verify.verify_all(v)
    assert result["corrupt"] == result["repaired"] == 1 and not result["errors"]
    assert digest(f) == asset["hash"]
    assert (
        v.file(v.scalar("SELECT path FROM quarantine WHERE hash=?", (asset["hash"],))).read_bytes()
        == b"damaged"
    )
    assert v.scalar("SELECT repair FROM integrity_scan WHERE hash=?", (asset["hash"],)) == full["id"]
    (dest / asset["path"]).write_bytes(b"bad-copy")
    with pytest.raises(ConfigurationError):
        backup.verify_backup(dest)
    assert not f.stat().st_mode & stat.S_IWRITE
    f.chmod(stat.S_IREAD | stat.S_IWRITE)
    f.write_bytes(b"also-damaged")
    assert verify.verify_all(v)["errors"] == [asset["id"]]
    with pytest.raises(ConfigurationError):
        shelf.pdf_path(v, asset["id"])


def test_A24_standards_and_catalog_cannot_prove_textbook_acceptance(v):
    fake_catalog(v, [title_row(1, "示例标准", kind="standard")])
    _, sha, _ = add_doc(
        v, pdf(v.file("cache/课标.pdf"), "示例标准", isbn=fake_isbn(1)), "DEMO", "示例标准", "standard"
    )
    review.match_asset(v, sha)
    add_doc(v, pdf(v.file("cache/目录.pdf"), "示例目录"), "DEMO", "示例目录", "catalog", role="catalog")
    rec = acceptance(v)["results"]
    lib = rec["archive"]["counts"]
    assert lib["standard"] == 1 and lib["pdf"] == 2 and lib["student"] == lib["teacher"] == 0
    assert rec["archive"]["status"] != "passed"
    assert (
        rec["complete"]["status"] == "blocked"
        and rec["complete"]["counts"]["confidence"] == "分母未确认"
    )


def test_local_ai_requires_verbatim_evidence_and_fails_closed(v):
    pages = {"1": "星野模拟出版社 2030年第1版"}
    advice = dict(suggestion="edition", quote="2030年第1版", reason="版权页", page=1)

    def run(item):
        import base64

        encoded = base64.b64encode(dump(item).encode()).decode()
        program = "import base64,sys;sys.stdout.buffer.write(base64.b64decode('" + encoded + "'))"
        return verify.advise(pages, {"enabled": True, "command": [sys.executable, "-c", program]})

    assert run(advice) == advice and run({**advice, "page": 2}) is None
    assert run({**advice, "extra": True}) is None
    assert verify.advise(pages, {"enabled": False}) is None


def test_verified_manifests_without_original_database(home, tmp_path):
    with Vault(home) as v:
        fixture(v, True)
        objs = v.all("SELECT id,hash,path FROM asset ORDER BY id")
        v.file("manifests/incomplete.jsonl").write_bytes(b'{"path":"../untrusted"}\ninvalid\n')
    dest = tmp_path / "仅文件重建"
    # 模拟 SQLite 丢失。历史清单与内容寻址对象仍完好。
    db = home / "db/archive.sqlite3"
    db.rename(db.with_name("unavailable.sqlite3"))
    result = backup.reindex(home, dest, TERM)
    assert len(result["errors"]) == 2 and result["objects"] == 5 and not result["activated"]
    with Vault(dest, True) as new:
        assert new.all("SELECT id,hash,path FROM asset ORDER BY id") == objs
        assert not new.scalar("SELECT count(*) FROM decision")
        assert query.Library(new).totals()["pdf"] == 5 and query.Library(new).totals()["student"] == 0
        assert shelf.open_item(new, objs[0]["id"], dry=True)[0]["sha256"] == objs[0]["hash"]
        assert new.scalar("SELECT count(*) FROM review WHERE category='recovery'") == 1
        assert new.file("shelf/index.html").exists()


def _synthetic_7z(files):
    """Minimal Copy streams and UTF-16 names, independent of the tar.exe locale."""
    from struct import pack
    from zlib import crc32

    assert 0 < len(files) < 128 and all(files.values())
    count = bytes([len(files)])
    data = b"".join(files.values())
    sizes = b"".join(b"\xff" + pack("<Q", len(buf)) for buf in files.values())
    checks = b"".join(pack("<I", crc32(buf)) for buf in files.values())
    names = b"\0" + "".join(name + "\0" for name in files).encode("utf-16-le")
    # Header, MainStreamsInfo, PackInfo. One uncompressed folder per stream.
    header = b"\x01\x04\x06\x00" + count + b"\x09" + sizes + b"\x00"
    header += b"\x07\x0b" + count + b"\x00" + b"\x01\x01\x00" * len(files)
    header += b"\x0c" + sizes + b"\x0a\x01" + checks + b"\x00\x08\x00\x00"
    header += b"\x05" + count + b"\x11\xff" + pack("<Q", len(names)) + names + b"\x00\x00"
    start = pack("<QQI", len(data), len(header), crc32(header))
    return b"7z\xbc\xaf\x27\x1c\x00\x04" + pack("<I", crc32(start)) + start + data + header


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 内置压缩组件")
def test_A19_windows_container_uses_numbered_pdf_streams(v, tmp_path):
    from deeparchive import packed

    directory = tmp_path / "模拟附件"
    directory.mkdir()
    good = pdf(directory / "甲.pdf", "示例科学七年级上册")
    package = tmp_path / "测试.7z"
    package.write_bytes(
        _synthetic_7z(
            {
                "模拟附件/甲.pdf": good.read_bytes(),
                "模拟附件/不应执行.exe": b"synthetic",
                "模拟附件/说明.txt": b"plain text",
            }
        )
    )
    cid, sha, _ = add_doc(v, package, "DEMO", "测试包", "bundle")
    job = v.one("SELECT * FROM job WHERE ref=? AND kind='unpack'", (sha,))
    assert job
    state, reason, data = engine.local_task(v, job)
    try:
        packed.library()
    except packed.FormatUnavailable:
        assert state == "blocked" and reason
        assert not v.scalar("SELECT 1 FROM acquisition WHERE parent=?", (sha,))
        return
    assert state == "done" and data["members"] == 1
    record = v.one("SELECT * FROM acquisition WHERE parent=?", (sha,))
    assert record["member"] == "模拟附件/甲.pdf" and record["hash"] == digest(good)
    rows = json.loads(v.file("manifests/members-" + sha + ".json").read_text("utf8"))["members"]
    assert {r["state"] for r in rows}.issuperset({"unsafe", "retained", "pdf"})
    assert archive.unpack(v, sha, cid) == 1
    assert v.scalar("SELECT count(*) FROM acquisition WHERE parent=?", (sha,)) == 1
    assert v.scalar("SELECT count(*) FROM quarantine WHERE hash=?", (sha,)) == 1
    assert not list(v.home.rglob("*.exe"))
    assert not list(v.home.rglob("*.part"))
    assert not list(v.home.rglob("说明.txt"))


def test_A19_damaged_rar_stays_blocked_and_recoverable(v):
    bad = v.file("cache/未完容器.rar")
    bad.write_bytes(b"Rar!\x1a\x07\x00truncated")
    _, sha, _ = add_doc(v, bad, "DEMO", "不完整压缩包", "bundle")
    job = v.one("SELECT * FROM job WHERE ref=? AND kind='unpack'", (sha,))
    state, reason, _ = engine.local_task(v, job)
    assert state == "blocked" and reason
    assert v.scalar("SELECT count(*) FROM review WHERE category='format' AND hash=?", (sha,)) == 1
    assert not v.scalar("SELECT 1 FROM acquisition WHERE parent=?", (sha,))
    assert digest(v.file(archive.object_path(sha, "rar"))) == sha


def test_A05_font_mapping_controls_are_not_bibliographic_evidence(v, monkeypatch):
    assert not verify.illegible_text("第1课\t我们的城市\n[Python] 使用 ISBN，练一练。" * 5)
    assert verify.illegible_text("abc\ufffd\ufffd" * 6)
    original = fitz.Page.get_text
    path = pdf(v.file("cache/异常文字层.pdf"), "有文字层的书", isbn=fake_isbn(2))

    def invalid_mapping(page, *args, **kwargs):
        if page.number == 0:
            return ("q!@#$\x81\x9a" * 15) + " ISBN " + fake_isbn(3)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, "get_text", invalid_mapping)
    monkeypatch.setattr(verify, "ocr_pages", lambda *args: {})
    ev = verify.inspect_pdf(path, v.home / "cache", v.cfg)
    assert ev["illegible_text_pages"] == [1] and ev["ocr_error"]
    assert fake_isbn(3) not in ev["isbn"] and not ev["sample"]["1"]
    monkeypatch.setattr(verify, "ocr_pages", lambda *args: {0: "已识别的标题"})
    ev = verify.inspect_pdf(path, v.home / "cache", v.cfg)
    assert ev["ocr_pages"] == [1] and not ev["ocr_error"]
    assert ev["sample"]["1"] == "已识别的标题" and fake_isbn(3) not in ev["isbn"]


def test_long_leaders_and_incomplete_exercise_contents(v):
    path = pdf(v.file("cache/练习部分.pdf"), "配套活动册", pages=8)
    cid, sha, _ = add_doc(v, path, "SYN", "配套活动册", "exercise", role="companion")
    ev = storage.parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)))
    ev["sample"]["2"] = "目录\n第一单元" + " " * 6000 + "导语\n课时作业……21\n参考答案……32"
    assert verify.toc_warnings(ev) == [{"page": 2, "printed": [21, 32]}]
    verify.apply_analysis(v, sha, ev, TERM)
    assert v.scalar("select role from candidate where id=?", (cid,)) == "excerpt"
    assert v.scalar("select blocking from asset where hash=?", (sha,)) == 1
    assert v.scalar("select category from review where hash=?", (sha,)) == "excerpt"
    assert not verify.toc_warnings(
        {"pages": 6, "landscape_pages": 6, "sample": {"1": "目录\n第一节……10\n第二节……12"}}
    )


def test_A05_folio_discrepancy_can_fit_inside_total_pdf_pages(v):
    path = pdf(v.file("cache/含前置页.pdf"), "模拟课文", pages=16)
    cid, sha, _ = add_doc(v, path, "SYN", "模拟课文", "student")
    ev = storage.parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)))
    ev["sample"].update(
        {
            "2": "目 录\n第一章　　1\n附 录　练习资料……14  星野出版社",
            "14": "第六章11 星野出版社",
            "15": "正文12 星野出版社",
            "16": "术语\n附录13 星野出版社",
        }
    )
    assert not verify.toc_warnings(ev)
    assert verify.printed_conflict(ev) == {
        "section": "附录",
        "page": 2,
        "observed": 13,
        "expected": 14,
        "last_page": 16,
    }
    assert not verify.printed_conflict({**ev, "landscape_pages": 16})
    for page, text in [("15", "正文1"), ("2", "目录\n附录……13"), ("2", "附录……14"), ("16", "第7章13")]:
        assert not verify.printed_conflict({**ev, "sample": {**ev["sample"], page: text}})
    verify.apply_analysis(v, sha, ev, TERM)
    verify.apply_analysis(v, sha, ev, TERM)
    assert v.scalar("select count(*) from review where category='pages' and hash=?", (sha,)) == 1
    assert v.scalar("select role from candidate where id=?", (cid,)) == "full"
    assert v.scalar("select technical from asset where hash=?", (sha,)) == "passed"
    assert v.scalar("select blocking from asset where hash=?", (sha,)) == 1


def test_A14_publisher_excerpt_with_matching_isbn_never_counts_as_full(v):
    tid = fake_catalog(v, [title_row(1)])["S1"]
    path = pdf(v.file("cache/试读本.pdf"), "学生数学甲", isbn=fake_isbn(1))
    _, sha, _ = add_doc(v, path, "DEMO", "学生数学甲", "student", role="excerpt")
    review.match_asset(v, sha)
    lib = query.Library(v)
    item = lib.items[tid]
    assert not item["original_pdf"] and not item["verified_pdf"]
    stored = lib.items[lib.objects[sha]["id"]]
    assert stored["has_pdf"] and not stored["original_pdf"] and not stored["verified_pdf"]
    assert stored["files"][0]["role"] == "excerpt"


def test_compressed_automatic_index_legacy_reader_and_tampering(v, tmp_path):
    fixture(v, True)
    before = v.scalar("select count(*) from decision")
    legacy = backup.backup(v, tmp_path / "指定索引")
    assert backup.verify_backup(legacy["location"])["kind"] == "index"
    snap = backup.backup(v)
    base = Path(snap["location"])
    folder = base / "sets" / snap["id"]
    manifest = folder / "manifest.json"
    data = json.loads(manifest.read_text("utf-8"))
    file = folder / "archive.sqlite3.gz"
    assert not (folder / "archive.sqlite3").exists() and file.stat().st_size < data["database_bytes"]
    restored = tmp_path / "独立空库"
    result = backup.restore(base, restored, index_only=True)
    assert result["objects"] == 0 and result["index_only"] and not result["activated"]
    with Vault(restored, readonly=True) as copy:
        assert copy.scalar("pragma integrity_check") == "ok"
        assert copy.scalar("select count(*) from decision") == before
        assert not copy.scalar("select count(*) from asset where technical='passed'")
    raw = manifest.read_bytes()
    data["database_bytes"] -= 512
    storage.atomic(manifest, dump(data))
    storage.atomic(folder / "manifest.sha256", digest(manifest))
    with pytest.raises(ConfigurationError, match="超出清单长度"):
        backup.verify_backup(base)
    storage.atomic(manifest, raw)
    storage.atomic(folder / "manifest.sha256", digest(manifest))
    original = file.read_bytes()
    file.write_bytes(original[:-10])
    with pytest.raises(ConfigurationError, match="压缩索引校验失败"):
        backup.restore(base, tmp_path / "不可恢复", index_only=True)
    assert not (tmp_path / "不可恢复").exists()
    assert backup.verify_backup(legacy["location"])["verified"]


def test_same_search_scope_keeps_independent_history_and_loads_legacy_json(v):
    from deeparchive.storage import compact_evidence, expand_evidence

    sources = [f"TEST-{i}" for i in range(80)]
    inputs = [
        {"checked": f"2026-12-{d:02}", "rounds": [{"round": 1, "sources": sources, "hits": [str(d)]}]}
        for d in (12, 13)
    ]
    jsons = [compact_evidence(v, p) for p in inputs]
    assert all(len(raw) < len(dump(p)) for raw, p in zip(jsons, inputs, strict=True))
    assert v.scalar("SELECT count(*) FROM search_scope") == 1
    cache = {}
    copies = [expand_evidence(v, raw, cache) for raw in jsons]
    assert copies == inputs and len(cache) == 1
    copies[0]["rounds"][0]["sources"].pop()
    assert copies[1] == inputs[1] and expand_evidence(v, jsons[0], cache) == inputs[0]
    assert expand_evidence(v, dump(inputs[0])) == inputs[0]
    v.sql("UPDATE search_scope SET sources='[]'")
    with pytest.raises(ConfigurationError, match="来源集合"):
        expand_evidence(v, jsons[0])
