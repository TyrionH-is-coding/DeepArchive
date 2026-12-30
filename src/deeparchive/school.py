"""按用途、目录批次及具体可见按钮取得原件。临时交付 URL 不写入日志和持久层。"""

import re
import time
import zipfile
from collections import Counter
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from . import engine, jobs, portal, sources, wenxuan
from .fetch import Response, allowed
from .storage import MIB, ConfigurationError, Pause, atomic, digest, dump, key, now, parse, uid
from .verify import norm

SITE = "WX-SC"
USE = "仅限本人所在学校教学活动，禁止出版、商业用途及转发"
MUSIC = re.compile("音乐|歌曲|伴奏|乐谱|唱游|歌唱|器乐|歌谱|合唱|配套音响")
MATCH = ("title", "publisher", "size", "url", "download", "stage", "subject")


def permitted(card):
    label = " ".join(card.get(k, "") for k in ("stage", "subject", "title"))
    return (
        card.get("download") == "下载"
        and not MUSIC.search(label)
        and not re.search("音频|录音|视频|程序包|离线包|客户端", label)
        and bool(re.fullmatch(r"大小[:：]\s*\d+(?:\.\d+)?\s*M", card.get("size", "")))
    )


def estimated(card):
    size = re.search(r"\d+(?:\.\d+)?", card["size"])
    return round(float(size[0]) * MIB)


def approved_delivery(url, p):
    try:
        a = urlsplit(url)
        return (
            a.scheme == "https"
            and a.path.lower().endswith((".pdf", ".zip", ".rar"))
            and allowed(url, {"allow": p["delivery"]})
        )
    except (ValueError, KeyError):
        return False


def plan(v, term, *, confirm=False):
    """规划可复算，只有显式选择学校用途且本机有实测目录才写入队列。"""
    p = sources.policy_for(v, SITE)
    batch = v.one(
        "SELECT * FROM discovery_batch WHERE source_id=? AND mode='all' AND term=? ORDER BY checked DESC LIMIT 1",
        (SITE, term),
    )
    if not batch or not p.get("rights") or not p.get("delivery"):
        raise ConfigurationError("需要先执行文轩全目录采集并核对适用条款")
    observations = v.all(
        """SELECT e.line,e.position,e.card_id,e.observed,c.publisher,c.entry_key FROM reader_evidence e
                         JOIN reader_card c ON c.id=e.card_id WHERE e.batch_id=? AND c.source_id=? AND c.term=?
                         ORDER BY e.line,e.position""",
        (batch["id"], SITE, term),
    )
    queue = []
    seen = set()
    gate = key(v.uuid, term, batch["id"], p["rights"], USE)
    if confirm and not v.meta("school:" + gate):
        receipt = dict(
            vault=v.uuid,
            term=term,
            batch=batch["id"],
            receipt=gate,
            confirmed=now(),
            rights=p["rights"],
            scope=USE,
        )
        v.setmeta("school:" + gate, dump(receipt))
        v.event("school.use.accepted", gate, **receipt)
    for obs in observations:
        base = parse(obs["observed"])
        card = base["card"]
        ref = obs["card_id"]
        if ref in seen or not permitted(card):
            continue
        if not allowed(card["source_ref"], p) or (card["url"] and not allowed(card["url"], p)):
            raise ConfigurationError("学校目录来源超出已核定范围")
        seen.add(ref)
        # 保存公开列表作为回溯页。锚点仅是本地定位符，既不伪造文件链接也不引用临时地址。
        page = card["source_ref"]
        anchor = page + "#local-card-" + ref
        rank = (card["stage"], card["subject"]) in portal.FOCUS
        priority = 0 if rank and obs["publisher"] == "人民教育出版社" else 1 if rank else 2
        unit = dict(
            ref=ref,
            card=card,
            page=page,
            number=int(base["page"]),
            position=obs["position"],
            expected=estimated(card),
            priority=priority,
            line=obs["line"],
            gate=gate,
        )
        if confirm:
            detail = dict(
                school_only=True,
                via="visible_download",
                use_scope=USE,
                rights=p["rights"],
                receipt=gate,
                card_id=ref,
                stage=card["stage"],
                subject=card["subject"],
                book_publisher=obs["publisher"],
                size=card["size"],
                filename=card["title"],
                page_number=unit["number"],
                section="文轩优教学校教学用书",
                anchor=card["title"],
                reader=card["url"],
                batch=batch["id"],
            )
            previous = v.one(
                """SELECT id,detail,state FROM candidate WHERE source_id=? AND access='school_only'
                        AND url=? AND term=? AND title=?""",
                (SITE, anchor, term, card["title"]),
            )
            # 实测保留文件对应的原始批次，避免用后来的书目大小改写旧回执。
            if previous and previous["state"] == "local":
                cid = previous["id"]
                unit["previous"] = parse(previous["detail"])
            else:
                cid = sources.candidate(
                    v,
                    SITE,
                    anchor,
                    card["title"],
                    "student",
                    "full",
                    term,
                    page=page,
                    snap=batch["snapshot_id"],
                    access="school_only",
                    detail=detail,
                )
            job = v.enqueue(
                "download",
                term,
                cid,
                dict(url=page, card_id=ref, kind="student", via="school_button"),
                source=SITE,
                priority=priority,
            )
            unit.update(cid=cid, job=job)
        queue.append(unit)
    if confirm:
        v.db.commit()
    return sorted(queue, key=lambda x: (x["priority"], x["line"], x["position"]))


def submit(v, unit, response):
    """只接收使用公开来源地址的结果。文件、任务、平台书目三者可独立查证。"""
    j = v.one(
        "SELECT * FROM job WHERE id=? AND ref=? AND source_id=? AND kind='download'",
        (unit["job"], unit["cid"], SITE),
    )
    receipt = parse(v.meta("school:" + unit["gate"]))
    detail = parse(
        v.scalar(
            "SELECT detail FROM candidate WHERE id=? AND source_id=? AND access='school_only'",
            (unit["cid"], SITE),
        )
    )
    if (
        not j
        or j["state"] != "running"
        or response.url != unit["page"]
        or not receipt
        or receipt.get("vault") != v.uuid
        or receipt.get("term") != j["term"]
        or receipt.get("receipt") != unit["gate"]
        or receipt.get("scope") != USE
        or receipt.get("batch") != detail.get("batch")
        or receipt.get("rights") != detail.get("rights")
        or detail.get("card_id") != unit["ref"]
        or detail.get("receipt") != unit["gate"]
        or not detail.get("school_only")
        or parse(j["payload"]).get("card_id") != unit["ref"]
        or parse(j["payload"]).get("url") != unit["page"]
        or (response.status in jobs.SUCCESS) != bool(response.path)
    ):
        raise ConfigurationError("下载回执与当前已确认书目不一致")
    if response.path:
        if (
            response.path != staged_path(v, unit)
            or estimated(detail) != unit["expected"]
            or not size_fits(unit, response.size)
        ):
            raise ValueError("未按本次任务交付文件")
        if response.path.parent != v.file("staging") or response.path.is_symlink():
            raise ConfigurationError("需使用同盘普通暂存文件")
        fmt = payload_format(response.path)
        detail.update(
            filename=unit["card"]["title"] + "." + fmt,
            delivered_format=fmt,
            expected_bytes=unit["expected"],
        )
        v.update(
            "candidate", unit["cid"], role="full" if fmt == "pdf" else "bundle", detail=dump(detail)
        )
    state = jobs.settle(v, j, response, sources.policy_for(v, SITE))
    if state in jobs.SUCCESS:
        receipt_path(v, unit).unlink(missing_ok=True)
        v.update("job", j["id"], next_check=None)
        v.update("candidate", unit["cid"], next_check=None)
        v.update("reader_card", unit["ref"], pdf_candidate=unit["cid"] if fmt == "pdf" else None)
        v.event(
            "school.file", unit["ref"], source=SITE, candidate=unit["cid"], sha256=response.sha, use=USE
        )
        v.db.commit()
    return state


def size_fits(unit, size):
    # 站点以二进制 M 显示小数，允许至多 0.01 M 的截断。不能容忍相邻册的大小互换。
    return size >= 1000 and abs(size - unit["expected"]) <= MIB // 100 + 1


def payload_format(path):
    with path.open("rb") as f:
        head = f.read(8)
    if head.startswith(b"%PDF-"):
        return "pdf"
    # 先登记容器。只有隔离读取组件核过的 PDF 成员才能独立进入分章清单。
    if head.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
        return "rar"
    if head.startswith(b"PK\x03\x04") and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            if any(i.filename.lower().endswith(".pdf") for i in z.infolist()):
                return "zip"
    raise ValueError("未取得 PDF 或含 PDF 的教材压缩包")


def completed(unit, path):
    if not path.is_file() or path.is_symlink():
        raise ValueError("暂存文件异常")
    size = path.stat().st_size
    if not size_fits(unit, size):
        raise ValueError("交付大小与本册标示不符，隔离后独立复查")
    payload_format(path)
    return Response("saved", unit["page"], path=path, sha=digest(path), size=size, transferred=size)


def receipt_path(v, u):
    return v.file("staging/" + u["job"] + ".school.json")


def staged_path(v, u):
    return v.file("staging/" + u["job"] + ".school.part")


def seal(v, u, response):
    if response.path != staged_path(v, u):
        raise ConfigurationError("下载与暂存位置不一致")
    atomic(
        receipt_path(v, u),
        dump(
            dict(
                job=u["job"],
                card=u["ref"],
                gate=u["gate"],
                candidate=u["cid"],
                sha256=response.sha,
                bytes=response.size,
                checked=now(),
            )
        ),
    )


def isolate(v, u, reason):
    path = staged_path(v, u)
    if not path.is_file() or path.is_symlink():
        raise ConfigurationError("需要普通的同盘暂存文件")
    sha = digest(path)
    dest = v.file("quarantine/" + uid() + ".school")
    path.rename(dest)
    item = v.add(
        "quarantine",
        id=uid(),
        at=now(),
        candidate_id=u["cid"],
        path=dest.relative_to(v.home).as_posix(),
        reason=reason,
        hash=sha,
    )
    receipt_path(v, u).unlink(missing_ok=True)
    v.event(
        "school.isolated",
        item,
        sha256=sha,
        card=u["ref"],
        expected=u["expected"],
        received=dest.stat().st_size,
        reason=reason,
    )
    v.db.commit()


def resume(v, u):
    path = staged_path(v, u)
    receipt = receipt_path(v, u)
    if not path.exists():
        return None
    if not v.meta("school:" + u["gate"]):
        raise ConfigurationError("缺少原下载的教学用途凭据")
    try:
        if not receipt.is_file() or receipt.is_symlink():
            raise ValueError("未找到完整回执")
        data = parse(receipt.read_text(encoding="utf-8"))
        r = completed(u, path)
        if not isinstance(data, dict) or not all(
            data.get(k) == value
            for k, value in [
                ("job", u["job"]),
                ("card", u["ref"]),
                ("gate", u["gate"]),
                ("candidate", u["cid"]),
                ("sha256", r.sha),
                ("bytes", r.size),
            ]
        ):
            raise ValueError("回执不适用")
    except ValueError:
        isolate(v, u, "交付文件未通过原下载回执校验，另行复查")
        return None
    r.attempts = r.transferred = 0
    return r


def last_restriction(v):
    return v.scalar(
        """SELECT max(next_check) FROM job WHERE source_id=? AND kind='download'
               AND state='restricted' AND next_check>?""",
        (SITE, now()),
    )


def check_download(v, unit, job):
    # 历史下载回执的大小不一致时只在已获准的批次内隔离，保留原始哈希和复核历史。
    previous = unit.get("previous", {})
    if previous.get("expected_bytes"):
        # 新回执在入库时已逐次核对大小。不同批次的历史文件不重套当前标值。
        return
    if previous.get("size"):
        unit = dict(unit, expected=estimated(previous))
    old = v.all(
        """SELECT ac.id,ac.hash,a.bytes,a.path FROM acquisition ac JOIN asset a ON ac.hash=a.hash
           WHERE ac.candidate_id=? AND ac.role='full' AND a.format='pdf'""",
        (unit["cid"],),
    )
    for row in old:
        if size_fits(unit, row["bytes"]):
            continue
        if v.scalar(
            """SELECT 1 FROM asset_link WHERE candidate_id=? AND hash=? AND (manual OR match='confirmed')""",
            (unit["cid"], row["hash"]),
        ):
            raise ConfigurationError("既有已确认的配对与标示大小不同，保留原判断并待人工核对")
        if not v.meta("school:" + unit["gate"]) or not v.scalar(
            """SELECT 1 FROM candidate WHERE id=?
            AND source_id=? AND access='school_only' AND json_extract(detail,'$.card_id')=?""",
            (unit["cid"], SITE, unit["ref"]),
        ):
            raise ConfigurationError("下载回执来源不符")
        reason = "交付长度与书目不符，作废此来源配对并单独复查。原文件及来源轨迹保留。"
        v.update("acquisition", row["id"], role="excluded")
        v.sql(
            """UPDATE asset_link SET match='rejected',basis=?,changed=?
              WHERE candidate_id=? AND hash=? AND manual=0 AND match='candidate'""",
            (reason, now(), unit["cid"], row["hash"]),
        )
        v.sql(
            """UPDATE review SET state='superseded',updated=? WHERE category='identity' AND state='open'
             AND candidate_id=? AND hash=?""",
            (now(), unit["cid"], row["hash"]),
        )
        v.update("reader_card", unit["ref"], pdf_candidate=None, pdf_available=None)
        v.update("candidate", unit["cid"], state="located", error=reason)
        v.event(
            "school.wrong_delivery",
            row["id"],
            sha256=row["hash"],
            expected=unit["expected"],
            received=row["bytes"],
            job=job,
            card=unit["ref"],
            reason=reason,
        )


def mismatch(v, cid, sha, reason, operator):
    """书内题名与按钮不符时只撤掉该交付的配对，同一原件的其他来源分别认定。"""
    c = v.one(
        """SELECT c.*,ac.id acquisition,ac.role file_role FROM candidate c JOIN acquisition ac
          ON c.id=ac.candidate_id WHERE c.id=? AND c.source_id=? AND c.access='school_only'
          AND ac.hash=? AND ac.parent IS NULL""",
        (cid, SITE, sha),
    )
    if not c or not reason.strip() or not operator.strip():
        raise ConfigurationError("需要逐册交付记录、题名冲突证据与复核人")
    d = parse(c["detail"])
    if d.get("mismatch") and d["mismatch"]["hash"] == sha:
        if d["mismatch"]["reason"] != reason:
            raise ConfigurationError("保留先前的错册判断，请复核差异")
        return
    if (
        d.get("via") != "visible_download"
        or c["file_role"] != "full"
        or not v.meta("school:" + d["receipt"])
        or not v.scalar("SELECT ok FROM asset_audit WHERE hash=? ORDER BY checked DESC LIMIT 1", (sha,))
        or v.scalar(
            """SELECT 1 FROM asset_link WHERE candidate_id=? AND hash=? AND (manual OR match='confirmed')""",
            (cid, sha),
        )
    ):
        raise ConfigurationError("交付未核或已有独立决定，保留原配对")
    d["mismatch"] = dict(hash=sha, checked=now(), operator=operator, reason=reason)
    v.update("acquisition", c["acquisition"], role="excluded")
    v.sql(
        """UPDATE asset_link SET match='rejected',basis=?,changed=?
        WHERE candidate_id=? AND hash=? AND manual=0 AND match='candidate'""",
        (reason, now(), cid, sha),
    )
    v.sql(
        """UPDATE review SET state='superseded',updated=? WHERE category IN ('identity','conflict')
        AND state='open' AND candidate_id=? AND hash=?""",
        (now(), cid, sha),
    )
    v.update("candidate", cid, detail=dump(d), error=reason)
    v.update("reader_card", d["card_id"], pdf_candidate=None, pdf_available=None)
    v.event("school.mismatch", c["acquisition"], card=d["card_id"], **d["mismatch"])


class Delivery:
    def __init__(self, home, term):
        self.walk = portal.Walk(home, "wenxuan", "all", term, False)
        self.page = None
        self.location = None
        self.ready = []
        self.denied = False
        self.unsupported = False
        self.restricted = False
        self.pending = False

    def guard(self, route):
        rq = route.request
        if rq.is_navigation_request() and not self.walk.allowed(rq.url):
            if not self.pending or not approved_delivery(rq.url, self.walk.policy):
                if self.pending:
                    self.unsupported = True
                return route.abort()
        route.continue_()

    def watch(self, pg):
        def received(d):
            if self.pending:
                self.ready.append(d)
            else:
                d.cancel()

        pg.on("download", received)

        def status(r):
            if (
                r.request.is_navigation_request()
                and r.status in (401, 403, 429)
                and (self.walk.allowed(r.url) or approved_delivery(r.url, self.walk.policy))
            ):
                self.restricted = True

        pg.on("response", status)

        def dismiss(dialog):
            self.denied = True
            dialog.dismiss()

        pg.on("dialog", dismiss)

    def locate(self, u):
        c = u["card"]
        w = self.walk
        p = self.page
        page, no = u["page"], u["number"]
        if self.location != (page, no) or not w.allowed(p.url):
            if self.location and self.location == (page, no - 1) and w.allowed(p.url):
                wenxuan.turn(w, p, no)
            else:
                status = w.entry(p, page, record=False)
                if status in (401, 403, 429) or re.search(
                    "验证|登录|拒绝访问|Forbidden|Access Denied", p.title(), re.I
                ):
                    raise PermissionError("目录要求验证或限流")
                if status != 200:
                    raise ValueError("目录没有正常打开")
                p.locator(".selection_list:visible .selection_selected").first.wait_for()
                p.wait_for_timeout(1300)
                for n in range(2, no + 1):
                    wenxuan.turn(w, p, n)
            self.location = (page, no)
        cards = wenxuan.page_data(w, p, c["stage"], c["subject"], no)[2]
        possible = [i for i, row in enumerate(cards) if all(row.get(k) == c.get(k) for k in MATCH)]
        if len(possible) != 1 or not permitted(c):
            raise ValueError("可见书名、出版社、册次或大小与已核目录不一致，需重查目录")
        btn = p.locator(".subTitle:visible").nth(possible[0]).locator(".a3:visible")
        if (
            btn.count() != 1
            or norm(btn.inner_text()) != "下载"
            or btn.get_attribute("ischarge") != "false"
        ):
            raise ValueError("没有确认免费的公开下载按钮")
        return btn

    def take(self, v, u):
        if not v.meta("school:" + u["gate"]):
            raise ConfigurationError("没有这批资料的用途确认")
        v.room(max(4 * u["expected"], 100 * MIB))
        self.denied = self.unsupported = False
        self.ready.clear()
        self.pending = False
        btn = self.locate(u)
        self.walk.pace()
        if self.denied or self.restricted:
            raise PermissionError("站点限制下载")
        self.pending = True
        p = self.page
        proof = staged_path(v, u)
        try:
            btn.click(timeout=12000)
            limit = time.monotonic() + 45
            while (
                not self.ready and not self.denied and not self.unsupported and time.monotonic() < limit
            ):
                p.wait_for_timeout(250)
            if self.denied or self.restricted:
                raise PermissionError("文轩下载提示需要另行确认或访问受限")
            if self.unsupported:
                raise ValueError("交付格式或主机超出许可范围，未接收")
            if len(self.ready) != 1:
                if p.locator("body").inner_text().strip().endswith(("验证码", "登录")):
                    raise PermissionError("文轩下载需要验证或登录")
                raise ValueError("未收到唯一的浏览器下载回执")
            dl = self.ready[0]
            if not approved_delivery(dl.url, self.walk.policy):
                dl.cancel()
                raise ValueError("浏览器交付不在认可的教材来源内")
            if dl.failure():
                raise ValueError("浏览器下载失败")
            v.room(u["expected"] * 2 + 10 * MIB)
            dl.save_as(proof)
            try:
                res = completed(u, proof)
                if not urlsplit(dl.url).path.lower().endswith("." + payload_format(proof)):
                    raise ValueError("交付的扩展名与文件结构不符")
            except ValueError:
                isolate(v, u, "交付与该按钮标示不符，未建立配对")
                raise
            seal(v, u, res)
            return res
        finally:
            self.pending = False
            for dl in self.ready:
                try:
                    dl.delete()
                except BrowserError:
                    pass
            # Edge 会在下载时打开浏览器自带的下载面板。面板由浏览器关闭，
            # 它不是网页，多次对其执行 page.close 会挂起后续原件的入库。


def needed(v, u):
    """命中过的文件每轮先复算，来源失效不影响现有字节。"""
    check_download(v, u, u["job"])
    before = v.one(
        """SELECT a.path,a.hash,a.bytes,a.technical FROM acquisition ac JOIN asset a ON a.hash=ac.hash
            JOIN candidate c ON c.id=ac.candidate_id
            WHERE ac.candidate_id=? AND (ac.role!='excluded' OR ac.hash=json_extract(c.detail,'$.mismatch.hash'))
            AND a.format IN ('pdf','zip','rar') ORDER BY ac.acquired DESC LIMIT 1""",
        (u["cid"],),
    )
    if before:
        path = v.file(before["path"])
        if (
            path.is_file()
            and path.stat().st_size == before["bytes"]
            and digest(path) == before["hash"]
            and before["technical"] == "passed"
        ):
            v.sql(
                "UPDATE job SET state='done',next_check=NULL,lease=NULL,error=NULL WHERE id=? AND state!='done'",
                (u["job"],),
            )
            receipt_path(v, u).unlink(missing_ok=True)
            return False
    if previous := u.get("previous"):
        # 旧文件不可用，重新取件时使用本次目录与用途凭据。
        previous.update(
            receipt=u["gate"],
            size=u["card"]["size"],
            batch=parse(v.meta("school:" + u["gate"]))["batch"],
        )
        v.update("candidate", u["cid"], detail=dump(previous))
    job = v.one("SELECT state,next_check FROM job WHERE id=?", (u["job"],))
    if job["state"] in ("failed", "gone", "restricted", "quarantine") and (
        not job["next_check"] or job["next_check"] > now()
    ):
        return False
    return True


def copy(v, term, *, confirm=False, progress=None):
    if not confirm:
        raise ConfigurationError("文轩文件仅供本人所在学校教学，确认用途后才可使用 --school-teaching")
    if limit := last_restriction(v):
        raise ConfigurationError("文轩站点有访问限制，复查日期 " + limit)
    deck = plan(v, term, confirm=confirm)
    policy = sources.policy_for(v, SITE)
    jobs.start_run(
        v, term, dict(profile="discovery", phase="school", scope=USE, rights=policy["rights"])
    )
    summary = Counter()
    reason = None
    batch = jobs.Batches(v)
    blocked = None

    def hook():
        engine.consume(v)
        if v.meta("paused") == "1":
            raise Pause("用户暂停")
        v.room()

    try:
        pending = [u for u in deck if needed(v, u)]
        summary["skipped"] = len(deck) - len(pending)
        summary["held"] = sum(
            v.scalar(
                "SELECT 1 FROM job WHERE id=? AND state IN ('failed','gone','restricted','quarantine')",
                (u["job"],),
            )
            or 0
            for u in deck
            if u not in pending
        )
        v.db.commit()
        if not pending:
            engine.local_queue(v, term, engine.LOCAL, batch, hook)
            batch.flush()
            return dict(summary)
        with sync_playwright() as browser:
            edge = browser.chromium.launch(
                headless=True,
                channel="msedge",
                downloads_path=str(v.file("staging")),
                args=[
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--no-first-run",
                ],
            )
            try:
                ctx = None
                delivery = None
                for n, u in enumerate(pending, 1):
                    hook()
                    j = v.one("SELECT * FROM job WHERE id=?", (u["job"],))
                    if blocked:
                        jobs.record(
                            v,
                            j,
                            "restricted",
                            error="该站点已触发限制，停止同站其他点击",
                            evidence=dict(attempts=0, trigger=blocked),
                        )
                        summary["not_attempted"] += 1
                        continue
                    jobs.claim(v, j)
                    try:
                        result = resume(v, u)
                        if result is None:
                            if delivery is None:
                                if ctx:
                                    ctx.close()
                                delivery = Delivery(v.home, term)
                                delivery.walk.checkpoint = hook
                                ctx = edge.new_context(
                                    accept_downloads=True,
                                    locale="zh-CN",
                                    viewport={"width": 1440, "height": 920},
                                )
                                ctx.set_default_timeout(12500)
                                ctx.set_default_navigation_timeout(30000)
                                ctx.route("**/*", delivery.guard)
                                ctx.on("page", delivery.watch)
                                delivery.page = ctx.new_page()
                            result = delivery.take(v, u)
                    except PermissionError:
                        result = Response(
                            "restricted", u["page"], error="文轩页面需验证、授权或另行确认，停止点击"
                        )
                    except BrowserError as exc:
                        result = Response(
                            "failed", u["page"], error="浏览器未完成交付 " + type(exc).__name__
                        )
                        delivery = None
                    except (OSError, ValueError, LookupError) as exc:
                        msg = (
                            str(exc)
                            if isinstance(exc, ValueError)
                            and not re.search(r"https?://|[?=&]", str(exc))
                            else type(exc).__name__
                        )
                        result = Response("failed", u["page"], error=msg[:96])
                    try:
                        state = submit(v, u, result)
                    except ValueError:
                        state = submit(
                            v,
                            u,
                            Response("restricted", u["page"], error="交付并非有效 PDF，停止该站点击"),
                        )
                    if state not in jobs.SUCCESS:
                        # 失败时销毁整套浏览器上下文，迟到的下载事件不能交给下一张卡片。
                        delivery = None
                    if state == "restricted":
                        blocked = j["id"]
                    if state == "paused":
                        raise Pause("文件提交已暂停")
                    summary[state] += 1
                    batch.add(state)
                    if progress:
                        progress(n, u["card"]["title"], state, dict(summary))
                    atomic(
                        v.file("state/school-progress.json"),
                        dump(
                            dict(
                                at=now(),
                                run=v.run_id,
                                eligible=len(deck),
                                position=n,
                                total=len(pending),
                                scope=USE,
                                results=dict(summary),
                            )
                        ),
                    )
            finally:
                edge.close()
        engine.local_queue(v, term, engine.LOCAL, batch, hook)
        batch.flush()
    except BaseException as exc:
        reason = type(exc).__name__
        v.db.rollback()
        raise
    finally:
        v.sql("UPDATE job SET state='paused',lease=NULL WHERE state='running' AND run_id=?", (v.run_id,))
        jobs.close_run(v, term, dict(summary), reason=reason)
    return dict(summary)


def refine_listing(v, cid, sha, note_id):
    """按已核读的书内题名拆分合并的临时书目。来源原文、历史文件与人工决定保持不变。"""
    from . import catalog, review

    note = v.one("SELECT * FROM edition_note WHERE id=? AND hash=?", (note_id, sha))
    row = v.one(
        """SELECT t.id target_id,e.*,te.row_id,ac.role FROM candidate c
        JOIN acquisition ac ON ac.candidate_id=c.id AND ac.hash=? AND ac.parent IS NULL
        JOIN catalog_row cr ON cr.locator=c.source_id||'/p1/r'||c.id
        JOIN target_evidence te ON te.row_id=cr.id AND te.counted=0
        JOIN target t ON t.id=te.target_id AND t.scope='publisher_listing'
        JOIN edition e ON t.edition_id=e.id
        JOIN asset_link l ON l.target_id=t.id AND l.hash=ac.hash AND l.candidate_id=c.id
        WHERE c.id=? AND c.source_id=? AND c.access='school_only' AND c.kind='student'
        AND ac.role IN ('full','excerpt') AND json_extract(c.detail,'$.via')='visible_download'
        AND l.manual=0 AND l.match='candidate' AND te.term='unknown' AND t.kind='student'""",
        (sha, cid, SITE),
    )
    if not note or not row or not (proof := parse(note["evidence"])).get("printed_title"):
        raise ConfigurationError("须有原件核读记录及对应的临时书目")
    old = row["target_id"]
    if (
        note["target_id"] not in (None, old)
        or not proof.get("cover")
        or v.scalar("SELECT 1 FROM target_evidence WHERE target_id=? AND counted=1", (old,))
        or v.scalar(
            "SELECT 1 FROM acquisition WHERE candidate_id=? AND hash!=? AND role!='excluded'", (cid, sha)
        )
        or v.scalar(
            """SELECT 1 FROM asset_link WHERE target_id=?
           AND (manual=1 OR match IN ('rejected','confirmed'))""",
            (old,),
        )
    ):
        raise ConfigurationError("存在已确认、不同版本或计入应收的关系，需单独核对")
    if proof["printed_title"] == row["title"]:
        return old
    fields = {k: row[k] for k in catalog.EDITION_KEYS}
    fields.update(title=proof["printed_title"])
    if proof.get("isbn"):
        if not catalog.isbn_valid(proof["isbn"]) or (fields["isbn"] and fields["isbn"] != proof["isbn"]):
            raise ConfigurationError("书号冲突")
        fields["isbn"] = proof["isbn"]
    if proof.get("series_label"):
        fields["series"] = proof["series_label"]
    updated = catalog.edition_id(v, fields, "student")
    if v.scalar("SELECT 1 FROM target_evidence WHERE target_id=? AND row_id!=?", (old, row["row_id"])):
        if note["target_id"] or v.scalar(
            """SELECT 1 FROM asset_link WHERE target_id=?
               AND candidate_id=? AND hash!=?""",
            (old, cid, sha),
        ):
            raise ConfigurationError("多条原件关联需按哈希独立核对")
        tid = catalog.create_target(v, fields, "student", "publisher_listing")
        if (
            tid == old
            or v.scalar("SELECT 1 FROM target_evidence WHERE target_id=? AND counted=1", (tid,))
            or v.scalar(
                """SELECT 1 FROM asset_link WHERE target_id=?
                  AND (hash!=? OR candidate_id=?)""",
                (tid, sha, cid),
            )
        ):
            raise ConfigurationError("新书目另有关系，请先复核")
        v.sql(
            "UPDATE target_evidence SET target_id=? WHERE target_id=? AND row_id=?",
            (tid, old, row["row_id"]),
        )
        v.sql(
            """UPDATE asset_link SET target_id=?,changed=? WHERE target_id=? AND candidate_id=?
                 AND hash=? AND manual=0 AND match='candidate'""",
            (tid, now(), old, cid, sha),
        )
        v.sql(
            """UPDATE review SET state='superseded',updated=? WHERE target_id=? AND candidate_id=?
                  AND hash=? AND state='open' AND category IN ('identity','conflict')""",
            (now(), old, cid, sha),
        )
        review.match_asset(v, sha)
    else:
        other = v.scalar(
            """SELECT id FROM target WHERE scope='publisher_listing' AND kind='student'
                 AND edition_id=? AND id!=?""",
            (updated, old),
        )
        if other or v.scalar("SELECT 1 FROM asset_link WHERE target_id=? AND hash!=?", (old, sha)):
            raise ConfigurationError("同名记录已有其他文件，需独立核对")
        tid = old
        v.update("target", tid, edition_id=updated)
    v.event(
        "school.printed_title",
        cid,
        sha256=sha,
        note=note_id,
        row=row["row_id"],
        previous=old,
        target=tid,
        old_edition=row["id"],
        edition=updated,
        operator=note["operator"],
    )
    return tid
