"""课本网的公开学科清单及逐册下载凭据。网页、结构化数据均作为不可信输入。"""

import re
from urllib.parse import urljoin, urlsplit

from . import archive, community, open_directory, sources
from . import priority_match as pm
from .adoption import MAIN
from .community_index import MEDIA, checked_json
from .fetch import Response, allowed
from .storage import ConfigurationError, atomic, digest, parse
from .verify import norm

SOURCE = "KB-PDF"
SITE = "https://keben.app"
SECTIONS = dict(
    yuwen="语文",
    shuxue="数学",
    yingyu="英语",
    wuli="物理",
    huaxue="化学",
    shengwuxue="生物学",
    sizheng="思想政治",
    lishi="历史",
    dili="地理",
    daodeyufazhi="道德与法治",
)
CDN = ("media.keben.app", "dl2.keben.app")
ID = re.compile(r"[0-9]{4,8}")
BOOKPATH = re.compile(r"/book/([0-9]{4,8})")
FILE = re.compile(r"https://media\.keben\.app/([0-9a-f]{64})\.pdf")
DENIED = re.compile(
    "登录后|请输入验证码|访问受限|禁止下载|仅在线|暂无下载|无权访问|仅供预览|视频教材|付费下载|会员专享"
)


def fail(reason):
    raise ConfigurationError("课本网 " + reason)


def section_url(slug):
    if slug not in SECTIONS:
        fail("不在主科学科表")
    return SITE + "/subject/" + slug


def detail_url(number):
    if not ID.fullmatch(number):
        fail("条目编号无效")
    return SITE + "/book/" + number


def html(raw):
    if not raw or len(raw) > 3 * 1024**2:
        fail("网页为空或过大")
    page = sources.soup_of(raw)
    if DENIED.search(page.get_text(" ", strip=True)):
        fail("页面有访问限制")
    return page


def listing(slug, raw):
    """只读明确链接及其原题名，不推测连续编号。学制和版次保留网站原值。"""
    address = section_url(slug)
    result = {}
    for pos, a in enumerate(html(raw).select("a[href]"), 1):
        url = urljoin(address, a["href"])
        u = urlsplit(url)
        m = BOOKPATH.fullmatch(u.path)
        if not m:
            continue
        number = m[1]
        if url != detail_url(number) or a["href"] not in (u.path, url):
            fail("书目链接越界")
        img = a.select_one("img[alt]")
        title = (img.get("alt") if img else "").strip()
        texts = list(a.stripped_strings)
        if (
            len(texts) < 3
            or not title
            or title not in texts
            or texts[0] not in ("六三制", "五四制", "高中")
        ):
            fail("条目结构变化")
        if MEDIA.search(title):
            continue
        year = re.search(r"(20[0-9]{2})版$", title)
        entry = dict(
            id=number,
            url=url,
            title=title,
            subject=SECTIONS[slug],
            system=texts[0],
            label=texts[1],
            revision=int(year[1]) if year else 0,
            section=slug,
        )
        if number in result and result[number]["entry"] != entry:
            fail("同一编号对应不同题名")
        result.setdefault(number, dict(entry=entry, line=pos))
    if not result:
        fail("学科目录为空或结构已变")
    return result


def unpack(value, depth=0):
    """只接受静态页面公开的标量、映射及数组。禁用任意表达式求值。"""
    if depth > 9 or not isinstance(value, list) or len(value) != 2 or type(value[0]) is not int:
        fail("书目字段损坏")
    t, v = value
    if t == 0:
        if isinstance(v, dict):
            return {k: unpack(x, depth + 1) for k, x in v.items()}
        if v is None or isinstance(v, (str, int, bool)):
            return v
    if t == 1 and isinstance(v, list):
        return [unpack(x, depth + 1) for x in v]
    fail("未知书目字段格式")


def sheet(entry, raw):
    """核对书目、可见题名、下载按钮、出版社、页数以及学制。下载动作独立登记。"""
    page = html(raw)
    if not page.h1 or norm(page.h1.get_text()) != norm(entry["title"]):
        fail("书目与详情题名不符")
    bags = []
    for node in page.select("astro-island[props]"):
        props = checked_json(node["props"].encode())
        if "book" in props:
            bags.append(unpack(props["book"]))
    if len(bags) != 1 or not isinstance(bags[0], dict):
        fail("单册数据缺失或冲突")
    data = bags[0]
    for k in ("id", "title", "subject", "revision"):
        if data.get(k) != entry[k]:
            fail("详情字段与学科目录冲突")
    if (
        entry["subject"] not in MAIN
        or MEDIA.search(entry["title"])
        or data.get("version") != entry["label"]
    ):
        fail("科目或版本不符")
    if entry["system"] != ("高中" if data.get("stage") == "高中" else data.get("system")):
        fail("学制不符")
    view = {}
    for tag in page.select("dt"):
        dd = tag.find_next_sibling("dd")
        if dd:
            view[norm(tag.get_text())] = norm(dd.get_text(" ", strip=True))
    pages = data.get("pages")
    pubs = data.get("publishers")
    editors = data.get("editors") or []
    unknown_publisher = not pubs and pubs in (None, []) and view.get("出版社") == "未知"
    if unknown_publisher:
        pubs = []
    if (
        not isinstance(pubs, list)
        or not (pubs or unknown_publisher)
        or not all(isinstance(t, str) and norm(t) and norm(t) in view.get("出版社", "") for t in pubs)
        or type(pages) is not int
        or not 1 <= pages <= 5000
        or view.get("页数") != str(pages) + "页"
        or not isinstance(editors, list)
        or not all(isinstance(t, str) for t in editors)
    ):
        fail("页数、主编或出版者不可交叉确认")
    fields = dict(
        title=data["title"],
        subject=entry["subject"],
        stage=data.get("stage") or "",
        system=entry["system"],
        grade=data.get("grade") or "",
        volume=data.get("semester") or "",
        series=data["version"],
        variant=data.get("variant") or "",
        publisher="、".join(pubs),
    )
    if not all(isinstance(y, str) for y in fields.values()) or not pm.accepts(fields):
        fail("不是主科学生整册")
    # 同一出版社有 A、B 两套高中数学。只接受详情单列且标题同时明示的版别。
    if fields["stage"] == "高中" and fields["subject"] == "数学" and fields["variant"] in ("A", "B"):
        if not re.search(
            r"(?<![A-Za-z])" + fields["variant"] + r"(?:版)?\s*(?:选择性)?必修", fields["title"]
        ):
            fail("高中数学版别不符")
        fields["series"] += fields["variant"] + "版"
    buttons = [
        x
        for x in page.select("button:not([disabled])")
        if norm(x.get_text()) == "下载pdf" and x.get("aria-disabled") != "true"
    ]
    free = "免费下载" in page.get_text() and "无需注册" in page.get_text()
    size = data.get("size")
    if size is not None and (not isinstance(size, str) or len(size) > 40):
        fail("标称大小格式有误")
    return dict(
        **fields,
        id=data["id"],
        label=entry["label"],
        editors=editors,
        pages=pages,
        revision=entry["revision"],
        size=size,
        offered=bool(buttons and free),
    )


def published(raw):
    """只保留站方交付的公开文件地址。拒绝查询令牌、预览、跳转页和外站文件。"""
    if not raw or len(raw) > 4096:
        fail("下载凭据不符")
    data = checked_json(raw)
    url = data.get("downloadUrl")
    if not isinstance(url, str) or url != data.get("primaryUrl", url) or not FILE.fullmatch(url):
        fail("不是独立、公开的整册链接")
    return url, FILE.fullmatch(url)[1]


def file_rule(url, policy):
    m = FILE.fullmatch(url)
    if not m:
        fail("未登记的文件主机或类型")
    routes = [
        host + "/" + m[1] + ".pdf"
        for host in CDN
        if allowed("https://" + host + "/" + m[1] + ".pdf", policy)
    ]
    return dict(allow=routes, https_only=True, exact_routes=True)


def seal(v, policy, path, url, title, info):
    if not allowed(url, policy):
        fail("网页不在来源白名单")
    meta = open_directory.checked(v, path, url)
    dest = v.file("snapshots/community/" + meta["hash"] + ".data")
    if not dest.exists():
        atomic(dest, path.read_bytes())
    if digest(dest) != meta["hash"]:
        fail("已封存快照损坏")
    r = Response("saved", url, dest, meta["hash"], meta["size"], headers=meta["headers"])
    return sources.snapshot(v, policy, url, r, title, info)[0]


def policy_for(v):
    policy = sources.policy_for(v, SOURCE)
    if (
        not policy
        or policy.get("adapter") != "keben"
        or policy.get("url") != SITE + "/"
        or not policy.get("https_only")
        or policy["access"] != "direct_file"
        or not policy.get("use_scope")
    ):
        fail("请先登记公开下载来源及使用条件")
    return policy


def register(v, slug, path, term):
    policy = policy_for(v)
    url = section_url(slug)
    meta = open_directory.checked(v, path, url)
    rows = listing(slug, path.read_bytes())
    snap = seal(v, policy, path, url, SECTIONS[slug] + "教材目录", dict(entries=len(rows), section=slug))
    if v.meta("kb:" + slug) == snap and v.meta("kb:term:" + slug) == term:
        return len(rows)
    for row in rows.values():
        entry = row["entry"]
        kind = sources.classify(entry["title"])
        sources.candidate(
            v,
            SOURCE,
            entry["url"],
            entry["title"],
            kind,
            sources.role_for(entry["title"], kind),
            term,
            page=url,
            snap=snap,
            access="viewer_only",
            detail=dict(
                **entry,
                line=row["line"],
                via="keben_catalog",
                snapshot_hash=meta["hash"],
                use_scope=policy["use_scope"],
            ),
        )
    v.setmeta("kb:" + slug, snap)
    v.setmeta("kb:term:" + slug, term)
    v.event("keben.index", slug, count=len(rows), snapshot=snap)
    return len(rows)


def readback(v, slug, term):
    snap = v.meta("kb:" + slug)
    row = v.one("SELECT * FROM snapshot WHERE source_id=? AND id=?", (SOURCE, snap))
    if not row or v.meta("kb:term:" + slug) != term or row["url"] != section_url(slug):
        fail("缺少当期学科目录")
    path = v.file(row["path"])
    if (
        row["path"] != "snapshots/community/" + row["hash"] + ".data"
        or digest(path) != row["hash"]
        or row["final_url"] != row["url"]
    ):
        fail("学科快照校验不符")
    return listing(slug, path.read_bytes())


def card_for(cards, book):
    label = book["series"] + book["title"] + book["variant"] + "、".join(book["editors"])
    base = pm.basic(book)
    direct = pm.select(cards, base, label=label)
    if direct or len(base) != 7 or not pm.usable((*base[:2], base[2] or "待查", *base[3:])):
        return direct
    # 同版别和册次可用合出方之一定位候选。书内仍须核对完整署名，不能据此通过版次。
    offers = set(filter(None, base[2].split("、")))
    matches = []
    for other in cards:
        if other[:2] != base[:2] or other[3:] != base[3:]:
            continue
        publishers = set(other[2].split("、"))
        if not (offers < publishers or publishers < offers):
            continue
        candidate = pm.select(cards, other, label=label)
        if candidate and any(
            norm(r["label"]).split("(")[0] == norm(book["label"]).split("(")[0]
            for r in [candidate, *candidate.get("aliases", [])]
        ):
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def identified(book, observation):
    """仅用具页码和摘要的书内信息补足缺失字段。不会写回原始目录。"""
    if not observation:
        return book
    if (
        not isinstance(observation, dict)
        or set(observation) - {"hash", "basis", "editor", "unit"}
        or not observation.get("basis")
        or not re.fullmatch("[0-9a-f]{64}", observation.get("hash", ""))
    ):
        fail("补充书目证据无效")
    if unit := observation.get("unit"):
        if (
            unit not in ("中国历史", "世界历史")
            or book["subject"] != "历史"
            or book["stage"] != "初中"
            or book["system"] != "五四制"
            or not re.fullmatch(r"第[一二三四]册", book["volume"])
            or any(k in book["title"] and k != unit for k in ("中国历史", "世界历史"))
        ):
            fail("书名页与历史书系不符")
        book = dict(book, grade="", title=f"义务教育教科书（五四学制）·{unit}{book['volume']}")
    if editor := observation.get("editor"):
        if not isinstance(editor, str) or not re.fullmatch(r"[\u3400-\u9fff·]{2,12}", editor):
            fail("主编格式无效")
        book = dict(book, editors=[editor])
    return book


def excluded(v, sha):
    from . import personal

    record = parse(v.meta("kb:rejected:" + sha))
    return bool(
        v.scalar("SELECT 1 FROM priority_retired WHERE hash=?", (sha,))
        or record
        and not personal.reconsider(v, sha, record)
        or v.scalar("SELECT 1 FROM asset WHERE hash=? AND technical='retired'", (sha,))
    )


def accept(v, term, slug, number, detail, receipt, path, *, observation=None):
    """逐册登记公开下载交付的 PDF，与目录记录分开。页数和摘要须与实际原件相合。"""
    policy = policy_for(v)
    row = readback(v, slug, term).get(number)
    if not row:
        fail("学科表没有对应条目")
    page = detail_url(number)
    open_directory.checked(v, detail, page)
    original = sheet(row["entry"], detail.read_bytes())
    book = identified(original, observation)
    if not book["offered"]:
        fail("仅阅读或未明示免费下载")
    card = card_for(pm.goals(v, term), book)
    if not card:
        fail("书名、出版社、学制、册别未唯一匹配")
    action = SITE + "/api/download/" + number
    open_directory.checked(v, receipt, action)
    url, sha = published(receipt.read_bytes())
    rule = file_rule(url, policy)
    if not allowed(url, rule) or excluded(v, sha) or observation and observation["hash"] != sha:
        fail("文件地址不符或已经按旧版退役")
    meta = open_directory.checked(v, path, url)
    if (
        meta["hash"] != sha
        or meta.get("expected") != meta["size"]
        or archive.inspect_file(path, "pdf") != ("pdf", book["pages"])
    ):
        fail("整册摘要、长度、页数不符")
    from . import personal

    loc = community.internal_notice(path)
    if loc and not personal.permitted(v, SOURCE, term):
        raise RestrictedBook("正文多页出现内部资料限制标记", loc)
    snap = seal(v, policy, detail, page, original["title"], dict(card=card["id"], locator=row["line"]))
    proof = seal(v, policy, receipt, action, "公开下载按钮返回的文件地址", dict(hash=sha, book=number))
    info = dict(
        via="keben",
        stage=book["stage"],
        subject=book["subject"],
        book_publisher=card["publisher"],
        reported_book_publisher=book["publisher"] or "未知",
        series_label=series_label(book),
        expected_hash=sha,
        filename=book["title"] + ".pdf",
        expected_pages=book["pages"],
        grade=book["grade"],
        volume=book["volume"],
        system=book["system"],
        use_scope=policy["use_scope"],
        directory_snapshot=v.meta("kb:" + slug),
        line=row["line"],
        detail_snapshot=snap,
        download_snapshot=proof,
        external_id=number,
        reported_year=book["revision"],
        reported_editors=original["editors"],
        reported_grade=original["grade"],
        reported_title=original["title"],
        observation=observation,
        card_reference=card["id"],
        term_basis="网站修订年份待书内核实",
    )
    cid = sources.candidate(
        v,
        SOURCE,
        url,
        book["title"],
        "student",
        "full",
        term,
        snap=snap,
        page=page,
        access="public_download",
        detail=personal.marked(info, loc),
    )
    if loc:
        personal.annotate(v, cid, sha, loc)
    if not v.scalar("SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha)):
        archive.stage_copy(v, path, cid, expected=sha)
    return cid, sha


def series_label(book):
    variant = book.get("variant", "")
    return (
        book["series"]
        if not variant or book["series"].endswith(variant + "版")
        else book["series"] + variant
    )


class RestrictedBook(ConfigurationError):
    def __init__(self, reason, pages):
        self.pages = pages
        super().__init__(reason + "（PDF 页 " + "/".join(map(str, pages)) + "）")
