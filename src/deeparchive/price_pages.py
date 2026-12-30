"""逐页检查省级政府公示栏目。只点击页面上看得见的分页控件，不拼接下一页网址。"""

import hashlib
import re
from urllib.parse import urlsplit

from .fetch import allowed
from .portal import ERRORS, Walk, error_text
from .price_survey import NAV, visible_links
from .sources import policy_for
from .storage import ConfigurationError, atomic, dump, key, now, parse

DATE = re.compile(r"(?<!\d)(20\d\d)[./年\-](0?[1-9]|1[0-2])[./月\-](0?[1-9]|[12]\d|3[01])(?!\d)")
PAGERS = "a:visible, button:visible, [role=button]:visible, .next:visible, .nextpage:visible, .layui-laypage a:visible"
FIELDS = """els => els.map((a,i)=>{
    const s = (a.innerText || '').trim();
    const label = (a.title && a.title.length>s.length ? a.title : s || a.getAttribute('aria-label') || '').trim();
    const block = a.closest('[class*="pagi" i],[class*="page" i],[id*="page" i],[class*="pager" i]');
    const around = a.parentElement?.innerText || '';
    const pager = !!block || /页|\\d\\s+\\d\\s+\\d/.test(around.slice(-140));
    const disabled=a.matches('[disabled],.disabled,[aria-disabled=true],.current,.active')||
      a.parentElement?.matches('li.disabled,li.active,[aria-disabled=true]');
    const container = a.closest('li, tr, dd') || a.parentElement;
    const row=container?.innerText||'';
    return {i, text:s.slice(0,35),label:label.slice(0,220),pager,disabled,
      same:a.matches('a') && (a.getAttribute('target') || '').toLowerCase()==='_blank',
      click:!!a.onclick||a.hasAttribute('onclick')||!!a.getAttribute('href')?.startsWith('javascript:'),
      url:a.matches('a[href]')&&/^https?:/.test(a.href)?a.href:'',
      dates:row.length<420?row:''}
})"""


def label_dates(text):
    return [f"{y}-{int(m):02d}-{int(d):02d}" for y, m, d in DATE.findall(text)]


def public(u, p):
    a = urlsplit(u)
    return bool(
        a.hostname
        and a.hostname.endswith(".gov.cn")
        and not a.query
        and not a.fragment
        and allowed(u, p)
    )


def inspect_directory(rows, p, address, title, number):
    labels = []
    stable = []
    dates = []
    next_button = None
    numbered = None
    for r in rows:
        x = re.sub(r"\s+", "", r["text"]) or r["label"]
        u = r.get("url") or ""
        if r.get("pager") and not r.get("disabled"):
            if (not u or public(u, p)) and (
                r.get("click") or not u or urlsplit(u).hostname == urlsplit(address).hostname
            ):
                if x == str(number + 1):
                    numbered = r
                elif re.fullmatch(r"[>»›→]*下[一]?页[>»›→]*|[>»›→]", x) or r["label"] in (
                    "下一页",
                    "下页",
                ):
                    next_button = r
        if not u or r.get("click") or not public(u, p) or not r.get("label"):
            continue
        label = r["label"].strip()
        labels.append(dict(label=label, url=u))
        if len(label) >= 8 and not re.search("备案号|ICP备|公安备", label):
            day = label_dates(r.get("dates", ""))
            if len(day) == 1:
                dates.extend(day)
            stable.append((u, label))
    info = visible_links(p, address, title, labels)
    signature = hashlib.sha256(dump(sorted(set(stable))).encode()).hexdigest()
    return dict(
        number=number,
        url=address,
        title=title,
        visible=len(labels),
        articles=len(stable),
        signature=signature,
        dates=len(dates),
        first=min(dates, default=None),
        last=max(dates, default=None),
        notices=info["notices"],
        links=info["links"],
    ), numbered or next_button


def scan(w, page, url, *, max_pages=60):
    result = dict(source=w.site, term=w.term, start=url, started=now(), pages=[], outcome="no_hit")
    seen = set()
    old = 0
    denied = []

    def check_response(response):
        if (
            response.request.is_navigation_request()
            and response.status in (401, 403, 429)
            and w.allowed(response.url)
        ):
            denied.append(response.status)

    page.on("response", check_response)
    try:
        status = w.entry(page, url, record=False)
        if status and status >= 400 and not denied:
            raise ValueError(f"政府栏目 HTTP {status}")
        page.locator("body").wait_for(timeout=16000)
        for n in range(1, max_pages + 1):
            if w.checkpoint:
                w.checkpoint()
            page.wait_for_timeout(1650 if n == 1 else 1000)
            for attempt in range(4):
                if denied:
                    raise PermissionError(f"政府页面要求验证或限流 HTTP {denied[0]}")
                w.check(page)
                if not public(page.url, w.policy):
                    raise ValueError("栏目地址超出政府公开页范围")
                title = page.title().strip()
                body = page.locator("body").inner_text()
                if re.search(
                    r"安全检查|验证|登录|拒绝访问|Forbidden|Access Denied", title, re.I
                ) or re.search("验证码|人机验证|请求过于频繁", body[:160]):
                    raise PermissionError("栏目要求验证或登录")
                controls = page.locator(PAGERS)
                raw = controls.evaluate_all(FIELDS)
                info, control = inspect_directory(raw, w.policy, page.url, title, n)
                sig = info["signature"]
                if sig not in seen and (info["articles"] or attempt == 3):
                    break
                if attempt < 3:
                    page.wait_for_timeout(860)
            if sig in seen:
                raise ValueError("可见公告内容重复，停止翻页")
            if not info["articles"]:
                raise ValueError("未见可核实的公告列表")
            seen.add(sig)
            info.update(checked=now(), http=status)
            result["pages"].append(info)
            if info["links"] or info["notices"]:
                result["outcome"] = "found"
            if info["dates"] >= 4 and info["last"] < w.term[:4] + "-01-01":
                old += 1
            else:
                old = 0
            if old >= 2:
                result["stop"] = "连续两页公告早于目标年份"
                break
            if not control:
                result["stop"] = "未见下一页" if n == 1 else "已到可见分页末尾"
                break
            if n == max_pages:
                result["outcome"] = "partial"
                result["stop"] = "本批达到页数上限，待续查"
                break
            w.pace()
            button = controls.nth(control["i"])
            if button.inner_text().strip()[:35] != control["text"]:
                raise ValueError("分页控件位置已变化")
            info["click"] = control["text"] or control["label"]
            if control.get("same") and control["url"]:
                status = w.entry(page, control["url"], record=False)
            else:
                button.click(timeout=10500)
                status = None
    except ERRORS as exc:
        result.update(
            outcome="restricted"
            if isinstance(exc, PermissionError) or denied
            else "partial"
            if seen
            else "failed",
            stop=error_text(exc),
        )
    result["checked"] = now()
    return result


def directories(v, term, refresh=False):
    blocked = set()
    for r in v.all(
        """SELECT query FROM search_record WHERE subject_type IN ('price_page','price_directory')
           AND result='restricted' AND next_check>?""",
        (now(),),
    ):
        blocked.add(urlsplit(parse(r["query"])["url"]).hostname)
    for r in v.all(
        """SELECT json_extract(payload,'$.url') url FROM job WHERE state='restricted' AND next_check>?""",
        (now(),),
    ):
        if r["url"]:
            blocked.add(urlsplit(r["url"]).hostname)
    seen = set()
    for row in v.all(
        """SELECT j.source_id sid,j.payload FROM job j JOIN source s ON s.id=j.source_id
        WHERE s.adapter='price_index' AND s.term=? AND j.term=? AND j.kind='page' AND j.state='done'
        AND json_extract(j.payload,'$.depth')>=1 ORDER BY j.source_id,j.priority,j.created""",
        (term, term),
    ):
        payload = parse(row["payload"])
        label = payload.get("label", "")
        url = payload["url"]
        sid = row["sid"]
        if not NAV.fullmatch(label) or label.startswith("价格监测"):
            continue
        p = policy_for(v, sid)
        if not public(url, p) or urlsplit(url).hostname in blocked:
            continue
        if url.rstrip("/") in seen:
            continue
        seen.add(url.rstrip("/"))
        ref = key(sid, term, url)
        checked = v.one(
            """SELECT result,next_check FROM search_record WHERE term=? AND ref=? AND subject_type='price_directory'
            ORDER BY checked DESC LIMIT 1""",
            (term, ref),
        )
        if (
            checked
            and checked["next_check"] > now()
            and (not refresh or checked["result"] == "restricted")
        ):
            continue
        yield dict(source=sid, term=term, url=url, label=label, ref=ref)


def visit(v, entry, hook=None):
    sid = entry["source"]
    p = policy_for(v, sid)
    if (
        p.get("adapter") != "price_index"
        or p.get("term") != entry["term"]
        or not public(entry["url"], p)
    ):
        raise ConfigurationError("需指定政府核价栏目")
    w = Walk(v.home, sid, "all", entry["term"], False, policy=p)
    w.checkpoint = hook
    with w.browser() as page:
        out = scan(w, page, entry["url"])
    data = dump(out)
    h = hashlib.sha256(data.encode()).hexdigest()
    path = v.file("state/discovery/directory-" + h + ".json")
    atomic(path, data)
    return path


def validate(v, entry, doc):
    """重放前从任务和白名单核实来源，用当前解析器重验每条可见线索。"""
    from datetime import datetime

    sid, term, url = entry["source"], entry["term"], entry["url"]
    p = policy_for(v, sid)
    if (
        not p
        or p.get("adapter") != "price_index"
        or not p.get("price_table")
        or p["term"] != term
        or not public(url, p)
        or (doc.get("source"), doc.get("term"), doc.get("start")) != (sid, term, url)
    ):
        raise ConfigurationError("政府栏目来源或学期不符")
    label = v.scalar(
        """SELECT json_extract(payload,'$.label') FROM job
        WHERE term=? AND source_id=? AND kind='page' AND state='done'
        AND json_extract(payload,'$.url')=? AND json_extract(payload,'$.depth')>=1""",
        (term, sid, url),
    )
    if not label or not NAV.fullmatch(label) or label.startswith("价格监测"):
        raise ConfigurationError("政府栏目未登记")
    try:
        t0 = datetime.fromisoformat(doc["started"])
        t1 = datetime.fromisoformat(doc["checked"])
        if t0 > t1 or t1 > datetime.fromisoformat(now()):
            raise ConfigurationError("政府栏目检查时间无效")
        if (
            doc["outcome"] not in ("found", "partial", "failed", "restricted", "no_hit")
            or not doc["stop"]
            or len(doc["pages"]) > 60
        ):
            raise ConfigurationError("政府栏目记录无效")
        seen = set()
        hits = 0
        for i, page in enumerate(doc["pages"], start=1):
            u = page["url"]
            time = datetime.fromisoformat(page["checked"])
            if (
                not public(u, p)
                or urlsplit(u).hostname != urlsplit(url).hostname
                or page["number"] != i
                or page["signature"] in seen
                or not re.fullmatch("[a-f0-9]{64}", page["signature"])
                or (i > 1 and not doc["pages"][i - 2].get("click"))
                or not t0 <= time <= t1
                or not 0 < page["articles"] <= page["visible"]
                or (page["http"] is not None and page["http"] >= 400)
            ):
                raise ConfigurationError("分页网址、顺序或页面签名无效")
            t0 = time
            seen.add(page["signature"])
            links = page["links"]
            notices = page["notices"]
            labels = [dict(label=x["detail"]["anchor"], url=x["url"]) for x in links]
            labels += [dict(label=title, url=target) for title, target in notices]
            observed = visible_links(p, u, page["title"], labels)
            if (
                any(not public(a["url"], p) for a in labels)
                or observed["notices"] != notices
                or observed["links"] != links
                or len(labels) > page["visible"]
            ):
                raise ConfigurationError("核价公告或附件不符")
            hits += len(labels)
        if doc["outcome"] in ("found", "no_hit") and (
            not seen or bool(hits) != (doc["outcome"] == "found")
        ):
            raise ConfigurationError("公告数量与分页结论不符")
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise ConfigurationError("政府栏目记录不完整") from exc
    return p, label


def merge(v, entry, path):
    from .fetch import Response
    from .price_survey import rendered
    from .sources import snapshot
    from .storage import digest

    if (
        path.resolve().parent != v.file("state/discovery").resolve()
        or not path.is_file()
        or path.stat().st_size > 8 * 1024**2
    ):
        raise ConfigurationError("政府目录快照路径无效")
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if path.name != "directory-" + sha + ".json":
        raise ConfigurationError("政府目录快照校验失败")
    doc = parse(data.decode("utf-8"))
    p, label = validate(v, entry, doc)
    term, sid, url = entry["term"], entry["source"], entry["url"]
    ref = key(sid, term, url)
    rid = key(ref, doc["checked"])
    old = v.scalar("SELECT evidence FROM search_record WHERE id=?", (rid,))
    if old:
        if parse(old).get("sha256") != sha:
            raise ConfigurationError("政府目录时间冲突")
        return dict(source=sid, id=rid, reused=True)
    dest = v.file("snapshots/" + sha + ".json")
    if not dest.exists():
        v.room(len(data))
        atomic(dest, data)
    if digest(dest) != sha:
        raise ConfigurationError("政府目录备份校验失败")
    snap, _ = snapshot(
        v, p, url + "#pagination", Response("saved", url, dest, sha, len(data)), label, doc
    )
    pages = doc["pages"]
    for page in pages:
        if page["notices"] or page["links"]:
            rendered(
                v, sid, term, url=page["url"], observations={**page, "nav": [], "price_article": False}
            )
    reason = doc["stop"]
    outcome = doc["outcome"]
    if outcome == "restricted" and reason == "栏目地址超出政府公开页范围":
        outcome = "partial" if pages else "failed"
    ev = dict(snapshot=snap, sha256=sha, pages=pages, label=label)
    v.add(
        "search_record",
        id=rid,
        term=term,
        subject_type="price_directory",
        ref=ref,
        checked=doc["checked"],
        query=dump(dict(source=sid, url=url)),
        scope="逐页检查政府栏目可见公告",
        result=outcome,
        evidence=dump(ev),
        reason=reason,
        next_check=now(days=30 if outcome == "restricted" else p.get("days", 7)),
    )
    counts = dict(
        pages=len(pages),
        notices=sum(len(x["notices"]) for x in pages),
        links=sum(len(x["links"]) for x in pages),
    )
    v.event("price.directory", sid, snapshot=snap, entry=url, result=outcome, **counts)
    return dict(source=sid, id=rid, result=outcome, **counts)


def survey(v, term, *, hook=None, refresh=False):
    blocked = set()
    results = []
    for entry in directories(v, term, refresh=refresh):
        host = urlsplit(entry["url"]).hostname
        if host in blocked:
            continue
        if hook:
            hook()
        v.room()
        path = visit(v, entry, hook)
        with v.db:
            record = merge(v, entry, path)
        if record.get("result") == "restricted":
            blocked.add(host)
        results.append(record)
        if hook and (record.get("notices") or record.get("links")):
            hook()
    return results


def rows(v, term):
    from .finding import latest

    for r in latest(v, term, "price_directory").values():
        ev = r["ev"]
        for page in ev["pages"] or [{}]:
            yield dict(
                **parse(r["query"]),
                label=ev["label"],
                result=r["result"],
                reason=r["reason"],
                checked=r["checked"],
                next_check=r["next_check"],
                snapshot=ev["snapshot"],
                sha256=ev["sha256"],
                page=page.get("number"),
                page_url=page.get("url"),
                signature=page.get("signature"),
                http=page.get("http"),
                articles=page.get("articles"),
                first=page.get("first"),
                last=page.get("last"),
                click=page.get("click"),
                notices=page.get("notices", []),
                links=page.get("links", []),
            )
