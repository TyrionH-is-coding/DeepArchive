"""来源注册与静态网页适配器。只扫描允许的栏目和明确的附件。"""

import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from .fetch import allowed, clean
from .storage import RES, ConfigurationError, dump, key, load_toml, now, parse, uid

EXT = {
    "pdf",
    "zip",
    "doc",
    "docx",
    "xls",
    "xlsx",
    "csv",
    "ppt",
    "pptx",
    "rar",
    "7z",
    "epub",
    "mp3",
    "mp4",
    "wav",
}
MEDIA = {"mp3", "mp4", "wav"}
EXCLUDE = re.compile(
    r"高校|高等教育|高职|中职|职业教育|职业学校|职业规划|研究生|大学生|职称|采购|招聘|人员名单|申报表|大赛|评优|教师资格|获奖|经费|成人教育|编写人员公示|成果表|答辩|就业|大学教材"
)
RESOURCE = re.compile(
    r"教科书|电子课本|教学用书|教材(?:目录|选用|电子版|下载|征订)|电子教材|教参|教师用书|教学参考|课程方案|课程标准|课标解读|指导意见|试卷|试题|评分参考|中小学.*教材|(?:小学|初中|高中|义务教育).*?(?:教材|课本|练习册|年级)|(?:年级|必修).*(?:上册|下册|第.册|全一册)"
)


def in_scope(label, page_title=""):
    name = re.sub(r"\s+", "", label + " " + page_title)
    return bool(RESOURCE.search(name) and not EXCLUDE.search(name))


def selection_table(p, url, label, page_title):
    return (
        p["level"] == "city"
        and p["adapter"] == "portal"
        and ext(url) in ("docx", "xlsx")
        and re.search(
            r"(?:教材|教学用书|教科书).{0,12}选用(?:结果|清单|公示)",
            re.sub(r"\s+", "", label + " " + (page_title or "")),
        )
    )


BOOKS = re.compile(
    r"教材|教科书|教学用书|教参|课程标准|电子课本|课标|教学指南|教材选用|学科教学|中考.*(?:试题|答案|评分)|高考.*(?:试题|答案|评分)"
)
NAV = re.compile(
    "通知公告|公示公告|公告公示|信息公开目录|政策文件|教材管理|教材建设|教科书选用|电子教材|课程教材|考试真题|下载中心"
)
EDITION_LINK = re.compile(r"^(?:下页|下一页|下页>|下一页>|[>›»])$")


def ext(url):
    return PurePosixPath(unquote(urlsplit(url).path)).suffix.lower().lstrip(".")


def plain(node):
    return " ".join(node.stripped_strings) if node else ""


def soup_of(data):
    if isinstance(data, bytes):
        for enc in ("utf-8-sig", "gb18030"):
            try:
                data = data.decode(enc)
                break
            except UnicodeDecodeError:
                pass
    if isinstance(data, str):
        data = data.lstrip("\ufeff")
    return BeautifulSoup(data, "lxml")


def seed(v):
    for policy in load_toml(RES / "config/sources.toml")["source"]:
        register(v, policy)
    register(
        v,
        dict(
            id="LOCAL",
            agency="本地导入",
            level="local",
            region="待核",
            term="unknown",
            url="",
            access="local_import",
            adapter="local",
            allow=[],
            days=0,
        ),
    )
    v.db.commit()


def register(v, p):
    if p["access"] not in {"direct_file", "viewer_only", "metadata_only", "local_import"}:
        raise ConfigurationError("来源访问类型无效")
    if p["access"] != "local_import" and not allowed(p["url"], p):
        raise ConfigurationError(f"入口超出白名单 {p['id']}")
    v.sql(
        """INSERT INTO source(id,agency,level,region,term,url,access,adapter,policy)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET agency=excluded.agency,level=excluded.level,
        region=excluded.region,term=excluded.term,url=excluded.url,access=excluded.access,
        adapter=excluded.adapter,policy=excluded.policy""",
        (
            *(p.get(n) for n in ("id", "agency", "level", "region", "term", "url", "access", "adapter")),
            dump(p),
        ),
    )


def policy_for(v, sid):
    return parse(v.scalar("SELECT policy FROM source WHERE id=?", (sid,)))


def classify(title, default="student"):
    for pattern, kind in [
        ("教学用书目录|教材目录", "catalog"),
        ("课程标准解读|课标解读|教学指导意见|教学指南|编写说明|衔接|教学设计", "guidance"),
        ("课程方案", "plan"),
        ("课程标准(?!实验教科书)", "standard"),
        ("目录|征订通知|教材.{0,6}零售价格|教材定价|教材价格", "catalog"),
        ("挂图", "poster"),
        ("练习部分|实验册|活动手册|练习册|一课一练", "exercise"),
        ("课件|U盘|优盘", "slides"),
        ("教师(?:教学)?用书|教参|教学参考|教师指导用书|教师手册", "teacher"),
        ("图册", "atlas"),
        ("听力|朗读|音频", "audio"),
        ("试卷|试题|考试说明|评分参考|中考|高考", "exam"),
        ("样章|样张|封面|样书", "sample"),
        ("义务教育(?:课程标准实验)?教科书|普通高中教科书|电子课本|学生用书", "student"),
    ]:
        if re.search(pattern, title, re.I):
            return kind
    return default


def role_for(title, kind):
    if re.search("样章|样张|封面|样书|试读|产品介绍", title):
        return "sample"
    if re.search(r"第[一二三四五六七八九十0-9]+(?:[课章节]|单元)", title):
        return "chapter"
    if re.search("勘误", title):
        return "errata"
    if kind == "catalog":
        return "catalog"
    if kind in {"exercise", "atlas", "slides", "poster", "audio", "video"}:
        return "companion"
    return "full"


def candidate(
    v,
    sid,
    url,
    title,
    kind,
    role,
    term,
    *,
    page="",
    snap=None,
    access="direct_file",
    detail=None,
    state="located",
):
    row = v.one(
        "SELECT id FROM candidate WHERE source_id=? AND url=? AND (title=? OR (?='direct_file' AND role=?)) ORDER BY title=? DESC,snapshot_id IS NULL,discovered LIMIT 1",
        (sid, url, title, access, role, title),
    )
    if row:
        if snap:
            v.update(
                "candidate",
                row["id"],
                snapshot_id=snap,
                detail=dump(detail or {}),
                title=title,
                kind=kind,
            )
        return row["id"]
    cid = v.add(
        "candidate",
        id=uid(),
        source_id=sid,
        snapshot_id=snap,
        page=page,
        url=url,
        title=title,
        kind=kind,
        role=role,
        term=term,
        access=access,
        state=state,
        discovered=now(),
        detail=dump(detail or {}),
    )
    v.event("candidate.created", cid, source=sid, role=role)
    return cid


def offer(v, p, url, title, term, *, snap=None, page="", detail=None, kind=None, role=None, parent=None):
    if not allowed(url, p):
        v.issue("policy", "发现白名单外的附件入口", source=p["id"], url=clean(url), title=title)
        return None
    kind = kind or classify(title, "other")
    role = role or role_for(title, kind)
    music = bool(
        re.search("唱游|歌曲|配套音响|乐谱|伴奏", title)
        or (kind not in {"catalog", "standard", "plan"} and "音乐" in title)
    )
    permitted = p["access"] == "direct_file" and not music
    cid = candidate(
        v,
        p["id"],
        url,
        title,
        kind,
        role,
        term,
        page=page or p["url"],
        snap=snap,
        access="metadata_only" if music else p["access"],
        detail=detail,
        state="located" if permitted else "restricted",
    )
    if not permitted:
        reason = "音乐或乐谱资源仅登记书目" if music else p.get("access_note") or "仅登记公开书目"
        v.update("candidate", cid, error=reason, next_check=now(days=p.get("days", 7)))
    if permitted:
        extension = ext(url)
        priority = (
            0
            if kind in ("student", "teacher") and role == "full"
            else 1
            if kind in ("standard", "plan", "catalog")
            else 2
        )
        if extension and extension != "pdf":
            priority = 4
        v.enqueue(
            "media" if extension in MEDIA else "download",
            term,
            cid,
            {"url": url, "kind": kind},
            source=p["id"],
            priority=priority,
            parent=parent,
        )
    return cid


def snapshot(v, p, url, r, title="", info=None):
    last = v.one(
        "SELECT * FROM snapshot WHERE source_id=? AND url=? ORDER BY accessed DESC LIMIT 1",
        (p["id"], url),
    )
    if last and last["hash"] == r.sha:
        return last["id"], False
    sid = uid()
    data = info or {}
    path = r.path.relative_to(v.home).as_posix()
    v.add(
        "snapshot",
        id=sid,
        source_id=p["id"],
        url=url,
        final_url=r.url,
        title=title,
        accessed=now(),
        hash=r.sha,
        path=path,
        etag=r.headers.get("etag"),
        modified=r.headers.get("last-modified"),
        parser="1",
        previous=last and last["id"],
        doc_no=data.get("doc_no"),
        published=data.get("published"),
        info=dump(data),
    )
    v.event(
        "snapshot.changed" if last else "snapshot.created",
        sid,
        source=p["id"],
        sha256=r.sha,
        previous=last and last["id"],
    )
    return sid, True


def _teaching_sets(soup):
    """按下载页的栏目和学段保留同名教材的上下文。"""
    category = group = ""
    context = {}
    for paragraph in soup.select(".article-mails p"):
        anchors = paragraph.select("a[href]")
        label = re.sub(r"\s+", "", plain(paragraph)).rstrip("：:")
        if not anchors:
            if re.match(r"^[一二三四五六七八九十]+、", label):
                category, group = label, ""
            elif re.search(r"小学|初中|高中", label) and len(label) <= 28:
                group = label
            continue
        for a in anchors:
            if not category or not group:
                continue
            name = re.sub(r"\.pdf$", "", plain(a), flags=re.I).strip()
            if not name or not re.search(
                r"语文|地理|数学|英语|物理|化学|生物|历史|道德与法治|科学", name
            ):
                continue
            if "电子教材" in category:
                kind = classify(name)
            elif "配套资源" in category:
                if re.search(r"教师|教参|教学用书|教学手册", name):
                    kind = "teacher"
                elif re.search(r"学法|练习|训练|深度学习", name):
                    kind = "exercise"
                else:
                    kind = classify(name, "other")
            else:
                continue
            context[id(a)] = (name, kind, category, group)
    return context


def extract(p, url, body):
    soup = soup_of(body)
    title = plain(soup.title) or plain(soup.find("h1"))
    text = plain(soup)
    if re.search(
        r"验证码|安全验证|云防护|访问过于频繁|验证您是人类|需要登录后|请输入密码", title or text[:150]
    ):
        raise PermissionError("访问受限或需要验证")
    if p["adapter"] in ("ecnu", "moe", "jn", "lesson") and p["title"] not in re.sub(r"\s+", "", text):
        raise ValueError("标题或发布机构变化，已保留证据")
    if p.get("check_title") and p["check_title"] not in re.sub(r"\s+", "", text):
        raise ValueError("公示标题与预期不符，保留快照待核")
    info = {"title": title, "agency": p["agency"], "links": [], "nav": [], "external": []}
    for name, pat in (
        ("doc_no", r"[\u4e00-\u9fa5]{2,10}〔\d{4}〕\d+号"),
        ("published", r"20\d\d[-年]\d{1,2}[-月]\d{1,2}日?"),
    ):
        hit = re.search(pat, text)
        if hit:
            info[name] = hit[0]
    if p["adapter"] == "lesson":
        info["category"] = next(
            (a for a in ("初中数学", "初中历史", "小学数学") if a in re.sub(r"\s+", "", text)),
            "栏目待核",
        )
    if p["adapter"] == "pep":
        num = re.search(r"97[89](?:[-\s]*\d){10}", text)
        if num:
            info["isbn"] = re.sub(r"\D", "", num[0])
        info["details"] = text[:1800]
    if p["adapter"] in ("notice", "sh", "viewer", "portal", "index", "xsc", "bulletin", "adoption"):
        info["excerpt"] = text[:3000]
    if p["adapter"] == "xsc" and "/Resource/show/" in urlsplit(url).path:
        name = re.search(r"资源名称[：:]\s*(.+?)\s+资源(?:年级|作者|学科)[：:]", text)
        if not name or not in_scope(name[1]):
            raise ValueError("公开资源详情题名或学段待核")
        book = name[1].strip()
        info["title"] = book
        # Only the advertised download action is eligible, never the full-screen reader.
        if re.search("登录后|会员下载|付费|仅限在线", text):
            raise PermissionError("资源页仅供登录、付费或在线访问")
        from .sections import unit_metadata

        entry = re.search(r"/Resource/show/id/(\d+)(?:/zid/(\d+))?/?$", urlsplit(url).path)
        unit = unit_metadata(p, url, soup, info, entry, book)
        for a in soup.select("a[href]"):
            if plain(a) != "下载该资源" or a.has_attr("onclick"):
                continue
            target = urldefrag(urljoin(url, a["href"])).url
            route = urlsplit(target)
            params = parse_qs(route.query)
            filename = params.get("file", [""])[0]
            if (
                not allowed(target, p)
                or not route.path.endswith("/Resource/dlr")
                or not entry
                or params.get("id") != [entry[1]]
                or not re.fullmatch(
                    r"(?:Public/Uploads|/bookimages/\w+)/[\w.-]+\.(?:pdf|zip|docx?)", filename, re.I
                )
            ):
                continue
            kind = classify(book, "other")
            info["links"].append(
                dict(
                    url=target,
                    title=book + " · " + unit["unit"] if unit else book,
                    kind=kind,
                    role="chapter" if unit else role_for(book, kind),
                    detail={
                        "filename": filename.split("/")[-1],
                        "anchor": book,
                        "section": "课程资源",
                        **unit,
                    },
                )
            )
            break
        if not info["links"]:
            raise PermissionError("未见明确公开下载操作，保留阅读入口")
        return info
    teaching = {}
    if p["adapter"] == "teaching_sets":
        if p["title"] not in re.sub(r"\s+", "", title) or p["agency"] not in text:
            raise ValueError("出版社或教材下载区标题变化")
        teaching = _teaching_sets(soup)
    seen = set()
    for a in soup.select("a[href]"):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        target = urldefrag(urljoin(url, href)).url
        if target in seen:
            continue
        label = unquote(
            a.get("title") or plain(a) or (a.img and a.img.get("alt")) or a.get("download") or ""
        )
        name = unquote(urlsplit(target).path.split("/")[-1])
        extension = ext(target)
        is_file = (
            extension in EXT
            or (
                urlsplit(target).path.endswith("/download.jsp")
                and bool(re.search(r"\.(?:pdf|zip|xlsx?|docx?)", label, re.I))
            )
            or ("/download." in target.lower() and "downloadattachurl" in target.lower())
            or bool(a.get("download"))
            or bool(re.search(r"\.(pdf|zip|docx?|xlsx?)$", label, re.I))
        )
        if not allowed(target, p):
            if (is_file or BOOKS.search(label)) and target.startswith(("http://", "https://")):
                info["external"].append([label, clean(target)])
            continue
        if not is_file:
            if EXCLUDE.search(label) or re.search("职教|音乐|乐谱|唱游", label):
                continue
            if extension in (
                "jpg",
                "png",
                "jpeg",
                "webp",
                "gif",
                "css",
                "js",
                "exe",
                "msi",
                "svg",
                "avif",
                "swf",
            ):
                continue
            if p.get("product_sections") and not set(
                parse_qs(urlsplit(target).query).get("mid", [])
            ).intersection(p["product_sections"]):
                continue
            if p.get("nav_paths") and not any(
                urlsplit(target).path.startswith(prefix) for prefix in p["nav_paths"]
            ):
                continue
            if (
                BOOKS.search(label)
                or NAV.search(label)
                or EDITION_LINK.match(label)
                or "课程方案" in label
            ):
                info["nav"].append([label, target])
                seen.add(target)
            continue
        label = re.sub(r"\.(pdf|zip|docx?|xlsx?)$", "", label, flags=re.I).strip()
        if label in {"", "下载", "点击下载"}:
            label = name.rsplit(".", 1)[0]
        detail = {"filename": name, "anchor": label}
        if p["adapter"] == "teaching_sets":
            if extension != "pdf" or id(a) not in teaching:
                continue
            label, kind, category, group = teaching[id(a)]
            detail.update(section=category, group=group, anchor=label, download_title=a.get("title"))
        elif p["adapter"] == "science_support":
            card = a.find_parent(class_="databox")
            if (
                not card
                or extension not in {"pdf", "ppt", "pptx", "doc", "docx"}
                or a.has_attr("onclick")
            ):
                continue
            label = plain(card.find("h4"))
            if not label or "资源上传：科学出版社" not in plain(card.find("h5")):
                continue
            kind = (
                "slides"
                if extension in ("ppt", "pptx")
                else "guidance"
                if "教学设计" in label
                else "exercise"
            )
            detail.update(section=title, anchor=label)
        elif p["adapter"] == "college_books":
            if p["access"] != "metadata_only" or not urlsplit(target).path.endswith("/download.jsp"):
                continue
            if not re.search("年级|[上下]册|必修|选修|高中|小学|初中|教材|电子课本", label + title):
                continue
            detail["section"] = title
            kind = classify(label, "student")
        elif p["adapter"] == "science_books":
            if p["agency"] not in title or p["title"] not in re.sub(r"\s+", "", text):
                raise ValueError("出版单位或栏目变化")
            if extension not in ("pdf", "zip", "rar") or not re.search("科学.*年级", name):
                continue
            detail.update(section=p["title"], anchor=plain(a))
            label = name.rsplit(".", 1)[0]
            kind = classify(label)
            if extension != "pdf":
                detail["publication_kind"] = kind
                kind = "bundle"
        elif p["adapter"] == "sflep":
            group = plain(a.find_previous("h3"))
            if "义务教育教科书" not in group or not re.search("学生用书|一课一练|教师用书", label):
                continue
            detail.update(section=group)
            label = f"{group} {label}"
            kind = classify(label)
        elif p["adapter"] == "sste":
            tr = a.find_parent("tr")
            cells = [plain(td) for td in tr.select("td")] if tr else []
            if len(cells) < 3:
                continue
            tag, subject, caption = cells[:3]
            detail.update(section=subject, version_label=tag, anchor=plain(a), table_row=cells)
            label = caption if subject in caption else f"{subject} {caption}"
            if tag not in ("新", "老"):
                label = f"{tag} {label}"
            kind = classify(label)
            if "配套资源" in plain(a):
                label += " 配套资源"
                kind = "bundle"
        elif p["adapter"] == "ecnu":
            ul = a.find_parent("ul")
            group = (
                plain(ul.find_previous_sibling()) if ul else plain(a.find_previous(["h2", "h3", "h4"]))
            )
            detail["section"] = group
            label = f"{group} {label}".strip()
            kind = classify(label)
        elif p["adapter"] == "lesson":
            kind = classify(label, "other")
            detail["section"] = info["category"]
        elif p["adapter"] == "moe":
            detail["note"] = plain(a.parent)
            kind = "bundle" if extension == "zip" else classify(label, "other")
        elif p["adapter"] == "adoption":
            if extension not in ("pdf", "docx", "xlsx", "xls", "zip", "doc", "csv") or EXCLUDE.search(
                label
            ):
                continue
            if re.fullmatch(r"(?:(?:附件|附件下载)[:：]?\s*)?(?:[a-fA-F0-9_-]{12,})?(?:\.\w+)?", label):
                label = p["title"] + " · " + label
            kind = "catalog"
        elif p["adapter"] == "sh":
            kind = "catalog"
        elif p["adapter"] == "exam":
            kind = "exam"
            detail.update(
                year=p["term"][:4], region=p["region"], purpose="参考答案" if "答案" in label else "试题"
            )
            label = title.split("_")[0] + " · " + label
        elif p["adapter"] == "history":
            kind = "catalog"
            if re.fullmatch(r"[0-9A-Fa-f_-]{12,}", label):
                label = p.get("file_title", p.get("title", label))
        elif p["adapter"] == "standards":
            if (
                re.search("课程方案|课程标准", title)
                and len(title) > 8
                and not re.search("课程方案|课程标准", label)
            ):
                label = title.split("-")[0]
            kind = classify(label, "other")
            if kind not in {"standard", "plan", "bundle"}:
                continue
        else:
            kind = classify(label, "other")
            if p["adapter"] in {"portal", "publisher", "pep", "index"} and not in_scope(label, title):
                continue
            if p["adapter"] == "notice" and EXCLUDE.search(label):
                continue
            if p["adapter"] == "notice" and "教辅" in p["title"]:
                kind = "catalog"
            if selection_table(p, target, label, title):
                kind = "catalog"
                detail["selection"] = True
                if "选用" not in label:
                    label = title.split("_")[0] + " · " + label
            elif kind == "other" and "目录" in title and re.search("教学用书|教科书|教辅|教材", title):
                kind = "catalog"
                label = title + " · " + label
        seen.add(target)
        info["links"].append(
            dict(
                url=target,
                title=label,
                kind=kind,
                role="chapter"
                if p["adapter"] == "lesson"
                else "companion"
                if p["adapter"] == "sste" and kind == "bundle"
                else role_for(label, kind),
                detail=detail,
            )
        )
    return info


def save_page(v, p, url, r, term, parent=None, depth=0):
    if r.size > 24 * 1024**2:
        raise ValueError("索引异常大，请核查文件类型")
    path = v.file(f"snapshots/{r.sha}.html")
    if r.path != path:
        if path.exists():
            r.path.unlink(missing_ok=True)
        else:
            r.path.replace(path)
        r.path = path
    try:
        info = extract(p, r.url, path.read_bytes())
    except (ValueError, PermissionError) as error:
        snap, _ = snapshot(v, p, url, r, "页面待复核", {"error": str(error)})
        v.issue("source", str(error), source=p["id"], snapshot=snap)
        raise
    snap, changed = snapshot(v, p, url, r, info["title"], info)
    if not changed:
        previous = v.one("SELECT info,title FROM snapshot WHERE id=?", (snap,))
        if parse(previous["info"]) != info:
            v.event(
                "snapshot.reparsed",
                snap,
                previous=previous["title"],
                updated=info["title"],
                previous_links=len(parse(previous["info"]).get("links", [])),
                links=len(info["links"]),
            )
            v.update("snapshot", snap, info=dump(info), title=info["title"], parser="2")
    for item in v.all(
        """SELECT id FROM review WHERE category='source' AND state='open'
        AND json_extract(evidence,'$.snapshot')=?""",
        (snap,),
    ):
        v.update("review", item["id"], state="superseded", updated=now())
        v.event("review.superseded", item["id"], snapshot=snap, reason="同一快照已重新解析")
    prev = v.one(
        "SELECT info FROM snapshot WHERE id=(SELECT previous FROM snapshot WHERE id=?)", (snap,)
    )
    prev_urls = {link["url"] for link in parse(prev["info"]).get("links", [])} if prev else set()
    urls = {link["url"] for link in info["links"]}
    if changed and prev_urls != urls:
        v.event(
            "index.diff",
            snap,
            source=p["id"],
            added=sorted(urls - prev_urls),
            removed=sorted(prev_urls - urls),
        )
    for link in info["links"]:
        if link["detail"].get("unit"):
            from .sections import register as register_section

            register_section(v, p, link, snap, url, term, parent)
        else:
            offer(v, p, term=term, snap=snap, page=url, parent=parent, **link)
    if info.get("units") and "/zid/" not in urlsplit(url).path and depth < p.get("depth", 1):
        for name, target in info["units"][: p.get("pages", 8)]:
            if target.rstrip("/") != r.url.rstrip("/") and not re.search("唱游|音乐|乐谱|歌曲", name):
                v.enqueue(
                    "page",
                    term,
                    key(target),
                    {"url": target, "depth": depth + 1, "label": info["title"] + " · " + name},
                    source=p["id"],
                    priority=5,
                    parent=parent,
                )
    if p["adapter"] in {
        "moe",
        "ecnu",
        "lesson",
        "teaching_sets",
        "science_books",
        "science_support",
    } and (not urls or len(urls) < len(prev_urls) * 0.8):
        v.issue(
            "index",
            "附件数骤减，保留旧索引",
            source=p["id"],
            before=len(prev_urls),
            after=len(urls),
            snapshot=snap,
        )
        raise ValueError("附件表为空或骤减")
    if p["adapter"] == "lesson":
        numbers = sorted(
            {int(m[1]) for link in info["links"] if (m := re.search(r"第\s*(\d+)\s*课", link["title"]))}
        )
        absent = sorted(set(range(1, max(numbers, default=0) + 1)) - set(numbers))
        v.issue(
            "classification",
            "栏目学科与附件题名需比对，跳号不证明缺章",
            section=info["category"],
            titles=[i["title"] for i in info["links"]],
            unseen=absent,
            snapshot=snap,
        )
    if p.get("baseline") and p["adapter"] in ("ecnu", "moe") and len(urls) != p["baseline"]:
        v.issue(
            "index",
            "本次链接数与基线不同",
            source=p["id"],
            before=p["baseline"],
            after=len(urls),
            snapshot=snap,
        )
    if p["access"] == "viewer_only":
        candidate(
            v,
            p["id"],
            url,
            p["title"],
            "portal",
            "entry",
            term,
            page=url,
            snap=snap,
            access="viewer_only",
            state="restricted",
        )
    if p["adapter"] == "pep" and info.get("isbn"):
        candidate(
            v,
            p["id"],
            url,
            info["title"],
            classify(info["title"]),
            "entry",
            term,
            page=url,
            snap=snap,
            access="metadata_only",
            detail=info,
        )
    if depth < p.get("depth", 1) and p["adapter"] in {
        "pep",
        "portal",
        "publisher",
        "index",
        "xsc",
        "college_books",
        "standards",
    }:
        for label, target in info["nav"][: p.get("pages", 8)]:
            if (
                target != url
                and ext(target) not in EXT
                and (
                    BOOKS.search(label) or "课程方案" in label or depth == 0 or EDITION_LINK.match(label)
                )
                and (p["adapter"] != "standards" or "修订" in label or EDITION_LINK.match(label))
            ):
                v.enqueue(
                    "page",
                    term,
                    key(target),
                    {"url": target, "depth": depth + 1, "label": label},
                    source=p["id"],
                    priority=6,
                    parent=parent,
                )
    return snap, info


def queue_seed(v, term):
    for row in v.all("SELECT * FROM source WHERE access!='local_import' ORDER BY rowid"):
        p = parse(row["policy"])
        if p["adapter"] in {"portal", "publisher"}:
            continue
        for u in [p["url"], *p.get("extra", [])]:
            if ext(u) in EXT:
                offer(
                    v,
                    p,
                    u,
                    p.get("file_title", p["title"]),
                    term,
                    kind=p.get("kind", "catalog"),
                    role=p.get("file_role"),
                )
            else:
                v.enqueue(
                    "page",
                    term,
                    key(u),
                    {"url": u},
                    source=p["id"],
                    priority=-1 if p["adapter"] in {"ecnu", "moe"} else 3,
                )
    v.db.commit()


def reconcile_scope(v):
    """范围规则升级时保留已归档字节，在统计和队列标识排除原因。"""
    count = 0
    for c in v.all("""SELECT c.id,c.title,c.kind,c.source_id FROM candidate c JOIN source s ON s.id=c.source_id
           WHERE c.kind='other' AND c.role='full' AND json_extract(s.policy,'$.book_index')=1"""):
        kind = classify(c["title"], "other")
        if kind in {"student", "teacher"}:
            v.update("candidate", c["id"], kind=kind)
            v.sql(
                "UPDATE review SET state='superseded',updated=? WHERE category='unmatched' AND candidate_id=? AND state='open'",
                (now(), c["id"]),
            )
            v.event("book.reclassified", c["id"], kind_name=kind)
            v.setmeta("rematch", 1)
            count += 1
    for row in v.all("""SELECT c.id,c.kind,c.role,c.term,c.title,c.source_id,c.url,c.detail,
             p.title parent_title,ac.hash,ac.snapshot_id FROM candidate c
             JOIN source s ON c.source_id=s.id JOIN acquisition ac ON ac.candidate_id=c.id
             LEFT JOIN snapshot p ON p.id=c.snapshot_id
             WHERE s.adapter='portal' AND s.level='city' AND c.role NOT IN ('catalog','excluded')"""):
        p = policy_for(v, row["source_id"])
        if not selection_table(p, row["url"], row["title"], row["parent_title"]):
            continue
        detail = parse(row["detail"])
        detail["selection"] = True
        v.update("candidate", row["id"], kind="catalog", role="catalog", detail=dump(detail))
        v.sql("UPDATE acquisition SET role='catalog' WHERE candidate_id=?", (row["id"],))
        v.enqueue(
            "catalog",
            row["term"],
            row["snapshot_id"],
            {"candidate": row["id"], "hash": row["hash"]},
            source=row["source_id"],
            priority=3,
        )
        v.event("catalog.reclassified", row["id"], before=row["kind"], title=row["title"])
        count += 1
    for row in v.all("""SELECT c.id,c.kind,c.role,c.term,c.title,c.source_id,ac.hash,ac.snapshot_id
             FROM candidate c JOIN source s ON c.source_id=s.id JOIN acquisition ac ON ac.candidate_id=c.id
             WHERE s.adapter='history' AND c.role!='excluded'"""):
        p = policy_for(v, row["source_id"])
        title = row["title"]
        if re.fullmatch(r"[0-9A-Fa-f_-]{12,}", title):
            title = p.get("file_title") or p["title"]
        if title == row["title"] and row["kind"] == "catalog" and row["role"] == "catalog":
            continue
        if "目录" not in title:
            continue
        v.update("candidate", row["id"], title=title, kind="catalog", role="catalog")
        v.sql("UPDATE acquisition SET role='catalog' WHERE candidate_id=?", (row["id"],))
        v.update("snapshot", row["snapshot_id"], title=title)
        v.enqueue(
            "catalog",
            row["term"],
            row["snapshot_id"],
            {"candidate": row["id"], "hash": row["hash"]},
            source=row["source_id"],
            priority=3,
        )
        v.event("catalog.reclassified", row["id"], before=row["kind"], title=title)
        count += 1
    for c in v.all("""SELECT c.*,s.adapter FROM candidate c JOIN source s ON s.id=c.source_id
                       WHERE s.adapter IN ('portal','publisher','index','pep') AND c.state!='excluded'"""):
        page_title = v.scalar(
            "SELECT title FROM snapshot WHERE url=? ORDER BY accessed DESC LIMIT 1", (c["page"],), ""
        )
        if not EXCLUDE.search((page_title or "") + c["title"]):
            continue
        reason = "范围外的行政、人事或高等职业教育附件，禁止计入资料"
        v.update("candidate", c["id"], state="excluded", role="excluded", error=reason, next_check=None)
        v.sql("UPDATE acquisition SET role='excluded' WHERE candidate_id=?", (c["id"],))
        v.sql(
            "UPDATE job SET state='excluded',error=?,next_check=NULL WHERE ref=? AND kind IN ('download','media')",
            (reason, c["id"]),
        )
        v.sql(
            """UPDATE job SET state='excluded',error=?,next_check=NULL WHERE kind IN ('analyze','unpack','ocr')
            AND ref IN (SELECT hash FROM acquisition WHERE candidate_id=?)
            AND NOT EXISTS (SELECT 1 FROM acquisition WHERE hash=job.ref AND role!='excluded')""",
            (reason, c["id"]),
        )
        v.sql("UPDATE review SET state='excluded' WHERE candidate_id=? AND state='open'", (c["id"],))
        v.event("scope.excluded", c["id"], reason=reason)
        count += 1
    return count
