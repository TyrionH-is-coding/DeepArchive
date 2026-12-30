"""全国目录和出版者普查。联合发布复用一次请求，两个学段各自核对。"""

import csv
import re
from urllib.parse import urlsplit

from .catalog import publisher_ledger, publishers
from .sources import BOOKS, policy_for, register
from .storage import RES, dump, key, now, parse, uid

STAGES = ["义务教育", "普通高中"]


def jurisdictions():
    with (RES / "config/jurisdictions.csv").open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def terms(region, stage, term):
    year, season = term.split("-")
    return [
        f"{region}{year}年{'秋季' if season == 'autumn' else '春季'}{stage}教学用书目录",
        f"{region}{year}年{stage}教科书选用公示",
        f"{year}年{stage}国家课程教学用书目录",
    ]


def survey_source(v, sid, entry, agency, region, term, level, adapter, **fields):
    host = urlsplit(entry).hostname
    p = dict(
        id=sid,
        url=entry,
        agency=agency,
        region=region,
        term=term,
        level=level,
        adapter=adapter,
        title=agency,
        access="direct_file",
        allow=[host + "/"],
        days=7,
        pages=6,
        depth=2,
        **fields,
    )
    if sid == "REG-CN":
        p["allow"] += [
            "so.moe.gov.cn/s",
            "www.moe.gov.cn/srcsite/A26/",
            "hudong.moe.gov.cn/srcsite/A26/",
        ]
        p["search_url"] = "https://so.moe.gov.cn/s?siteCode=bm05000001&tab=all&qt={query}"
    if sid == "REG-GD":
        p["allow"].append("search.gd.gov.cn/search/all/168")
    if adapter == "publisher":
        from .storage import parse

        alias = v.scalar(
            "SELECT policy FROM source WHERE url=? AND adapter='grouped_books' AND id!=? ORDER BY id LIMIT 1",
            (entry, sid),
        )
        if alias:
            group = parse(alias)
            if group.get("book_publisher") == agency:
                p.update(
                    adapter="grouped_books", book_publisher=agency, book_index=True, allow=group["allow"]
                )
    register(v, p)
    return p


def add_region(v, term, region, agency, entry, sid, *, parent=None, stages=STAGES, proof=None):
    level = "city" if parent else "national" if region == "全国" else "province"
    survey_source(v, sid, entry, agency, region, term, level, "portal", proof=proof)
    ids = []
    for stage in stages:
        prompts = terms(region, stage, term)
        row = v.one(
            "SELECT * FROM survey WHERE region=? AND stage=? AND term=? AND layer=?",
            (region, stage, term, level),
        )
        ident = (
            row["id"]
            if row
            else v.add(
                "survey",
                id=uid(),
                term=term,
                region=region,
                stage=stage,
                layer=level,
                parent=parent,
                query=dump(prompts),
                entry=entry,
                source_id=sid,
            )
        )
        ids.append(ident)
        v.enqueue(
            "survey",
            term,
            ident,
            {"query": " | ".join(prompts), "url": entry},
            source=sid,
            priority=5,
            parent=parent,
        )
    v.enqueue(
        "portal",
        term,
        key(entry),
        {"url": entry, "surveys": ids, "query": " | ".join(terms(region, "中小学", term))},
        source=sid,
        parent=parent,
        priority=2,
    )
    return ids


def plan_regions(v, term):
    for row in jurisdictions():
        add_region(
            v,
            term,
            row["region"],
            row["agency"],
            row["entry"],
            "REG-" + row["code"],
            proof=row["evidence"],
        )
    # 已有正式通知时，续跑无需等七天后的入口复查才展开地市。
    for item in v.all("SELECT * FROM survey WHERE term=? AND layer='province'", (term,)):
        for d in documented_delegates(v, item):
            add_delegate(v, item, d)
    for stage in STAGES:
        v.enqueue(
            "national_catalog",
            term,
            stage,
            {"query": terms("全国", stage, term)[2]},
            source="REG-CN",
            priority=1,
        )
    v.db.commit()


def plan_publishers(v, term):
    for p in {x["name"]: x for x in publishers().values()}.values():
        prior = v.one("SELECT * FROM publisher WHERE name=?", (p["name"],))
        if prior and (prior["url"] or "") != p["entry"]:
            v.event("publisher.entry", p["name"], previous=prior, url=p["entry"], proof=p["evidence"])
            v.sql(
                "UPDATE publisher SET checked=NULL,outcome=NULL,next_check=NULL,source_id=NULL WHERE name=?",
                (p["name"],),
            )
            v.sql(
                """UPDATE job SET state='superseded',next_check=NULL,updated=?
                WHERE kind IN ('publisher','publisher_lookup') AND ref=? AND state!='running'""",
                (now(), p["name"]),
            )
        v.sql(
            """INSERT INTO publisher(name,url,basis) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET url=excluded.url,
            basis=CASE WHEN publisher.basis LIKE 'row:%' THEN publisher.basis ELSE excluded.basis END""",
            (p["name"], p["entry"], p["evidence"]),
        )
    for row in publisher_ledger(v):
        name = row["name"]
        for alias in row["aliases"]:
            v.sql(
                """UPDATE job SET state='superseded',next_check=NULL,updated=?
                   WHERE kind='publisher_lookup' AND ref=? AND state NOT IN ('running','superseded')""",
                (now(), alias),
            )
        sid = "PUB-" + key(name)[:12]
        if row["url"]:
            survey_source(
                v,
                sid,
                row["url"],
                name,
                "全国",
                "unknown",
                "publisher",
                "publisher",
                proof=row["website_basis"] or row["basis"],
            )
            v.sql("UPDATE publisher SET source_id=? WHERE name=?", (sid, name))
            v.sql(
                "UPDATE job SET state='superseded',next_check=NULL WHERE kind='publisher_lookup' AND term=? AND ref=?",
                (term, name),
            )
        else:
            sid = None
        names = [name, *row["aliases"]]
        probes = [
            dict(x)
            for x in v.sql(
                "SELECT DISTINCT stage,subject,system,series,revision_year FROM edition WHERE publisher IN ("
                + ",".join("?" * len(names))
                + ") ORDER BY 1,2,3,4,5",
                names,
            )
        ]
        query = " ".join(
            [
                name,
                term[:4],
                "电子教材 教师用书 教学参考 下载",
                *sorted({str(val) for x in probes for val in x.values() if val}),
            ]
        )
        payload = {"url": row["url"], "query": query, "scope": probes}
        job = v.enqueue(
            "publisher" if sid else "publisher_lookup",
            term,
            name,
            payload,
            source=sid,
            priority=4,
        )
        existing = v.one("SELECT state,payload FROM job WHERE id=?", (job,))
        if existing["state"] == "superseded":
            v.update(
                "job",
                job,
                state="queued",
                next_check=None,
                error=None,
                updated=now(),
                payload=dump(payload),
            )
        elif existing["state"] != "running" and existing["payload"] != dump(payload):
            v.update("job", job, payload=dump(payload), updated=now())
    v.db.commit()


def finish_survey(v, j, status, meta, error):
    if j["kind"] == "publisher":
        result = error or "官网已访问，未检出可存附件"
        if meta.get("snapshot"):
            info = parse(v.scalar("SELECT info FROM snapshot WHERE id=?", (meta["snapshot"],)))
            names = [title for title, url in info.get("nav", []) if BOOKS.search(title)]
            result = "待核栏目 " + "/".join(names[:5]) if names else result
            if meta["links"]:
                result = f"已发现 {meta['links']} 个候选附件"
        v.sql(
            "UPDATE publisher SET checked=?,outcome=?,next_check=? WHERE name=?",
            (now(), result, now(days=7), j["ref"]),
        )
    if j["kind"] == "portal":
        # 同一地市的两个学段可由不同上级任务发现，共用一个入口请求。
        for row in v.all(
            "SELECT id FROM survey WHERE source_id=? AND term=?", (j["source_id"], j["term"])
        ):
            sid = row["id"]
            v.update(
                "survey",
                sid,
                outcome="入口已访问，待核目录" if not error else "站点暂不可用",
                checked=now(),
                evidence=dump({"index": meta, "error": error}),
                next_check=now(days=1 if error else 7),
            )
            v.sql(
                "UPDATE job SET state='queued',next_check=NULL WHERE kind='survey' AND ref=? AND term=?",
                (sid, j["term"]),
            )


def evaluate_region(v, j):
    item = v.one("SELECT * FROM survey WHERE id=?", (j["ref"],))
    parents = v.all(
        "SELECT * FROM discovery_attempt WHERE source_id=? AND term=? AND scope='portal' ORDER BY checked DESC LIMIT 1",
        (item["source_id"], j["term"]),
    )
    if not parents:
        return "blocked", "尚未实际访问入口", {}
    term = j["term"]
    year = term[:4]
    stage = item["stage"]
    aliases = "义务教育|小学|初中|中小学" if stage == "义务教育" else "普通高中|高中|中小学"
    sources = [item["source_id"]] + [
        r["id"]
        for r in v.all(
            "SELECT id FROM source WHERE region=? AND level=? AND term IN (?, 'unknown')",
            (item["region"], item["layer"], term),
        )
    ]
    hits = []
    delegated = []
    for sid in set(sources):
        for s in v.all(
            "SELECT id,title,info,url FROM snapshot WHERE source_id=? AND path LIKE 'snapshots/%' ORDER BY accessed DESC",
            (sid,),
        ):
            info = parse(s["info"])
            for title, url in [
                (s["title"] or "", s["url"]),
                *info.get("nav", []),
                *info.get("external", []),
            ]:
                if (
                    year in title
                    and re.search(aliases, title)
                    and re.search(r"选用|教材|教科书|用书目录|征订|征用", title)
                ):
                    hits.append({"title": title, "url": url, "snapshot": s["id"]})
            statement = info.get("excerpt", "")
            if year in statement and re.search(
                r"由各(?:地|市|设区市).{0,15}(?:发布|公布|选用|确定)", statement
            ):
                delegated.append(s["id"])
    attachments = v.all(
        """SELECT DISTINCT s.id, s.title, c.id catalog_id, c.scope, c.state, c.parsed, so.id source_id
        FROM catalog c JOIN snapshot s ON s.id=c.snapshot_id JOIN source so ON so.id=s.source_id
        WHERE so.region=? AND so.level=? AND c.term=? AND c.kind='catalog' AND c.parsed>0""",
        (item["region"], item["layer"], term),
    )
    verified = []
    for a in attachments:
        policy = policy_for(v, a["source_id"])
        if policy.get("scope_verified") or policy["adapter"] == "sh":
            evidence = v.scalar(
                """SELECT count(*) FROM catalog_row r JOIN catalog c ON c.id=r.catalog_id
              JOIN target_evidence e ON e.row_id=r.id JOIN target t ON t.id=e.target_id JOIN edition ed ON ed.id=t.edition_id
              WHERE c.id=? AND (ed.stage=? OR (?='义务教育' AND ed.stage IN ('小学','初中','义务教育')))""",
                (a["catalog_id"], stage, stage),
            )
            if evidence:
                verified.append(a)
    unavailable = parents[0]["outcome"] not in {"saved", "reused", "done"}
    result = (
        "已确认附件"
        if verified
        else "委托地市发布"
        if delegated
        else "待核候选"
        if attachments or any("目录" in h["title"] for h in hits)
        else "仅有通知"
        if hits
        else "站点暂不可用"
        if unavailable
        else "无公开入口"
    )
    children = documented_delegates(v, item)
    proof = {
        "entry": parents[0]["id"],
        "source": item["source_id"],
        "matches": hits,
        "attachments": verified,
        "delegation": list(dict.fromkeys([*delegated, *(d["snapshot"] for d in children)])),
        "child_scopes": [d["region"] for d in children],
        "note": "只核到已登记公开入口及其相关分页，未证明完整",
    }
    for d in children:
        add_delegate(v, item, d)
    if delegated or children:
        for d in load_delegates(v, item):
            if d["region"] not in proof["child_scopes"]:
                add_delegate(v, item, d)
    v.update(
        "survey", item["id"], outcome=result, checked=now(), evidence=dump(proof), next_check=now(days=7)
    )
    return ("done" if verified else "blocked", None if verified else result, proof)


def add_delegate(v, item, d):
    add_region(
        v,
        item["term"],
        d["region"],
        d["agency"],
        d["entry"],
        "CITY-" + key(d["entry"])[:12],
        parent=item["id"],
        stages=[item["stage"]],
        proof={"basis": d["basis"], "parent_snapshot": d.get("snapshot")},
    )


def documented_delegates(v, item):
    """地域清单只提供待查入口。上级同学期原文实际命中后才纳入任务。"""
    if item["layer"] != "province":
        return []
    term, parent = item["term"], item["region"]
    rows, notices = [], {}
    with (RES / "config/delegations.csv").open(encoding="utf-8-sig") as f:
        for d in csv.DictReader(f):
            if d["parent"] != parent or d["term"] != term or not d["trigger"].strip():
                continue
            sid = d["source_id"]
            if sid not in notices:
                notices[sid] = v.one(
                    """SELECT s.id,s.info FROM snapshot s JOIN source so ON so.id=s.source_id
                       WHERE so.id=? AND so.level='province' AND so.region=? AND so.term=?
                       AND s.url=so.url AND s.path LIKE 'snapshots/%'
                       ORDER BY s.accessed DESC LIMIT 1""",
                    (sid, parent, term),
                )
            notice = notices[sid]
            if not notice:
                continue
            body = re.sub(r"\s+", "", parse(notice["info"]).get("excerpt", ""))
            if term[:4] in body and d["trigger"] in body:
                rows.append(dict(d, snapshot=notice["id"]))
    return rows


def load_delegates(v, item):
    local = v.file("inbox/delegations.csv")
    if not local.exists():
        return []
    with local.open(encoding="utf-8-sig") as f:
        return [
            d
            for d in csv.DictReader(f)
            if d.get("parent") == item["region"]
            and d.get("basis")
            and d.get("entry")
            and d.get("agency")
            and d.get("region")
            and d["region"] != item["region"]
            and (not d.get("term") or d["term"] == item["term"])
            and (not d.get("stage") or d["stage"] == item["stage"])
        ]


def resolve_catalog(v, term, stage):
    expected = terms("全国", stage, term)[2]
    hits = v.all(
        """SELECT c.id,c.scope,c.state,s.title FROM catalog c JOIN snapshot s ON s.id=c.snapshot_id JOIN source so ON so.id=s.source_id WHERE so.level='national' AND c.term=? AND c.kind='catalog' AND (s.title LIKE ? OR c.scope LIKE ?)""",
        (term, "%" + expected + "%", "%" + expected + "%"),
    )
    full = [a for a in hits if a["state"] == "complete"]
    return (
        "done" if full else "blocked",
        None if full else "未取得并核实国家目录原表",
        {"expected": expected, "catalogs": hits},
    )


def check_publisher(v, j):
    name = j["ref"]
    rows = v.all("SELECT id,url,agency FROM source WHERE level='publisher' AND agency=?", (name,))
    result = "未查证官网，需补充出版单位全名或官网证据" if not rows else "发现出版单位同名入口，待核对"
    v.sql(
        "UPDATE publisher SET checked=?,outcome=?,next_check=? WHERE name=?",
        (now(), result, now(days=7), name),
    )
    return "blocked", result, {"matches": rows, "checked": "公开来源登记表、同名出版者、导入清单"}


def schedule_all_gaps(v, term):
    """Revisit unresolved titles after actual additions to the local search index."""
    stamp = v.scalar("""SELECT max(at) FROM change_event WHERE kind IN
         ('candidate.created','source.attached','role.corrected','snapshot.changed','target.created','evidence.added','edition.corrected')""")
    if stamp:
        v.sql(
            """UPDATE job SET state='queued',next_check=NULL WHERE kind IN ('resolve','companion')
           AND state IN ('blocked','failed') AND (updated<? OR next_check<=?)""",
            (stamp, now()),
        )
    schedule_gaps(v, term)
    for historical in v.all(
        """SELECT DISTINCT te.term FROM target_evidence te JOIN catalog_row r ON r.id=te.row_id WHERE te.term<>? AND
        (te.counted=1 OR te.layer='school' OR (te.layer='city' AND json_extract(r.normal,'$.selection')=1))
        ORDER BY te.term DESC""",
        (term,),
    ):
        schedule_gaps(v, historical["term"])
    v.db.commit()


def schedule_gaps(v, term):
    for target in v.sql(
        """SELECT DISTINCT t.id,t.kind,t.total,e.* FROM target t JOIN edition e ON e.id=t.edition_id
       JOIN target_evidence te ON t.id=te.target_id JOIN catalog_row r ON r.id=te.row_id
       WHERE te.term=? AND t.kind NOT IN ('catalog','notice') AND (te.counted=1 OR
       (t.pending IS NULL AND r.state='parsed' AND (te.layer='school'
        OR (te.layer='city' AND json_extract(r.normal,'$.selection')=1))))""",
        (term,),
    ):
        query = " ".join(
            dict.fromkeys(
                str(target[k])
                for k in (
                    "isbn",
                    "publisher",
                    "author",
                    "title",
                    "system",
                    "grade",
                    "subject",
                    "volume",
                    "edition",
                )
                if target[k]
            )
        )
        v.enqueue("resolve", term, target["id"], {"query": query, "kind": target["kind"]}, priority=7)
    v.db.commit()
