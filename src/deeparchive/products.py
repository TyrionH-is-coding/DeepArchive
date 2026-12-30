"""人教社产品中心。图书说明页和阅读平台各有独立入口，不能从题名推断同版。"""

import re
from collections import Counter
from urllib.parse import parse_qs, urlsplit

from filelock import FileLock, Timeout

from .fetch import Response, allowed
from .portal import ERRORS, FOCUS, Walk, advance, error_text, rank
from .sources import candidate, classify, policy_for, snapshot
from .storage import ConfigurationError, Pause, atomic, digest, inside, key, parse
from .verify import norm

LINK = "dd h3 a.fenlei:visible"
START = "https://www.pep.com.cn/products/jc/"


def filters(items):
    stages = {}
    for item in items:
        cid = parse_qs(urlsplit(item["url"]).query).get("cid", [""])[0]
        if item["title"] in ("小学", "初中", "高中") and cid:
            stages[cid] = item["title"]
    choices = {}
    for item in items:
        url = item["url"]
        route = urlsplit(url)
        if (
            route.netloc != "www.pep.com.cn"
            or route.scheme != "https"
            or route.path != "/products/search/"
            or not re.fullmatch(r"cid=[\d,]+", route.query)
        ):
            continue
        cid = parse_qs(route.query)["cid"][0]
        sid = cid if cid in stages else cid.rpartition(",")[0]
        if sid not in stages:
            continue
        subject = item["title"] if cid != sid else "全学科"
        if subject not in ("必修", "选修", ""):
            choices[url] = (stages[sid], subject)
    return sorted(
        [(stage, subject, url) for url, (stage, subject) in choices.items()],
        key=lambda x: ((x[0], x[1]) not in FOCUS, x[1] == "全学科", rank(x[1]), x[0]),
    )


def branch(w, page, stage, subject, url):
    w.entry(page, url)
    page.locator("div.page:visible").or_(
        page.get_by_text("很抱歉，没有找到", exact=False)
    ).first.wait_for(timeout=16000)
    text = norm(page.locator("body").inner_text())
    label = "教科书×" + stage + "×" + (subject + "×" if subject != "全学科" else "")
    if "很抱歉,没有找到" in text:
        raise ValueError("筛选无结果，页面未回显所选科目" if label not in text else "该筛选未返回产品")
    if label not in text:
        raise ValueError("页面未确认所选学段与学科")
    seen = set()
    expected = None
    reported = 0
    while True:
        w.check(page)
        pager = page.locator("div.page:visible").last
        count = re.search(r"共(\d+)页(\d+)条当前在第(\d+)页", norm(pager.inner_text()))
        if not count:
            raise ValueError("产品分页计数缺失")
        last, total, number = map(int, count.groups())
        if not expected:
            expected = last, total
        if expected != (last, total):
            raise ValueError("翻页期间总数变化")
        page.locator(LINK).first.wait_for()
        rows = page.locator(LINK).evaluate_all("as=>as.map(a=>({title:a.innerText.trim(),url:a.href}))")
        reason = advance(seen, rows, number, total)
        if reason:
            raise ValueError(reason)
        reported += len(rows)
        w.emit(
            "products",
            url=url,
            stage=stage,
            subject=subject,
            total=total,
            pages=last,
            number=number,
            links=rows,
        )
        if number >= last:
            break
        w.pace()
        pager.get_by_text("下一页", exact=True).click()
        page.wait_for_function(
            """n=>Array.from(document.querySelectorAll('div.page')).some(
           p=>p.offsetHeight&&p.innerText.replace(/\\s+/g,'').includes('当前在第'+n+'页'))""",
            arg=number + 1,
        )
        if label not in norm(page.locator("body").inner_text()):
            raise ValueError("翻页后筛选变化")
    if total != reported:
        raise ValueError(f"产品数不合，读得 {reported} 条，页面标示 {total} 条")


def observe(home, term, *, checkpoint=None):
    w = Walk(home, "PEP-01", "all", term, False)
    w.checkpoint = checkpoint
    w.emit("start", trace=w.trace, site="PEP-01", term=term, mode="products")
    try:
        with FileLock(inside(home, "state/pep-products.lock"), timeout=0), w.browser() as page:
            w.entry(page, START)
            menu = filters(
                page.locator(".main1_left_mly a[href]:visible").evaluate_all(
                    "links=>links.map(a=>({title:a.innerText.trim(),url:a.href}))"
                )
            )
            if not menu:
                raise ValueError("产品中心未发现学段入口")
            w.emit("directory", branches=menu)
            for stage, subject, url in menu:
                try:
                    branch(w, page, stage, subject, url)
                except ERRORS as exc:
                    w.emit("error", stage=stage, subject=subject, url=url, reason=error_text(exc))
                    if isinstance(exc, PermissionError) or re.search(
                        "验证|拒绝访问|访问受限|安全检查", page.title()
                    ):
                        break
    except Timeout as exc:
        raise Pause("产品目录浏览正在进行") from exc
    except ERRORS as exc:
        w.emit("error", reason=error_text(exc))
    w.emit("end", counts=dict(w.count))
    atomic(w.path.with_suffix(".sha256"), digest(w.path))
    return w.trace


def merge(v, trace, term):
    if not re.fullmatch("[a-f0-9-]{36}", trace):
        raise ConfigurationError("产品记录编号不合法")
    path = v.file(f"state/discovery/{trace}.jsonl")
    sha = digest(path)
    if sha != path.with_suffix(".sha256").read_text("ascii").strip():
        raise ConfigurationError("产品记录校验失败")
    rows = [parse(x) for x in path.read_text("utf8").splitlines()]
    if (
        not rows
        or rows[0].get("event") != "start"
        or rows[0].get("site") != "PEP-01"
        or rows[0].get("trace") != trace
        or rows[0].get("term") != term
        or rows[0].get("mode") != "products"
        or rows[-1].get("event") != "end"
        or rows[-1].get("counts") != dict(Counter(x["event"] for x in rows[:-1]))
    ):
        raise ConfigurationError("产品发现记录有缺失")
    policy = policy_for(v, "PEP-01")
    target = v.file(f"snapshots/{sha}.jsonl")
    if not target.exists():
        v.room(path.stat().st_size)
        atomic(target, path.read_bytes())
    if digest(target) != sha:
        raise ConfigurationError("产品记录冲突")
    pages = [r for r in rows if r["event"] == "products"]
    errors = [r for r in rows if r["event"] == "error"]
    found = {}
    for r in pages:
        if not allowed(r["url"], policy):
            raise ConfigurationError("目录超出白名单")
        for item in r["links"]:
            link = item["url"]
            if (
                item["title"]
                and allowed(link, policy)
                and re.fullmatch(r"https://www\.pep\.com\.cn/products/jc/[\w/-]+\.s?html", link)
            ):
                found.setdefault(link, (item["title"], r))
    summary = dict(
        trace=trace,
        term=term,
        mode="products",
        pages=len(pages),
        turns=sum(r["number"] > 1 for r in pages),
        observed=sum(len(r["links"]) for r in pages),
        admitted=len(found),
        errors=errors,
    )
    with v.db:
        sid, _ = snapshot(
            v,
            policy,
            START + "#products-" + trace,
            Response("saved", START, target, sha, target.stat().st_size),
            "人民教育出版社产品目录（可见页面）",
            summary,
        )
        for url, (title, r) in found.items():
            if not v.scalar(
                "SELECT 1 FROM candidate WHERE source_id=? AND url=? AND role='entry'",
                (policy["id"], url),
            ):
                candidate(
                    v,
                    policy["id"],
                    url,
                    title,
                    classify(title),
                    "entry",
                    term,
                    page=r["url"],
                    snap=sid,
                    access="metadata_only",
                    detail=dict(stage=r["stage"], subject=r["subject"], number=r["number"]),
                )
            if re.search("唱游|歌曲|配套音响|乐谱|伴奏|音乐", title + " " + r["subject"]):
                continue
            v.enqueue(
                "page",
                term,
                key(url),
                {"url": url, "depth": policy.get("depth", 1), "label": title},
                source=policy["id"],
                priority=4 if (r["stage"], r["subject"]) in FOCUS else 6,
            )
        v.event("products.discovered", sid, **summary)
    return summary
