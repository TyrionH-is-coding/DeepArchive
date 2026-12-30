"""用公开目录中的单册编号查验下载菜单，独立保留标称页数、长度及实收结果。

只读取主科目录数据和下载菜单列明的 PDF。无登录、换线、页面拼接或脚本执行。
"""

import re
from collections import Counter
from datetime import datetime
from urllib.parse import unquote

from . import (
    archive,
    book_index,
    community,
    keben,
    open_directory,
    personal,
    reading_links,
    sources,
    sun_library,
)
from .adoption import MAIN
from .community_index import CatalogError, checked_json, path_ok
from .fetch import Response, Traffic, allowed, make_client
from .storage import ConfigurationError, digest, dump, key, now, parse

SOURCE = "SYN-DIR"
HOME = "https://textbook.synaiv.com/"
PUBLIC = "https://r1-ndr.ykt.cbern.com.cn/"
PREFIX = "edu_product/esp/assets/"
RELEASE = re.compile("[0-9a-f]{8,64}")
MAXINDEX = 4 * 1024**2
ID = reading_links.ID


def fail(reason):
    raise ConfigurationError("公开教材目录" + reason)


def policy_for(v):
    p = sources.policy_for(v, SOURCE)
    if (
        not p
        or p["url"] != HOME
        or p.get("adapter") != "catalog_files"
        or not p.get("https_only")
        or p["access"] != "direct_file"
        or not p.get("use_scope")
    ):
        fail("未启用原件来源")
    return p


def version(raw):
    if not raw or len(raw) > MAXINDEX:
        fail("入口为空或过大")
    html = sources.soup_of(raw)
    matches = html.select('meta[name="textbook-data"][content]')
    if (
        len(matches) != 1
        or not RELEASE.fullmatch(matches[0]["content"])
        or keben.DENIED.search(html.get_text())
    ):
        fail("入口改版或访问受限")
    return matches[0]["content"]


def chunk(release, code):
    if not RELEASE.fullmatch(release) or not ID.fullmatch(code):
        fail("编号异常")
    # 公开书目按编号首字节的高 6 位分组。分组号永不用于生成原件路径。
    return HOME + f"data/{release}/books/{int(code[:2], 16) // 4:02d}.json"


def read_json(raw):
    try:
        if not raw or len(raw) > MAXINDEX:
            fail("分组缺失或过大")
        return checked_json(raw)
    except CatalogError as exc:
        raise ConfigurationError("公开书目分组格式变化") from exc


def delivery(pdf):
    """限原文公布的默认下载链接，不从页图地址或书目编号猜测。"""
    if not isinstance(pdf, dict):
        fail("没有独立文件说明")
    path = pdf.get("path")
    if not isinstance(path, str) or len(path) > 1800 or not path.startswith(PREFIX):
        fail("原件不在允许目录")
    parts = path.removeprefix(PREFIX).split("/")
    if (
        len(parts) != 2
        or not parts[0].endswith(".pkg")
        or not ID.fullmatch(parts[0][:-4])
        or not re.fullmatch(r"(?:[A-Za-z0-9._()~-]|%[0-9A-Fa-f]{2})+\.pdf", parts[1])
    ):
        fail("下载路径或类型异常")
    try:
        name = unquote(parts[1], errors="strict")
    except UnicodeError as exc:
        raise ConfigurationError("文件名编码有误") from exc
    if not path_ok(name) or name != pdf.get("fileName") or ".." in name or re.search(r"[/\\:?#]", name):
        fail("文件名与下载项不一致")
    return PUBLIC + path, parts[0][:-4]


def entry(code, g, record, group, sha):
    """出版机构用平台所列原值校对，人工证实的合出关系仍归书内核对层。"""
    if (
        not isinstance(record, dict)
        or record.get("kind") != "book"
        or not isinstance(record.get("viewer"), dict)
    ):
        fail("该编号不是单册")
    b = record["viewer"]
    tags = b.get("tags")
    link = g.get("reading") or {}
    stage = g["stage"] + ("（五•四学制）" if g["system"] == "五四" else "")
    sig = reading_links.signature
    if (
        not ID.fullmatch(code)
        or link.get("platform_id") != code
        or b.get("id") != code
        or g.get("subject") not in MAIN
        or not isinstance(tags, dict)
        or not all(
            isinstance(a, str) and a.strip() and sig(a) == sig(x)
            for a, x in (
                (tags.get("stage"), stage),
                (tags.get("subject"), g["subject"]),
                (tags.get("version"), g["label"]),
                (record.get("title"), g["title"]),
                (b.get("title"), g["title"]),
                (b.get("publisher"), link.get("publisher")),
            )
        )
    ):
        fail("编号、出版者、学制、主编版本或题名有出入")
    pages = b.get("pages")
    n = pages.get("count") if isinstance(pages, dict) else None
    url, package = delivery(b.get("pdf"))
    length = b["pdf"].get("size")
    updated = b.get("updated")
    if (
        type(n) is not int
        or not 1 < n <= 5000
        or type(length) is not int
        or not 1024 < length < 2**32
        or not isinstance(updated, str)
        or not updated.endswith("Z")
    ):
        fail("缺少页数、字节或时间")
    try:
        day = datetime.fromisoformat(updated).date().isoformat()
    except ValueError as exc:
        raise ConfigurationError("上架时间无效") from exc
    # 同一教材的英语课本等可能采用另一资源包，保留两个独立标识，不能仅凭编号下结论。
    return dict(
        card=g["id"],
        platform_id=code,
        title=g["title"],
        label=g["label"],
        publisher=g["publisher"],
        subject=g["subject"],
        stage=g["stage"],
        grade=g.get("grade"),
        volume=g["volume"],
        system=g["system"],
        page=HOME + "book/" + code + "/",
        url=url,
        package=package,
        listing=group,
        sha256=sha,
        pages=n,
        size=length,
        updated=day,
    )


def collect_index(read, goals):
    import hashlib

    release = version(read(HOME))
    groups = {}
    for code, g in goals.items():
        groups.setdefault(chunk(release, code), {})[code] = g
    result = {}
    for u, group in sorted(groups.items()):
        raw = read(u)
        sha = hashlib.sha256(raw).hexdigest()
        obj = read_json(raw)
        for code, g in group.items():
            item = entry(code, g, obj.get(code), u, sha)
            result[item["card"]] = item
    if (
        not result
        or len(result) != len(goals)
        or len({x["url"] for x in result.values()}) != len(result)
    ):
        fail("分组为空或同一下载项指向不同教材")
    return result


def saved(v, term, goals=None):
    raw = v.meta("catalog-files:" + term)
    if not raw:
        return {}
    p = policy_for(v)
    refs = parse(raw)
    seen = set()

    def read(url):
        r = v.one("SELECT * FROM snapshot WHERE id=? AND source_id=?", (refs.get(url), SOURCE))
        if (
            not r
            or r["url"] != url
            or r["final_url"] != url
            or not allowed(url, p)
            or r["path"] != "snapshots/community/" + r["hash"] + ".data"
        ):
            fail("缺少可回读的分组快照")
        path = v.file(r["path"])
        if (
            path != v.home / r["path"]
            or not path.is_file()
            or path.stat().st_size > MAXINDEX
            or digest(path) != r["hash"]
        ):
            fail("分组快照校验失败")
        seen.add(url)
        return path.read_bytes()

    index = collect_index(read, sun_library.goals(v, term) if goals is None else goals)
    if seen != set(refs) or any(not allowed(i["url"], p) for i in index.values()):
        fail("分组变化或链接已超出白名单")
    return index


def register(v, term, get):
    p = policy_for(v)
    files = {}

    def read(url):
        if not allowed(url, p) or not url.startswith(HOME):
            fail("分组地址异常")
        path = files[url] = get(url)
        open_directory.checked(v, path, url)
        if path.stat().st_size > MAXINDEX:
            fail("分组过大")
        return path.read_bytes()

    index = collect_index(read, sun_library.goals(v, term))
    meta = "catalog-files:" + term
    with v.db:
        refs = {u: keben.seal(v, p, f, u, p["title"], dict(term=term)) for u, f in files.items()}
        if v.meta(meta) != dump(refs):
            v.setmeta(meta, dump(refs))
            v.event("catalog_files.index", term, entries=len(index), snapshots=refs)
        if saved(v, term) != index:
            fail("回读与原清单不一致")
    return index


def receipt_key(term, item):
    return "menu-file:" + key(term, item["url"], item["size"], item["pages"])


def status(v, term, item):
    """同一交付项只处理一次。已有明确访问限制的 URL 不因目录更新时间变化重试。"""
    if v.meta("menu-blocked:" + key(item["url"])):
        return "restricted"
    row = parse(v.meta(receipt_key(term, item)))
    if not row:
        return ""
    if row.get("state") != "saved":
        return row.get("state", "")
    a = v.one(
        """SELECT a.* FROM asset a JOIN acquisition ac ON ac.hash=a.hash
          JOIN candidate c ON c.id=ac.candidate_id WHERE a.hash=? AND c.url=? AND c.source_id=?""",
        (row["sha"], item["url"], SOURCE),
    )
    if a and a["technical"] == "retired":
        return "superseded"
    if (
        not a
        or a["technical"] != "passed"
        or a["format"] != "pdf"
        or a["path"] != archive.object_path(row["sha"], "pdf")
        or a["pages"] != item["pages"]
        or a["bytes"] != item["size"]
        or not v.file(a["path"]).is_file()
        or v.file(a["path"]).stat().st_size != a["bytes"]
    ):
        return "unavailable"
    return "saved"


def confirmed(v, term, item):
    if not item or saved(v, term).get(item["card"]) != item:
        fail("菜单或当期书目已变化")
    rule = policy_for(v)
    if not allowed(item["url"], rule) or not item["url"].startswith(PUBLIC + PREFIX):
        fail("下载入口异常")
    return rule


def restricted(v, term, item, code):
    confirmed(v, term, item)
    if code not in (401, 403, 407, 451):
        fail("未确认单册限制")
    label = "menu-blocked:" + key(item["url"])
    with v.db:
        if not v.meta(label):
            detail = dict(
                at=now(),
                term=term,
                platform_id=item["platform_id"],
                state="restricted",
                http=code,
                listing=item["sha256"],
                card=item["card"],
                url=item["url"],
            )
            v.setmeta(label, dump(detail))
            v.event("catalog_files.restricted", item["card"], **detail)


def accept(v, term, item, path):
    """复读封存条目与下载回执后，只从指定暂存位原子归档。重复运行校验同一摘要。"""
    p = confirmed(v, term, item)
    state = status(v, term, item)
    if state == "saved":
        sha = parse(v.meta(receipt_key(term, item)))["sha"]
        if digest(v.file(archive.object_path(sha, "pdf"))) != sha:
            fail("已有原件摘要变化")
        return sha
    if state:
        fail("此前访问受限、原件已替换或需要完整性核对")
    code = item["platform_id"]
    if (
        path not in (book_index.cache(v, item["url"]), v.file("staging/pr54-" + code + ".part"))
        or path.resolve() != path
        or not path.is_file()
        or path.stat().st_nlink != 1
    ):
        fail("不是本册独立下载暂存位")
    meta = open_directory.checked(v, path, item["url"])
    sha = meta["hash"]
    if (
        meta["size"] != item["size"]
        or keben.excluded(v, sha)
        or archive.inspect_file(path, "pdf") != ("pdf", item["pages"])
    ):
        fail("原件、册次、字节数或页数不符")
    pages = community.internal_notice(path)
    if pages and not personal.permitted(v, SOURCE, term):
        raise keben.RestrictedBook("发现内部资料限制标记", pages)
    before = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    if before and (
        before["technical"] != "passed"
        or before["pages"] != item["pages"]
        or before["path"] != archive.object_path(sha, "pdf")
        or digest(v.file(before["path"])) != sha
    ):
        fail("既有同摘要对象需独立核验")
    refs = parse(v.meta("catalog-files:" + term))
    info = dict(
        via="catalog_files",
        stage=item["stage"],
        subject=item["subject"],
        book_publisher=item["publisher"],
        series_label=item["label"],
        expected_hash=sha,
        filename=item["title"] + ".pdf",
        expected_pages=item["pages"],
        grade=item.get("grade"),
        volume=item["volume"],
        system=item["system"],
        use_scope=p["use_scope"],
        directory_snapshot=refs[item["listing"]],
        upstream_platform_id=code,
        package_id=item["package"],
        reported_update=item["updated"],
        card_reference=item["card"],
        term_basis="公开下载项，须另核版权页和正文",
    )
    # candidate 先落库。发生断电时 archive.recover 依赖这条记录恢复已移入的对象。
    with v.db:
        cid = sources.candidate(
            v,
            SOURCE,
            item["url"],
            item["title"],
            "student",
            "full",
            term,
            snap=refs[item["listing"]],
            page=item["page"],
            access="public_download",
            detail=personal.marked(info, pages),
        )
        if pages:
            personal.annotate(v, cid, sha, pages)
    res = Response("saved", item["url"], path, sha, meta["size"], headers=meta["headers"])
    archive.store(v, cid, res)
    with v.db:
        v.setmeta(receipt_key(term, item), dump(dict(state="saved", sha=sha, cid=cid, at=now())))
        if status(v, term, item) != "saved" or digest(v.file(archive.object_path(sha, "pdf"))) != sha:
            fail("已提交原件无法回读")
    return sha


def ref_info(item):
    return {k: item[k] for k in ("pages", "size", "updated", "page", "sha256", "package")}


def candidates(v, term, index, *, updates=False):
    goals = sun_library.goals(v, term)
    order = ("语文", "数学", "英语", "物理", "化学", "生物学", "思想政治", "历史", "地理", "道德与法治")
    pending = []
    reasons = Counter()
    dimensions = {
        tuple(r)
        for r in v.sql("""SELECT json_extract(p.detail,'$.card'),a.pages,a.bytes
            FROM priority_active p JOIN asset a USING(hash) WHERE p.tier IN ('P0','P1') AND a.technical='passed'""")
    }
    for item in index.values():
        g = goals[item["platform_id"]]
        state = status(v, term, item)
        if state:
            reasons[state] += 1
            continue
        current = g["current"]
        if current and not updates:
            reasons["on_shelf"] += 1
            continue
        if (item["card"], item["pages"], item["size"]) in dimensions:
            reasons["same_dimensions"] += 1
            continue
        pending.append(item)
    pending.sort(
        key=lambda x: (
            bool(goals[x["platform_id"]]["current"]),
            order.index(x["subject"]),
            -int(x["updated"].replace("-", "")),
            x["stage"],
            x["size"],
            x["card"],
        )
    )
    return pending, dict(reasons)


def workflow(
    v, term, *, refresh=False, offline=False, collect=False, updates=False, max_files=None, selected=()
):
    """默认只列计划。单册访问受限会单独记录，后续不重复请求。"""
    from contextlib import nullcontext

    from . import engine, jobs, priority_jobs
    from .fetch import transfer
    from .storage import Pause

    if max_files is not None and (type(max_files) is not int or max_files <= 0):
        fail("上限须为正整数")
    online = not offline and (refresh or collect)
    if online:
        sources.seed(v)
    p = policy_for(v)
    traffic = Traffic(v.home, {**v.cfg, "network": dict(v.cfg["network"], retries=1)})
    out = dict(source=SOURCE, term=term, saved=[], errors={}, network_bytes=0)
    code = 0
    with make_client(v.cfg) if online else nullcontext(None) as client:

        def get(u):
            return book_index.load(v, client, traffic, u, rule=dict(p, exact_urls=[u]), policy=p)

        try:
            index = register(v, term, get) if refresh and online else saved(v, term)
        except book_index.DeliveryError as exc:
            out["errors"]["catalog"] = str(exc)[:160]
            out["network_bytes"] = traffic.total
            return out, 4 if exc.restricted else 2
        if not index:
            fail("尚未归档，先更新公开目录")
        if selected:
            wanted = set(selected)
            if wanted - {x["platform_id"] for x in index.values()}:
                fail("未列入本学期书目")
            index = {k: i for k, i in index.items() if i["platform_id"] in wanted}
        queue, states = candidates(v, term, index, updates=updates)
        chosen = queue[:max_files]
        out.update(
            entries=len(index),
            states=states,
            available=len(queue),
            selected=len(chosen),
            expected_bytes=sum(i["size"] for i in chosen),
            plan=[
                {k: i[k] for k in ("title", "label", "platform_id", "updated", "size", "pages")}
                for i in chosen
            ],
        )
        if states.get("unavailable"):
            code = 2
        if collect:
            for item in chosen:
                engine.consume(v)
                if v.meta("paused") == "1":
                    raise Pause("用户暂停")
                url = item["url"]
                f = book_index.cache(v, url)
                try:
                    if online:
                        f.parent.mkdir(parents=True, exist_ok=True)
                        if not (
                            f.is_file()
                            and f.stat().st_size == item["size"]
                            and f.with_suffix(".resume").is_file()
                        ):
                            if gate := jobs.delivery_hold(v, SOURCE, url):
                                out["deferred"] = dict(
                                    until=gate["until"],
                                    reference=gate["job"],
                                    scope=gate.get("scope", "host"),
                                )
                                out["errors"][item["platform_id"]] = "沿用已有的访问限制，本次未请求"
                                code = 4
                                break
                            r = transfer(client, url, dict(p, exact_urls=[url]), f, traffic)
                            if r.status == "paused":
                                raise Pause(r.error)
                            if r.status_code in (401, 403, 407, 451):
                                restricted(v, term, item, r.status_code)
                                with v.db:
                                    jobs.remember_hold(
                                        v, SOURCE, url, r, item["card"], stop_source=False
                                    )
                            if r.status != "saved" or r.url != url:
                                raise book_index.DeliveryError(r)
                    out["saved"].append(accept(v, term, item, f))
                except (ConfigurationError, ValueError, OSError, book_index.DeliveryError) as exc:
                    v.db.rollback()
                    out["errors"][item["platform_id"]] = str(exc)[:160]
                    if (
                        isinstance(exc, keben.RestrictedBook)
                        or isinstance(exc, book_index.DeliveryError)
                        and (exc.restricted or exc.status_code == 429)
                    ):
                        code = 4
                        break
                    code = 2
    out["network_bytes"] = traffic.total
    if out["saved"] or (refresh and online) or (collect and out["errors"]):
        check, rc = priority_jobs.workflow(v, term, scan=bool(out["saved"]), offline=True)
        out.update(path=check["path"], analysis=check.get("analysis", {}), index=check["index"])
        code = max(code, rc)
    return out, code
