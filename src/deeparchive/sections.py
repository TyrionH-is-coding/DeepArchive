"""出版社把目录拆成下载单元时，单元齐备和整册到位各自计数。"""

import re
from urllib.parse import urldefrag, urljoin, urlsplit

from .storage import dump, key, now, parse


def unit_metadata(p, url, soup, info, entry, book):
    from .sources import allowed, plain

    if not entry or not entry[2]:
        return {}
    index = {}
    for a in soup.select("a[href]"):
        target = urldefrag(urljoin(url, a["href"])).url
        parsed = urlsplit(target)
        rid = re.search(r"/Resource/show/id/(\d+)/zid/(\d+)/?$", parsed.path)
        if rid and rid[1] == entry[1] and allowed(target, p) and plain(a):
            index.setdefault(rid[2], [plain(a), target])
    if not index or entry[2] not in index:
        raise ValueError("章节标识与可见目录不一致")
    info["units"] = list(index.values())
    part = list(index).index(entry[2]) + 1
    return dict(
        book=book,
        unit=index[entry[2]][0],
        part=part,
        total=len(index),
        version="sections:" + key(p["id"], entry[1], book, list(index)),
    )


def register(v, p, link, snap, page, term, parent):
    """同一目录的各单元指向同一书目。下载后的原件永远不因此变为全本。"""
    from .catalog import listed_publication
    from .review import link as pair
    from .sources import offer

    d = link["detail"]
    old = v.one(
        "SELECT id,title,role FROM candidate WHERE source_id=? AND url=? ORDER BY discovered LIMIT 1",
        (p["id"], link["url"]),
    )
    if old and old["role"] in ("full", "excerpt"):
        if v.scalar("SELECT 1 FROM asset_link WHERE candidate_id=? AND manual", (old["id"],)):
            v.issue("conflict", "章节证据与旧决定需核对", candidate=old["id"], source=p["id"], section=d)
            return
        v.update("candidate", old["id"], role="chapter", title=link["title"])
        v.sql(
            "UPDATE acquisition SET role='chapter',part=?,total=?,version=? WHERE candidate_id=? AND role IN ('full','excerpt')",
            (d["part"], d["total"], d["version"], old["id"]),
        )
        v.sql(
            """UPDATE asset_link SET role='chapter',part=?,total=?,version=?,match='candidate',basis=?,changed=?
                 WHERE candidate_id=? AND role IN ('full','excerpt') AND NOT manual""",
            (d["part"], d["total"], d["version"], "单元目录与独立下载操作，仅属章节", now(), old["id"]),
        )
        v.sql(
            "UPDATE review SET state='superseded',updated=? WHERE category IN ('identity','unmatched') AND state='open' AND candidate_id=?",
            (now(), old["id"]),
        )
        v.event("role.corrected", old["id"], before=old, after="chapter", detail=d)
    cid = offer(v, p, term=term, snap=snap, page=page, parent=parent, **link)
    if not cid:
        return
    c = v.one("SELECT * FROM candidate WHERE id=?", (cid,))
    c["title"] = d["book"]
    tid = listed_publication(
        v,
        c,
        {"title_raw": d["book"], "publisher": p["agency"]},
        term=p.get("term", "unknown"),
        basis="出版单位逐单元目录，未见整册证据",
    )
    v.update("candidate", cid, detail=dump({**d, "section_target": tid}))
    for f in v.all("SELECT * FROM acquisition WHERE candidate_id=? AND role='chapter'", (cid,)):
        pair(
            v,
            cid,
            f["hash"],
            tid,
            basis="出版单位逐单元下载 · " + d["unit"],
            part=f["part"],
            total=f["total"],
            version=f["version"],
            role="chapter",
        )


def school_sections(v, candidate, sha, indices):
    """保留包内清单和原次序。成员数仅说明该压缩包的覆盖，不等价于完整课本。"""
    from .catalog import listed_publication
    from .storage import ConfigurationError

    d = parse(candidate["detail"])
    if not d.get("school_only") or not v.meta("school:" + d["receipt"]):
        raise ConfigurationError("缺少该教学资料包的用途确认")
    if not indices:
        return {}
    tid = listed_publication(
        v,
        candidate,
        dict(
            title_raw=candidate["title"],
            stage=d["stage"],
            subject=d["subject"],
            publisher=d["book_publisher"],
        ),
        term="unknown",
        basis="文轩优教目录及教材压缩包内的独立 PDF。保留压缩包次序，限校内教学。",
    )
    return {
        pos: dict(
            **d,
            section_target=tid,
            book=candidate["title"],
            part=i,
            total=len(indices),
            version="sections:" + sha,
        )
        for i, pos in enumerate(indices, 1)
    }


def after_store(v, c, sha):
    from .review import link

    d = parse(c["detail"])
    if c["role"] == "chapter" and d.get("section_target"):
        link(
            v,
            c["id"],
            sha,
            d["section_target"],
            basis=("校内教学资料包 · " if d.get("school_only") else "出版单位逐单元下载 · ") + d["unit"],
            role="chapter",
            version=d["version"],
            part=d["part"],
            total=d["total"],
        )


def reading_order(rows):
    """同一资料包中带明确序号的单元按数字展示，原清单序号始终保留。"""
    order = {}
    for row in rows:
        if row.get("parent"):
            order.setdefault(row["parent"], len(order))
    if not order or any(not row.get("parent") for row in rows):
        return rows

    def position(r):
        title = r.get("title") or r.get("name") or r.get("member") or ""
        number = re.search(r"\bModule\s*(\d+)\b|第\s*(\d+)(?=\s*(?:章|[-~—]))", title, re.I)
        unit = int(number[1] or number[2]) if number else 0
        return order[r["parent"]], not bool(number), unit, r["part"]

    return sorted(rows, key=position)


def progress(valid):
    groups = {}
    for f in valid:
        if f["role"] != "chapter" or not (f.get("version") or "").startswith("sections:"):
            continue
        total = f["total"]
        available = groups.setdefault((f["version"], total), set())
        if f["technical"] == "passed" and f["format"] == "pdf":
            available.add(f["part"])
    return [
        {"total": n, "saved": len(got), "missing": sorted(set(range(1, n + 1)) - got)}
        for (_, n), got in groups.items()
    ]
