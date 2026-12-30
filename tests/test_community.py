"""公开仓库回归。只用本地生成的 PDF、模拟树和 MockTransport。"""

import hashlib
import json

import httpx
import pytest

from deeparchive import community as gh
from deeparchive import community_index as ix
from deeparchive import jobs, sources
from deeparchive.demo import TERM, pdf
from deeparchive.fetch import Traffic
from deeparchive.storage import digest, parse

COMMIT = "c" * 40
NAME = "初中/数学/人教版/七年级/数学七年级上册.pdf"
PREFIX = "初中/数学/人教版/数学七年级上册.pdf"


def data(value):
    return json.dumps(value, ensure_ascii=False).encode()


def blob(name, body):
    h = ix.git_hasher(len(body))
    h.update(body)
    return dict(path=name, mode="100644", type="blob", sha=h.hexdigest(), size=len(body))


def tree(files):
    return data(dict(tree=[blob(name, f) for name, f in files.items()], truncated=False, sha=COMMIT))


def repository(v, sid, *, change=None):
    content = pdf(v.file("cache/合成.pdf"), "数学七年级上册", pages=12).read_bytes()
    return mock(sid, content, change)


def mock(sid, content, change=None):
    files = {"README.md": b"local study only"}
    if sid == ix.NEW:
        sha = hashlib.sha256(content).hexdigest()
        book = dict(
            path=PREFIX,
            stage="初中",
            subject="数学",
            grade=7,
            volume="上册",
            edition="人教版",
            status="最新",
            pages=12,
            bytes=len(content),
            sha256=sha,
            platform_url="https://no.invalid",
            parts=[PREFIX + ".part1", PREFIX + ".part2"],
            download_url="https://no.invalid",
        )
        files["catalog.json"] = data(dict(books=[book]))
        files["SHA256SUMS.txt"] = (sha + "  " + PREFIX).encode()
        files[PREFIX + ".part1"] = content[:75]
        files[PREFIX + ".part2"] = content[75:]
    else:
        files[NAME] = content
        folder = NAME + "_merge_folder/" + NAME.split("/")[-1]
        files[folder + ".1"] = content[:40]
        files[folder + ".2"] = content[40:]
        files["高中/英语/演示版/merge.exe"] = b"no"
        files["小学/音乐/演示版/音乐一年级.pdf"] = b"catalog only"
        files["大学/数学/演示版/高等数学.pdf"] = b"out of scope"
    repo, branch = ix.REPOS[sid]
    api = "/repos/" + repo + "/git/"
    body = {
        api + "ref/heads/" + branch: data(
            dict(ref="refs/heads/" + branch, object=dict(type="commit", sha=COMMIT))
        ),
        api + "trees/" + COMMIT: tree(files),
        **{"/" + repo + "/" + COMMIT + "/" + k: f for k, f in files.items()},
    }
    if change:
        change(body)
    visits = []

    def answer(req):
        visits.append(req.url.path)
        value = body[req.url.path]
        assert req.method == "GET"
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, content=value)

    return httpx.Client(transport=httpx.MockTransport(answer)), visits, content


def inline(v):
    v.cfg["verify"]["analysis_workers"] = 0


def test_manifest_assembling_preserves_verified_bytes_and_provenance(v):
    inline(v)
    client, visited, content = repository(v, ix.NEW)
    t = Traffic(v.home, v.cfg)
    with client:
        b = gh.get_index(v, ix.NEW, client, t)
        assert len(visited) == 5 and not v.scalar("SELECT count(*) FROM asset")
        assert b["rows"][0]["detail"]["upstream_platform_id"] is None
        stats = gh.copy(v, TERM, [b], client, t)
        assert stats["saved"] == 1 and len(visited) == 7
        a = v.one("SELECT * FROM asset")
        assert v.file(a["path"]).read_bytes() == content
        assert digest(v.file(a["path"])) == hashlib.sha256(content).hexdigest()
        assert v.scalar("SELECT count(*) FROM target WHERE scope='community_listing'") == 1
        assert not v.scalar("SELECT count(*) FROM target_evidence WHERE counted")
        assert not v.scalar("SELECT count(*) FROM asset_link WHERE match='confirmed'")
        assert not v.scalar("SELECT count(*) FROM job WHERE state='failed'")
        info = parse(v.scalar("SELECT info FROM snapshot WHERE hash=?", (a["hash"],)))
        assert info["commit"] == COMMIT and info["use_scope"] and len(info["parts"]) == 2
        assert not list(v.file("staging/community").glob("*.joined"))
        original_ids = v.all("SELECT id FROM acquisition")
        new = gh.reload_index(v, ix.NEW)
        assert gh.copy(v, TERM, [new], client, t) == {"verified_existing": 1}
        assert len(visited) == 7 and v.all("SELECT id FROM acquisition") == original_ids


def test_same_bytes_in_two_repos_and_split_copy_reuse_one_original(v):
    inline(v)
    client, visited, content = repository(v, ix.TAP)
    t = Traffic(v.home, v.cfg)
    with client:
        b = gh.get_index(v, ix.TAP, client, t)
        assert gh.describe([b])[ix.TAP]["eligible"] == 2
        assert len(b["rows"]) == 3
        assert gh.copy(v, TERM, [b], client, t) == {"saved": 1, "reused": 1}
        assert len(visited) == 4 and visited[-1].endswith(NAME)
    alternate, hits, _ = mock(ix.NEW, content)
    with alternate:
        book = gh.get_index(v, ix.NEW, alternate, t)
        assert gh.copy(v, TERM, [book], alternate, t) == {"reused": 1}
        assert len(hits) == 5
    assert v.scalar("SELECT count(*) FROM asset") == 1
    assert v.scalar("SELECT count(*) FROM acquisition") == 3
    assert v.scalar("SELECT count(*) FROM candidate WHERE access='metadata_only'") == 1
    assert v.scalar("SELECT count(*) FROM candidate WHERE access='community'") == 3
    assert v.scalar("SELECT count(*) FROM job WHERE kind='download'") == 3


@pytest.mark.parametrize(
    "issue", ["truncated", "empty", "other", "invalid", "duplicate", "renamed", "checksum", "mixed"]
)
def test_drift_bad_manifest_or_unsafe_path(v, issue):
    def change(mapping):
        for path, body in mapping.items():
            if "/trees/" in path:
                doc = json.loads(body)
                if issue == "truncated":
                    doc["truncated"] = True
                elif issue == "empty":
                    doc["tree"] = []
                elif issue == "other":
                    doc["sha"] = "b" * 40
                elif issue == "invalid":
                    doc["tree"][0]["path"] = "dir/../evil"
                elif issue == "duplicate":
                    doc["tree"] *= 2
                elif issue == "renamed":
                    doc["tree"][-1]["path"] = "extra.pdf.part3"
                elif issue == "mixed":
                    doc["tree"][-1]["mode"] = "120000"
                mapping[path] = data(doc)
            if issue == "checksum" and path.endswith("/SHA256SUMS.txt"):
                mapping[path] = b"0" * 64 + body[64:]

    client, _, _ = repository(v, ix.NEW, change=change)
    with client, pytest.raises(ix.CatalogError):
        gh.get_index(v, ix.NEW, client, Traffic(v.home, v.cfg))
    assert not v.scalar("SELECT count(*) FROM acquisition")


@pytest.mark.parametrize("code", [403, 429, 302, 200])
def test_limited_wrong_attachment_and_redirect(v, code):
    inline(v)

    def change(mapping):
        k = next(n for n in mapping if n.endswith(".part1"))
        mapping[k] = httpx.Response(
            code,
            headers={"location": "https://not-whitelisted.invalid/file"},
            content=b"<html>different</html>",
        )

    client, visited, _ = repository(v, ix.NEW, change=change)
    t = Traffic(v.home, v.cfg)
    with client:
        b = gh.get_index(v, ix.NEW, client, t)
        stats = gh.copy(v, TERM, [b], client, t)
    assert not stats.get("saved") and len(visited) == 6 and visited[-1].endswith(".part1")
    assert not v.scalar("SELECT count(*) FROM asset")
    assert v.scalar("SELECT state FROM job WHERE kind='download'") in (
        "failed",
        "restricted",
        "quarantine",
    )
    assert v.scalar("SELECT count(*) FROM discovery_attempt WHERE scope='download'") == 1


def test_part_order_rejected_and_stage_assembly_checks_each_blob(v):
    files = {NAME + ".1": b"A", NAME + ".3": b"C"}
    with pytest.raises(ix.CatalogError):
        ix.school_tree(COMMIT, ix.check_tree(tree(files), COMMIT))
    for name in ["../A", "a%2f../x", "abc#ref", "/home", "a//b", "a\\b"]:
        with pytest.raises(ix.CatalogError):
            ix.source_url(ix.NEW, COMMIT, name)
    assert ix.verify_stream(v.file("cache/missing.pdf"), []) is None
    assert not ix.school_tree(COMMIT, ix.check_tree(tree({NAME: b"A"}), COMMIT))[0]["detail"][
        "exclusion"
    ]


def test_no_unattended_raw_request_from_default_queue(v):
    sources.queue_seed(v, TERM)
    assert not v.scalar("SELECT count(*) FROM job WHERE source_id IN ('GH-NEW','GH-TAP')")
    inline(v)
    client, visits, _ = repository(v, ix.NEW)
    t = Traffic(v.home, v.cfg)
    with client:
        b = gh.get_index(v, ix.NEW, client, t)
        [u] = gh.register_index(v, b, TERM)
        v.sql("UPDATE job SET state='done' WHERE id!=?", (u["job"],))
        jobs.start_run(v, TERM, {})
        jobs.drain(v, TERM, client=client)
        assert (
            len(visits) == 5 and v.scalar("SELECT state FROM job WHERE id=?", (u["job"],)) == "blocked"
        )


@pytest.mark.parametrize("opt_in", [False, True])
def test_only_explicit_local_use_for_marked_public_object(v, monkeypatch, opt_in):
    from deeparchive import personal

    inline(v)
    client, _, _ = repository(v, ix.NEW)
    if opt_in:
        personal.enable(v, TERM, "本机非商业学习")
    monkeypatch.setattr(gh, "internal_notice", lambda p: [1, 3])
    with client:
        t = Traffic(v.home, v.cfg)
        manifest = gh.get_index(v, ix.NEW, client, t)
        gh.copy(v, TERM, [manifest], client, t)
    r = v.one("select * from candidate where kind='student' and role='full' and source_id=?", (ix.NEW,))
    sha = v.scalar("select hash from acquisition where candidate_id=?", (r["id"],))
    if not opt_in:
        assert not sha and r["access"] == "metadata_only"
        return
    assert sha and personal.permitted(v, ix.NEW, TERM)
    assert not personal.permitted(v, ix.NEW, "other")
    assert not personal.permitted(v, "NAT-01", TERM)
    record = parse(v.meta("personal:object:" + sha))
    assert record["pages"] == [1, 3]
    assert parse(r["detail"])["use_scope"].count(personal.SCOPE) == 1


def test_only_restore_exact_previously_withdrawn_download(v, monkeypatch):
    import stat

    from deeparchive import personal
    from deeparchive.storage import ConfigurationError, dump

    inline(v)
    client, _, raw = repository(v, ix.NEW)
    with client:
        t = Traffic(v.home, v.cfg)
        manifest = gh.get_index(v, ix.NEW, client, t)
        gh.copy(v, TERM, [manifest], client, t)
    a = v.one("select * from asset")
    sha = a["hash"]
    cid = v.scalar("select candidate_id from acquisition where hash=?", (sha,))
    reason = "内部资料请勿外传"
    v.update("candidate", cid, state="restricted", access="metadata_only", error=reason)
    v.sql(
        "update asset set technical='retired',evidence=? where hash=?",
        (dump(dict(reason=reason, internal_pages=[1, 2])), sha),
    )
    old = v.file(a["path"])
    old.chmod(stat.S_IWRITE | stat.S_IREAD)
    old.unlink()
    path = v.file("staging/marked.part")
    path.write_bytes(raw)
    monkeypatch.setattr(gh, "internal_notice", lambda p: [1, 2])
    with pytest.raises(ConfigurationError):
        personal.restore(v, cid, sha, path)
    personal.enable(v, TERM, "仅本人学习")
    with pytest.raises(ConfigurationError):
        personal.restore(v, cid, sha, path)
    v.event("community.internal", cid, sha=sha)
    path.write_bytes(raw + b"altered")
    with pytest.raises(ConfigurationError):
        personal.restore(v, cid, sha, path)
    path.write_bytes(raw)
    with pytest.raises(ConfigurationError):
        personal.restore(v, cid, sha, v.file("cache/合成.pdf"))
    assert personal.restore(v, cid, sha, path) == sha
    assert digest(old) == sha and personal.restore(v, cid, sha, path) == sha
    assert v.scalar("select count(*) from acquisition where hash=?", (sha,)) == 1
    assert parse(v.meta("personal:object:" + sha))["pages"] == [1, 2]
