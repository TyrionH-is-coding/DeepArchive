"""离线对照书架。书目按阅读入口分组，原件按摘要去重，各来源分别列出。"""

import re
from collections import defaultdict
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader

from .export import csv_write
from .storage import PACKAGE, atomic, digest, local, parse


def template(name):
    env = Environment(loader=FileSystemLoader(PACKAGE / "web"), autoescape=True)
    env.policies["json.dumps_kwargs"] = {"ensure_ascii": False, "separators": (",", ":")}
    return env.get_template(name)


def pdf_path(v, sha, *, verify=False):
    if not re.fullmatch("[a-f0-9]{64}", sha or ""):
        raise ValueError("非法文件摘要")
    path = f"objects/sha256/{sha[:2]}/{sha[2:4]}/{sha}.pdf"
    file = v.file(path)
    if not file.is_file() or (verify and digest(file) != sha):
        raise ValueError(f"对象缺失或 SHA-256 不符 {sha}")
    return path


def source_links(v):
    links = defaultdict(list)
    for row in v.sql("""SELECT ac.hash,c.source_id,c.url,c.page,c.detail FROM acquisition ac
                      JOIN candidate c ON c.id=ac.candidate_id WHERE ac.role!='excluded'
                      ORDER BY ac.acquired,c.source_id"""):
        d = parse(row["detail"])
        community = d.get("via") == "community"
        href = row["url"] if community else row["page"]
        extra = {
            "SYN-DIR": {"textbook.synaiv.com"},
            "SUN-SCH": {"sun.bdfz.net"},
            "KB-PDF": {"keben.app"},
            "WX-SC": {"www.winshareyj.com"},
        }
        allowed = {"github.com"} if community else extra.get(row["source_id"], set())
        if not href or urlsplit(href).scheme != "https" or urlsplit(href).netloc not in allowed:
            continue
        item = dict(
            label=d.get("repository") or row["source_id"],
            href=href,
            scope=d.get("use_scope") or "",
            community=community,
        )
        if item not in links[row["hash"]]:
            links[row["hash"]].append(item)
    return links


def book_order(record):
    title = record["label"]
    parts = re.split(r"(\d+)", title.translate(str.maketrans("一二三四五六七八九", "123456789")))
    return ("选择性" in title, tuple((1, int(x)) if x.isdigit() else (0, x) for x in parts))


def focus_index(v, rows, links):
    """把同册的已核新本放在第一位。每个文件的查验字段严格按自身摘要读取。"""
    lookup = {}
    by_key = defaultdict(list)
    for r in v.all("""SELECT p.hash,p.title,p.book_key,p.tier,p.detail,a.pages FROM priority_active p
                             JOIN asset a ON p.hash=a.hash WHERE p.tier IN ('P0','P1','P2')"""):
        d = parse(r["detail"])
        lookup[r["hash"]] = r, d
        if (
            r["tier"] in ("P0", "P1")
            and d.get("card")
            and d.get("publisher") == "人民教育出版社"
            and links.get(r["hash"])
        ):
            by_key[r["book_key"]].append((r, d))
    original = {(str(r["id"]), r["sha256"]) for r in rows}
    replaced = {
        r["hash"]: r["replacement"]
        for r in v.sql("SELECT hash,replacement FROM priority_retired WHERE state='removed'")
    }
    emitted = set()
    for row in rows:
        sha = row["sha256"]
        chain = set()
        while sha in replaced:
            if sha in chain:
                raise ValueError("旧版替换记录存在循环")
            chain.add(sha)
            sha = replaced[sha]
        found = lookup.get(sha)
        if not found:
            yield row
            continue
        anchor, detail = found
        if not chain:
            yield dict(row, tier=anchor["tier"], index=detail)
        # 仅用身份一致的锚点。实验本的数字不能直接对应现行高中的必修模块。
        if not anchor["book_key"] or (anchor["tier"] == "P2" and detail["stage"] == "高中"):
            continue
        for hit, entry in by_key[anchor["book_key"]]:
            pair = (str(row["id"]), hit["hash"])
            if pair in original or pair in emitted:
                continue
            proof = entry.get("proof", {})
            if not proof.get("identity") or not proof.get("complete"):
                continue
            info = dict(
                printed_title=proof.get("printed_title") or hit["title"],
                cover=proof["basis"],
                copyright=proof.get("check", ""),
                edition=proof.get("printing") or "印次未明",
                printing=proof.get("binding") or "",
                standard_year=proof.get("edition"),
                standard=proof.get("comparison") or "",
                isbn=", ".join(entry.get("isbn", [])),
                region="、".join(
                    dict.fromkeys(r["region"] for r in entry["regions"] if not r.get("difference"))
                ),
            )
            emitted.add(pair)
            yield dict(
                row,
                sha256=hit["hash"],
                pages=hit["pages"],
                tier=hit["tier"],
                book_info=info,
                index=entry,
            )


def refresh_focus(v):
    record = parse(v.meta("priority.focus"))
    if record:
        original = v.file("state/discovery/gh-focus-proof.json")
        if original.is_file() and digest(original) == record["hash"]:
            return write_focus(v, parse(original.read_text("utf8")), record.get("price_hash"))


def write_focus(v, rows, price_hash=None):
    """从人工逐份核读记录生成可移动的本机书架。文件位置、页数、来源以数据库为准。"""
    from .shelf import safe_url

    links = source_links(v)
    groups = defaultdict(dict)
    seen = set()
    export = []
    prices = pdf_path(v, price_hash, verify=True) if price_hash else None
    rows = list(rows)
    entrances = {}
    if v.meta("priority.build"):
        for rec in v.sql(
            "SELECT card_id,detail FROM priority_goal WHERE build=?", (v.meta("priority.build"),)
        ):
            link = (parse(rec["detail"]).get("reading") or {}).get("url") or ""
            if link.startswith("https://basic.smartedu.cn/tchMaterial/detail?"):
                entrances[rec["card_id"]] = link
    for row in focus_index(v, rows, links) if v.meta("priority.build") else rows:
        pid = str(row["id"])
        sha = row["sha256"]
        if v.scalar("SELECT 1 FROM priority_retired WHERE hash=? AND state='removed'", (sha,)):
            continue
        if (pid, sha) in seen:
            continue
        seen.add((pid, sha))
        asset = v.one("select path,pages,blocking from asset where hash=? and format='pdf'", (sha,))
        if not asset or asset["blocking"] or asset["pages"] != row["pages"] or not links[sha]:
            raise ValueError(f"原件待复核 {pid} / {sha}")
        path = pdf_path(v, sha, verify=True)
        if path != asset["path"] or not re.fullmatch(r"\d+", pid):
            raise ValueError("对象路径或平台编号异常")
        official = f"https://book.pep.com.cn/{pid}/"
        if row["reader"] != official:
            raise ValueError("请检查平台编号与人教社入口")
        group = row["stage"] + row["subject"]
        title = row["title"]
        label = re.sub(r"^(?:普通高中|义务教育)教科书", "", re.sub(r"\s+", "", title))
        page = str(row.get("price_page") or "")
        price_page = int(page) if re.fullmatch("[1-9][0-9]*", page) else None
        book = groups[group].setdefault(
            pid,
            dict(
                label=label,
                reader=official,
                id=pid,
                price=price_page,
                price_row=row.get("price_row"),
                online=row.get("online_pages"),
                files=[],
            ),
        )
        b = dict(row["book_info"])
        tier = row.get("tier", "")
        detail = row.get("index", {})
        contrast = detail.get("collation") or {}
        if detail.get("card") in entrances and tier in ("P0", "P1"):
            book["platform"] = entrances[detail["card"]]
        if tier:
            b["conclusion"] = {
                "P0": "现行书系及整册核对通过。",
                "P1": "仅作对照。",
                "P2": "旧版已移出正式书架。",
            }[tier]
            b["conflict"] = "。".join(detail["reasons"])
            b["action"] = ""
            if contrast:
                b["action"] = (
                    f"正文对照中较早表述命中 {contrast['earlier']} 处，较晚表述命中 {contrast['later']} 处。"
                )
                if detail.get("checked_differences"):
                    b["action"] += "已对读两侧原页，排除误报。" + " ".join(
                        f"本件第 {c['actual']} 页，对照第 {c['reference_page']} 页，{c['basis']}"
                        for c in detail["checked_differences"]
                    )
        proof = detail.get("proof") or {}
        refs = [
            dict(name=ref["name"], url=safe_url(ref.get("url")))
            for ref in proof.get("comparison_refs", [])
            if ref.get("name")
        ]
        if tier == "P2" and proof.get("comparison"):
            b["action"] = proof["comparison"]
            book["assessment"] = b["action"]
        book["files"].append(
            dict(
                info=b, path=path, pages=asset["pages"], sha=sha, links=links[sha], tier=tier, refs=refs
            )
        )
        export.append(
            {
                "学段学科": group,
                "书名": title,
                "人教社编号": pid,
                "阅读入口": official,
                "国家平台阅读入口": entrances.get(detail.get("card"), "")
                if tier in ("P0", "P1")
                else "",
                "阅读页数观察值": book["online"],
                "本地页数": asset["pages"],
                "书内ISBN": b.get("isbn"),
                "外部目录ISBN线索": b.get("listed_isbn"),
                "课标年": b.get("standard_year"),
                "封面": b.get("cover"),
                "版权信息": b.get("copyright"),
                "课标依据": b.get("standard"),
                "版次": b.get("edition"),
                "印次": b.get("printing"),
                "地区证据": b.get("region"),
                "优先级": tier,
                "判断": b.get("conclusion"),
                "待核事项": b.get("conflict"),
                "对照记录": b.get("action"),
                "核价表页": price_page,
                "核价表行": book["price_row"],
                "出处": " | ".join(x["href"] for x in links[sha]),
                "使用范围": " | ".join(dict.fromkeys(x["scope"] for x in links[sha])),
                "核查来源": " | ".join(t["url"] for t in refs if t["url"]),
                "SHA-256": sha,
                "相对库根目录": path,
            }
        )
    ordered = {}
    for group, books in groups.items():
        ordered[group] = sorted(books.values(), key=book_order)
        for book in ordered[group]:
            book["files"].sort(key=lambda f: (f["tier"] or "P3", f["sha"]))
            book["tier"] = book["files"][0]["tier"]
    stats = {
        "books": sum(len(g) for g in ordered.values()),
        "copies": len({s for _, s in seen}),
        "pairs": sum(len(b["files"]) > 1 for g in ordered.values() for b in g),
        "priced": sum(bool(b["price"]) for g in ordered.values() for b in g),
    }
    csv_write(v.file("reports/pep-originals.csv"), list(export[0]) if export else [], export)
    if v.meta("priority.build"):
        stats.update(
            {k: sum(b["tier"] == k for g in ordered.values() for b in g) for k in ("P0", "P1", "P2")}
        )
    atomic(
        v.file("reports/pep-originals.html"),
        template("editions.html").render(
            groups=ordered,
            stats=stats,
            prices=prices,
            date=local()[:10],
            priority=v.meta("priority.build"),
        ),
    )
    return stats


def write_community(v, review=()):
    """生成一条文件一个入口的离线书架。允许长批次中途单独建立书架快照。"""
    from . import community_reports
    from .community_index import USE

    lookup = {r["sha256"]: r for r in review}
    assets = v.all("""SELECT DISTINCT a.hash sha256,a.path,a.bytes,a.pages,a.blocking,a.evidence IS NULL processing
           FROM asset a JOIN acquisition ac ON a.hash=ac.hash JOIN candidate c ON ac.candidate_id=c.id
           WHERE a.format='pdf' AND a.technical='passed' AND ac.role!='excluded'
           AND json_extract(c.detail,'$.via')='community'""")
    valid = []
    for a in assets:
        record = lookup.get(a["sha256"])
        if record is not None and not record["readable"]:
            continue
        try:
            path = pdf_path(v, a["sha256"])
        except ValueError:
            continue
        if path != a["path"] or v.file(path).stat().st_size != a["bytes"]:
            continue
        valid.append({"readable": True, **a, **(record or {}), "path": path})
    files = {x["sha256"]: x for x in valid}
    rows = [f for f in community_reports.records(v, valid) if f["eligible"] and f["readable"]]
    links = source_links(v)
    labels = {"student": "学生书", "teacher": "教师用书", "atlas": "图册", "exercise": "练习与指导"}
    display = {}
    sources = set()
    for row in rows:
        sha = row["sha256"]
        a = files[sha]
        if not any(link["community"] and link["href"] == row["source_ref"] for link in links[sha]):
            continue
        sources.add(row["candidate_id"])
        info = display.setdefault(
            sha,
            dict(
                sha=sha,
                path=a["path"],
                pages=a["pages"],
                bytes=a["bytes"],
                status="页序待复核"
                if a["blocking"]
                else "内容分析中"
                if a["processing"]
                else "已核读"
                if a.get("reviewed")
                else "已入库",
                title=a.get("printed_title") or row["source_title"],
                isbn=a.get("isbn"),
                aliases=[],
                labels=[],
                stage=[],
                subject=[],
                publisher=[],
                repos=[],
                system=[],
                refs=links[sha],
                standard=a.get("standard"),
                conclusion=a.get("conclusion"),
                conflict=a.get("conflict"),
            ),
        )
        for key, value in (
            ("labels", labels.get(row["kind"], "其他")),
            ("aliases", row["source_title"]),
            ("stage", row["stage"]),
            ("subject", row["subject"]),
            ("system", row["system"]),
            ("publisher", row["publisher"] or row["series_label"]),
            ("repos", row["repository"]),
        ):
            if value and value not in info[key]:
                info[key].append(value)
    stats = dict(
        total=len(display),
        entries=len(sources),
        bytes=sum(x["bytes"] for x in display.values()),
        flagged=sum(x["status"] == "页序待复核" for x in display.values()),
    )
    if display or v.file("reports/community.html").is_file():
        atomic(
            v.file("reports/community.html"),
            template("community.html").render(
                stats=stats,
                scope=USE,
                data=list(display.values()),
                date=local(),
                focus=v.file("reports/pep-originals.html").is_file(),
                priority=v.meta("priority.build"),
            ),
        )
    return stats
