"""教材核价独立调查。只跟同一官方站点上的公开导航、当季公告与表格。"""

import csv
import re
from collections import defaultdict
from urllib.parse import urldefrag, urljoin, urlsplit

from .fetch import allowed
from .sources import ext, plain, register
from .storage import RES, ConfigurationError, dump, key, now, parse
from .survey import jurisdictions
from .tariff import region_of

NAV = re.compile(
    r"^(价格政策|教育收费|价格收费|通知公告|公示公告|政府公报|公示公[示告]栏|公告通知|价格管理|价格信息|出版管理|收费管理|价格公示|价格监测|价格服务|通知公示|收费公示|政策文件)(?:\(\d+\))?$"
)
ATTACHMENT = {"pdf", "xls", "xlsx", "et", "docx", "csv"}

# 只对已复核的公告按钮接受同一部门在政务云的正式附件重定向。
GOV_DELIVERY = {
    "fzggw.zj.gov.cn": [
        "zjjcmspublicnew.oss-cn-hangzhou-zwynet-d01-a.internet.cloud.zj.gov.cn/cms_files/filemanager/1568219/attach/"
    ],
}


def button_policy(p, locator):
    routes = GOV_DELIVERY.get(urlsplit(locator).hostname, [])
    return dict(p, allow=[*p["allow"], *routes], public_locator=locator)


def price_title(label, term):
    y, s = term.split("-")
    return bool(
        y + "年" in label
        and ("秋季" if s == "autumn" else "春季") in label
        and re.search("教材|教科书|教辅材料", label)
        and re.search("零售|定价|核价|价格", label)
        and not re.search("大学|高校|大中专|职校|中职|采购|招标|培训", label)
    )


def queue(v, term):
    ids = []
    with (RES / "config/price-portals.csv").open(encoding="utf-8-sig") as f:
        addresses = list(csv.DictReader(f))
    known = {x["code"]: x["region"] for x in jurisdictions()}
    for r in addresses:
        entry = r["url"]
        host = urlsplit(entry).hostname or ""
        if not host.endswith(".gov.cn") or r["region"] != known.get(r["code"]):
            raise ConfigurationError("核价部门入口需核对所属地区与正式网址")
        sid = f"RATE-{r['code']}-{r['type']}-{term}"
        register(
            v,
            dict(
                id=sid,
                url=entry,
                agency=r["agency"],
                region=r["region"],
                level="price",
                term=term,
                adapter="price_index",
                title=r["agency"],
                access="direct_file",
                allow=[host + "/"],
                depth=1,
                days=7,
                price_table=True,
                provisional=True,
                reference=r["reference"],
                stop_on_restriction=True,
            ),
        )
        ids.append(v.enqueue("page", term, key(entry), {"url": entry}, source=sid, priority=5))
    return ids


def images(policy, url, soup):
    """只采用公告实际列出的当季核价表原图，排除网页装饰、缩略图及未知页次。"""
    year, season = policy["term"].split("-")
    stamp = year + r"年?" + ("秋" if season == "autumn" else "春") + "季?"
    selected = {}
    block = policy.get("price_body")
    form = policy.get("form_title")
    heading = plain(soup.title).split(" - ", 1)[0]
    if form and (not block or heading != form or url != policy["url"] or not policy.get("form_count")):
        raise ValueError("原表标题、页数或来源需复查")
    if form:
        # 少数出版社将年份简写，限定到已逐份回看的公示地址和年月目录。
        stamp = "(?:20)?" + stamp[2:]
    display = policy.get("printed_heading", heading) if form else heading
    if block and (
        len(soup.select(block)) != 1
        or not re.search(stamp, display)
        or ("价格" not in heading and not form)
    ):
        raise ValueError("缺少对应学期与唯一的公告正文")
    for index, element in enumerate(soup.select(block + " img[src]" if block else "img[src]"), 1):
        title = element.get("title") or element.get("alt") or ""
        target = urljoin(url, element["src"])
        if block:
            title = display + f" 页面_{index}"
        if form and year not in urlsplit(target).path:
            raise ValueError("原表照片所在年份与登记学期不符")
        if not re.search(stamp, title) or (not form and not re.search("核价|价格", title)):
            continue
        if not (page := re.search(r"页面[_-]?([0-9]{1,4})(?:\.(?:jpe?g|png))?$", title, re.I)):
            continue
        if (
            not allowed(target, policy)
            or not target.startswith("https://")
            or ext(target) not in {"jpg", "jpeg", "png"}
            or any(x in target for x in ("?", "#", "thumb"))
        ):
            continue
        i = int(page[1])
        if i in selected and selected[i]["url"] != target:
            raise ValueError("核价原图存在重号，需复查")
        selected[i] = dict(
            url=target,
            title=title,
            kind="catalog",
            role="price_catalog",
            detail=dict(
                filename=urlsplit(target).path.rsplit("/", 1)[-1],
                anchor=title,
                price_image=True,
                price_table=True,
                source_number=i,
                announcement_title=heading,
                check_heading=display if display != heading else None,
            ),
        )
    if (
        not selected
        or (form and len(selected) != policy["form_count"])
        or sorted(selected) != list(range(1, len(selected) + 1))
        or len({x["url"] for x in selected.values()}) != len(selected)
    ):
        raise ValueError("核价公告原图缺失、缺号或重复，需复查")
    return [selected[k] for k in sorted(selected)]


def directory(p, url, soup, info):
    heading = plain(soup.find("h1")) or plain(soup.title)
    seen = set()
    term = p["term"]
    article = price_title(re.sub(r"\s+", "", heading), term)
    info["price_article"] = article
    info["price_html"] = article and bool(soup.find("table"))
    info["notices"] = []
    for link in soup.select("a[href]"):
        href = link["href"].strip()
        if not href or link.has_attr("onclick") or href.startswith(("#", "javascript:")):
            continue
        target = urldefrag(urljoin(url, href)).url
        if not allowed(target, p) or target in seen or target == url or urlsplit(target).query:
            continue
        label = re.sub(r"\s+", "", plain(link) or link.get("title", ""))
        if not label:
            continue
        fmt = ext(target)
        if fmt in ATTACHMENT:
            if not price_title(label, term) and not (
                article
                and re.fullmatch(
                    r"(?:附件(?:下载)?[\d一二三四五六七八九十：:.、-]*|.{0,80}(?:教材|教科书|教辅材料).{0,20}价格.{0,25})(?:\.\w+)?",
                    label,
                )
            ):
                continue
            if re.search(r"20\d\d年", label) and term[:4] + "年" not in label:
                continue
            if ("春季" if term.endswith("autumn") else "秋季") in label:
                continue
            info["links"].append(
                dict(
                    url=target,
                    title=label if price_title(label, term) else heading + " · " + label,
                    kind="catalog",
                    role="price_catalog",
                    detail={
                        "filename": urlsplit(target).path.rsplit("/", 1)[-1],
                        "anchor": label,
                        "section": heading,
                        "price_table": True,
                    },
                )
            )
        elif fmt in ("htm", "html", "shtml", "aspx", "jsp", ""):
            if price_title(label, term):
                info["notices"].append([label, target])
            elif NAV.fullmatch(label):
                info["nav"].append([label, target])
            else:
                continue
        else:
            continue
        seen.add(target)
    return info


def follow(v, p, info, term, parent, depth):
    if p["term"] != term:
        raise ConfigurationError("核价任务学期不匹配")
    if depth < p["depth"]:
        for label, target in info["nav"]:
            v.enqueue(
                "page",
                term,
                key(target),
                {"url": target, "depth": depth + 1, "label": label},
                source=p["id"],
                parent=parent,
                priority=6,
            )
    if not info["price_article"]:
        for label, target in info["notices"]:
            if not v.scalar("SELECT 1 FROM source WHERE url=? AND adapter='tariff'", (target,)):
                v.enqueue(
                    "page",
                    term,
                    key(target),
                    {"url": target, "depth": p["depth"] + 1, "label": label},
                    source=p["id"],
                    parent=parent,
                    priority=2,
                )


def evidence_by_region(v, term):
    entries = defaultdict(list)
    for r in v.all(
        """SELECT so.region,so.level,so.id,so.agency,so.adapter,so.policy,so.url AS entry,
            j.kind,j.state,j.error,j.next_check,j.id AS job,j.updated,j.payload,s.url,s.title,s.hash,s.id AS snap,s.path
            FROM source so LEFT JOIN job j ON j.source_id=so.id AND j.term=? AND j.kind IN ('page','download')
            LEFT JOIN snapshot s ON s.id=(SELECT t.id FROM snapshot t WHERE t.source_id=so.id
             AND t.url=json_extract(j.payload,'$.url') ORDER BY t.accessed DESC LIMIT 1)
            WHERE so.term=? AND json_extract(so.policy,'$.price_table')=1
            ORDER BY so.id,j.created""",
        (term, term),
    ):
        policy = parse(r["policy"])
        payload = parse(r["payload"]) or {}
        r["url"] = r["url"] or payload.get("url") or r["entry"]
        if not r["title"]:
            r["title"] = (
                v.scalar("SELECT title FROM candidate WHERE url=? LIMIT 1", (r["url"],)) or r["agency"]
            )
        region = region_of(r)
        if policy.get("regional_pages"):
            zones = v.all(
                "SELECT region,count(*) n FROM tariff WHERE snapshot_id=? AND active=1 GROUP BY region",
                (r["snap"],),
            )
            for item in zones:
                if item["region"] in ("全国", "待核"):
                    continue
                row = {k: x for k, x in r.items() if k not in ("payload", "policy")}
                row.update(
                    region=item["region"],
                    rows=item["n"],
                    layer="出版社公示" if r["level"] == "publisher" else "部门公告",
                    manual="逐张核对原图、地区及价格栏",
                )
                entries[item["region"]].append(row)
            continue
        if region in ("全国", "待核"):
            continue
        r.pop("policy")
        r.pop("payload")
        r["rows"] = v.scalar(
            "SELECT COUNT(*) FROM tariff WHERE snapshot_id=? AND active=1", (r["snap"],)
        )
        r["layer"] = (
            "出版社公示"
            if r["level"] == "publisher"
            else "政府转载"
            if r["level"] == "city" or "转载" in r["agency"]
            else "部门入口"
            if r["adapter"] == "price_index" and not r["rows"]
            else "部门公告"
        )
        r["manual"] = policy.get("access_note") or (
            "核对原表断栏与版本" if r["rows"] else "核对新公告及附件"
        )
        entries[region].append(r)
    return entries


def summarize(v, term, web=None):
    found = evidence_by_region(v, term)
    summary = defaultdict(int)
    for reg in jurisdictions():
        if reg["code"] == "CN":
            continue
        name = reg["region"]
        prev = v.one("SELECT * FROM tariff_survey WHERE region=? AND term=?", (name, term))
        prior = parse(prev["evidence"]) if prev else {}
        ext = (web or {}).get(name) or prior.get("web", [])
        entries = found.get(name, [])
        status = (
            "有可定位价格行"
            if any(x["rows"] for x in entries)
            else "发现公告或附件，逐册字段待核"
            if any(x["snap"] and x["layer"] != "部门入口" for x in entries)
            else "已查，未取得当季原表"
            if ext or any(x["state"] not in (None, "queued", "running") for x in entries)
            else "尚未查找"
        )
        summary[status] += 1
        query = [x["query"] for x in ext]
        ev = dump(dict(web=ext, sources=entries))
        check_on = min((x["next_check"] for x in entries if x["next_check"]), default=now(days=7))
        if prev and prev["evidence"] == ev and prev["status"] == status:
            continue
        v.sql(
            """INSERT OR REPLACE INTO tariff_survey(term,region,query,checked,status,evidence,next_check)
            VALUES(?,?,?,?,?,?,?)""",
            (term, name, dump(query), now() if status != "尚未查找" else None, status, ev, check_on),
        )
    return dict(summary)


def visible_links(policy, url, title, labels):
    """仅把正常页面中能点击的链接交给同一核价规则，不解析脚本或推测文件编号。"""
    from bs4 import BeautifulSoup

    tree = BeautifulSoup("<title></title><body></body>", "html.parser")
    tree.title.string = title
    for row in labels:
        if not row.get("label") or not row.get("url"):
            continue
        anchor = tree.new_tag("a", href=row["url"])
        anchor.string = row["label"]
        tree.body.append(anchor)
    return directory(policy, url, tree, dict(title=title, nav=[], links=[], external=[]))


def observe_price(w, page, url):
    status = w.entry(page, url, record=False)
    if status in (401, 403, 429):
        raise PermissionError(f"政府页面要求验证或限流 HTTP {status}")
    if status and status >= 400:
        raise ValueError(f"政府页面 HTTP {status}")
    page.locator("body").wait_for(timeout=16000)
    page.wait_for_timeout(3300)
    w.check(page)
    title = page.title().strip()
    if re.search("安全检查|验证|登录|拒绝访问|Forbidden|Access Denied", title, re.I):
        raise PermissionError("政府页面要求验证")
    labels = page.locator("a:visible[href]").evaluate_all("""aa=>aa.filter(a=>/^https?:/.test(a.href)
        && !a.hasAttribute('onclick')).map(a=>({label:(a.title&&a.title.length>a.innerText.trim().length?
             a.title:a.innerText.trim()||a.title||'').trim(),url:a.href}))""")
    if not title and not labels:
        raise ValueError("政府网页未显示可核实的内容")
    return dict(visible_links(w.policy, page.url, title, labels), http=status, visible=len(labels))


def rendered(v, sid, term, *, url=None, observations=None):
    import hashlib

    from .fetch import Response
    from .portal import ERRORS, Walk, error_text
    from .sources import offer, policy_for, snapshot
    from .storage import atomic, digest

    policy = policy_for(v, sid)
    if (
        not policy
        or not policy.get("price_table")
        or policy["term"] != term
        or policy["adapter"] not in ("price_index", "tariff")
        or policy["access"] != "direct_file"
    ):
        raise ConfigurationError("不是可核查的当季政府入口")
    url = url or policy["url"]
    if not (allowed(url, policy) and urlsplit(url).hostname.endswith(".gov.cn")):
        raise ConfigurationError("核价入口超出政府网站范围")
    try:
        info = observations
        if info is None:
            w = Walk(v.home, sid, "all", term, False, policy=policy)
            with w.browser() as page:
                info = observe_price(w, page, url)
        validated = visible_links(
            policy,
            url,
            info["title"],
            [dict(label=x["detail"]["anchor"], url=x["url"]) for x in info["links"]]
            + [dict(label=label, url=target) for label, target in info["notices"]],
        )
        if validated["links"] != info["links"] or validated["notices"] != info["notices"]:
            raise ConfigurationError("政府附件核对失败")
    except ERRORS as exc:
        error = error_text(exc)
        v.issue("source", error, source=sid, step="核价公告动态附件")
        v.event("price.rendered_error", sid, url=url, error=error)
        return dict(source=sid, error=error)
    doc = dict(
        title=info["title"],
        url=url,
        links=info["links"],
        notices=info["notices"],
        method="可见附件区",
        http=info.get("http"),
        visible=info.get("visible"),
    )
    blob = dump(doc).encode()
    sha = hashlib.sha256(blob).hexdigest()
    dest = v.file(f"snapshots/{sha}.json")
    if not dest.exists():
        v.room(len(blob))
        atomic(dest, blob)
    if digest(dest) != sha:
        raise ConfigurationError("政府公告可见附件快照冲突")
    snap, _ = snapshot(
        v, policy, url + "#visible", Response("saved", url, dest, sha, len(blob)), info["title"], doc
    )
    for x in info["links"]:
        offer(v, policy, page=url, snap=snap, term=term, **x)
    if policy["adapter"] == "price_index":
        follow(v, policy, {**info, "nav": []}, term, None, policy["depth"])
    v.event(
        "price.rendered",
        sid,
        snapshot=snap,
        url=url,
        links=len(info["links"]),
        notices=len(info["notices"]),
    )
    return dict(
        source=sid,
        snapshot=snap,
        links=len(info["links"]),
        notices=len(info["notices"]),
        http=info.get("http"),
        visible=info.get("visible"),
    )


def scan_rendered(v, term, *, hook=None, refresh=False):
    """重查已登记的可访问政府栏目。逐页保存结果，已完成的页面按登记复查日续跑。"""
    from .sources import policy_for

    results = []
    blocked = {
        urlsplit(parse(r["query"])["url"]).hostname
        for r in v.sql(
            """SELECT query FROM search_record WHERE subject_type='price_page'
             AND result='restricted' AND next_check>?""",
            (now(),),
        )
    }
    for j in v.all(
        """SELECT j.source_id,j.state,j.next_check,j.payload,j.updated FROM job j JOIN source s
        ON s.id=j.source_id WHERE s.term=? AND j.term=? AND j.kind='page'
        AND (s.adapter='price_index' OR json_extract(s.policy,'$.rendered_prices')=1)
        AND j.state!='restricted' AND j.state IN ('done','failed') ORDER BY j.source_id,j.priority,j.created""",
        (term, term),
    ):
        sid = j["source_id"]
        url = parse(j["payload"])["url"]
        host = urlsplit(url).hostname
        ref = key(term, sid, url)
        if not host or host in blocked or not host.endswith(".gov.cn") or urlsplit(url).query:
            continue
        older = v.one(
            """SELECT next_check,result FROM search_record WHERE subject_type='price_page'
          AND term=? AND ref=? ORDER BY checked DESC LIMIT 1""",
            (term, ref),
        )
        if older and older["next_check"] > now() and (not refresh or older["result"] == "restricted"):
            continue
        if hook:
            hook()
        v.room()
        info = rendered(v, sid, term, url=url)
        error = info.get("error", "")
        reason = (
            ("restricted" if "需要验证" in error or "要求验证" in error else "failed")
            if error
            else ("found" if info["links"] or info["notices"] else "no_hit")
        )
        if reason == "restricted":
            blocked.add(host)
        stamp = now()
        v.add(
            "search_record",
            id=key(ref, stamp),
            term=term,
            subject_type="price_page",
            ref=ref,
            checked=stamp,
            query=dump(dict(source=sid, url=url)),
            scope="政府页面可见附件区",
            result=reason,
            evidence=dump(info),
            reason=error or "按学期、教材关键词与文件类型筛选",
            next_check=now(days=30 if reason == "restricted" else policy_for(v, sid).get("days", 7)),
        )
        v.db.commit()
        results.append(info)
    return results


def attachment_buttons(p, url, soup):
    """同站公开公告的原始附件超链接。仅保存原公告定位，下载时从原快照核对后原样使用。"""
    from urllib.parse import parse_qsl

    root = urlsplit(url)
    if (
        p.get("adapter") != "price_index"
        or not p.get("price_table")
        or p.get("access") != "direct_file"
        or not allowed(url, p)
        or not root.hostname.endswith(".gov.cn")
        or root.query
        or root.fragment
        or root.scheme != "https"
    ):
        return
    heading = plain(soup.find("h1")) or plain(soup.title)
    if not price_title(re.sub(r"\s+", "", heading), p["term"]):
        return
    for a in soup.select("a[href]"):
        label = re.sub(r"\s+", "", plain(a))
        if (
            not price_title(label, p["term"])
            or a.has_attr("onclick")
            or a.find_parent(["template", "noscript"])
        ):
            continue
        u = urljoin(url, a["href"].strip())
        to = urlsplit(u)
        if (
            to.hostname != root.hostname
            or to.scheme != "https"
            or to.fragment
            or to.path != "/api-gateway/jpaas-web-server/front/document/download"
            or not allowed(u, p)
            or not to.query
            or len(to.query) > 3000
        ):
            continue
        args = parse_qsl(to.query, keep_blank_values=True)
        if len(args) != 2 or {k for k, _ in args} != {"fileName", "fileUrl"}:
            continue
        fields = dict(args)
        filename = fields["fileName"]
        if (
            not re.fullmatch(r"[\w +/=.-]{8,2048}", fields["fileUrl"], re.ASCII)
            or not re.fullmatch(r"[^/\\?#:\x00-\x1f]{1,160}\.pdf", filename, re.I)
            or not price_title(re.sub(r"\s+", "", filename), p["term"])
            or any((x in label) != (x in filename) for x in ("教辅", "教科书"))
        ):
            continue
        yield (
            dict(
                url=url + "#price-attachment-" + key(label, filename),
                title=label,
                kind="catalog",
                role="price_catalog",
                detail=dict(
                    anchor=label,
                    filename=filename,
                    public_button=True,
                    price_table=True,
                    section=heading,
                ),
            ),
            u,
        )


def button_location(v, job, p, locator):
    from .sources import soup_of
    from .storage import digest

    row = v.one(
        """SELECT s.path,s.hash,s.final_url,c.title,c.detail FROM candidate c JOIN snapshot s
        ON s.id=c.snapshot_id AND c.source_id=s.source_id WHERE c.id=? AND c.source_id=?
        AND c.url=? AND c.role='price_catalog' AND c.access='direct_file'""",
        (job["ref"], p["id"], locator),
    )
    if not row or job["kind"] != "download" or job["term"] != p["term"]:
        return None
    path = v.file(row["path"])
    if path.suffix != ".html" or not path.is_file() or digest(path) != row["hash"]:
        return None
    targets = {
        u
        for item, u in attachment_buttons(p, row["final_url"], soup_of(path.read_bytes()))
        if item["url"] == locator
        and item["title"] == row["title"]
        and item["detail"] == parse(row["detail"])
    }
    return next(iter(targets)) if len(targets) == 1 else None
