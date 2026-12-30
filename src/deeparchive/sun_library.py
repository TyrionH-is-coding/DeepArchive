"""北大附中 AI 教材的公开目录。仅接收标作「本站」的现行整本原件。"""

import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from urllib.parse import unquote, urlencode, urlsplit

from . import (
    archive,
    book_index,
    community,
    keben,
    open_directory,
    priority_match,
    reading_links,
    sources,
)
from .adoption import MAIN
from .fetch import Traffic, allowed, make_client
from .storage import ConfigurationError, digest, dump, parse

SOURCE = "SUN-SCH"
HOME = "https://sun.bdfz.net"
LIB = HOME + "/api/library/"
RELEASE = LIB + "release"
DOWNLOADS = HOME + "/?view=downloads"
EDITIONS = re.compile(r"cn-([a-f0-9-]{36})-([a-f0-9]{12})")
ORIGINALS = {"platform-current", "byte-proven-original"}
BROWSE = 60
BATCH = 30


def fail(message):
    raise ConfigurationError("本站教材目录" + message)


def policy_for(v):
    p = sources.policy_for(v, SOURCE)
    if (
        not p
        or p.get("adapter") != "sun_library"
        or p.get("url") != RELEASE
        or not p.get("https_only")
        or p.get("directory") != DOWNLOADS
        or p.get("access") != "direct_file"
        or not p.get("use_scope")
    ):
        fail("未登记公开下载来源和使用范围")
    return p


def rule(policy, url):
    if not allowed(url, policy) or not url.startswith(HOME + "/"):
        fail("地址不在来源范围")
    return dict(policy, exact_urls=[url])


def edition_url(offset):
    return LIB + "editions?" + urlencode({"region": "CN", "offset": offset, "limit": BROWSE})


def download_url(stage, subject, offset):
    if stage not in ("小学", "初中", "高中") or subject not in MAIN:
        fail("学段或学科超出范围")
    return (
        LIB
        + "downloads?"
        + urlencode(
            {"stage": stage, "subject": subject, "region": "CN", "offset": offset, "limit": BATCH}
        )
    )


def obj(raw):
    try:
        if not raw or len(raw) > 5 * 1024**2:
            fail("响应长度异常")
        data = parse(raw)
    except (ValueError, RecursionError) as exc:
        raise ConfigurationError("本站教材目录无法读取") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("release_id"), str)
        or not data["release_id"]
    ):
        fail("格式已变或访问受限")
    return data


def pages(read, release, kind, make_url, limit):
    offset = 0
    total = None
    while True:
        url = make_url(offset)
        data = obj(read(url))
        entries = data.get(kind)
        if total is None:
            total = data.get("total")
        if (
            data["release_id"] != release
            or type(total) is not int
            or not 0 < total <= 100000
            or data.get("total") != total
            or data.get("limit") != limit
            or data.get("offset") != offset
            or not isinstance(entries, list)
            or len(entries) != min(total - offset, limit)
            or not all(isinstance(r, dict) for r in entries)
        ):
            fail("分页有缺失，或更新时目录已换版")
        for i, row in enumerate(entries, 1):
            yield url, i, row
        offset += len(entries)
        if offset == total:
            return


def title_match(b, g):
    sig = reading_links.signature
    return (
        all(isinstance(b.get(k), str) and b[k].strip() for k in ("title", "edition_label", "publisher"))
        and b.get("stage") == g["stage"]
        and b.get("subject") == g["subject"]
        and sig(b.get("title")) == sig(g["title"])
        and sig(b.get("edition_label")) == sig(g["label"])
        and priority_match.house(b.get("publisher"))
        and priority_match.house(b["publisher"])
        in {priority_match.house(g["publisher"]), priority_match.house(g.get("reported_publisher"))}
    )


def local_pdf(edition, source):
    """检查公开按钮返回的同站相对链接。禁止派生文件名或跟随跨站跳转。"""
    rel = source.get("url")
    match = EDITIONS.fullmatch(edition)
    if (
        not isinstance(rel, str)
        or not match
        or not rel.startswith("/files/pdf/" + edition + "/" + match[2] + "/")
    ):
        fail("文件不属于所列版次")
    if rel.count("/") != 5 or any(ord(c) < 32 or c == "\\" for c in rel):
        fail("路径有多余成分")
    q = urlsplit(rel)
    try:
        filename = unquote(q.path.rsplit("/", 1)[-1], errors="strict")
    except UnicodeError as exc:
        raise ConfigurationError("文件名解码失败") from exc
    if (
        q.query != "download=1"
        or "#" in rel
        or not rel.endswith(".pdf?download=1")
        or not filename.endswith(".pdf")
        or len(filename) > 260
        or re.search(r"[%/\\?#:\x00-\x1f]", filename)
        or ".." in filename
    ):
        fail("不接受目录以外的下载链接")
    return HOME + rel


def pair(b, r):
    """下载页与本站所藏版次相互印证。外部平台、重组图册、旧版或预览件不交付。"""
    edition = b["edition_id"]
    m = EDITIONS.fullmatch(edition)
    if not m or not reading_links.ID.fullmatch(m[1]) or not isinstance(r.get("sources"), list):
        fail("版次编号或下载按钮格式异常")
    local = [
        s
        for s in r["sources"]
        if isinstance(s, dict)
        and s.get("kind") == "vps"
        and s.get("label") == "本站"
        and s.get("edition_id") == edition
        and s.get("platform_current") is True
        and s.get("available") is True
        and s.get("same_origin") is True
    ]
    if not local:
        return None
    s = local[0]
    if (
        len(local) != 1
        or r.get("source_id") != m[1]
        or r.get("row_id") != edition
        or r.get("newer_edition")
        or b.get("newer_edition_id")
        or b.get("provenance") not in ORIGINALS
        or b.get("holding") != "sun"
        or b.get("status") != "active"
        or b.get("region") != "CN"
        or any(r.get(k) != b.get(k) for k in ("stage", "region", "subject", "title", "publisher"))
        or any(
            x.get("edition_id") != edition
            or x.get("edition_label") != b.get("edition_label")
            or x.get("platform_current") is not True
            for x in (b, r, s)
        )
        or any(x.get("previewable") is not True for x in (r, s))
        or any(type(b.get(k)) is not int or b[k] <= 0 or s.get(k) != b[k] for k in ("pages", "bytes"))
        or r.get("size_bytes") != b["bytes"]
    ):
        fail("书目、版次、大小或来源不一致")
    return dict(
        url=local_pdf(edition, s),
        prefix=m[2],
        platform_id=m[1],
        pages=b["pages"],
        size=b["bytes"],
        edition=edition,
        source_date=s.get("acquired_at"),
        provenance=b["provenance"],
    )


def goals(v, term):
    build = v.meta("priority.build")
    if (
        term != v.meta("term")
        or v.meta("priority.enabled") != "1"
        or term != v.scalar("SELECT term FROM priority_build WHERE id=?", (build,))
    ):
        fail("请先重建当季目标")
    out = {}
    for row in v.sql("SELECT * FROM priority_goal WHERE build=?", (build,)):
        g = parse(row["detail"])
        link = g.get("reading")
        if not link:
            continue
        code = reading_links.identifier(link["url"])
        if code != link["platform_id"] or code in out:
            fail("国家平台编号冲突")
        out[code] = dict(g, id=row["card_id"], state=row["state"])
    if not out:
        fail("需要先定位国家平台逐册入口")
    return out


def catalog(read, targets):
    data = obj(read(RELEASE))
    if (
        data.get("schema") != "sun-catalog-v1"
        or data.get("available") is not True
        or data.get("pending_error")
    ):
        fail("当前目录不可用")
    release = data["release_id"]
    wanted = defaultdict(dict)
    seen = set()
    for u, i, b in pages(read, release, "editions", edition_url, BROWSE):
        ed = b.get("edition_id")
        if not isinstance(ed, str) or ed in seen:
            fail("版本清单重复或字段异常")
        seen.add(ed)
        m = EDITIONS.fullmatch(ed)
        if (
            not m
            or b.get("platform_current") is not True
            or b.get("provenance") not in ORIGINALS
            or b.get("holding") != "sun"
            or b.get("status") != "active"
            or not isinstance(b.get("subject"), str)
            or b.get("subject") not in MAIN
        ):
            continue
        g = targets.get(m[1])
        if g and title_match(b, g):
            wanted[b["stage"], b["subject"]][ed] = (u, i, b, g)
    counts = data.get("counts")
    if not isinstance(counts, dict) or counts.get("preview_cards") != len(seen):
        fail("在库版次总数与目录声明不符")
    out = {}
    for (stage, subject), pool in sorted(wanted.items()):

        def make_url(offset, stage=stage, subject=subject):
            return download_url(stage, subject, offset)

        checked = set()
        for url, line, row in pages(read, release, "downloads", make_url, BATCH):
            if not isinstance(row.get("row_id"), str) or not row["row_id"] or row["row_id"] in checked:
                fail("重复分页或条目没有编号")
            checked.add(row["row_id"])
            ed = row.get("edition_id")
            if not isinstance(ed, str) or ed not in pool:
                continue
            u, i, b, g = pool[ed]
            choice = pair(b, row)
            if choice:
                if g["id"] in out:
                    fail("同一书目有多个声称为现行的文件")
                out[g["id"]] = dict(
                    choice,
                    goal=g,
                    index_url=u,
                    index_line=i,
                    directory_url=url,
                    line=line,
                    release=release,
                )
    if not out:
        fail("找不到对应的公开现行原件")
    return out


def saved(v, term):
    manifest = parse(v.meta("sun-index:" + term))
    if not isinstance(manifest, dict) or not manifest:
        fail("尚未刷新")
    policy = policy_for(v)

    def read(url):
        rule(policy, url)
        snap = v.one("SELECT * FROM snapshot WHERE id=? AND source_id=?", (manifest.get(url), SOURCE))
        if (
            not snap
            or snap["url"] != url
            or snap["final_url"] != url
            or not re.fullmatch("[a-f0-9]{64}", snap["hash"] or "")
            or snap["path"] != "snapshots/community/" + snap["hash"] + ".data"
        ):
            fail("缺少有效的分组快照")
        f = v.file(snap["path"])
        if f != v.home / snap["path"] or not f.is_file() or digest(f) != snap["hash"]:
            fail("快照损坏")
        return f.read_bytes()

    return catalog(read, goals(v, term))


def register(v, term, get):
    policy = policy_for(v)
    files = {}

    def read(url):
        rule(policy, url)
        files[url] = path = get(url)
        open_directory.checked(v, path, url)
        return path.read_bytes()

    result = catalog(read, goals(v, term))
    key = "sun-index:" + term
    with v.db:
        refs = {
            url: keben.seal(v, policy, f, url, policy["title"], dict(term=term))
            for url, f in files.items()
        }
        if v.meta(key) != dump(refs):
            v.setmeta(key, dump(refs))
            v.event("sun.index", term, entries=len(result), snapshots=refs)
        if saved(v, term) != result:
            fail("重读目录不一致")
    return result


def existing(v, item, *, verify=False):
    if not re.fullmatch("[0-9a-f]{12}", item.get("prefix", "")):
        fail("原件摘要前缀异常")
    rows = v.all("SELECT * FROM asset WHERE hash LIKE ?", (item["prefix"] + "%",))
    if not rows:
        return None
    r = rows[0]
    if (
        len(rows) != 1
        or r["technical"] != "passed"
        or r["bytes"] != item["size"]
        or r["pages"] != item["pages"]
        or r["path"] != archive.object_path(r["hash"], "pdf")
    ):
        return "blocked"
    f = v.file(r["path"])
    if (
        f != v.home / r["path"]
        or not f.is_file()
        or f.stat().st_size != r["bytes"]
        or keben.excluded(v, r["hash"])
        or (verify and digest(f) != r["hash"])
    ):
        return "blocked"
    return r["hash"]


def store_one(v, term, item, path):
    """仅内部调用，item 取自校验过的 saved() 结果。下载摘要前缀仅作交付核对。"""
    p = policy_for(v)
    if item != saved(v, term).get(item["goal"]["id"]):
        fail("交付项不在当前已封存的本站目录中")
    url = item["url"]
    rule(p, url)
    meta = open_directory.checked(v, path, url)
    sha = meta["hash"]
    if (
        not sha.startswith(item["prefix"])
        or meta["size"] != item["size"]
        or keben.excluded(v, sha)
        or archive.inspect_file(path, "pdf") != ("pdf", item["pages"])
    ):
        fail("交付的完整摘要前缀、长度、页数或格式不符")
    from . import personal

    pages = community.internal_notice(path)
    if pages and not personal.permitted(v, SOURCE, term):
        raise keben.RestrictedBook("发现内部资料限制标记", pages)
    refs = parse(v.meta("sun-index:" + term))
    goal = item["goal"]
    info = dict(
        via="sun_library",
        stage=goal["stage"],
        subject=goal["subject"],
        book_publisher=goal["publisher"],
        series_label=goal["label"],
        expected_hash=sha,
        filename=goal["title"] + ".pdf",
        expected_pages=item["pages"],
        grade=goal["grade"],
        volume=goal["volume"],
        system=goal["system"],
        use_scope=p["use_scope"],
        directory_snapshot=refs[item["directory_url"]],
        line=item["line"],
        detail_snapshot=refs[item["index_url"]],
        edition_line=item["index_line"],
        external_id=item["edition"],
        upstream_platform_id=item["platform_id"],
        source_release=item["release"],
        reported_acquired=item["source_date"],
        provenance=item["provenance"],
        card_reference=goal["id"],
        term_basis="本站标记平台现行，仅作线索，另核课标及正文",
    )
    with v.db:
        cid = sources.candidate(
            v,
            SOURCE,
            url,
            goal["title"],
            "student",
            "full",
            term,
            snap=refs[item["directory_url"]],
            page=DOWNLOADS,
            access="public_download",
            detail=personal.marked(info, pages),
        )
        if pages:
            personal.annotate(v, cid, sha, pages)
        if not v.scalar("SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha)):
            archive.stage_copy(v, path, cid, expected=sha)
        row = v.one("SELECT * FROM asset WHERE hash=? AND technical='passed'", (sha,))
        if (
            not row
            or row["path"] != archive.object_path(sha, "pdf")
            or digest(v.file(row["path"])) != sha
            or not v.scalar("SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha))
        ):
            fail("归档关系或原件校验未通过")
    if path == book_index.cache(v, url) and digest(path) == sha:
        path.unlink()
    return sha


def selection(v, entries, *, updates, verify):
    """目录前缀只用于查重。收件前重算原件摘要，绝不用短码核准版本。"""
    states = Counter()
    available = []
    priority = {"missing": 0, "review": 1, "current": 2}
    for item in entries.values():
        state = item["goal"]["state"]
        if state not in priority:
            fail("未知的书目状态")
        from . import personal

        refused = parse(v.meta("sun:rejected:" + item["edition"]))
        if refused and not personal.reconsider(v, refused.get("book_hash"), refused):
            states["restricted"] += 1
            continue
        known = existing(v, item, verify=verify)
        if known:
            states["blocked" if known == "blocked" else "known"] += 1
        elif state == "current" and not updates:
            states["alternative"] += 1
        else:
            states[state] += 1
            available.append(item)
    available.sort(key=lambda x: (priority[x["goal"]["state"]], x["size"], x["edition"]))
    return available, dict(states)


def accept(v, term, item, file):
    try:
        return store_one(v, term, item, file)
    except keben.RestrictedBook as exc:
        sha = digest(file)
        info = dict(
            source=SOURCE,
            edition=item["edition"],
            title=item["goal"]["title"],
            pages=exc.pages,
            url=item["url"],
            basis=str(exc),
            book_hash=sha,
            restricted=True,
        )
        with v.db:
            v.event("priority.rejected_stage", sha, **info)
            v.setmeta("sun:rejected:" + item["edition"], dump(info))
            v.setmeta("kb:rejected:" + sha, dump(info))
        if file == book_index.cache(v, item["url"]) and digest(file) == sha:
            file.unlink()
        raise


def workflow(v, term, *, refresh=False, offline=False, collect=False, updates=False, max_files=None):
    """读目录、验收件分开。只联机读取登记的发布清单和本站按钮。"""
    from . import priority_jobs
    from .storage import Pause

    if max_files is not None and (type(max_files) is not int or max_files < 1):
        fail("上限必须为正整数")
    online = (refresh or collect) and not offline
    if online:
        sources.seed(v)
    p = policy_for(v)
    traffic = Traffic(v.home, v.cfg)
    out = dict(source=SOURCE, term=term, saved=[], errors={}, network_bytes=0)
    code = 0
    with make_client(v.cfg) if online else nullcontext(None) as client:

        def get(url):
            return book_index.load(v, client, traffic, url, rule=rule(p, url), policy=p)

        try:
            entries = register(v, term, get) if refresh and online else saved(v, term)
        except book_index.DeliveryError as exc:
            out["errors"]["catalog"] = str(exc)[:160]
            out["network_bytes"] = traffic.total
            return out, 4 if exc.restricted else 2
        available, states = selection(v, entries, updates=updates, verify=collect)
        selected = available[:max_files]
        out.update(
            entries=len(entries),
            states=states,
            available=len(available),
            selected=len(selected),
            expected_bytes=sum(x["size"] for x in selected),
            plan=[
                dict(
                    id=x["goal"]["id"],
                    title=x["goal"]["title"],
                    state=x["goal"]["state"],
                    size=x["size"],
                    label=x["goal"]["label"],
                    pages=x["pages"],
                )
                for x in selected
            ],
        )
        if states.get("blocked"):
            code = 2
        if collect:
            for item in selected:
                if v.meta("paused") == "1":
                    raise Pause("用户暂停")
                try:
                    file = get(item["url"])
                    out["saved"].append(accept(v, term, item, file))
                except (ConfigurationError, ValueError, OSError, book_index.DeliveryError) as exc:
                    v.db.rollback()
                    out["errors"][item["edition"]] = str(exc)[:160]
                    if (
                        isinstance(exc, keben.RestrictedBook)
                        or isinstance(exc, book_index.DeliveryError)
                        and exc.restricted
                    ):
                        code = 4
                        break
                    code = 2
    out["network_bytes"] = traffic.total
    if out["saved"]:
        check, rc = priority_jobs.workflow(v, term, scan=True, offline=True)
        out.update(path=check["path"], analysis=check["analysis"], index=check["index"])
        code = max(rc, code)
    return out, code
