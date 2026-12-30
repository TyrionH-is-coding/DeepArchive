"""静态书目发现与点选单册交付。批量更新只访问公开学科页。"""

from contextlib import nullcontext
from urllib.parse import urlsplit

from . import engine, open_directory, sources
from . import keben as kb
from . import priority_match as pm
from .fetch import Traffic, allowed, make_client, transfer
from .storage import ConfigurationError, Pause, digest, dump, key


def cache(v, url):
    """路径来自地址摘要。避免重定向、链接或同名文件改写原件。"""
    relative = "staging/book-index/" + key(url) + ".part"
    path = v.file(relative)
    if path != v.home / relative:
        kb.fail("书目暂存路径存在链接")
    for f in (path, path.with_suffix(".resume")):
        if f.is_symlink() or (f.exists() and (not f.is_file() or f.stat().st_nlink != 1)):
            kb.fail("拒绝使用链接形式的暂存文件")
    return path


def load(v, client, traffic, url, *, rule=None, policy=None):
    p = policy or kb.policy_for(v)
    if not allowed(url, p):
        raise ConfigurationError("访问范围不符")
    u = urlsplit(url)
    rule = rule or dict(https_only=True, exact_routes=True, allow=[u.netloc + u.path])
    if not allowed(url, rule):
        raise ConfigurationError("链接不匹配")
    f = cache(v, url)
    if client is not None:
        f.parent.mkdir(parents=True, exist_ok=True)
        engine.consume(v)
        if v.meta("paused") == "1":
            raise Pause("用户已暂停")
        res = transfer(client, url, rule, f, traffic)
        if res.status != "saved" or not allowed(res.url, rule) or not allowed(res.url, p):
            raise DeliveryError(res)
    open_directory.checked(v, f, url)
    return f


class DeliveryError(Exception):
    def __init__(self, result):
        self.status_code = getattr(result, "status_code", 0)
        self.restricted = result.status == "restricted" or self.status_code in (401, 403, 407, 429, 451)
        super().__init__(result.error or result.status)


def sealed(v, url):
    """离线详情优先使用已校验的快照。无快照时允许从已完成的暂存件继续。"""
    row = v.one(
        """SELECT * FROM snapshot WHERE source_id=? AND url=?
                ORDER BY accessed DESC LIMIT 1""",
        (kb.SOURCE, url),
    )
    if row:
        path = v.file(row["path"])
        if (
            row["path"] != "snapshots/community/" + row["hash"] + ".data"
            or row["final_url"] != url
            or not path.is_file()
            or digest(path) != row["hash"]
        ):
            kb.fail("单册快照与原记录不符")
        return path
    return load(v, None, None, url)


def preview(v, term, slug, number, client, traffic):
    entry = kb.readback(v, slug, term).get(number)
    if not entry:
        kb.fail("当期学科目录中未列该编号")
    url = kb.detail_url(number)
    f = sealed(v, url) if client is None else load(v, client, traffic, url)
    book = kb.sheet(entry["entry"], f.read_bytes())
    card = kb.card_for(pm.goals(v, term), book)
    if client is not None:
        kb.seal(v, kb.policy_for(v), f, url, book["title"], dict(locator=entry["line"]))
        v.db.commit()
    return f, dict(
        book,
        card=card and card["id"],
        catalog_publisher=card and card["publisher"],
        scope=kb.policy_for(v)["use_scope"],
        url=url,
        locator=entry["line"],
    )


def receive(v, term, slug, number, f, book, client, traffic):
    """仅下载本次点选的书。无精确匹配或非公开下载时只登记入口。"""
    if not book["offered"] or not book["card"]:
        kb.fail("没有公开下载按钮或当季书目未唯一匹配")
    action = kb.SITE + "/api/download/" + number
    receipt = load(v, client, traffic, action)
    url, sha = kb.published(receipt.read_bytes())
    rule = kb.file_rule(url, kb.policy_for(v))
    if not allowed(url, rule) or kb.excluded(v, sha):
        kb.fail("来源或摘要不符，或已按旧版清理")
    known = v.one(
        """SELECT a.path,a.pages,c.id FROM asset a JOIN acquisition ac ON ac.hash=a.hash
        JOIN candidate c ON c.id=ac.candidate_id WHERE c.source_id=? AND c.access='public_download'
        AND c.term=? AND c.url=? AND json_extract(c.detail,'$.external_id')=?
        AND a.hash=? AND a.technical='passed'""",
        (kb.SOURCE, term, url, number, sha),
    )
    if known:
        if known["pages"] != book["pages"] or digest(v.file(known["path"])) != sha:
            kb.fail("已归档文件回读不符")
        return dict(state="existing", sha256=sha, candidate=known["id"])
    if client is None:
        staged = load(v, None, traffic, kb.detail_url(number))
        if digest(staged) != digest(f):
            kb.fail("暂存详情与最新书目不符")
        f = staged
    data = load(v, client, traffic, url, rule=rule)
    try:
        cid, h = kb.accept(v, term, slug, number, f, receipt, data)
    except kb.RestrictedBook as exc:
        info = dict(
            source=kb.SOURCE,
            id=number,
            title=book["title"],
            pages=book["pages"],
            url=book["url"],
            basis=str(exc),
            book_hash=sha,
            restricted=True,
        )
        with v.db:
            v.event("priority.rejected_stage", sha, **info)
            v.setmeta("kb:rejected:" + sha, dump(info))
        if data == cache(v, url) and digest(data) == sha:
            data.unlink()
        raise
    stored = v.one("""SELECT * FROM asset WHERE hash=? AND technical='passed'""", (sha,))
    if (
        not stored
        or h != sha
        or not v.scalar("SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha))
        or digest(v.file(stored["path"])) != sha
    ):
        kb.fail("保存的文件未通过回读")
    v.db.commit()
    if data == cache(v, url) and data != v.file(stored["path"]) and digest(data) == sha:
        data.unlink()
    return dict(state="saved", sha256=sha, candidate=cid)


def workflow(v, term, *, refresh=False, offline=False, sections=None, detail=None, receive_book=False):
    """普通查询不联网。遇到访问限制停止本次联网，保留已验证的快照。"""
    if v.meta("term") != term or v.meta("priority.enabled") != "1":
        raise ConfigurationError("请先建立本学期主科索引")
    selected = tuple(dict.fromkeys(sections or kb.SECTIONS))
    if (
        not selected
        or set(selected) - set(kb.SECTIONS)
        or receive_book
        and not detail
        or detail is not None
        and (len(selected) != 1 or not kb.ID.fullmatch(detail))
    ):
        kb.fail("逐册查询需要一个学科和一个已编目的单册编号")
    online = (refresh or receive_book) and not offline
    if online:
        sources.seed(v)
    traffic = Traffic(v.home, v.cfg)
    out = dict(source=kb.SOURCE, term=term, sections={}, errors={})
    restricted = False
    with make_client(v.cfg) if online else nullcontext(None) as client:
        for slug in selected:
            if restricted:
                out["errors"][slug] = "前序访问受限，保留已有快照"
                continue
            try:
                if refresh and online:
                    path = load(v, client, traffic, kb.section_url(slug))
                    kb.register(v, slug, path, term)
                    v.db.commit()
                rows = kb.readback(v, slug, term)
                out["sections"][slug] = len(rows)
                if detail is not None:
                    f, book = preview(v, term, slug, detail, client, traffic)
                    out["detail"] = book
                    if receive_book:
                        out["delivery"] = receive(v, term, slug, detail, f, book, client, traffic)
            except (ConfigurationError, ValueError, OSError, DeliveryError) as exc:
                if online or receive_book:
                    v.db.rollback()
                out["errors"][slug] = str(exc)[:175]
                restricted = isinstance(exc, DeliveryError) and exc.restricted
    out.update(entries=sum(out["sections"].values()), network_bytes=traffic.total)
    if out.get("delivery"):
        from . import priority_jobs

        status, code = priority_jobs.workflow(v, term, scan=True, offline=True)
        out.update(path=status["path"], analysis=status["analysis"], index=status["index"])
        return out, code
    return out, (4 if restricted else 2 if out["errors"] else 0)
