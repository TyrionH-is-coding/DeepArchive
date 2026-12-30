"""只从正常浏览器的可见控件读取书目。采集进程不打开索引，也不接受种子。"""

import hashlib
import re
import time
from collections import Counter
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

from filelock import FileLock, Timeout
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from .fetch import allowed
from .storage import (
    RES,
    ConfigurationError,
    Pause,
    append,
    atomic,
    digest,
    inside,
    load_toml,
    now,
    preferences,
    space,
    uid,
)
from .verify import norm

FOCUS = (("初中", "数学"), ("初中", "化学"), ("高中", "英语"), ("高中", "化学"), ("高中", "地理"))
PRIORITY = ("语文", "数学", "英语", "物理", "化学", "生物学", "地理", "历史")
SITES = {"pep": "PEP-READ", "smartedu": "NAT-01", "wenxuan": "WX-SC"}
ERRORS = (BrowserError, ValueError, LookupError, PermissionError)


def policies():
    return {p["id"]: p for p in load_toml(RES / "config/sources.toml")["source"]}


def group(url):
    q = parse_qs(urlsplit(url).query)
    return tuple(q.get(k, [""])[0] for k in ("filed", "subject"))


def platform_id(url):
    p = urlsplit(url)
    if (
        p.scheme == "https"
        and p.netloc == "book.pep.com.cn"
        and not p.query
        and not p.fragment
        and re.fullmatch(r"/[0-9]+/?", p.path)
    ):
        return p.path.strip("/")
    return ""


def stage_of(title, system):
    if "高中" in system:
        return "高中"
    if "义务教育" not in system:
        return system
    match = re.search("([一二三四五六七八九1-9])年级(?!起点|起始)", norm(title))
    if not match:
        return "义务教育"
    grade = int(match[1]) if match[1].isdigit() else "一二三四五六七八九".index(match[1]) + 1
    return "初中" if grade > (5 if "五四" in system else 6) else "小学"


def pep_cards(links, system, subject, policy):
    """保留来源显示的 title，按阅读地址合并同页封面和在线阅读。"""
    distinct = {}
    skipped = []
    for x in links:
        title, url = x["title"].strip(), x["url"]
        if not title or not allowed(url, policy) or urlsplit(url).scheme != "https":
            skipped.append({"title": title, "reason": "缺题名或来源白名单外"})
            continue
        code = platform_id(url)
        entry = code or url
        card = distinct.setdefault(
            entry,
            dict(
                title=title,
                url=url,
                platform_id=code,
                stage=stage_of(title, system),
                subject=subject,
                publisher="人民教育出版社",
                anchors=0,
                system=system,
            ),
        )
        if norm(title) != norm(card["title"]):
            card["conflict"] = title
        card["anchors"] += 1
    return list(distinct.values()), skipped


def advance(seen, cards, page, expected):
    sig = tuple(sorted((c["url"], norm(c["title"])) for c in cards))
    if not sig:
        return "可见列表为空" if expected else "筛选后无公开条目"
    if sig in seen:
        return "整页内容重复，停止该分支"
    if page != len(seen) + 1:
        return "页码没有按顺序变化"
    seen.add(sig)
    return ""


def error_text(exc):
    if isinstance(exc, BrowserError):
        return "浏览器操作未完成 " + type(exc).__name__ + " " + str(exc).split(":")[0][:60]
    return str(exc)[:160]


def rank(subject):
    return (PRIORITY.index(subject) if subject in PRIORITY else len(PRIORITY), subject)


def visible_downloads(page):
    # 不读取内联脚本、接口响应、客户端缓存或内嵌页资源。
    return page.locator(
        "a:visible,button:visible,[role=button]:visible,[title]:visible,span:visible,div:visible"
    ).evaluate_all(
        """els=>els.flatMap(e=>{
        if((e.tagName==='DIV'||e.tagName==='SPAN') && !e.title &&
           (e.childElementCount || e.closest('a,button,[role=button],[title]')))return [];
        const label=[e.title,e.getAttribute("aria-label"),e.innerText].filter(Boolean).join(" ").trim();
        if (label.length>96||!(/下载|保存为|download|独立PDF/i.test(label)||e.hasAttribute("download")))return [];
        const file=e.tagName==="A" && e.href && /^https?:/.test(e.href)?new URL(e.href):null;
        return [{label:label.slice(0,96),url:file&&!file.search&&!file.hash?file.href:"",
                 client:/客户端|APP|离线包|手机版|桌面端/i.test(label)}]
        })"""
    )


class Walk:
    def __init__(self, home, site, scope, term, open_books, *, policy=None):
        self.site, self.scope = site, scope
        self.cfg = preferences(home)
        self.home = home
        self.policies = policies()
        self.policy = policy or self.policies[SITES.get(site, site)]
        self.interval = max(2.0, float(self.cfg["network"]["interval"]), self.policy.get("interval", 0))
        self.trace = uid()
        self.path = inside(home, f"state/discovery/{self.trace}.jsonl")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.count = Counter()
        self.last = 0.0
        self.open_books = open_books
        self.reader_block = ""
        self.reader_gate = inside(home, f"state/{site}-reader-recheck.txt")
        if self.reader_gate.is_file() and self.reader_gate.read_text("utf8").strip() > now():
            self.reader_block = "上次点击遇到访问验证，等待下次重查"
        self.visited = set()
        self.started = now()
        self.term = term
        self.checkpoint = None

    def emit(self, event, **kw):
        if space(self.home, self.cfg)["available"] < 1024**2:
            raise Pause("浏览器证据空间不足")
        self.count[event] += 1
        append(self.path, {"event": event, "checked": now(), **kw})

    def pace(self):
        if self.checkpoint:
            self.checkpoint()
        time.sleep(max(0, self.last + self.interval - time.monotonic()))
        self.last = time.monotonic()

    def allowed(self, url):
        return allowed(url, self.policy) or (
            self.site == "pep" and url == self.policies["PEP-01"]["url"]
        )

    @contextmanager
    def browser(self):
        with sync_playwright() as driver:
            browser = driver.chromium.launch(
                channel="msedge",
                headless=True,
                args=[
                    "--disable-component-update",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--no-first-run",
                ],
            )
            try:
                ctx = browser.new_context(
                    accept_downloads=False, locale="zh-CN", viewport={"width": 1440, "height": 920}
                )
                ctx.set_default_timeout(9500)
                ctx.set_default_navigation_timeout(30000)

                # 新窗口第一次导航时 frame 尚未就绪，同一白名单也用于嵌套导航。
                def guard(route):
                    req = route.request
                    if req.is_navigation_request() and not self.allowed(req.url):
                        route.abort()
                    else:
                        route.continue_()

                ctx.route("**/*", guard)
                yield ctx.new_page()
            finally:
                browser.close()

    def check(self, page):
        if not self.allowed(page.url):
            raise PermissionError("顶层地址超出来源范围，停止本分支")

    def run(self):
        self.emit(
            "start",
            schema=1,
            trace=self.trace,
            site=self.site,
            scope=self.scope,
            term=self.term,
            seeds_read=0,
            index_rows_before=0,
            open_books=self.open_books,
        )
        try:
            with self.browser() as p:
                if self.site == "pep":
                    self.pep(p)
                elif self.site == "wenxuan":
                    from .wenxuan import walk

                    walk(self, p)
                else:
                    self.smartedu(p)
        except ERRORS as exc:
            self.emit("error", step="entry", reason=error_text(exc))
        except (KeyboardInterrupt, Pause):
            self.emit("end", counts=dict(self.count), interrupted=True)
            atomic(self.path.with_suffix(".sha256"), digest(self.path))
            raise
        self.emit("end", counts=dict(self.count))
        sha = digest(self.path)
        atomic(self.path.with_suffix(".sha256"), sha)
        return dict(trace=self.trace, sha256=sha, path=str(self.path), **self.count)

    def entry(self, p, url, *, record=True):
        if not self.allowed(url):
            raise PermissionError("入口未授权")
        self.pace()
        r = p.goto(url, wait_until="domcontentloaded")
        self.check(p)
        if record:
            self.emit("entry", http=(r.status if r else None), url=url, title=p.title())
        return r.status if r else None

    def reader(self, p, card):
        if not card.get("platform_id") or card["url"] in self.visited or "音乐" in card["title"]:
            return
        self.visited.add(card["url"])
        ev = dict(
            viewer_available=None, pdf_available=None, downloads=[], checked=now(), via="目录 → 在线阅读"
        )
        card["reader"] = ev
        if self.reader_block:
            ev.update(error=self.reader_block, attempted=False)
            return
        ev["attempted"] = True
        other = None
        try:
            self.pace()
            anchor = p.locator(f'a.read[href="{card["url"]}"]:visible').first
            if anchor.get_attribute("target") != "_blank":
                raise ValueError("阅读器打开方式有变")
            with p.expect_popup(timeout=16000) as pop:
                anchor.click()
            other = pop.value
            other.wait_for_load_state("domcontentloaded")
            self.check(other)
            if re.search("验证|验证码|登录|拒绝访问|Forbidden|Access Denied", other.title(), re.I):
                raise PermissionError("阅读器需要验证")
            field = other.locator("#currentPageIndexTextField:visible")
            field.wait_for(timeout=12000)
            other.wait_for_function(
                """()=> Array.from(document.querySelectorAll("img")).some(
              i=>i.complete&&i.naturalWidth>150&&i.offsetWidth>150&&i.offsetHeight>180)""",
                timeout=12000,
            )
            self.check(other)
            label = field.input_value()
            match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", label)
            ev.update(
                reader_title=other.title(),
                display=label,
                cover_rendered=True,
                downloads=visible_downloads(other),
                path=urlsplit(other.url).path,
            )
            if not match or int(match[1]) != 1 or int(match[2]) < 1:
                raise ValueError("未能确认阅读器页码")
            ev.update(pages=int(match[2]), viewer_available=True)
        except ERRORS as exc:
            ev["error"] = error_text(exc)
            if other and not other.is_closed() and self.allowed(other.url):
                ev["reader_title"] = other.title()[:160]
                if re.search("验证|登录|拒绝访问|Forbidden|Access Denied|403", ev["reader_title"], re.I):
                    self.reader_block = "阅读器出现访问验证，已停止该主机的逐册点击"
                    ev.update(error=self.reader_block, restricted=True, next_check=now(days=30))
                    atomic(self.reader_gate, ev["next_check"])
        finally:
            if other and not other.is_closed():
                other.close()
        self.emit("reader", url=card["url"], title=card["title"], **ev)

    @staticmethod
    def pep_options(page):
        return page.locator("ul.body_type:visible").evaluate_all("""ls=>ls.map(l=>({
           options:[...l.querySelectorAll('li')].filter(x=>x.offsetWidth).map(x=>x.innerText.trim()),
           active:l.querySelector('li.active')?.innerText.trim()||''}))""")

    def pep_switch(self, page, i, value):
        opts = self.pep_options(page)
        if len(opts) <= i or value not in opts[i]["options"]:
            raise ValueError(f"筛选器没有 {value}")
        if opts[i]["active"] == value:
            return
        self.pace()
        box = page.locator("ul.body_type:visible").nth(i)
        box.get_by_text(value, exact=True).click()
        page.wait_for_timeout(1150)
        if self.pep_options(page)[i]["active"] != value:
            raise ValueError(f"未能选中 {value}")

    def pep_pages(self, p, system, subject, requested, entry):
        seen = set()
        ids = set()
        total = None
        num = 0
        excluded = 0
        state = ""
        while True:
            self.check(p)
            act = [row["active"] for row in self.pep_options(p)]
            if act[:2] != [system, subject] or (len(act) > 2 and act[2] not in ("", "全部")):
                raise ValueError("激活的筛选与请求不符 " + "/".join(act))
            pager = p.locator(".el-pagination:visible").first
            if not pager.count():
                state = "未能确认页码或总数"
                break
            hint = pager.locator(".el-pagination__total").inner_text()
            hint_count = re.search(r"\d+", hint)
            if not hint_count:
                state = "页码区未能读出总数"
                break
            expected = int(hint_count[0])
            number = pager.locator(".el-pager li.active")
            current = int(number.inner_text()) if number.count() else 1
            # 不能只看页码。Vue 可能先更新页码和总数，随后才替换书目。
            previous = None
            for _ in range(12):
                links = p.locator(".page_pc_btm_book_body a[href]:visible").evaluate_all(
                    """as=>as.map(a=>({title:a.title||a.querySelector("img")?.alt||"",url:a.href}))"""
                )
                cards, skipped = pep_cards(links, system, subject, self.policy)
                if (
                    links == previous
                    and cards
                    and tuple(sorted((c["url"], norm(c["title"])) for c in cards)) not in seen
                ):
                    break
                previous = links
                p.wait_for_timeout(320)
            if total is None:
                total = expected
            state = "翻页后总数变化" if total != expected else advance(seen, cards, current, expected)
            duplicates = sum(1 for c in cards if c["url"] in ids)
            downloads = visible_downloads(p)
            if not state:
                num += 1
                ids.update(c["url"] for c in cards)
                excluded += len(skipped)
                if self.open_books:
                    for card in cards:
                        if self.scope != "focus" or card["stage"] == requested:
                            self.reader(p, card)
            self.emit(
                "page",
                entry=entry,
                url=p.url,
                requested=requested,
                system=system,
                subject=subject,
                selected=act,
                number=current,
                total=expected,
                anchors=len(links),
                cards=cards,
                skipped=skipped,
                duplicates=duplicates,
                downloads=downloads,
                reason=state,
            )
            if state:
                break
            btn = pager.locator("button.btn-next:visible")
            if not btn.count() or btn.is_disabled() or btn.get_attribute("aria-disabled") == "true":
                if len(ids) != total:
                    state = f"末页唯一条目 {len(ids)} 与可见总数 {total} 不一致"
                break
            self.pace()
            btn.click()
            try:
                pager.locator(".el-pager li.active").filter(
                    has_text=re.compile(f"^{current + 1}$")
                ).wait_for(timeout=4200)
            except BrowserError:
                # 父节点本身可能就是文本节点所在的 li。
                if number.count() and number.inner_text().strip() != str(current + 1):
                    state = "点击后页码未变化"
                    break
            p.wait_for_timeout(450)
        self.emit(
            "branch",
            entry=entry,
            system=system,
            subject=subject,
            requested=requested,
            total=total,
            pages=num,
            turns=max(num - 1, 0),
            distinct=len(ids),
            excluded=excluded,
            reason=state,
        )

    def pep_open(self, home, url):
        self.pace()
        link = home.locator(f'a[href="{url}"]:visible').first
        if link.get_attribute("target") != "_blank":
            raise ValueError("官网跳转方式有变")
        with home.expect_popup(timeout=16000) as tab:
            link.click()
        page = tab.value
        page.wait_for_load_state("domcontentloaded")
        self.check(page)
        page.locator("ul.body_type:visible").first.wait_for()
        page.locator(".el-pagination__total:visible").first.wait_for()
        page.wait_for_timeout(900)
        return page

    def pep(self, home):
        self.entry(home, self.policies["PEP-01"]["url"])
        home.locator('a[href*="jc.pep.com.cn/"]:visible').first.wait_for()
        links = home.locator('a[href*="jc.pep.com.cn/"]:visible').evaluate_all(
            """as=>as.map(a=>({url:a.href,raw:a.getAttribute('href'),target:a.target}))"""
        )
        entries = {
            group(a["url"]): a
            for a in links
            if all(group(a["url"]))
            and allowed(a["url"], self.policy)
            and a["url"].startswith("https://jc.pep.com.cn/")
        }
        self.emit("directory", url=home.url, visible=len(links), filters=[list(x) for x in entries])
        if not entries:
            raise ValueError("人教社教材电子版未找到可见分组")
        if self.scope == "focus":
            for stage, subject in FOCUS:
                a = entries.get((stage, subject))
                if not a:
                    self.emit(
                        "error", step="homepage", requested=stage, subject=subject, reason="官网缺少分组"
                    )
                    continue
                try:
                    p = self.pep_open(home, a["raw"])
                    opts = self.pep_options(p)
                    system = next(
                        x for x in opts[0]["options"] if ("高中" if stage == "高中" else "六三") in x
                    )
                    self.pep_switch(p, 0, system)
                    self.pep_switch(p, 1, subject)
                    self.pep_pages(p, system, subject, stage, a["url"])
                except (*ERRORS, StopIteration) as exc:
                    self.emit(
                        "error",
                        step="catalog",
                        requested=stage,
                        subject=subject,
                        entry=a["url"],
                        reason=error_text(exc) or "学制不可用",
                    )
                finally:
                    for t in home.context.pages:
                        if t != home:
                            t.close()
        else:
            a = entries.get(FOCUS[0]) or next(iter(entries.values()))
            p = self.pep_open(home, a["raw"])
            for system in self.pep_options(p)[0]["options"]:
                try:
                    self.pep_switch(p, 0, system)
                    subjects = self.pep_options(p)[1]["options"]
                except ERRORS as exc:
                    self.emit("error", step="system", system=system, reason=error_text(exc))
                    continue
                for subject in sorted((s for s in subjects if s != "全部"), key=rank):
                    try:
                        self.pep_switch(p, 1, subject)
                        if len(self.pep_options(p)) > 2:
                            self.pep_switch(p, 2, "全部")
                        self.pep_pages(p, system, subject, system, a["url"])
                    except ERRORS as exc:
                        self.emit(
                            "error",
                            step="catalog",
                            subject=subject,
                            system=system,
                            reason=error_text(exc),
                        )

    @staticmethod
    def smart_fields(p):
        return p.locator(".fish-radio-group:visible").evaluate_all(
            """groups=>groups.map(g=>{
               const labels=[...g.querySelectorAll("label")].filter(i=>i.offsetWidth);
               return {name:g.parentElement.innerText.split(/\\n/)[0].trim(),
                  values:labels.map(x=>x.innerText.trim()),
                  active:labels.find(x=>x.querySelector('input:checked'))?.innerText.trim()||""}
            })"""
        )

    @staticmethod
    def smart_cards(p):
        return p.locator('li:visible:has([data-testid="topic-source"])').evaluate_all(
            """els=>els.map(li=>{
             let source=li.querySelector('[data-testid="topic-source"]');
             let title=[...li.querySelectorAll('span[title]')].find(a=>!source.contains(a)&&a.offsetWidth);
             return {title:title?.innerText.trim()||'', publisher:source.innerText.trim()}
           })"""
        )

    def smart_leaf(self, p, system, choices):
        seen = set()
        seen_cards = set()
        while True:
            more = self.smart_page(p, system, choices, seen, seen_cards)
            if more is None:
                return
            self.pace()
            more.click()
            p.wait_for_timeout(1100)

    def smart_reader(self, p, card, page_url, choices):
        """从当前列表点入。登录提示只记录一次，不采集身份信息或构造单册网址。"""
        title = card["title"]
        marker = (title, card["publisher"], tuple(choices.items()))
        if self.reader_block or marker in self.visited or "音乐" in title:
            return
        self.visited.add(marker)
        info = dict(
            checked=now(), via="目录 → 点击书目", viewer_available=None, pdf_available=None, downloads=[]
        )
        card["reader"] = info
        before = set(p.context.pages)
        original = p.url
        try:
            self.check(p)
            rows = p.locator('li:visible:has([data-testid="topic-source"])')
            row = rows.filter(has_text=title).filter(has_text=card["publisher"])
            if row.count() != 1:
                raise ValueError("没有可唯一定位的可见卡片")
            self.pace()
            row.click()
            info["attempted"] = True
            p.wait_for_timeout(2200)
            tab = next((t for t in p.context.pages if t not in before), p)
            tab.wait_for_load_state("domcontentloaded")
            self.check(tab)
            prompt = tab.locator("[role=dialog]:visible,[role=alert]:visible,.fish-modal:visible")
            for _ in range(7):
                if prompt.count() or tab.locator("canvas:visible,.pdfViewer:visible").count():
                    break
                tab.wait_for_timeout(400)
            gates = " ".join(prompt.all_inner_texts())
            info["downloads"] = visible_downloads(tab)
            if re.search("登录|验证|拒绝访问|Forbidden|Access Denied", gates + " " + tab.title(), re.I):
                self.reader_block = "教材详情要求登录或验证，停止后续单册点击"
                info.update(
                    error=self.reader_block,
                    restricted=True,
                    login_prompt="登录" in gates,
                    next_check=now(days=30),
                )
                atomic(self.reader_gate, info["next_check"])
            elif prompt.count():
                self.reader_block = "教材详情出现未识别弹窗，暂停单册检查"
                info.update(error=self.reader_block)
            else:
                info["detail_title_visible"] = norm(title) in norm(tab.locator("body").inner_text())
                info["error"] = "已点击，正文与页码尚未证实"
        except ERRORS as exc:
            info["error"] = error_text(exc)
            self.reader_block = "详情页操作有变，暂停单册检查"
        finally:
            for tab in p.context.pages:
                if tab not in before:
                    tab.close()
            self.emit(
                "reader",
                title=title,
                url=page_url,
                system=card["system"],
                subject=card["subject"],
                selected=choices,
                **info,
            )
        if not p.is_closed() and original != p.url:
            p.go_back(wait_until="domcontentloaded")
            self.check(p)
            p.locator(".fish-radio-group:visible").first.wait_for()

    def smart_page(self, p, system, choices, seen, seen_cards):
        self.check(p)
        fields = self.smart_fields(p)
        selected = {x["name"]: x["active"] for x in fields}
        if (
            selected != choices
            or system != p.locator("li[class*='_current_']:visible").first.inner_text().strip()
        ):
            raise ValueError("筛选状态与显示不符")
        # 仅保存浏览器地址栏里公开的筛选标签，绝不拼接单书地址。
        q = parse_qs(urlsplit(p.url).query)
        base = self.policy["url"]
        page_url = (
            p.url
            if set(q) == {"defaultTag"} and re.fullmatch(r"[-a-fA-F0-9/]+", q["defaultTag"][0])
            else base
        )
        prev = []
        for _ in range(10):
            data = self.smart_cards(p)
            sig = tuple(sorted((d["title"], d["publisher"]) for d in data))
            if data and data == prev and sig not in seen:
                break
            prev = data
            p.wait_for_timeout(400)
        number = len(seen) + 1
        active = p.locator(".fish-pagination-item-active:visible").first
        actual = active.inner_text().strip() if active.count() else None
        reason = ""
        if sig in seen:
            reason = "整页内容重复，停止该分支"
        elif (actual or number > 1) and actual != str(number):
            reason = "页码没有按顺序变化"
        seen.add(sig)
        cards = []
        for d in data:
            k = (d["title"], d["publisher"])
            if not all(k) or k in seen_cards:
                continue
            seen_cards.add(k)
            cards.append(
                dict(
                    **d,
                    system=system,
                    stage=choices.get("学段", system.split("（")[0]),
                    subject=choices.get("学科", ""),
                    url="",
                    anchors=1,
                )
            )
        if not cards and not reason:
            reason = "书目未加载或筛选无结果"
        if len(cards) < len(data) and not reason:
            reason = "卡片重复或字段不全"
        if self.open_books and not reason:
            for card in cards:
                self.smart_reader(p, card, page_url, choices)
                if self.reader_block:
                    break
        more = p.locator(
            ".fish-pagination-next:visible:not([aria-disabled=true]):not(.fish-pagination-disabled)"
        ).first
        self.emit(
            "page",
            entry=base,
            url=page_url,
            system=system,
            subject=choices.get("学科", ""),
            requested=system,
            selected=choices,
            number=number,
            total=None,
            anchors=len(data),
            cards=cards,
            duplicates=len(data) - len(cards),
            downloads=visible_downloads(p),
            reason=reason,
        )
        if not reason and more.count() and not more.is_disabled():
            return more

    def smart_branch(self, p, system, choices):
        fields = self.smart_fields(p)
        if not fields or len(fields) < len(choices) or len(fields) > 8:
            raise ValueError("可见筛选层级异常")
        if len(choices) == len(fields):
            self.smart_leaf(p, system, choices)
            return
        field = fields[len(choices)]
        name = field["name"]
        values = field["values"]
        if not values or name in choices:
            raise ValueError("筛选项为空或重复")
        if self.scope == "focus":
            if name == "学科":
                values = [s for stage, s in FOCUS if stage == system]
            if name == "版本":
                values = ["人教版"]
        elif name == "学科":
            values = sorted(values, key=rank)
        for value in values:
            branch = {**choices, name: value}
            try:
                group = p.locator(".fish-radio-group:visible").nth(len(choices))
                btn = group.locator("label:visible").filter(
                    has_text=re.compile(r"^\s*" + re.escape(value) + r"\s*$")
                )
                if not btn.count():
                    raise ValueError(f"未提供筛选 {value}")
                if not btn.first.locator("input").is_checked():
                    self.pace()
                    btn.first.click()
                    p.wait_for_timeout(1750)
                if not btn.first.locator("input").is_checked():
                    raise ValueError(f"未选中 {value}")
                self.smart_branch(p, system, branch)
            except ERRORS as exc:
                self.emit(
                    "error", step="filters", system=system, selected=branch, reason=error_text(exc)
                )

    def smartedu(self, p):
        self.entry(p, self.policy["url"])
        current = p.locator("li[class*='_current_']:visible").first
        current.wait_for(timeout=20000)
        p.locator(".fish-radio-group:visible").first.wait_for()
        stages = current.locator("..").locator("li:visible")
        systems = [s.strip() for s in stages.all_inner_texts()]
        self.emit("directory", url=self.policy["url"], filters=systems)
        for system in ["初中", "高中"] if self.scope == "focus" else systems:
            try:
                if system not in systems:
                    raise ValueError("学段不存在")
                self.pace()
                stages.nth(systems.index(system)).click()
                p.wait_for_timeout(2200)
                if current.inner_text().strip() != system:
                    raise ValueError("学段未切换")
                self.smart_branch(p, system, {})
            except ERRORS as exc:
                self.emit("error", step="system", system=system, reason=error_text(exc))


def capture(home, site, scope, term, open_books=False, *, checkpoint=None):
    """写入独立的本地观察记录；完成并校验后才由资料库的唯一写入者合并。"""
    if site not in SITES or scope not in ("focus", "all"):
        raise ConfigurationError("无效的浏览范围")
    try:
        with FileLock(inside(home, f"state/{site}.lock"), timeout=0):
            walker = Walk(home, site, scope, term, open_books)
            walker.checkpoint = checkpoint
            return walker.run()
    except Timeout as exc:
        raise Pause("同一平台的浏览还在运行") from exc


def public_rows(policy, labels):
    from .sources import classify, ext, role_for

    if policy["adapter"] != "download_rows" or policy["access"] != "direct_file":
        raise ConfigurationError("该来源未开放整册下载")
    found = {}
    for item in labels:
        url = item["url"]
        title = " ".join((item["group"].strip(), item["title"].strip()))
        if (
            not item["group"].strip()
            or not item["title"].strip()
            or not allowed(url, policy)
            or (urlsplit(url).scheme != "https" and not policy["url"].startswith("http://"))
            or ext(url) != "pdf"
            or not re.search("教科书|教材|教学用书", title)
            or re.search("验证码|登录|支付|客户端|仅在线", title)
        ):
            continue
        kind = classify(title)
        if "书法练习指导" in title:
            kind = "exercise"
        found.setdefault(
            url,
            dict(
                url=url,
                title=title,
                kind=kind,
                role=role_for(title, kind),
                detail=dict(anchor=item["title"], group=item["group"], source_term=policy["term"]),
            ),
        )
    return list(found.values())


def read_download_page(home, policy, term):
    sid = policy["id"]
    w = Walk(home, sid, "all", term, False)
    with w.browser() as p:
        w.entry(p, policy["url"], record=False)
        selector = p.locator(policy["book_selector"])
        selector.first.wait_for(timeout=18000)
        w.check(p)
        text = p.locator("body").inner_text()
        if not all(norm(s) in norm(text) for s in (policy["title"], policy["scope_text"], "下载")):
            raise ValueError("下载公告、学期或下载说明有变")
        if policy.get("popup_pdf"):
            visible = []
            book_groups = [s.strip() for s in text.splitlines() if policy["scope_text"] in s]
            if len(book_groups) != 1:
                raise ValueError("需确认分组标题")
            for button in selector.all():
                w.pace()
                title = button.inner_text().strip()
                with p.expect_popup(timeout=18000) as new:
                    button.click()
                opened = new.value
                try:
                    opened.wait_for_load_state("domcontentloaded")
                    w.check(opened)
                    if re.search("验证|登录|拒绝访问|Forbidden|Access Denied", opened.title(), re.I):
                        raise PermissionError("下载页要求验证")
                    visible.append(dict(title=title, url=opened.url, group=book_groups[0]))
                finally:
                    opened.close()
        else:
            visible = selector.evaluate_all("""links=>links.map(a=>({
              title:a.innerText.trim(),url:a.href,group:a.parentElement.previousElementSibling?.innerText||''}))""")
        links = public_rows(policy, visible)
        if not links:
            raise ValueError("没有符合来源策略的可见 PDF 下载项")
        return dict(links=links, visible=len(visible), title=policy["title"], source_term=policy["term"])


def offer_rendered(v, sid, term, *, observations=None):
    """出版社明示下载，按屏幕显示的分组与链接送入原有文件队列。"""
    from .fetch import Response
    from .sources import offer, policy_for, snapshot
    from .storage import dump

    policy = policy_for(v, sid)
    if not policy or policy["adapter"] != "download_rows":
        raise ConfigurationError("下载来源未登记")
    try:
        info = observations or read_download_page(v.home, policy, term)
        links = info["links"]
    except ERRORS as exc:
        error = error_text(exc)
        v.update(
            "source",
            sid,
            status="restricted" if isinstance(exc, PermissionError) else "failed",
            checked=now(),
            error=error,
            next_check=now(days=7),
        )
        v.issue("source", error, source=sid, step="可见下载区")
        return dict(source_id=sid, error=error)
    data = dump(info).encode()
    sha = hashlib.sha256(data).hexdigest()
    path = v.file(f"snapshots/{sha}.json")
    if not path.exists():
        v.room(len(data))
        atomic(path, data)
    if digest(path) != sha:
        raise ConfigurationError("下载入口快照有冲突")
    url = policy["url"]
    snap, _ = snapshot(
        v, policy, url, Response("saved", url, path, sha, len(data)), policy["title"], info
    )
    for link in links:
        offer(v, policy, term=term, page=url, snap=snap, **link)
    v.update(
        "source",
        sid,
        status="saved",
        checked=now(),
        success=now(),
        error=None,
        next_check=now(days=policy.get("days", 7)),
    )
    v.event("browser.downloads", sid, links=len(links), snapshot=snap)
    return dict(source_id=sid, visible=info["visible"], unique=len(links), snapshot=snap)
