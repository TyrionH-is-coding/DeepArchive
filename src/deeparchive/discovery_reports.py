"""冻结基线的实跑报告。关联、读取能力、文件与使用证据分别导出。"""

import csv
import io
import re
from collections import Counter, defaultdict
from urllib.parse import urlsplit

from . import audit, community_reports, finding, ledger, readers
from .catalog import metadata, pubname
from .fetch import allowed
from .sources import product_fields
from .storage import ConfigurationError, atomic, digest, dump, now, parse
from .tariff import applied_row, price_scope, tariff_fields
from .verify import norm

SITES = {
    "PEP-READ": "人教社阅读目录",
    "NAT-01": "国家智慧教育平台",
    "PEP-01": "人教社产品中心",
    "WX-SC": "文轩优教",
}


def cell(value):
    if isinstance(value, (list, dict, tuple, bool)):
        return dump(value)
    if not isinstance(value, str):
        return value
    s = value.replace("\0", "")
    # 保证哈希、来源标识和字段可机器对账，只隔离表格公式开头。
    return "\u200b" + s if s.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) else s


def csv_file(folder, name, rows, fields=()):
    data = io.StringIO(newline="")
    cols = list(dict.fromkeys([*fields, *(k for row in rows for k in row)])) or ["id"]
    writer = csv.DictWriter(data, fieldnames=cols)
    writer.writeheader()
    for row in rows:
        writer.writerow({k: cell(x) for k, x in row.items()})
    atomic(folder / name, data.getvalue().encode("utf-8-sig"))


def events(v, s):
    path = v.file(s["path"])
    if not path.is_file() or digest(path) != s["hash"]:
        raise ConfigurationError("发现快照字节与索引不符")
    return [parse(x) for x in path.read_text("utf-8").splitlines()]


def portal_log(v, term):
    batches = v.all(
        """SELECT b.id,b.source_id,b.mode,b.checked,b.summary,s.hash,s.path FROM discovery_batch b
        JOIN snapshot s ON s.id=b.snapshot_id WHERE b.term=? AND b.mode!='seed' ORDER BY b.checked""",
        (term,),
    )
    for x in v.all("""SELECT source_id,hash,path,accessed AS checked,info AS summary FROM snapshot
            WHERE source_id='PEP-01' AND json_extract(info,'$.mode')='products' ORDER BY accessed"""):
        rows = events(v, x)
        if rows[0].get("term") != term:
            continue
        batches.append(dict(x, id=rows[0]["trace"], mode="products"))
    logs = []
    latest = {}
    for s in batches:
        rows = events(v, s)
        system = s["source_id"]
        visited = {
            (r["url"], r["title"]): r
            for r in rows
            if r["event"] == "reader" and r.get("attempted", True)
        }
        http = None
        for i, r in enumerate(rows, 1):
            if r["event"] == "entry":
                http = r.get("http")
            if r["event"] not in ("page", "products", "reader", "error", "entry", "branch"):
                continue
            cards = r.get("cards", r.get("links", []))
            seen = [
                visited[k] for c in cards if (k := (c.get("url") or r.get("url"), c["title"])) in visited
            ]
            if r["event"] == "reader":
                seen = [r] if r.get("attempted", True) else []
            visible = r.get("downloads") or []
            files = [
                x
                for x in visible
                if not x.get("client") and urlsplit(x.get("url", "")).path.lower().endswith(".pdf")
            ]
            admitted = [
                c
                for c in cards
                if s["mode"] != "focus" or system != "PEP-READ" or r.get("requested") == c.get("stage")
            ]
            why = r.get("reason") or r.get("error")
            if not why:
                if r["event"] == "entry":
                    why = "初次导航状态，渲染后列表另计"
                elif r["event"] == "branch":
                    why = "本分组翻页核对完成"
                elif system == "PEP-01":
                    why = "产品说明页，需查详情页是否明示正文下载"
                elif system == "WX-SC":
                    why = "学校教学用途限制，逐册功能和实际下载另核"
                elif files:
                    why = "需核准下载权限、来源和文件类型"
                elif visible:
                    why = "客户端下载或未见独立 PDF 链接"
                else:
                    why = "仅见书目或在线阅读，未见独立 PDF 下载"
            logs.append(
                dict(
                    trace=s["id"],
                    site=system,
                    mode=s["mode"],
                    event=r["event"],
                    line=i,
                    observed=r["checked"],
                    http_entry=http,
                    stage=r.get("stage") or r.get("requested"),
                    system=r.get("system"),
                    subject=r.get("subject"),
                    selected=r.get("selected"),
                    number=r.get("number"),
                    total=r.get("total"),
                    pages=r.get("pages") if not seen else None,
                    turns=r.get("turns"),
                    entry=r.get("entry"),
                    url=r.get("url"),
                    anchors=r.get("anchors", len(cards)),
                    after_dedup=len(cards),
                    in_group=len(admitted),
                    duplicates=r.get("duplicates"),
                    skipped=r.get("skipped"),
                    titles=[c["title"] for c in cards] or ([r["title"]] if r.get("title") else []),
                    opened=sum(bool(x.get("viewer_available")) for x in seen),
                    clicks=len(seen),
                    reader_title=r.get("reader_title"),
                    page_display=r.get("display"),
                    via=r.get("via"),
                    download_controls=visible,
                    client_controls=sum(bool(x.get("client")) for x in visible),
                    explicit_pdf=len(files),
                    reason=why,
                    trace_sha=s["hash"],
                )
            )
        latest[system, s["mode"]] = dict(
            parse(s["summary"]),
            trace=s["id"],
            observed=s["checked"],
            http=http,
            subjects=len({r.get("subject") for r in rows if r["event"] in ("page", "products")}),
            groups=len({r.get("system") for r in rows if r["event"] == "page"}),
            visible_controls=sum(
                len(r.get("downloads", [])) for r in rows if r["event"] in {"page", "reader"}
            ),
            click_count=len(visited),
            challenges=sum(
                bool(x.get("restricted") or re.search("验证|拒绝访问|登录", x.get("reader_title", "")))
                for x in visited.values()
            ),
        )
    return logs, latest


def authority(v, term):
    rows = v.all(
        """SELECT t.*,s.source_id,s.hash,s.url,s.title AS document,s.path,a.level,a.agency,
               m.fields readback,m.operator readback_by,m.basis readback_basis,m.checked readback_at
                 FROM tariff t JOIN snapshot s ON t.snapshot_id=s.id JOIN source a ON s.source_id=a.id
                 LEFT JOIN tariff_readback m ON m.tariff_id=t.id
                 WHERE t.term=? AND t.active=1 ORDER BY t.region,t.snapshot_id,t.page,t.locator""",
        (term,),
    )
    for r in rows:
        corrected = applied_row(r)
        layout = parse(r["context"])
        r.update(
            **price_scope(corrected),
            effective_state=corrected["state"],
            price_field=layout.get("price_field"),
            detail_lines=len(layout.get("component_rows", [])),
        )
    byid = {r["id"]: r for r in rows}
    links = []
    linkmap = defaultdict(list)
    for link in v.all(
        """SELECT link.*,c.fields,c.source_id AS platform,c.entry_key,c.title,c.publisher
                FROM tariff_link link JOIN reader_card c ON link.card_id=c.id WHERE c.term=?
                ORDER BY c.source_id,link.card_id,link.tariff_id""",
        (term,),
    ):
        price = byid.get(link["tariff_id"])
        if not price:
            continue
        m = tariff_fields(price)
        effective = applied_row(price)
        link["raw_compatible"] = bool(m and readers.compatible(parse(link["fields"]), m))
        link.update(
            price_source=price["url"],
            source_id=price["source_id"],
            agency=price["agency"],
            evidence_level=price["level"],
            period_scope=price["period_scope"],
            price_category=price["price_category"],
            price_field=price["price_field"],
            price_sha=price["hash"],
            region=price["region"],
            sheet=price["sheet"],
            page=price["page"],
            locator=price["locator"],
            serial=effective["serial"],
            title_in_table=effective["title"],
            publisher_in_table=effective["publisher"],
            price_raw=price["price"],
            price_reviewed=parse(link["corrected"]).get("price")
            or parse(price.get("readback")).get("price"),
            readback=price.get("readback"),
            affects_denominator=False,
        )
        links.append(link)
        linkmap[link["card_id"]].append(link)
    for r in rows:
        r.update(role="price_catalog", affects_denominator=False, local_path=str(v.file(r["path"])))
    survey = []
    details = []
    for r in v.all("SELECT * FROM tariff_survey WHERE term=? ORDER BY region", (term,)):
        e = parse(r.pop("evidence"))
        src = e.get("sources", [])
        docs = {s["snap"]: s for s in src if s["rows"]}
        gov = {k for k, s in docs.items() if s["level"] != "publisher"}
        survey.append(
            dict(
                r,
                documents=len(docs),
                gov_documents=len(gov),
                publisher_documents=len(docs) - len(gov),
                price_rows=sum(s["rows"] for s in docs.values()),
                queries=len(e.get("web", [])),
                web=e.get("web"),
                agencies=audit.unique(s["agency"] for s in src),
                adoption_proved=False,
            )
        )
        details.extend(dict(x, term=term, area=r["region"]) for x in src)
    proofs = v.all(
        """SELECT a.*,s.url,s.hash,s.source_id,s.title FROM usage_proof a
               JOIN snapshot s ON s.id=a.snapshot_id WHERE a.term=? ORDER BY a.region,a.subject""",
        (term,),
    )
    return rows, links, linkmap, survey, details, proofs


def press_inventory(v, term):
    """通告原表逐行对照。站点同名或同域并不说明已核实所指页面。"""
    by_url = defaultdict(list)
    by_host = defaultdict(list)
    for r in v.all("SELECT id,url,checked,status,next_check,error FROM source ORDER BY id"):
        by_url[r["url"].rstrip("/")].append(r["id"])
        by_host[urlsplit(r["url"]).hostname].append(r["id"])
    linked = {}
    for r in v.all(
        """SELECT c.id candidate_id,c.url,c.source_id,c.kind,c.role,c.access,c.state,c.checked,
        coalesce(j.error,c.error) error,coalesce(j.next_check,c.next_check) next_check,
        j.id job_id,j.state job_state,j.attempts,json_extract(c.detail,'$.historical_title') historical_title,
        json_extract(c.detail,'$.history_evidence') history_evidence,
        (SELECT group_concat(a.hash) FROM acquisition a WHERE a.candidate_id=c.id AND a.role!='excluded') hashes
        FROM candidate c JOIN source s ON c.source_id=s.id LEFT JOIN job j ON j.ref=c.id AND j.kind='download' AND j.term=c.term
        WHERE s.adapter='press_links' AND c.term=?""",
        (term,),
    ):
        linked[r["source_id"], r.pop("url")] = r
    for s in v.all(
        """SELECT n.id snapshot_id,n.source_id,n.url notice,n.accessed,n.info FROM snapshot n JOIN source s ON s.id=n.source_id
        WHERE s.adapter='press_links' AND n.id=(SELECT k.id FROM snapshot k WHERE k.source_id=n.source_id
        AND json_type(k.info,'$.press_rows')='array' ORDER BY k.accessed DESC LIMIT 1)"""
    ):
        for row in parse(s.pop("info")).get("press_rows", []):
            addr = row.get("url", "")
            ref = linked.get((s["source_id"], addr), {})
            yield {
                **s,
                **row,
                **ref,
                "exact_sources": by_url.get(addr.rstrip("/"), []),
                "same_host": by_host.get(urlsplit(addr).hostname, []) if addr else [],
                "action": "按任务状态复核原件和版次"
                if ref.get("job_id")
                else "保留用途限制"
                if ref
                else "回看通告原表，另核当前公开入口",
            }


def public_inventories(v, term):
    products = []
    for r in v.all("""SELECT c.id,c.title,c.url,c.page,c.kind,c.detail,c.access,c.snapshot_id,s.accessed
                   FROM candidate c LEFT JOIN snapshot s ON s.id=c.snapshot_id
                   WHERE c.source_id='PEP-01' AND c.role='entry' ORDER BY c.title"""):
        info = parse(r.pop("detail"))
        info = product_fields(info.get("details") or "") | info
        products.append(
            dict(
                r,
                **{
                    k: info.get(k)
                    for k in (
                        "stage",
                        "subject",
                        "number",
                        "book_title",
                        "isbn",
                        "book_publisher",
                        "book_edition",
                        "book_series",
                    )
                },
                download_links=len(info.get("links") or []),
                verified_edition=False,
            )
        )
    jobs = v.all(
        """SELECT a.id AS job_id,a.source_id,a.kind,a.state,a.attempts,a.updated,a.next_check,a.error,
                 json_extract(a.payload,'$.url') url,b.title,b.role,b.kind AS material,b.access,b.id candidate_id
                 FROM job a LEFT JOIN candidate b ON b.id=a.ref
                 WHERE a.term=? AND a.kind IN ('page','media','download','publisher','portal') ORDER BY a.updated""",
        (term,),
    )
    return products, jobs


def compare_products(card, standard, products):
    """把同科同册的出版记录列为查找线索，判别旧版、必修与选修等冲突。"""
    fields = parse(card["fields"])
    possible = {}
    for row in products:
        if row["kind"] != "student" or not row["isbn"]:
            continue
        title = row["book_title"] or row["title"]
        book = metadata(
            dict(title=title, publisher=row["book_publisher"] or "人民教育出版社", isbn=row["isbn"])
        )
        if not finding.matches_volume(fields, book) or book["publisher"] != card["publisher"]:
            continue
        edition = row["book_edition"]
        if not readers.compatible(fields, book):
            issue = "课程类别、册次或适用范围冲突"
        elif standard and edition and edition[:4] < str(standard)[:4]:
            issue = "出版日期早于国家平台所列课标"
        else:
            issue = "未证实产品书号与阅读入口属同一版本"
        result = dict(
            title=title,
            product_id=row["id"],
            url=row["url"],
            isbn=row["isbn"],
            edition=edition,
            series=row.get("book_series"),
            reason=issue,
        )
        old = possible.get(row["isbn"])
        if not old or (bool(edition), bool(result["series"])) > (
            bool(old["edition"]),
            bool(old["series"]),
        ):
            possible[row["isbn"]] = result
    return list(possible.values())


def cards(v, term, records, linkmap, current, proofs):
    linked = defaultdict(list)
    for x in v.sql(
        """SELECT a.* FROM reader_target a JOIN reader_card c ON a.card_id=c.id WHERE c.term=?""",
        (term,),
    ):
        linked[x["card_id"]].append(x["target_id"])
    observations = defaultdict(list)
    for x in v.sql(
        """SELECT e.card_id,e.observed,b.checked,b.mode,b.id,e.line,e.position
            FROM reader_evidence e JOIN discovery_batch b ON e.batch_id=b.id
            WHERE b.term=? ORDER BY b.checked DESC""",
        (term,),
    ):
        observations[x["card_id"]].append(dict(x, observed=parse(x["observed"])))
    for c in v.all(
        "SELECT * FROM reader_card WHERE term=? ORDER BY source_id,stage,subject,publisher,title",
        (term,),
    ):
        cid = c["id"]
        assoc = linked[cid]
        obs = observations[cid]
        online = next((x for x in obs if x["mode"] != "seed"), {})
        page = online.get("observed", {})
        observed = page.get("card", {})
        r = records.get(cid, {})
        ev = r.get("ev", {})
        prices = linkmap[cid]
        refs = []
        # 只在学段与学科相同时列版别证据。同名而出版者不同的反例也保留。
        for x in proofs:
            if x["subject"] != c["subject"] or norm(x["stage"]).replace("普通", "") != norm(
                c["stage"]
            ).replace("普通", ""):
                continue
            if x["layer"] == "city_subject":
                refs.append(
                    dict(
                        source=x["source_id"],
                        area=x["region"],
                        publisher=x["publisher"],
                        same_publisher=pubname(x["publisher"]) == c["publisher"],
                        level=x["layer"],
                        id=x["id"],
                    )
                )
        origin = (
            "清单与实测"
            if online and any(y["mode"] == "seed" for y in obs)
            else "新发现"
            if online
            else "仅种子可见"
        )
        yield dict(
            card_id=cid,
            source_id=c["source_id"],
            platform_id=c["platform_id"],
            title=c["title"],
            publisher=c["publisher"],
            stage=c["stage"],
            subject=c["subject"],
            system=c["system"],
            volume=c["volume"],
            observed_title=observed.get("title"),
            origin=origin,
            reader_url=c["reader_url"],
            source_ref=observed.get("source_ref") or c["source_ref"],
            selected=observed.get("filters"),
            page=page.get("page"),
            seen=page.get("checked"),
            trace=online.get("id"),
            line=online.get("line"),
            position=online.get("position"),
            fields=c["fields"],
            candidate_id=c["candidate_id"],
            viewer_available=c["viewer_available"],
            pdf_available=c["pdf_available"],
            download_control=observed.get("download"),
            displayed_size=observed.get("size"),
            pdf_candidate=c["pdf_candidate"],
            affects_denominator=False,
            confirmed_scope=[tid for tid in assoc if tid in current],
            other_catalogs=[tid for tid in assoc if tid not in current],
            price_refs=[link["tariff_id"] for link in prices],
            price_verified=sum(link["verdict"] == "verified_row" for link in prices),
            city_publisher_evidence=refs,
            record=r.get("id"),
            index_id=r.get("scope"),
            checked=r.get("checked"),
            result=r.get("result", "unsearched"),
            reason=r.get("reason", "尚未查找"),
            action=ev.get("action"),
            hits=ev.get("hits", []),
            excluded=ev.get("excluded", {}),
            examples=ev.get("sample", []),
            next_check=r.get("next_check"),
        )


def school_records(v, term, review):
    """一行对应一个已授权的按钮。包内单元、同哈希的多个来源分别对账。"""
    from .sections import reading_order

    by_hash = {r["sha256"]: r for r in review}
    parts = defaultdict(list)
    for x in v.sql("""SELECT ac.parent,ac.hash,c.title,ac.part,ac.total,ac.member,ac.candidate_id
        FROM acquisition ac JOIN candidate c ON c.id=ac.candidate_id
        WHERE c.access='school_only' AND ac.role='chapter' ORDER BY ac.part"""):
        doc = by_hash.get(x["hash"], {})
        parts[x["parent"]].append(
            dict(x, readable=doc.get("readable"), pages=doc.get("pages"), path=doc.get("path"))
        )
    for r in v.all(
        """SELECT c.id candidate_id,c.page source_ref,c.title source_title,c.state,c.error,
          c.detail,j.id job_id,j.attempts,j.updated checked,j.next_check,j.state job_state,ac.hash,ac.original,
          a.format,a.path,a.bytes,a.technical,a.blocking,a.pages,a.acquired
          FROM candidate c
          JOIN job j ON j.ref=c.id AND j.kind='download' AND j.term=c.term
          LEFT JOIN acquisition ac ON ac.id=(SELECT id FROM acquisition WHERE candidate_id=c.id AND (role!='excluded'
                 OR hash=json_extract(c.detail,'$.mismatch.hash'))
                 ORDER BY acquired DESC LIMIT 1)
          LEFT JOIN asset a ON a.hash=ac.hash
          WHERE c.term=? AND c.access='school_only' AND json_extract(c.detail,'$.via')='visible_download'
          ORDER BY j.priority,c.discovered""",
        (term,),
    ):
        d = parse(r.pop("detail"))
        h = r["hash"]
        wrong = bool(h and d.get("mismatch", {}).get("hash") == h)
        doc = by_hash.get(h, {})
        units = reading_order(parts[h])
        broken = sum(not u["readable"] for u in units)
        bundle = r["format"] in {"zip", "rar"}
        ok = bool(r["original"] and r["technical"] == "passed" and doc.get("readable"))
        if wrong:
            status = "交付错册"
            r["error"] = d["mismatch"]["reason"]
        elif bundle:
            status = (
                "分章资料包"
                if units and not broken and len(units) == units[0]["total"]
                else "分章待复核"
            )
        elif ok and doc.get("role") == "excerpt":
            status = "节选 PDF"
        elif ok:
            status = "独立 PDF" if doc.get("whole") else "待复核 PDF"
        else:
            status = "未获有效原件" if r["error"] else "待检查"
        if r["path"]:
            r["path"] = str(v.file(r["path"]))
        yield dict(
            **r,
            card_id=d["card_id"],
            stage=d["stage"],
            subject=d["subject"],
            publisher=d["book_publisher"],
            title=doc.get("printed_title") or r["source_title"],
            size=d["size"],
            page=d["page_number"],
            use_scope=d["use_scope"],
            rights=d["rights"],
            reader_url=d.get("reader"),
            receipt=d["receipt"],
            result=status,
            sha256=h if not bundle else None,
            bundle_sha256=h if bundle else None,
            chapter_count=len(units),
            units=units,
            readable=ok,
            whole=not wrong and bool(doc.get("whole")),
            **{
                k: doc.get(k)
                for k in (
                    "cover",
                    "copyright",
                    "isbn",
                    "edition",
                    "standard",
                    "printing",
                    "series_label",
                    "reviewed",
                    "conflict",
                    "regional_basis",
                    "action",
                    "classification",
                    "conclusion",
                )
            },
        )


def physical_matches(card, schools):
    """仅纳入已回看封面、版权页的同书名文件，保留版次冲突，禁止反填当季。"""
    fields = parse(card["fields"])
    for x in schools:
        if (
            not x["reviewed"]
            or not x["whole"]
            or not x["readable"]
            or not x["cover"]
            or x["publisher"] != card["publisher"]
            or x["stage"] != card["stage"]
            or x["subject"] != card["subject"]
        ):
            continue
        if readers.title_key(x["title"]) != readers.title_key(fields["title"]):
            continue
        yield {
            k: x[k]
            for k in (
                "title",
                "source_title",
                "sha256",
                "path",
                "isbn",
                "edition",
                "printing",
                "pages",
                "standard",
                "conclusion",
                "conflict",
                "use_scope",
                "rights",
                "source_ref",
                "whole",
                "card_id",
            )
        }


def collect(v, lib, base):
    from . import price_pages
    from .discovery import revisit_plan
    from .portal import FOCUS

    term = base["term"]
    inspections = audit.audits(v)
    cohort, current = ledger.cohort(lib, base)
    rec = audit.reconciliation(v, base, lib, inspections)
    review = list(ledger.reviews(v, base, lib, current, rec, inspections))
    original = [x for x in review if x["new_whole"]]
    sample = list(ledger.original_candidates(base, lib, review))
    tasks = ledger.task_stats(rec, base, inspections)
    repair = list(ledger.repair_rows(rec, inspections))
    searched = finding.latest(v, term, "target")
    indices = finding.latest(v, term, "index")
    books = finding.latest(v, term, "reader")
    diff = list(readers.diff(v, term))
    community = list(community_reports.records(v, review))
    linked_files = community_reports.crosswalk(diff, community)
    items = list(ledger.items(lib, base, current, searched))
    gaps = [x for x in items if not x["verified_pdf"]]
    pages, batches = portal_log(v, term)
    tariffs, links, lookup, survey, details, proofs = authority(v, term)
    documents = list(cards(v, term, books, lookup, current, proofs))
    products, jobs = public_inventories(v, term)
    schools = list(school_records(v, term, review))
    focus_files = [
        x for x in schools if x["publisher"] == "人民教育出版社" and (x["stage"], x["subject"]) in FOCUS
    ]
    by_card = {x["card_id"]: x for x in schools}
    lookup_diff = {r["platform_id"]: r for r in diff}
    for c in documents:
        if evidence := by_card.get(c["card_id"]):
            c.update(
                {
                    k: evidence[k]
                    for k in (
                        "use_scope",
                        "rights",
                        "path",
                        "sha256",
                        "bundle_sha256",
                        "chapter_count",
                        "readable",
                    )
                }
            )
            c["printed_title"] = evidence["title"]
            c["delivered_hash"] = evidence["sha256"] if evidence["readable"] else None
            c["delivery"] = evidence["result"]
        if c["source_id"] == "PEP-READ" and c["platform_id"] in lookup_diff:
            d = lookup_diff[c["platform_id"]]
            d["other_prices"] = [
                dict(
                    region=m["region"],
                    source=m["source_id"],
                    title=m["title_in_table"],
                    publisher=m["publisher_in_table"],
                    locator=m["locator"],
                    serial=m["serial"],
                    price=m["price_reviewed"] or m["price_raw"],
                    verdict=m["verdict"],
                    url=m["price_source"],
                    sha256=m["price_sha"],
                )
                for m in lookup[c["card_id"]]
                if m["price_source"] != d["price_source"]
            ]
            d.update(
                card_id=c["card_id"],
                current_targets=c["confirmed_scope"],
                other_catalogs=c["other_catalogs"],
                automatic_price_match=any(
                    m["raw_compatible"]
                    and m["price_source"] == d["price_source"]
                    and m["serial"] == d["price_row"]
                    and str(m["page"]) == str(d["price_page"])
                    for m in lookup[c["card_id"]]
                ),
                city_subject=c["city_publisher_evidence"],
                search_result=c["result"],
                search_record=c["record"],
                file_leads=c["hits"],
                same_title_files=list(physical_matches(c, focus_files)),
                similar_products=compare_products(c, d["smartedu_standard"], products),
                excluded=c["excluded"],
                action=c["action"],
                next_check=c["next_check"],
            )
    attempts = v.all(
        """SELECT source_id,checked,scope,url,reason,outcome,next_check,evidence FROM discovery_attempt
        WHERE source_id IN ('NAT-01','PEP-READ') AND term=? ORDER BY checked""",
        (term,),
    )
    notes = v.all(
        """SELECT ref,checked,scope,result,reason,evidence,next_check FROM search_record
               WHERE subject_type='inspection' AND term=? ORDER BY checked""",
        (term,),
    )
    government = [
        dict(
            **parse(r["query"]),
            **{k: r[k] for k in ("checked", "result", "reason", "next_check", "evidence")},
        )
        for r in finding.latest(v, term, "price_page").values()
    ]
    for r in repair:
        r["inspection"] = [n for n in notes if n["ref"] in (r["candidate_id"], r["source_id"])]
    checks = []
    for r in indices.values():
        for s in r["ev"]["sources"]:
            checks.append(dict(index_id=r["id"], indexed=r["checked"], **s))
    tables = {
        "pep-discovery-diff": diff,
        "focus-cohort": list(ledger.focus_cohort(base, diff)),
        "asset-reconciliation": rec,
        "edition-review": review,
        "edition-six": sample,
        "pdf-recheck": repair,
        "new-originals": original,
        "school-files": schools,
        "school-focus": focus_files,
        "community-files": community,
        "community-focus": linked_files,
        "cohort": items,
        "pdf-gaps": gaps,
        "portal-pages": pages,
        "portal-recheck": list(revisit_plan(v, term)),
        "portal-books": documents,
        "pep-products": products,
        "file-leads": [
            dict(origin=label, ref=d[key], sought=d["title"], record=d["record"], **hit)
            for label, rows, key in (("target", items, "target_id"), ("reader", documents, "card_id"))
            for d in rows
            for hit in d["hits"]
        ],
        "portal-http": attempts,
        "source-inspections": notes,
        "publication-checks": jobs,
        "press-leads": list(press_inventory(v, term)),
        "search-sources": checks,
        "tariff-records": tariffs,
        "tariff-browser": government,
        "tariff-pagination": list(price_pages.rows(v, term)),
        "tariff-matches": links,
        "tariff-survey": survey,
        "tariff-sources": details,
        "usage-proof": proofs,
    }
    return dict(
        cohort=cohort,
        tasks=tasks,
        tables=tables,
        batches=batches,
        search=indices.get("all", {}).get("ev", {}),
        checked=now(),
        old_decisions=len(base["decisions"]),
        preserved=len(set(base["decisions"]) & {r[0] for r in v.sql("SELECT id FROM decision")}),
    )


def stat(data):
    t = data["tables"]
    pages = t["portal-pages"]
    dif = t["pep-discovery-diff"]
    review = t["edition-review"]
    originals = t["new-originals"]
    fixed = [r for r in t["cohort"] if r["fixed_student"]]
    price = t["tariff-records"]
    tasks = data["tasks"]

    def series(c):
        return "、".join(f"{s} {n}" for s, n in sorted(c.items())) or "无"

    def grouped(kind):
        return dict(Counter(v["result"] for v in t[kind]))

    results = []
    for (site, mode), b in sorted(data["batches"].items()):
        events = [x for x in pages if x["trace"] == b["trace"]]
        paths = [r for r in events if r["event"] in ("page", "products")]
        results.append(
            dict(
                site=site,
                label=SITES.get(site, site),
                mode={
                    "all": "全范围",
                    "focus": "五组测试",
                    "probe": "点击抽查",
                    "products": "产品说明",
                }.get(mode, mode),
                trace=b["trace"],
                http=b["http"],
                pages=len(paths),
                subjects=b["subjects"],
                turns=b.get("turns", 0),
                anchors=sum(r["anchors"] for r in paths),
                visible=sum(r["after_dedup"] for r in paths),
                distinct=b.get("distinct", b.get("admitted", 0)),
                clicks=b["click_count"],
                opened=b.get("opened", 0),
                challenges=b["challenges"],
                controls=b["visible_controls"],
                warnings=sum(
                    r["event"] == "error"
                    or (
                        r["event"] == "page"
                        and r["reason"] in ("未见书目", "整页内容重复", "书目未加载或筛选无结果")
                    )
                    for r in events
                ),
                explicit=sum(
                    r["explicit_pdf"] for r in events if r["event"] in {"reader", "page", "products"}
                ),
            )
        )
    return dict(
        checked=data["checked"],
        community=community_reports.counts(t["community-files"], t["community-focus"]),
        cohort=data["cohort"],
        tasks=tasks,
        seeds=sum(r["seed"] for r in dif),
        changes=dict(Counter(r["result"] for r in dif)),
        independent=sum(r["auto"] and r["seed"] for r in dif),
        smart=sum(bool(r["smartedu_title"]) for r in dif),
        school_sources=dict(
            Counter(
                src
                for r in dif
                for src in {h["source"] for h in r["file_leads"] if h["channel"] == "education"}
            )
        ),
        product_conflicts=dict(Counter(h["reason"] for r in dif for h in r["similar_products"])),
        similar_products=sum(bool(r["similar_products"]) for r in dif),
        price_verified=sum(r["price_check"] == "verified_row" for r in dif),
        raw_matched=sum(r.get("automatic_price_match", False) for r in dif),
        verified_reader=sum(r["viewer_available"] is True for r in dif),
        pdf=sum(bool(r["pdf_available"]) for r in dif),
        clicked=sum(r["reader_clicked"] for r in dif),
        readers=len(t["portal-books"]),
        reader_search=grouped("portal-books"),
        linked=sum(bool(r["reader_ids"]) for r in fixed),
        unsearched=sum(r["result"] == "unsearched" for r in t["pdf-gaps"]),
        checked_targets=sum(bool(r["record"]) for r in t["cohort"] if r["current"]),
        excluded=sum(not r["active"] for r in review),
        audit_pass=sum(bool(r["readable"]) for r in review),
        student_review=sum(r["baseline"] == "student" for r in review),
        old_other=dict(Counter(r["role"] for r in review if r["baseline"] == "other")),
        roles=series(
            Counter(
                r["classification"] for r in review if r["baseline"] == "other" and r["role"] == "full"
            )
        ),
        prior_recheck=dict(Counter(r["state"] for r in t["pdf-recheck"])),
        search=grouped("pdf-gaps"),
        original_count=len(originals),
        school_results=grouped("school-files"),
        school_whole=len({d["sha256"] for d in t["school-files"] if d["whole"]}),
        school_chapters=len({u["hash"] for d in t["school-files"] for u in d["units"] if u["readable"]}),
        school_focus=len(t["school-focus"]),
        school_same=sum(bool(x.get("same_title_files")) for x in dif),
        new_pdf=sum(r["baseline"] == "新增" and r["active"] and bool(r["readable"]) for r in review),
        new_price=sum(
            r["role"] == "price_catalog"
            and r["baseline"] == "新增"
            and r["active"]
            and bool(r["readable"])
            for r in review
        ),
        price_rows=len(price),
        price_categories=dict(Counter(r["price_category"] for r in price)),
        not_comparable=sum(not r["comparable"] for r in price),
        price_issues=sum(r["effective_state"].startswith("待") for r in price),
        price_readbacks=sum(bool(r.get("readback")) for r in price),
        price_components=sum(r["detail_lines"] for r in price),
        price_documents=len({r["snapshot_id"] for r in price}),
        price_photos=len({r["snapshot_id"] for r in price if r["path"].endswith((".jpg", ".png"))}),
        unassigned_prices=sum(r["region"] in ("待核", "全国") for r in price),
        automatic_price=sum(r["raw_compatible"] for r in t["tariff-matches"]),
        price_areas=sum(bool(r["documents"]) for r in t["tariff-survey"]),
        gov_areas=sum(bool(r["gov_documents"]) for r in t["tariff-survey"]),
        pending_areas=[r["region"] for r in t["tariff-survey"] if not r["documents"]],
        proofs=dict(Counter(r["layer"] for r in t["usage-proof"])),
        product_ids=len({r["isbn"] for r in t["pep-products"] if r["isbn"]}),
        other_prices=dict(
            Counter(key for r in dif for key in {i["region"] for i in r.get("other_prices", [])})
        ),
        government=grouped("tariff-browser"),
        directories=len({x["snapshot"] for x in t["tariff-pagination"]}),
        directory_pages=sum(bool(x["page"]) for x in t["tariff-pagination"]),
        directory_hits=len({url for x in t["tariff-pagination"] for _, url in x["notices"]}),
        portal=results,
        search_index=data["search"].get("counts", {}),
        decisions=data["old_decisions"],
        preserved=data["preserved"],
    )


def md(text):
    return (
        re.sub(r"[\r\n]+", " ", str(text or "—"))
        .replace("|", r"\|")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def note(data, stats, base, s):
    t = data["tables"]
    a = stats["cohort"]
    x, y = a["before"], a["after"]
    c = a["current"]
    z = stats["tasks"]
    fixed = [r for r in t["cohort"] if r["fixed_student"]]
    pdf = sum(x["role"] == "full" and x["kind"] == "student" for x in t["new-originals"])
    totals = s["library"]
    msg = [
        f"# DeepArchive 资源发现与原件核对　{base['term']}",
        "",
        "| 范围 | 应收项 | 有原始 PDF 候选（含已核） | 当季版本已核 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for title, r in [
        ("冻结学生书 · 修复前", x),
        ("原 ID · 修复后", y),
        ("动态学生书", a["student"]),
        ("动态全部类型", c),
    ]:
        msg.append(f"| {title} | {r['denominator']} | {r['original_pdf']} | {r['verified_pdf']} |")
    msg.extend(
        [
            "",
            f"**新增不重复整册原件 {len(t['new-originals'])} 份**（学生书 {pdf}，教参 {len(t['new-originals']) - pdf}）。"
            f"本轮新增可读 PDF 共 {stats['new_pdf']} 份，其中核价表 {stats['new_price']} 份。整册按原始文件角色、分卷、可读性与阻断状态统计，具体版次和适用范围另核。",
            "",
            f"**分母变动**　学生书增 {a['added_student']}、退出 {a['retired_student']}。全部类型增 {a['added']}、退出 {a['retired']}。"
            f"冻结集重定向 {a['redirected']} 项，未能回查 {a['unresolved']} 项。全国分母仍以证据完整度为准，目前{s['coverage']['confidence']}。",
            "",
            f"**五组人教版**　清单 {stats['seeds']}，独立发现重合 {stats['independent']}，国家平台同题同社 {stats['smart']}。"
            f"核价原文自动对应 {stats['raw_matched']}，回看原表后确认 {stats['price_verified']}。点击阅读器 {stats['clicked']}，本机见封面和页码 {stats['verified_reader']}。"
            f"从出版社上述入口直接取得的独立 PDF {stats['pdf']}。可用性空值表示未知。",
            "",
            *community_reports.summary(stats["community"]),
            "[打开离线核对页](discovery.html)　[同一批目标逐项比较](cohort.csv)　[本轮原件](new-originals.csv)　[缺口](pdf-gaps.csv)",
            "",
            "## 为什么找到入口后覆盖数仍可能不变",
            "",
            "固定学生书的有效计入地区为 "
            + ("、".join(f"{key} {n} 项" for key, n in sorted(a["fixed_regions"].items())) or "暂缺")
            + "。同一目标可以有多个地区依据。",
            "原范围含普通国家课程 "
            + str(a["fixed_scope"].get("national_course", 0))
            + " 项、特殊教育 "
            + str(a["fixed_scope"].get("special", 0))
            + " 项、体育运动学校 "
            + str(a["fixed_scope"].get("sports_school", 0))
            + " 项、地方课程 "
            + str(a["fixed_scope"].get("local_course", 0))
            + " 项。同科目的不同出版社、学制与特殊版本不能相互替代。",
            "",
            "| 学段与学科 | 清单 | 固定普通国家课程中的出版单位及项数 | 其他范围同社项 | 关联固定应收的卡片 | 关联当前应收的卡片 | 关联其他书目的卡片 |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for g in t["focus-cohort"]:
        names = "、".join(f"{k} {n}" for k, n in sorted(g["regular_publishers"].items())) or "未列"
        msg.append(
            f"| {md(g['stage'])} · {md(g['subject'])} | {g['books']} | {md(names)} | {g['non_regular_same_publisher']} | {g['fixed_linked_cards']} | {g['current_linked_cards']} | {g['other_leads']} |"
        )
    msg.extend(
        [
            "",
            "[逐组范围和目标 ID](focus-cohort.csv)　独立发现使用空的书目索引。导入清单只提供比对线索，新增应收须有独立证据。",
            "",
            "## 逐册目录和独立下载",
            "",
            "| 来源 | 范围 | 导航 HTTP | 学科标签数 | 页或筛选结果 | 翻页 | 原始锚点或卡片 | 页内去重后 | 入选去重 | 点击 / 打开 | 下载控件 | 直接 PDF 链接 | 警告 |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for p in stats["portal"]:
        msg.append(
            f"| {p['label']} | {p['mode']} | {p['http']} | {p['subjects']} | {p['pages']} | {p['turns']} | {p['anchors']} | {p['visible']} | {p['distinct']} | {p['clicks']} / {p['opened']} | {p['controls']} | {p['explicit']} | {p['warnings']} |"
        )
    msg += [
        "",
        "人教社从官网“教材电子版”进入，以学制、科目、页码和可见内容验证翻页。封面和在线阅读同址合并，学段在全分组读完后筛选。点击抽查是另一个批次，不加到全量。",
    ]
    focus = data["batches"].get(("PEP-READ", "focus"), {})
    for p in t["portal-pages"]:
        if (
            p["trace"] == focus.get("trace")
            and p["stage"] == "初中"
            and p["subject"] == "数学"
            and p["event"] == "page"
        ):
            msg.append(
                f"- 初中数学第 {p['number']} 页显示 {p['after_dedup']} 册，其中初中 {p['in_group']} 册，分组总数 {p['total']}。"
            )
    diff = t["pep-discovery-diff"]
    visited = [i for i in diff if i["reader_clicked"]]
    if visited:
        msg += ["", "| 目录点击 | 本次结果 | 入口清单中的观察 |", "| --- | --- | --- |"]
        for i in visited:
            live = f"1 / {i['displayed_pages']}" if i["viewer_available"] else md(i["reader_result"])
            msg.append(
                f"| {md(i['title'])} | {live} | {md(i['seed_observation'])} · {md(i['seed_pages'])} |"
            )
    for r in t["portal-http"]:
        ev = parse(r["evidence"])
        msg.append(
            f"\n- {md(r['source_id'])} 静态入口 HTTP {ev.get('http', '—')}，{md(r['outcome'])}，{md(r['reason'])}。见 {r['checked']}。"
        )
    for r in t["source-inspections"]:
        if r["ref"] in SITES:
            msg.append(
                f"- {SITES[r['ref']]}单独检查　{md(r['scope'])}。{md(r['reason'])} 记录于 {r['checked']}。"
            )
    for key, label in SITES.items():
        j = [r for r in t["publication-checks"] if r["source_id"] == key]
        if not j and not any(r["site"] == key for r in stats["portal"]):
            continue
        msg.append(
            f"- {label}的普通文件下载任务 {sum(r['kind'] == 'download' for r in j)} 条，网页任务 {sum(r['kind'] == 'page' for r in j)} 条。"
        )
    if t["press-leads"]:
        rows = t["press-leads"]
        links = [x for x in rows if x["result"] == "已登记附件"]
        msg += [
            "",
            f"[历史下载通告](press-leads.csv)登记 {len(rows)} 行，含五四学制 {sum(r.get('system') == '五四' for r in rows)} 行。"
            + f"直接附件 {len(links)} 条，其中网址栏明文 {sum(r['link_type'] == '网址栏明文' for r in links)} 条。"
            + f"进入下载队列 {sum(bool(r.get('job_id')) for r in links)} 条，有本地文件的入口 {sum(bool(r.get('hashes')) for r in links)} 条。"
            + "只在原表可查的网盘、含参数地址及尚未核实的入口另记。历史通告不能证明当季版次。",
        ]
    if t["school-files"]:
        title_matches = [(x, file) for x in diff for file in x.get("same_title_files", [])]
        msg += [
            "",
            "### 校内教学资料",
            "",
            f"文轩优教授权用途下检查 {len(t['school-files'])} 个可见按钮。"
            + "、".join(f"{k} {val}" for k, val in stats["school_results"].items())
            + f"。其中入库不重复整册 {stats['school_whole']} 份，另有独立分章 PDF {stats['school_chapters']} 份。压缩包及分章均不计入整册。",
            "",
            f"**{t['school-files'][0]['use_scope']}**。见[网站声明第四条]({t['school-files'][0]['rights']})、[逐次交付和分章](school-files.csv)及[五组人教版原件](school-focus.csv)。",
            "",
            f"五组内的文轩人教版书目 {stats['school_focus']} 条。核读后与人教社入口同社同题 {stats['school_same']} 种。下列跨站原件不反填人教社网页的 PDF 状态。",
        ]
        if title_matches:
            msg += ["", "| 人教社目录 | 校内文件书号 | 页数 | 核读结论 |", "| --- | --- | ---: | --- |"]
            for entry, book in title_matches:
                msg.append(
                    f"| {md(entry['title'])} | {md(book['isbn'])} | {book['pages']} | {md(book['conclusion'])} |"
                )
    if stats["school_sources"]:
        by_school = "、".join(f"{k} {n} 册" for k, n in sorted(stats["school_sources"].items()))
        msg += [
            "",
            f"教育机构的同社同册附件线索涉及{by_school}，跨站可重复。验证码或同主机拒绝访问后跳过的附件单独注明。来源标签不能证明文件身份。见[逐项文件线索](file-leads.csv)。",
        ]
    if stats["similar_products"]:
        conflicts = "、".join(f"{reason} {n} 条" for reason, n in stats["product_conflicts"].items())
        msg += [
            "",
            f"五组中 {stats['similar_products']} 册找到学科和年级或模块序号相近的产品记录。{conflicts}。实际书号和版本没有回填到阅读卡片。",
        ]
    msg.extend(
        [
            "",
            "国家平台的首次导航状态、可见筛选、单册打开和下载分别记录。可见题名没有独立链接时保存选择条件。人教社在线阅读入口只进入书目检索。程序没有把阅读网址改成 PDF，也未将客户端和阅读器页码当作文件证据。",
            "",
            f"产品中心取得 {stats['product_ids']} 个不同的校验有效 ISBN，时间、版本和课程类别需逐项比对。学校教学限定来源的下载功能只按实际按钮计，未取得符合条件的文件时不计作原件。各平台按自身入口去重，跨站书目可能同册。",
            "",
            "[五组差异](pep-discovery-diff.csv)　[全部卡片](portal-books.csv)　[逐页结果](portal-pages.csv)　[初始响应](portal-http.csv)　[产品资料](pep-products.csv)　[其他检查](source-inspections.csv)　[目录下次复查](portal-recheck.csv)",
            "",
            "## 当季候选为何尚未核定",
            "",
            "| 册别与地区码 | 版次与课标 | 待解决的分歧与动作 | 文件指纹前 12 位 |",
            "| --- | --- | --- | --- |",
        ]
    )
    for r in t["edition-six"]:
        msg.append(
            f"| {md(r.get('title') or r['target'])} · {md(r['codes'])} | {md(r.get('edition'))} · {md(r.get('standard'))} | {md(r['conclusion'])}。{md(r.get('conflict'))} {md(r.get('action'))} | {r['sha256'][:12]} |"
        )
    msg.extend(
        [
            "",
            f"[逐项证据](edition-six.csv)保存完整哈希、路径、封面、版权页、课标、区域目录行和另行排除的文件。保留基线人工决定 {stats['preserved']}/{stats['decisions']} 条。",
            "",
            "## 馆藏与任务对账",
            "",
            f"基线 {z['tasks']} 条本地候选，直接下载 {z['independent']}，压缩包成员 {z['member']}，对应 {z['objects']} 个不同 PDF。{z['passed']} 个通过长度、SHA-256、PDF 结构和抽页可读性检查。多出 {z['tasks'] - z['objects']} 条来源关系。",
            "",
            "| 每对象入口记录数 | 不同来源数 | 不同地址数 | 对象数 |",
            "| ---: | ---: | ---: | ---: |",
        ]
    )
    msg.extend(
        f"| {r['entries']} | {r['sources']} | {r['urls']} | {r['objects']} |" for r in z["groups"]
    )
    other = stats["old_other"]
    msg.extend(
        [
            "",
            f"同候选多版本 {z['history']}，失效路径 {z['lost_path']}，未通过复核 {z['unread']}，字节或格式异常 {z['inconsistent']}，未定位到对象 {z['not_linked']}，未建下载或解包任务 {z['no_task']}，活跃对象未在清单 {z['orphan']}，清单对象在原统计外 {z['outside']}。",
            "",
            f"逐份复查基线学生书 {stats['student_review']} 份。其他资料 {sum(other.values())} 份，包括章节 {other.get('chapter', 0)}、目录 {other.get('catalog', 0)}、节选 {other.get('excerpt', 0)}、配套 {other.get('companion', 0)} 以及整份文件 {other.get('full', 0)}。整份文件的分类为 {stats['roles']}。",
            "",
            f"原未成功的 {len(t['pdf-recheck'])} 条中，现已取得 {stats['prior_recheck'].get('local', 0)}，受限 {stats['prior_recheck'].get('restricted', 0)}，连接或下载失败 {stats['prior_recheck'].get('failed', 0)}，地址失效 {stats['prior_recheck'].get('gone', 0)}。受限的不重复触发验证，同名转载保留独立来源。",
            "",
            f"当前活跃可读 PDF {totals['pdf']}，其中原有馆藏口径下已核学生书 {totals['student']}、教参 {totals['teacher']}、课标 {totals['standard']}、其他 {totals['other_pdf']}。技术库另含范围外 PDF {stats['excluded']}。馆藏身份、当季选用和整册文件到位分别核对。",
            "",
            "[候选与文件对账](asset-reconciliation.csv)　[逐文件复查](edition-review.csv)　[原未成功队列](pdf-recheck.csv)",
            "",
            "## 检索与核价普查",
            "",
            f"已查当前目标 {stats['checked_targets']}/{c['denominator']}，固定学生书 {len(fixed)} 项中 {stats['linked']} 项有关联书目，缺口表中尚未查找 {stats['unsearched']} 项。"
            f"另有 {stats['readers']} 条平台记录。按书名、科目、出版者、册次、学制、课标与 ISBN 检查本机对象、授权收件箱文件名、出版社下载区和已有教育部门页面及附件。每条记录关联检索时间与索引清单。未命中只适用于这一范围。",
            "",
            f"核价普查 {len(t['tariff-survey'])} 个省级地区或单列单位，{stats['price_areas']} 个有可定位价格行，其中 {stats['gov_areas']} 个有政府部门原表或正式转载，其余需区分出版社自报。尚缺原表的地区为 {'、'.join(stats['pending_areas']) or '无'}。",
            "",
            f"本地核价资料 {stats['price_documents']} 个文件或页面快照（含 {stats['price_photos']} 张公示原图），共 {stats['price_rows']} 条，含教材与教辅。另保留共用书名和价格的 {stats['price_components']} 行组成明细。{stats['price_readbacks']} 行附独立原表核读，{stats['price_issues']} 行仍标记待核，{stats['unassigned_prices']} 行未归省。申报价、自算价、核定价分别保留原栏目。按原文字段得到 {stats['automatic_price']} 条可能对应关系，可能一行对应多个平台。核价不计入选用。"
            f"另有市级学科版别 {stats['proofs'].get('city_subject', 0)} 条、学校学科版别 {stats['proofs'].get('school_subject', 0)} 条。授课版本相同也不直接确认实际印次。",
            "",
            "按原表及分表区分为 "
            + "、".join(f"{k} {n} 行" for k, n in stats["price_categories"].items())
            + f"。其中教辅、配套图册和跨季申报等 {stats['not_comparable']} 行不参与当季教科书自动配对。",
            "",
            "五组在其他核价表中的同社同册线索按地区去重后为 "
            + ("、".join(f"{k} {n} 册" for k, n in stats["other_prices"].items()) or "暂无")
            + "。详见差异表 other_prices 列，该列与配套清单的原表核读结果分开。",
            "",
            f"按可见分页控件检查 {stats['directories']} 个政府栏目，读到 {stats['directory_pages']} 页，命中 {stats['directory_hits']} 个不同公告地址，含既有公告。重复页、受限和未见下一页的栏目保留停止位置。",
            "",
            "[检索来源](search-sources.csv)　[来源任务](publication-checks.csv)　[分地区核价](tariff-survey.csv)　[浏览器复查](tariff-browser.csv)　[政府分页](tariff-pagination.csv)　[核价来源](tariff-sources.csv)　[原始表行](tariff-records.csv)　[价格关联](tariff-matches.csv)　[市校差异](usage-proof.csv)",
            "",
            f"资料库 {base['vault']}，冻结于 {base['at']}，旧报表 {len(base['reports'])} 份，基线索引 {base['index']}。各项时间带时区。详情见 [冻结清单](../baseline/{base['term']}/baseline.json)。",
            "",
        ]
    )
    return "\n".join(msg)


def project(v, tables, stats):
    """离线页只携带结果摘要。各表的来源细节和机器对账字段保留在同目录 CSV。"""
    from jinja2 import Environment, FileSystemLoader

    from .storage import PACKAGE

    shortcuts = {
        "pep-discovery-diff": "title subject stage platform_id publisher result price_check viewer_available reader_result reader_url source_ref catalog_page smartedu_filter smartedu_title smartedu_selection smartedu_standard smartedu_reader smartedu_login smartedu_checked seed_observation seed_pages displayed_pages price_row price_page price_hash price_checked automatic_price_match price_source pdf_available action search_result",
        "edition-six": "title target_publisher grade module volume subject codes cover copyright isbn edition printing standard conflict conclusion action regional_basis sha256 pages readable",
        "new-originals": "title kind source_ids urls classification edition pages cover copyright isbn printing standard conflict conclusion action sha256 readable",
        "portal-books": "title stage publisher system subject source_id origin volume source_ref page reader_url viewer_available pdf_available selected download_control displayed_size result reason checked next_check action price_verified confirmed_scope excluded",
        "pdf-gaps": "title kind publisher stage subject grade module volume codes regions reason result action target_id fixed_student original_pdf reader_ids excluded checked next_check",
        "tariff-survey": "region status documents price_rows gov_documents publisher_documents agencies checked next_check queries",
        "tariff-records": "title region publisher grade volume price serial sheet locator page hash document price_field agency source_id level effective_state readback_by readback_basis detail_lines",
        "edition-review": "title kind classification baseline active reuse conclusion checked readable pages source_ids isbn edition pages_checked copyright cover revision conflict action blocking sha256",
    }
    for name in ("new-originals", "edition-review", "portal-books"):
        shortcuts[name] += (
            " use_scope rights source_title printed_title publisher delivery chapter_count"
        )
    shortcuts["school-files"] = (
        "title source_title stage subject page publisher size chapter_count pages sha256 bundle_sha256 readable whole source_ref reader_url use_scope rights result job_state checked next_check error attempts cover copyright isbn edition standard printing series_label conflict regional_basis conclusion action"
    )
    shortcuts["school-focus"] = shortcuts["school-files"]
    shortcuts["community-files"] = (
        "title source_title repository commit git_path part_count stage subject publisher source_id "
        "series_label result outcome readable whole source_ref sha256 isbn edition standard pages "
        "printing regional_basis conflict conclusion action use_scope rights error next_check "
        "upstream_claim upstream_status upstream_platform_id kind role latest expected_pages expected_hash"
    )
    shortcuts["community-focus"] = (
        shortcuts["community-files"]
        + " official_title reader_url displayed_pages pages_agree comparison"
    )
    shortcuts["portal-books"] += " delivered_hash"
    policies = {p["id"]: parse(p["policy"]) for p in v.sql("SELECT policy,id FROM source")}
    hosts = defaultdict(list)
    for policy in policies.values():
        for prefix in policy.get("allow", []):
            hosts[prefix.partition("/")[0].lower()].append(policy)

    def safe_link(url, sid=None):
        if not url or re.search("signature|token|expires|secret|authkey|sessionid", url, re.I):
            return False
        checks = [policies[sid]] if sid in policies else hosts[urlsplit(url).hostname]
        return any(allowed(url, policy) for policy in checks)

    output = {}
    for k, fields in shortcuts.items():
        data = []
        for row in tables[k]:
            item = {x: row.get(x) for x in fields.split() if row.get(x) not in (None, "", [], {})}
            if leads := row.get("file_leads") or row.get("hits"):
                item["leads"] = []
                for hit in leads:
                    info = {
                        key: hit[key]
                        for key in (
                            "source",
                            "agency",
                            "title",
                            "state",
                            "access_error",
                            "by",
                            "next_check",
                            "original_pdf",
                            "use_scope",
                            "printed_title",
                            "standard",
                            "conclusion",
                            "hash",
                            "reason",
                        )
                        if hit.get(key)
                    }
                    link = hit.get("page")
                    if link and link != hit.get("url") and safe_link(link, hit["source"]):
                        info["page"] = link
                    item["leads"].append(info)
            if k == "school-files":
                item["units"] = [
                    dict(
                        title=u["title"],
                        part=u["part"],
                        hash=u["hash"],
                        readable=u["readable"],
                        pages=u["pages"],
                    )
                    for u in row["units"]
                ]
            if k == "pep-discovery-diff":
                item["community_files"] = [
                    {n: val for n, val in f.items() if n != "source_ref" or safe_link(val)}
                    for f in row.get("community_files", [])
                ]
                item["same_title_files"] = [
                    {n: val for n, val in f.items() if n not in ("source_ref", "rights", "path")}
                    for f in row.get("same_title_files", [])
                ]
                item["similar_products"] = [
                    r for r in row["similar_products"] if safe_link(r["url"], "PEP-01")
                ]
                item["other_prices"] = [
                    f"{r['region']} · {r['locator']} · 序号 {r['serial']} · {r['price']} 元 · "
                    + ("已核" if r["verdict"] == "verified_row" else "待核")
                    for r in row.get("other_prices", [])
                ]
            for name in (
                "reader_url",
                "source_ref",
                "smartedu_filter",
                "price_source",
                "urls",
                "rights",
            ):
                if name not in item:
                    continue
                urls = item[name] if isinstance(item[name], list) else [item[name]]
                safe = [url for url in urls if safe_link(url)]
                item.pop(name)
                if safe:
                    item[name] = safe[0]
            for field in ("reader_ids", "confirmed_scope"):
                if field in item:
                    item[field] = len(item[field])
            if k == "tariff-records":
                if inspected := row.get("readback"):
                    corrected = parse(inspected)
                    labels = {
                        "serial": "序号",
                        "grade": "年级",
                        "publisher": "出版单位",
                        "title": "书名",
                        "volume": "册次",
                        "price": "价格",
                    }
                    item["raw"] = " · ".join(
                        f"{labels.get(name, name)} {row.get(name) or '空'}" for name in labels
                    )
                    item.update(corrected)
                item["normalized_publisher"] = pubname(item.get("publisher"))
                item["format"] = row["path"].rsplit(".", 1)[-1].lower()
                if safe_link(row["url"], row["source_id"]):
                    item["source_ref"] = row["url"]
            if k == "tariff-survey":
                item["title"] = row["region"]
                item["sources"] = [
                    dict(
                        agency=r["agency"],
                        title=r["title"],
                        hash=r["hash"],
                        rows=r["rows"],
                        image=(r.get("path") or "").rsplit(".", 1)[-1]
                        if (r.get("path") or "").endswith((".jpg", ".png"))
                        else None,
                    )
                    for r in tables["tariff-sources"]
                    if r["area"] == row["region"] and r["rows"]
                ]
            if k == "edition-six":
                item["refs"] = [
                    f"{x['region']} · {x['source_id']} · {x['code'] or '未列码'} · {x['locator']}"
                    for x in row["regional_evidence"]
                ]
            data.append(item)
        output[k] = data
    template = Environment(loader=FileSystemLoader(PACKAGE / "web"), autoescape=True)
    template.policies["json.dumps_kwargs"] = {"ensure_ascii": False, "separators": (",", ":")}
    return template.get_template("discovery.html").render(
        payload={"tables": output, "stats": stats, "term": v.meta("term")},
        stats=stats,
        priority=v.meta("priority.build"),
    )


def write(v, lib, base, s, folder):
    from .editions import write_community

    data = collect(v, lib, base)
    tables = data["tables"]
    stats = stat(data)
    if tables["community-files"]:
        stats["local_shelf"] = write_community(v, tables["edition-review"])
    for name, rows in tables.items():
        csv_file(folder, name + ".csv", rows)
    atomic(folder / "discovery.json", dump(stats))
    atomic(folder / "discovery.html", project(v, tables, stats))
    return note(data, stats, base, s)
