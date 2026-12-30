"""GitHub 公开发布附件。只识别可见列表、明确 PDF 名、仓库编号及 SHA-256。"""

import hashlib
import re
from collections import Counter
from urllib.parse import urljoin, urlsplit

from . import archive, jobs, sources
from .community_index import USE, CatalogError
from .fetch import Response, Traffic, allowed, make_client, transfer
from .storage import ConfigurationError, Pause, atomic, digest, dump, now, parse

SUBJECT = {
    "chinese": "语文",
    "english": "英语",
    "math": "数学",
    "physics": "物理",
    "chemistry": "化学",
    "biology": "生物学",
    "politics": "道德与法治",
    "history": "历史",
    "geography": "地理",
}
PRESS = {
    "renjiao": ("人教版", "人民教育出版社"),
    "beishida": ("北师大版", "北京师范大学出版社"),
    "xiangjiao": ("湘教版", "湖南教育出版社"),
    "jijiao": ("冀教版", "河北教育出版社"),
}


def visible_list(policy, data):
    root = policy["url"]
    page = sources.soup_of(data)
    rid = page.select_one('meta[name="octolytics-dimension-repository_id"]')
    expected = f"https://github.com/{policy['agency']}/releases/expanded_assets/{policy['release_tag']}"
    if (
        not rid
        or rid.get("content") != policy["release_id"]
        or expected not in {urljoin(root, x["src"]) for x in page.select("include-fragment[src]")}
        or not allowed(expected, policy)
    ):
        raise CatalogError("发布页未明确指向本仓库的附件列表")
    return expected


def listings(policy, url, data):
    prefix = f"https://github.com/{policy['agency']}/releases/download/{policy['release_tag']}/"
    page = sources.soup_of(data)
    result = {}
    for element in page.select("li"):
        anchor = element.select_one("a[href]")
        if not anchor:
            continue
        href = urljoin(url, anchor["href"])
        name = href.split("/")[-1]
        if not name.lower().endswith(".pdf"):
            continue
        if href != prefix + name or not allowed(href, policy) or name != sources.plain(anchor):
            raise CatalogError("发布文件超出当前项目或名称与定位不符")
        if not (m := re.fullmatch(r"([a-z]+)_g([1-9])_([a-z]+)\.pdf", name)):
            raise CatalogError("新文件命名方式需复核")
        if m[1] not in SUBJECT or m[3] not in PRESS or m[2] != policy["release_grade"]:
            raise CatalogError("学科、学段或出版线索待核")
        hashes = set(re.findall(r"\bsha256:([0-9a-f]{64})\b", sources.plain(element)))
        if len(hashes) != 1:
            raise CatalogError("发布文件没有唯一 SHA-256")
        sha = hashes.pop()
        if name in result and result[name]["sha"] != sha:
            raise CatalogError("同名附件出现不同摘要")
        label, press = PRESS[m[3]]
        grade = int(m[2])
        subject = SUBJECT[m[1]]
        title = (
            subject + "一二三四五六七八九"[grade - 1] + "年级" + policy["release_volume"] + "·" + label
        )
        result[name] = dict(
            name=name,
            url=href,
            sha=sha,
            subject=subject,
            title=title,
            grade=grade,
            publisher=press,
            label=label,
            stage="初中" if grade >= 7 else "小学",
        )
    if not result:
        raise CatalogError("发布页未发现可核对 PDF")
    return sorted(result.values(), key=lambda row: ("人教版" == row["label"], row["name"]))


def get_pages(v, p, client, traffic, offline=False):
    artifacts = []

    def read(url):
        previous = v.one(
            """SELECT hash,path FROM snapshot WHERE source_id=? AND url=?
                           ORDER BY accessed DESC LIMIT 1""",
            (p["id"], url),
        )
        if (
            previous
            and (path := v.file(previous["path"])).is_file()
            and digest(path) == previous["hash"]
        ):
            return path.read_bytes()
        if offline:
            raise ConfigurationError("缺少本地发布页快照")
        path = v.file("staging/priority/" + hashlib.sha256(url.encode()).hexdigest() + ".html")
        path.parent.mkdir(exist_ok=True, parents=True)
        r = transfer(
            client,
            url,
            {"allow": ["github.com" + urlsplit(url).path], "https_only": True},
            path,
            traffic,
        )
        if r.status != "saved" or r.size > 8 * 1024**2:
            raise CatalogError("公开发布页获取未成功 " + r.status)
        return path.read_bytes()

    page = read(p["url"])
    listing = visible_list(p, page)
    attachments = read(listing)
    entries = listings(p, listing, attachments)
    for url, data in ((p["url"], page), (listing, attachments)):
        sha = hashlib.sha256(data).hexdigest()
        dest = v.file(f"snapshots/community/{sha}.html")
        if not dest.exists():
            atomic(dest, data)
        if digest(dest) != sha:
            raise CatalogError("发布页快照校验未通过")
        resp = Response("saved", url, dest, sha, len(data))
        artifacts.append(sources.snapshot(v, p, url, resp, p["title"], {"entries": len(entries)})[0])
    return entries, artifacts


def register(v, p, term, entries, indexes):
    sid = p["id"]
    tag = p["release_tag"]
    units = []
    for x in entries:
        detail = dict(
            via="community",
            repository=p["agency"],
            commit=tag,
            git_path=x["name"],
            parts=[dict(path=x["name"], sha256=x["sha"])],
            expected_hash=x["sha"],
            expected_bytes=None,
            expected_pages=None,
            stage=x["stage"],
            subject=x["subject"],
            grade=x["grade"],
            volume=p["release_volume"],
            system="",
            book_publisher=x["publisher"],
            series_label=x["label"],
            filename=x["name"],
            focus=False,
            upstream_claim="公开发布附件，版本需核原件",
            upstream_status=None,
            upstream_platform_id=None,
            use_scope=USE,
            rights="https://github.com/" + p["agency"],
            indexes=indexes,
            exclusion="",
            release=True,
        )
        previous = v.one("SELECT id,detail FROM candidate WHERE source_id=? AND url=?", (sid, x["url"]))
        if previous and parse(previous["detail"]).get("expected_hash") != x["sha"]:
            v.issue(
                "revision",
                "同一发布附件哈希发生变化，保留原记录",
                candidate=previous["id"],
                sha=x["sha"],
                snap=indexes[-1],
            )
            continue
        cid = sources.candidate(
            v,
            sid,
            x["url"],
            x["title"],
            "student",
            "full",
            term,
            page=p["url"],
            snap=indexes[-1],
            access="community",
            detail=detail,
        )
        jid = v.enqueue(
            "download",
            term,
            cid,
            dict(url=x["url"], kind="student", via="release", commit=tag),
            source=sid,
            priority=1,
        )
        units.append(dict(x, cid=cid, job=jid))
    v.setmeta("community:" + sid, dump(dict(commit=tag, indexes=indexes, checked=now())))
    v.db.commit()
    return units


def deliver(v, p, u, client, traffic, offline=False):
    sha = u["sha"]
    original = v.file(archive.object_path(sha, "pdf"))
    if original.is_file() and digest(original) == sha:
        return Response("reused", u["url"], original, sha, original.stat().st_size, attempts=0)
    stage = v.file("staging/priority/" + sha + ".part")
    stage.parent.mkdir(exist_ok=True, parents=True)
    if stage.is_file() and digest(stage) == sha:
        return Response("saved", u["url"], stage, sha, stage.stat().st_size, attempts=0)
    if offline:
        return None
    if not allowed(u["url"], p):
        raise ConfigurationError("发布附件超出来源许可")
    policy = dict(
        allow=[
            "github.com" + urlsplit(u["url"]).path,
            "release-assets.githubusercontent.com/github-production-release-asset/"
            + p["release_id"]
            + "/",
        ],
        https_only=True,
        public_locator=u["url"],
    )
    r = transfer(client, u["url"], policy, stage, traffic)
    if r.status == "saved" and r.sha != sha:
        error = archive.restriction(stage)
        r.status = "restricted" if error else "quarantine"
        r.error = error or "发布附件与页面的 SHA-256 不符"
        if not error:
            archive.quarantine(v, stage, u["cid"], r.error, r.sha)
    return r


def collect(v, term, sid, *, offline=False, hook=None):
    p = sources.policy_for(v, sid)
    traffic = Traffic(v.home, v.cfg)
    stats = Counter()
    with make_client(v.cfg) as client:
        entries, snapshots = get_pages(v, p, client, traffic, offline)
        for u in register(v, p, term, entries, snapshots):
            if hook:
                hook()
            j = v.one("SELECT * FROM job WHERE id=?", (u["job"],))
            if j["state"] == "done" and v.scalar(
                "SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (u["cid"], u["sha"])
            ):
                file = v.file(archive.object_path(u["sha"], "pdf"))
                if file.is_file() and digest(file) == u["sha"]:
                    stats["existing"] += 1
                    continue
            if j["state"] not in ("queued", "paused", "done"):
                stats["held"] += 1
                continue
            jobs.claim(v, j)
            r = deliver(v, p, u, client, traffic, offline)
            if not r:
                v.update(
                    "job",
                    j["id"],
                    state="queued",
                    attempts=j["attempts"],
                    run_id=j["run_id"],
                    lease=None,
                    updated=now(),
                )
                stats["pending"] += 1
                continue
            state = r.status
            error = r.error
            if state in ("saved", "reused"):
                try:
                    state = archive.store(v, u["cid"], r)
                except archive.InvalidAsset as exc:
                    state, error = "quarantine", str(exc)
            jobs.record(
                v,
                j,
                state,
                error=error or None,
                days=0 if state in jobs.SUCCESS else None,
                evidence=dict(
                    sha256=r.sha,
                    expected=u["sha"],
                    attempts=r.attempts,
                    transferred=r.transferred,
                    bytes=r.size,
                    http=r.status_code,
                    repository=p["agency"],
                    release=p["release_tag"],
                ),
            )
            stats[state] += 1
            if state == "paused":
                raise Pause(error)
            if state == "restricted" or r.status_code == 429:
                break
    return dict(stats)
