"""从两份静态公开目录定位平台单册。只处理入口，不访问阅读器或估算下载权限。"""

import hashlib
import re
from collections import Counter, defaultdict
from urllib.parse import parse_qs, urljoin, urlsplit

from . import book_index, keben, sources
from . import priority_match as pm
from .adoption import MAIN
from .fetch import Traffic, allowed, make_client
from .storage import ConfigurationError, digest, dump, parse
from .verify import norm

HOME = "https://61me.com/keben/"
INDEX = "INDEX-61"
CROSSWALK = "INDEX-EG"
DETAIL = "https://basic.smartedu.cn/tchMaterial/detail"
PAGE = re.compile(
    re.escape(HOME) + r"(?:(?:yi|er|san|si|wu|liu|qi|ba|jiu)nianji-(?:shang|xia)"
    r"|gaozhong/(?:yuwen|shuxue|yingyu|sixiang-zhengzhi|lishi|dili|wuli|huaxue|shengwu)"
    r"|banben/tongbian)/"
)
ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
PIN = re.compile(
    r"https://raw\.githubusercontent\.com/OpenRaiser/EduGraph/[0-9a-f]{40}/catalog-supplements/smartedu-textbooks\.json"
)
BASE = {"contentType": ["assets_document"], "catalogType": ["tchMaterial"]}


def invalid(reason):
    raise ConfigurationError("逐册入口目录" + reason)


def policies(v):
    index = sources.policy_for(v, INDEX)
    cross = sources.policy_for(v, CROSSWALK)
    if (
        not index
        or not cross
        or index["url"] != HOME
        or not PIN.fullmatch(cross["url"])
        or not re.fullmatch("[a-f0-9]{64}", cross.get("sha256", ""))
        or any(
            p.get("adapter") != "reading_links"
            or p.get("access") != "metadata_only"
            or not p.get("https_only")
            or not allowed(p["url"], p)
            for p in (index, cross)
        )
    ):
        invalid("缺少已登记的目录或固定版本")
    return index, cross


def document(raw):
    if not raw or len(raw) > 3 * 1024**2:
        invalid("为空或过大")
    page = sources.soup_of(raw)
    if not page.h1 or "电子课本" not in page.h1.get_text() or page.select_one("input[type=password]"):
        invalid("标题已变或需要登录")
    return page


def discover(raw):
    urls = {urljoin(HOME, a["href"]) for a in document(raw).select("a[href]")}
    pages = sorted(u for u in urls if PAGE.fullmatch(u))
    if not pages:
        invalid("没有可用分组")
    return pages


def identifier(url, sub="tchMaterial"):
    """过滤跳转、片段、重复参数、额外参数和畸形编号。"""
    if not isinstance(url, str) or not url.startswith(DETAIL + "?") or re.search(r"[\s#%\\]", url):
        invalid("有非规范的阅读链接")
    try:
        fields = parse_qs(
            urlsplit(url).query, keep_blank_values=True, strict_parsing=True, max_num_fields=4
        )
    except ValueError:
        invalid("链接参数异常")
    ids = fields.pop("contentId", [])
    if len(ids) != 1 or not ID.fullmatch(ids[0]) or fields != {**BASE, "subCatalog": [sub]}:
        invalid("阅读链接参数不符")
    return ids[0]


def rows(url, raw):
    if not PAGE.fullmatch(url):
        invalid("来源分组不符")
    page = document(raw)
    found = []
    for line, a in enumerate(page.select('a[href*="tchMaterial/detail"]'), 1):
        code = identifier(a["href"])
        li = a.parent
        parts = li.find_all("p", recursive=False)
        if li.name != "li" or len(parts) < 2:
            invalid("条目结构发生变化")
        title = parts[0].get_text(" ", strip=True)
        if title and not any(subject in title for subject in MAIN):
            continue
        labels = parts[1].get_text(" ", strip=True).split(" · ")
        if len(labels) != 2 or not all(labels) or not title or max(map(len, [title, *labels])) > 300:
            invalid("缺少题名、版本或出版社")
        found.append(
            dict(
                title=title,
                label=labels[0],
                publisher=labels[1],
                platform_id=code,
                url=a["href"],
                reference=url,
                line=line,
            )
        )
    if not found:
        invalid("分组无阅读入口")
    return found


def editors(raw, policy):
    """只提取用于消歧的主编及主编号。别名、年份与目录页不能代替书内证据。"""
    if hashlib.sha256(raw).hexdigest() != policy["sha256"]:
        invalid("对照表与固定摘要不同")
    try:
        catalog = parse(raw)
        if (
            not isinstance(catalog, dict)
            or catalog.get("provider") != "smartedu"
            or catalog.get("schema") != 1
            or not isinstance(catalog.get("books"), list)
        ):
            invalid("对照表格式有变")
        out = {}
        for line, book in enumerate(catalog["books"], 1):
            if not isinstance(book, dict):
                invalid("对照表存在无效行")
            if book.get("subject") != "english" or book.get("stage") != "primary":
                continue
            code = identifier(book.get("source_url"), "dzjc")
            if (
                book.get("content_id") != code
                or code in out
                or not all(
                    isinstance(book.get(k), str) for k in ("publisher", "source_edition", "volume_label")
                )
            ):
                invalid("主编与编号对照异常")
            out[code] = dict(
                label=book["source_edition"],
                publisher=book["publisher"],
                unit=book["volume_label"],
                line=line,
                reference=policy["url"].replace(
                    "raw.githubusercontent.com/OpenRaiser/EduGraph/",
                    "github.com/OpenRaiser/EduGraph/blob/",
                ),
            )
        if not out:
            invalid("未检出英语主编对照")
        return out
    except (ValueError, TypeError, RecursionError) as exc:
        raise ConfigurationError("逐册入口对照表解析失败") from exc


def signature(s):
    # 保留课标修订、学制、教材变体、册次及题名中的主编。
    return norm(s).translate(str.maketrans("", "", "·•．・"))


def resolve(cards, entries, authors):
    names = defaultdict(list)
    used = {}
    for row in entries:
        code = row["platform_id"]
        key = tuple(signature(row[k]) for k in ("title", "label", "publisher"))
        if code in used:
            if used[code] != key:
                invalid("同一编号有互相矛盾的书目")
            continue
        names[key[0]].append(row)
        used[code] = key
    results = {}
    for group in cards.values():
        for c in group:
            title = signature(c["title"])
            label = signature(c.get("label"))
            presses = {pm.house(c["publisher"]), pm.house(c.get("reported_publisher"))} - {""}
            candidates = [
                d
                for d in names[title]
                if signature(d["label"]) in {label, label.split("(")[0]}
                and pm.house(d["publisher"]) in presses
            ]
            hits = []
            for d in candidates:
                code = d["platform_id"]
                if c.get("platform_id") and c["platform_id"] != code:
                    continue
                cross = None
                if len(candidates) > 1 or (code in authors and c.get("editor")):
                    cross = authors.get(code)
                    if (
                        not cross
                        or not c.get("editor")
                        or c.get("stage") != "小学"
                        or c.get("subject") != "英语"
                        or pm.editor(cross["label"]) != c["editor"]
                        or signature(cross["label"]).split("(")[0] != label.split("(")[0]
                        or pm.house(cross["publisher"]) not in presses
                        or signature(cross["unit"])
                        != signature((c.get("grade") or "") + (c.get("volume") or ""))
                    ):
                        continue
                hits.append(dict(d, cross=cross))
            if len(hits) == 1:
                results[c["id"]] = hits[0]
    counts = Counter(x["platform_id"] for x in results.values())
    return {cid: d for cid, d in results.items() if counts[d["platform_id"]] == 1}


def current(v, term, cards):
    saved = v.meta("reading:" + term)
    if not saved:
        return {}
    index, cross = policies(v)
    refs = parse(saved)

    def read(policy, url):
        ref = refs.get(url)
        snap = v.one("SELECT * FROM snapshot WHERE id=? AND source_id=?", (ref, policy["id"]))
        if (
            not snap
            or snap["url"] != url
            or snap["final_url"] != url
            or not allowed(url, policy)
            or snap["path"] != "snapshots/community/" + snap["hash"] + ".data"
        ):
            invalid("快照来源异常")
        path = v.file(snap["path"])
        if (
            path != v.home / snap["path"]
            or not path.is_file()
            or path.stat().st_size > 4 * 1024**2
            or digest(path) != snap["hash"]
        ):
            invalid("快照缺失或已改变")
        return path.read_bytes()

    pages = discover(read(index, HOME))
    if set(refs) != {HOME, cross["url"], *pages}:
        invalid("分组不完整")
    authors = editors(read(cross, cross["url"]), cross)
    for info in authors.values():
        info["sha256"] = cross["sha256"]
    entries = []
    for u in pages:
        raw = read(index, u)
        sha = hashlib.sha256(raw).hexdigest()
        entries.extend(dict(d, sha256=sha) for d in rows(u, raw))
    return resolve(cards, entries, authors)


def register(v, term, files):
    """全部页面校验完成后原子替换入口清单。保留旧快照供追溯。"""
    index, cross = policies(v)
    if (
        v.meta("term") != term
        or v.meta("priority.enabled") != "1"
        or HOME not in files
        or set(files) != {HOME, cross["url"], *discover(files[HOME].read_bytes())}
    ):
        invalid("分组清单或学期不符")
    cards = pm.goals(v, term)
    old = current(v, term, cards)
    refs = {}
    with v.db:
        for url, path in sorted(files.items()):
            policy = cross if url == cross["url"] else index
            refs[url] = keben.seal(v, policy, path, url, policy["title"], dict(term=term))
        key = "reading:" + term
        changed = v.meta(key) != dump(refs)
        v.setmeta(key, dump(refs))
        found = current(v, term, cards)
        if not found or old.keys() - found.keys():
            invalid("更新后丢失可定位条目，继续使用旧快照")
        if changed:
            v.event("reading.index", term, entries=len(found), snapshots=refs)
    return found


def workflow(v, term, *, refresh=False):
    if v.meta("term") != term or v.meta("priority.enabled") != "1":
        invalid("请先建立本学期主科索引")
    traffic = Traffic(v.home, v.cfg)
    try:
        if refresh:
            sources.seed(v)
            index, cross = policies(v)
            with make_client(v.cfg) as client:

                def get(u, p):
                    return book_index.load(v, client, traffic, u, policy=p)

                files = {HOME: get(HOME, index)}
                for u in discover(files[HOME].read_bytes()):
                    files[u] = get(u, index)
                files[cross["url"]] = get(cross["url"], cross)
            links = register(v, term, files)
        else:
            links = current(v, term, pm.goals(v, term))
    except book_index.DeliveryError as exc:
        return dict(term=term, error=str(exc), network_bytes=traffic.total), 4 if exc.restricted else 2
    report = dict(
        term=term,
        located=len(links),
        by_editor=sum(bool(x.get("cross")) for x in links.values()),
        network_bytes=traffic.total,
    )
    if refresh:
        from . import priority, priority_reports

        priority.rebuild(v, term)
        priority_reports.write(v)
        report["path"] = str(v.file("shelf/index.html"))
    return report, 0 if links else 2
