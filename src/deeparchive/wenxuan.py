"""文轩优教公开书目。仅使用学科入口、页面控件和明确展示的书目信息。"""

import re
from urllib.parse import parse_qs, urlsplit

from .portal import ERRORS, FOCUS, error_text, rank
from .verify import norm


def menu(w, p):
    w.entry(p, w.policy["url"])
    if w.policy["title"] not in p.title():
        raise ValueError("文轩学科栏目标题有变")
    selector = p.locator("a[href*='/dzjc/front/list'][href*='subjectCode']:visible")
    selector.first.wait_for(timeout=20000)
    p.wait_for_timeout(1500)
    rows = selector.evaluate_all("aa=>aa.map(a=>({url:a.href,label:a.innerText.trim()}))")
    branches = {}
    for x in rows:
        u = urlsplit(x["url"])
        q = parse_qs(u.query)
        if (
            not w.allowed(x["url"])
            or u.scheme != "https"
            or not u.path.endswith("/front/list")
            or set(q) != {"subjectCode", "phaseCode"}
            or not x["label"]
            or not all(len(v) == 1 and re.fullmatch(r"[a-zA-Z0-9_]+", v[0]) for v in q.values())
        ):
            continue
        stage = {"period_small": "小学", "period_middle": "初中", "period_high": "高中"}.get(
            q["phaseCode"][0]
        )
        if stage:
            branches[x["url"]] = (stage, x["label"])
    if not branches:
        raise ValueError("缺少可见学科入口")
    return sorted(
        [(s, k, url) for url, (s, k) in branches.items()],
        key=lambda x: (x[:2] not in FOCUS, rank(x[1]), x[0]),
    )


def visible(w, p, stage, subject):
    candidates = p.locator(".subTitle:visible").evaluate_all("""rows=>rows.map(e=>{
        const a=e.querySelector('a.a2[href]'), d=e.querySelector('.a3');
        const text=s=>e.querySelector(s)?.innerText.trim()||'';
        return {title:text('.t1'),publisher:text('.t2'),size:text('.t3'),
                url:a?.offsetWidth?a.href:'',download:d?.offsetWidth?d.innerText.trim():''}
    })""")
    cards = []
    for c in candidates:
        c["publisher"] = c["publisher"].strip("[]【】")
        if not c["title"] or not c["publisher"]:
            raise ValueError("卡片缺少出版单位或题名")
        if c["url"] and (
            not w.allowed(c["url"])
            or not re.fullmatch(
                r"https://www\.winshareyj\.com/winshare-web-cscfront/dzjc/front/view/[\w-]+", c["url"]
            )
        ):
            raise ValueError("阅读入口超出该来源范围")
        cards.append(dict(c, system=stage, stage=stage, subject=subject, anchors=1, platform_id=""))
    return cards


def page_data(w, p, stage, subject, number):
    w.check(p)
    active = p.locator(".selection_list:visible .selection_selected:visible").all_inner_texts()
    if list(map(norm, active[:2])) != [norm(stage), norm(subject)] or any(
        norm(x) != "全部" for x in active[2:]
    ):
        raise ValueError("学段、学科或版本筛选与预期不符")
    pages = p.locator(".pagenum:visible")
    count = 1
    if pages.count():
        current = pages.locator(".pages .on:visible").inner_text().strip()
        match = re.search(r"共【(\d+)页】", norm(pages.inner_text()))
        if current != str(number) or not match:
            raise ValueError("未确认页数或页码")
        count = int(match[1])
    elif number != 1:
        raise ValueError("翻页控件丢失")
    return active, count, visible(w, p, stage, subject)


def turn(w, p, number):
    w.pace()
    p.locator('.pagenum a[tag="nextPage"]:visible:not(.paginationno)').click()
    p.locator(".pagenum .pages .on:visible").filter(has_text=re.compile(f"^{number}$")).wait_for()
    p.wait_for_timeout(650)


def walk(w, p):
    items = menu(w, p)
    w.emit("directory", url=w.policy["url"], branches=items)
    for stage, subject, url in items:
        if w.scope == "focus" and (stage, subject) not in FOCUS:
            continue
        try:
            w.entry(p, url)
            if re.search("验证|登录|拒绝访问|Forbidden|Access Denied", p.title(), re.I):
                raise PermissionError("目录需要验证")
            p.locator(".selection_list:visible .selection_selected").first.wait_for()
            p.wait_for_timeout(1400)
            seen = set()
            expected = None
            while True:
                n = len(seen) + 1
                selected, count, cards = page_data(w, p, stage, subject, n)
                if expected is None:
                    expected = count
                if count != expected:
                    raise ValueError("页面标示的总页数变化")
                sig = tuple(sorted((c["url"], c["title"], c["publisher"], c["size"]) for c in cards))
                reason = "整页内容重复" if sig in seen else "" if sig else "未见书目"
                w.emit(
                    "page",
                    entry=url,
                    url=url,
                    number=n,
                    total=None,
                    pages=count,
                    requested=stage,
                    subject=subject,
                    system=stage,
                    selected=selected,
                    anchors=len(cards),
                    cards=cards,
                    downloads=[
                        dict(label=c["download"], title=c["title"]) for c in cards if c["download"]
                    ],
                    reason=reason,
                    duplicates=len(cards) - len(set(sig)),
                )
                if reason or n >= count:
                    break
                seen.add(sig)
                turn(w, p, n + 1)
        except ERRORS as exc:
            w.emit(
                "error", step="catalog", system=stage, subject=subject, url=url, reason=error_text(exc)
            )
            if isinstance(exc, PermissionError):
                break
