"""经逐册授权的同范围换版清理。既有历史关系不改写，删除目标仅由内容库摘要推导。"""

import os
import stat
from collections import Counter, defaultdict

from . import archive, collation, impressions, pagecheck, priority_match, revision
from .storage import ConfigurationError, atomic, digest, dump, key, now, parse
from .verify import norm


def scope(v, sid, locator, clause, *, print_region=""):
    """由操作员从已核公告选取适用条款，解析程序不能自行决定删除范围。"""
    from .sources import soup_of

    r = v.one(
        """SELECT p.*,s.region,s.level,s.term FROM snapshot p JOIN source s ON p.source_id=s.id
               WHERE p.source_id=? AND (?='' OR (s.region=? AND (s.level IN ('province','city')
                 OR (s.level='publisher' AND json_extract(s.policy,'$.price_table')=1 AND json_extract(s.policy,'$.grouped_prices')=1))
                 AND p.url=s.url AND p.path LIKE 'snapshots/%.html'))
               ORDER BY p.accessed DESC,p.id DESC LIMIT 1""",
        (sid, print_region, print_region),
    )
    if (
        not r
        or not r["path"].startswith("snapshots/" if print_region else "snapshots/selection/")
        or not clause
        or not locator
    ):
        raise ConfigurationError("缺少版本适用范围证据")
    path = v.file(r["path"])
    if digest(path) != r["hash"] or norm(clause) not in norm(soup_of(path.read_bytes()).get_text()):
        raise ConfigurationError("公告内容与记录不一致")
    return dict(
        id=r["id"],
        hash=r["hash"],
        url=r["url"],
        term=r["term"],
        region=r["region"],
        level=r["level"],
        locator=locator,
        source=sid,
        clause=clause,
    )


def current_proof(v, sha):
    return parse(
        v.scalar(
            "SELECT detail FROM priority_proof WHERE hash=? ORDER BY recorded DESC,id DESC LIMIT 1",
            (sha,),
        )
    )


def same(old, new):
    """同版本线、同范围的普通整册。并行主编、起点、学制、语言和特殊版本不能互相替代。"""
    a, b = old["detail"], new["detail"]
    if not a.get("base") or a.get("base") != b.get("base") or len(a["base"]) != 7:
        return False
    stage, sub, pub, system, grade, volume, _ = a["base"]
    direct = press_continuity(old, new)
    if (
        stage not in ("小学", "初中")
        or not pub
        or system not in ("五四", "六三")
        or not grade
        or volume not in ("上册", "下册", "全一册")
        or not sub
        or not a["proof"].get("identity")
        or a["proof"].get("edition") != "historical"
        or not b["proof"].get("identity")
        or b["proof"].get("edition") != "2022"
        or not (b.get("card") or direct)
        or not b["proof"].get("complete")
        or b.get("reasons")
        or a.get("origin", 0) != b.get("origin", 0)
    ):
        return False
    if sub == "英语" and stage == "小学" and not a.get("origin"):
        return False
    if (
        not direct
        and b.get("editor")
        and any(norm(b["editor"]) not in norm(d["proof"].get("author")) for d in (a, b))
    ):
        return False
    if a.get("card") and a.get("card") != b["card"]:
        return False
    return bool(old["tier"] == "P2" and new["tier"] == "P0" and old["hash"] != new["hash"])


def press_continuity(old, new):
    """出版社续修时主编可能更换。仅接受逐本点名、后记可复核的同一套书。"""
    a, b = old["detail"], new["detail"]
    claim = b.get("proof", {})
    listed = claim.get("predecessors")
    return bool(
        b.get("press_only")
        and b.get("publisher_reference")
        and not b.get("card")
        and not a.get("card")
        and not a.get("alert")
        and not b.get("alert")
        and a.get("base") == b.get("base")
        and claim.get("press_revision") is True
        and isinstance(listed, list)
        and old["hash"] in listed
        and claim.get("predecessor_basis")
        and a.get("proof", {}).get("author")
        and claim.get("author")
        and claim.get("ordered")
        and a.get("publisher") == b.get("publisher") == claim.get("publisher")
    )


def eligible(v, sha, term):
    links = v.all(
        """SELECT ac.*,c.kind,c.source_id,c.detail,c.access FROM acquisition ac
                    JOIN candidate c ON c.id=ac.candidate_id WHERE ac.hash=?""",
        (sha,),
    )
    if not links or any(
        x["role"] != "full"
        or x["kind"] != "student"
        or x["parent"]
        or x["member"]
        or x["part"] != 1
        or x["total"] != 1
        or not x["original"]
        or x["access"] not in ("community", "school_only", "direct_file", "public_download")
        for x in links
    ):
        return False
    if any(
        any(
            parse(link["detail"]).get(name)
            for name in ("region", "province", "city", "school", "language", "variant")
        )
        for link in links
    ):
        return False
    if v.scalar(
        """SELECT 1 FROM asset_link l JOIN target_evidence e ON e.target_id=l.target_id
         WHERE l.hash=? AND l.match='confirmed' AND (e.term=? OR (e.counted AND e.term>?) )""",
        (sha, term, term),
    ):
        return False
    if v.scalar(
        """SELECT 1 FROM review WHERE hash=? AND state='open'
                AND (severity=0 OR (category='conflict' AND reason LIKE '书内版次%'))""",
        (sha,),
    ):
        return False
    if v.scalar("SELECT 1 FROM acquisition WHERE parent=? LIMIT 1", (sha,)):
        return False
    return not v.scalar("SELECT 1 FROM priority_retired WHERE hash=? AND state='removed'", (sha,))


def checked_changes(v, old, new, latest, catalog):
    """重新读取固定版本对照与两册原件。中断续办只接受已持久化的逐页对照。"""
    a, b = old["detail"], new["detail"]
    if any(latest.get(x["hash"]) != x["detail"].get("collation") for x in (old, new)):
        return []
    entry = catalog.get(tuple(b["base"]))
    if (
        not entry
        or entry["label"] != a["collation"]["label"]
        or b["collation"]["snapshot"] != v.meta("priority.collation")
    ):
        return []
    pending = v.one("SELECT * FROM priority_retired WHERE hash=? AND state='planned'", (old["hash"],))
    before = object_guard(v, old["hash"], missing_ok=bool(pending))
    after = object_guard(v, new["hash"])
    reviewed = a["proof"].get("revision_check")
    if b["collation"].get("earlier") and not collation.page_review(
        v, new["hash"], b["collation"], b["proof"]
    ):
        return []
    if before:
        result = collation.paired(before, after, entry)
        if result["reverse"] or (reviewed and result["alignment"] != reviewed.get("alignment")):
            return []
        changes = result["locations"]
    elif (
        pending
        and pending["replacement"] == new["hash"]
        and pending["build"] == v.meta("priority.build")
    ):
        changes = parse(pending["detail"]).get("text_locations", [])
    else:
        return []
    if reviewed:
        return changes if changes and changes == reviewed.get("locations") else []
    if len({row["before"] for row in changes}) < 2 or changes != b["proof"].get("text_locations"):
        return []
    return changes


def unified_replacement(old, new, notices, term):
    """三科统编前的地方出版普通教材。必须点名旧摘要，不能仅凭学科或出版者变化推断。"""
    from .verify import isbn_valid

    a, b = old["detail"], new["detail"]
    x, y = a.get("proof", {}), b.get("proof", {})
    left, right = a.get("base"), b.get("base")
    if (
        not left
        or not right
        or len(left) != 7
        or len(right) != 7
        or left[:2] != right[:2]
        or left[3:] != right[3:]
        or left[0] not in ("小学", "初中")
        or left[1] not in ("语文", "历史", "道德与法治")
        or not left[2]
        or left[2] == right[2]
        or left[3] not in ("六三", "五四")
        or not left[4]
        or left[5] not in ("上册", "下册", "全一册")
        or left[6]
        or a.get("card")
        or not b.get("card")
        or b.get("series") != "统编版"
        or a.get("alert")
        or b.get("alert")
        or b.get("reasons")
        or old["tier"] != "P2"
        or new["tier"] != "P0"
        or old["hash"] == new["hash"]
        or x.get("edition") != "historical"
        or y.get("edition") != "2022"
        or x.get("conflict")
        or y.get("conflict")
        or x.get("publisher") != left[2]
        or y.get("publisher") != right[2]
        or not isinstance(y.get("unified_predecessors"), list)
        or old["hash"] not in y["unified_predecessors"]
        or not y.get("predecessor_basis")
        or not x.get("uniform_scope")
        or not all(
            p.get("identity") is True and p.get("author") and isbn_valid(p.get("isbn")) for p in (x, y)
        )
        or not all(y.get(k) is True for k in ("cover", "closing", "ordered", "complete"))
    ):
        return False
    return any(
        n["level"] == "national"
        and n["term"] == term
        and "三科统编教材" in n["clause"]
        and "全覆盖" in n["clause"]
        for n in notices
    ) and any(
        n["level"] == "national"
        and n["term"] < term
        and "义务教育三科教材" in n["clause"]
        and "全覆盖" in n["clause"]
        for n in notices
    )


def references_intact(v, refs):
    if not refs:
        return False
    for ref in refs:
        row = v.one(
            """SELECT s.url,s.source_id,s.path,s.hash,r.locator,r.term,r.layer FROM priority_region r
                     JOIN snapshot s ON s.id=r.snapshot_id WHERE r.id=?""",
            (ref["id"],),
        )
        if (
            not row
            or row["source_id"] != ref["source"]
            or any(row[k] != ref[k] for k in ("url", "term", "layer", "locator"))
            or row["hash"] != ref.get("hash", row["hash"])
            or digest(v.file(row["path"])) != row["hash"]
        ):
            return False
    return True


def checked_scope(v, record, notices, term):
    """核验两边所指的正式目录和选用表原行，避免仅凭学校所在地或印刷地扩大范围。"""
    d = record["detail"]
    area = [r for r in d["regions"] if r["layer"] == "local_selection" and not r.get("difference")]
    if {r["source"] for r in area} - {n["source"] for n in notices if n["term"] == term}:
        return ""
    if any(n["layer"] != "high_catalog" for n in d["national"]):
        return ""
    if not references_intact(v, d["national"] + area):
        return ""
    if area:
        return "、".join(sorted({r["region"] for r in area})) + "选用的同一高中书系"
    if not any("全面实施新课程新教材" in n["clause"] and n["level"] == "national" for n in notices):
        return ""
    return "全国课程目录中同一高中书系"


def confirmed_price(v, notice, a, b):
    """仅佐证本地区发行的印张，核价表不能单独决定新旧或证明学校选用。"""
    from urllib.parse import urljoin

    from .bulletins import grouped_prices
    from .priority_jobs import key_high
    from .sources import soup_of

    before, after = a["proof"], b["proof"]
    ident = before.get("price_row")
    if (
        not ident
        or ident != after.get("price_row")
        or len(b["base"]) != 4
        or not before.get("sheets")
        or not after.get("sheets")
        or before["sheets"] == after["sheets"]
        or before.get("isbn") != after.get("isbn")
        or not before.get("ordered")
    ):
        return None
    row = v.one(
        """SELECT t.*,p.url,p.path,p.hash,s.policy FROM tariff t JOIN snapshot p ON t.snapshot_id=p.id
          JOIN source s ON s.id=p.source_id WHERE t.id=? AND p.source_id=? AND t.active=1
          AND t.term=? AND t.region=? AND t.state='书目线索'""",
        (ident, notice["source"], notice["term"], notice["region"]),
    )
    if not row or not row["path"].endswith(".xls") or not row["title"].startswith("普通高中教科书"):
        return None
    data = parse(row["context"])
    policy = parse(row["policy"])
    if (
        not policy.get("grouped_prices")
        or data.get("category") != "教科书"
        or data.get("method") != "catalog_row"
        or not data.get("group_locator")
        or data.get("sheets") != after["sheets"]
        or list(key_high(dict(row, subject=row["title"].split("教科书", 1)[1]))) != b["base"]
    ):
        return None
    page = v.file(v.scalar("SELECT path FROM snapshot WHERE id=?", (notice["id"],)))
    path = v.file(row["path"])
    if (
        not path.is_file()
        or digest(path) != row["hash"]
        or digest(page) != notice["hash"]
        or row["url"]
        not in {urljoin(notice["url"], e["href"]) for e in soup_of(page.read_bytes()).select("a[href]")}
    ):
        return None
    found = [r for r in grouped_prices(path, policy) if r.locator == row["locator"]]
    if len(found) != 1 or found[0].issue or found[0].exclusion or dump(found[0].cells) != row["cells"]:
        return None
    detail = found[0].data or {}
    if (
        detail.get("title_raw") != row["title"]
        or detail.get("publisher") != row["publisher"]
        or detail.get("scope") != "price_listing"
        or detail.get("sheets") != after["sheets"]
        or detail.get("group_locator") != data.get("group_locator")
        or detail.get("price") != row["price"]
    ):
        return None
    return dict(
        id=ident,
        source=notice["source"],
        url=row["url"],
        hash=row["hash"],
        title=row["title"],
        locator=row["locator"],
        publisher=row["publisher"],
        group=data["group_locator"],
        sheets=after["sheets"],
        price=row["price"],
    )


def issue_row(v, ident, base, term, cache):
    """重读当学期、同出版社、同模块的核价原行。仅佐证书系在售，不推定地域选用。"""
    from . import bulletins, tariff
    from .priority_jobs import key_high

    row = v.one(
        """SELECT t.*,s.url,s.source_id,s.hash,s.path,p.policy FROM tariff t JOIN snapshot s ON t.snapshot_id=s.id
          JOIN source p ON s.source_id=p.id WHERE t.id=? AND t.active=1 AND t.term=? AND p.term=t.term
          AND t.state='书目线索'""",
        (ident, term),
    )
    if not row or not row["price"] or len(base) != 4 or "高中" not in row["title"]:
        return None
    course = row["title"].split("教科书")[-1].removeprefix("普通").removeprefix("高中")
    if list(key_high(dict(row, subject=course))) != base:
        return None
    policy = parse(row["policy"])
    context = parse(row["context"])
    path = v.file(row["path"])
    if (
        not policy.get("price_table")
        or context.get("category", "教科书") != "教科书"
        or not path.is_file()
        or context.get("method") == "manual"
    ):
        return None
    if row["snapshot_id"] not in cache:
        if digest(path) != row["hash"]:
            return None
        valid = Counter()
        if policy.get("grouped_prices") or policy.get("html_table"):
            parser = (
                bulletins.grouped_prices if policy.get("grouped_prices") else bulletins.bulletin_rows
            )
            for r in parser(path, policy):
                d = r.data or {}
                if not r.issue and not r.exclusion and d.get("scope") == "price_listing":
                    valid[
                        (
                            r.locator,
                            dump(r.cells),
                            d["title_raw"],
                            d["publisher"],
                            norm(d["price"]).removesuffix("元"),
                        )
                    ] += 1
        elif path.suffix.lower() == ".html" and policy.get("adapter") == "tariff":
            for r in tariff.extract(path):
                valid[(r["locator"], r["cells"], r["title"], r["publisher"], r["price"])] += 1
        cache[row["snapshot_id"]] = valid
    if (
        cache[row["snapshot_id"]][
            (row["locator"], row["cells"], row["title"], row["publisher"], row["price"])
        ]
        != 1
    ):
        return None
    return dict(
        id=ident,
        source=row["source_id"],
        url=row["url"],
        hash=row["hash"],
        title=row["title"],
        locator=row["locator"],
        publisher=row["publisher"],
        region=row["region"],
        price=row["price"],
    )


def recheck_pair(v, old, new, term, menu, comparisons, records, prices):
    """双向绑定、当前目录、印次、两份全国目录、逐页对应和原始载体缺一不可。"""
    from . import catalog_files

    if not impressions.verified_pair(old, new):
        return None
    a, b = old["detail"], new["detail"]
    pair = a["proof"]["print_pair"]
    before, after = old["hash"], new["hash"]
    issue = pair.get("price_row")
    item = menu.get(b["card"])
    if (
        not references_intact(v, b["national"])
        or (b["regions"] and not references_intact(v, b["regions"]))
        or not item
        or not issue
        or not (price := issue_row(v, issue, b["base"], term, prices))
    ):
        return None
    region = b["proof"]["print_region"]
    if region != "全国" and price["region"] != region:
        return None
    receipt = parse(v.meta(catalog_files.receipt_key(term, item))) or {}
    if receipt:
        if receipt.get("sha") != after or catalog_files.status(v, term, item) != "saved":
            return None
    elif (
        not any(x["source"] == "SUN-SCH" for x in b["sources"])
        or item["pages"] != b["pages"]
        or item["size"] != b["size"]
    ):
        return None
    files = [v.file(archive.object_path(x, "pdf")) for x in (before, after)]
    if any(not f.is_file() or digest(f) != sha for f, sha in zip(files, (before, after), strict=True)):
        return None
    entry = comparisons.get(tuple(b["base"]))
    manual = []
    if entry:
        if any(records.get(r["hash"]) != r["detail"].get("collation") for r in (old, new)):
            return None
        match = b.get("collation") or {}
        if (
            match.get("snapshot") != v.meta("priority.collation")
            or pair.get("snapshot") != match.get("snapshot")
            or match.get("label") != entry["label"]
            or match.get("earlier")
        ):
            return None
        if not match.get("later"):
            manual = collation.full_review(v, after, match, b["proof"], entry, term)
            if not manual or any(before not in r["compared"] for r in manual):
                return None
    aligned = collation.paired(*files, entry or dict(groups=[]))
    if aligned["reverse"] or aligned["locations"] != pair.get("locations"):
        return None
    if pair["alignment"].get("method") == "grayscale-32x40":
        aligned["alignment"] = collation.pictured_pages(*files)
    if aligned["alignment"] != pair["alignment"]:
        return None
    return dict(
        price=price,
        alignment=aligned["alignment"],
        text_locations=aligned["locations"],
        comparison=pair.get("snapshot"),
        visual_checks=manual,
        menu=catalog_files.ref_info(item),
    )


def plans(v, notices, *, basis, print_region="", text_revision=False, print_series=False):
    """只返回建议，对照材料来自已存档、带校验的全国换版公告和国家课程修订目录。"""
    build = v.meta("priority.build")
    term = v.scalar("SELECT term FROM priority_build WHERE id=?", (build,))
    if not term or term != v.meta("term") or not basis:
        raise ConfigurationError("先重建当前学期索引并指明换版依据")
    verified = [
        scope(v, n["source"], n["locator"], n["clause"], print_region=print_region) for n in notices
    ]
    if not notices or notices != verified:
        raise ConfigurationError("适用范围凭据失效")
    if print_series:
        from . import catalog_files

        if (
            print_region
            or text_revision
            or not any(
                n["level"] == "national"
                and n["region"] == "全国"
                and "全面实施新课程新教材" in n["clause"]
                for n in notices
            )
        ):
            raise ConfigurationError("核印批次需独立审核两份全国课程目录和当季核价行")
        menu = catalog_files.saved(v, term)
        latest, catalog = collation.latest(v), collation.catalog(v)
        prices = {}
    elif not any(n["term"] == term and n["region"] == (print_region or "全国") for n in notices):
        raise ConfigurationError("缺少当期适用范围凭据，不能按此书系清理")
    if text_revision:
        if print_region or not any(
            n["term"] == term and n["level"] == "national" and "统编" in n["clause"] for n in notices
        ):
            raise ConfigurationError("统编教材正文替换须有当季全国统编依据")
        latest, catalog = collation.latest(v), collation.catalog(v)
    approvals = revision.indexes(v)
    active = defaultdict(list)
    unified = defaultdict(list)
    for r in v.all("SELECT * FROM priority_books"):
        r["detail"] = d = parse(r["detail"])
        active[dump(d["base"])].append(r)
        refs = d.get("proof", {}).get("unified_predecessors")
        if isinstance(refs, list):
            for sha in refs:
                if isinstance(sha, str):
                    unified[sha].append(r)
    proposals = []
    for old in v.all("SELECT * FROM priority_active WHERE tier='P2' AND state='older' ORDER BY hash"):
        old["detail"] = a = parse(old["detail"])
        choices = active.get(dump(a.get("base")), [])
        if print_series:
            matches = [
                r
                for r in choices
                if a.get("earlier_print")
                and a.get("same_as") == r["hash"]
                and impressions.verified_pair(old, r)
            ]
        elif text_revision:
            matches = [
                r
                for r in choices
                if a.get("earlier_text")
                and a.get("same_as") == r["hash"]
                and impressions.revised_text(old, r)
            ]
        elif print_region:
            if not a.get("earlier_print") or a.get("alert"):
                continue
            matches = [
                r
                for r in choices
                if a.get("same_as") == r["hash"]
                and old["hash"] != r["hash"]
                and impressions.region(a, r["detail"], old["hash"]) == print_region
            ]
        else:
            matches = [r for r in choices if not a.get("earlier_print") and same(old, r)]
            matches.extend(
                r for r in unified.get(old["hash"], []) if unified_replacement(old, r, notices, term)
            )
        if len(matches) != 1 or not eligible(v, old["hash"], term):
            continue
        new = matches[0]
        b = new["detail"]
        national = revision.match(approvals, b["base"], b.get("editor"))
        direct = press_continuity(old, new)
        if direct:
            national = revision.match(approvals, b["base"])
            if (
                len(national) != 1
                or national != a.get("national")
                or impressions.author(national[0]["author"]) != impressions.author(a["proof"]["author"])
                or priority_match.publisher_identity(v, new["hash"], tuple(b["base"]), b["proof"])
                != b["publisher_reference"]
            ):
                continue
        elif not national or national != b.get("national"):
            continue
        if print_region or text_revision or print_series:
            if a.get("national") != national or {impressions.author(n["author"]) for n in national} != {
                impressions.author(b["proof"]["author"])
            }:
                continue
        elif len(national) != 1:
            continue
        if any(current_proof(v, i["hash"]) != i["detail"]["proof"] for i in (old, new)):
            continue
        reg = [
            x
            for x in b["regions"]
            if not x.get("difference") and x["layer"] in ("school", "local_selection")
        ]
        if unified_replacement(old, new, notices, term):
            if (
                len(national) != 1
                or national[0]["layer"] != "national_revision"
                or national[0]["year"] != "2022"
                or impressions.author(national[0]["author"]) != impressions.author(b["proof"]["author"])
                or not references_intact(v, national)
            ):
                continue
            area = "全国义务教育统编替代（" + b["system"] + "制）"
        elif print_series:
            checked = recheck_pair(v, old, new, term, menu, catalog, latest, prices)
            if not checked:
                continue
            area = b["proof"]["print_region"] + "同一高中书系同书号较早印本"
        elif text_revision:
            if a["proof"].get("revision_check"):
                area = checked_scope(v, new, notices, term)
                if not area:
                    continue
            else:
                area = "全国统编同书号较早正文"
        elif print_region:
            area = print_region + (
                "同书系早期样本"
                if b["proof"].get("draft_predecessor") == old["hash"]
                else "同书系同书号较早印本"
            )
        else:
            area = "全国同一普通书系（" + b["system"] + "制）"
        reason = dict(
            scope=basis,
            notices=notices,
            national=national[0],
            regional=reg,
            old=a["proof"],
            new=b["proof"],
            card=b.get("card"),
            base=b["base"],
            origin=b.get("origin"),
            sources=a["sources"],
            title=old["title"],
            replacement_title=new["title"],
            bytes=a["size"],
            term=term,
            old_base=a["base"],
        )
        if print_series:
            reason.update(
                checked,
                print_region=b["proof"]["print_region"],
                national_refs=national,
                notices=[*notices, checked["price"]],
            )
            if checked["comparison"]:
                reason["notices"].append(
                    dict(source="GH-COLLATE", locator="逐处校勘", url=b["collation"]["url"])
                )
        if print_region:
            reason.update(print_region=print_region, national_refs=national)
            if any(n["level"] == "publisher" for n in notices):
                if len(notices) != 1 or not (price := confirmed_price(v, notices[0], a, b)):
                    continue
                reason.update(price=price, notices=[*notices, price])
        if text_revision:
            changes = checked_changes(v, old, new, latest, catalog)
            if not changes:
                continue
            reason.update(
                text_locations=changes, national_refs=national, comparison=b["collation"]["snapshot"]
            )
            if a["proof"].get("revision_check"):
                reason["alignment"] = a["proof"]["revision_check"]["alignment"]
            reason["notices"] = [
                *notices,
                dict(source="GH-COLLATE", locator="逐处改文对照", url=b["collation"]["url"]),
            ]
        if direct:
            reason.update(publisher_reference=b["publisher_reference"])
            reason["notices"] = [
                *notices,
                dict(
                    source=b["publisher_reference"]["source_id"],
                    locator="出版者直接提供的修订本及书内后记",
                    url=b["publisher_reference"]["page"],
                ),
            ]
        proposals.append(
            dict(
                hash=old["hash"],
                replacement=new["hash"],
                region=area,
                reason=basis,
                build=build,
                detail=reason,
            )
        )
    return proposals


def object_guard(v, sha, *, missing_ok=False):
    path = archive.object_path(sha, "pdf")
    item = v.one("SELECT format,path,bytes,pages,technical,blocking FROM asset WHERE hash=?", (sha,))
    if (
        not item
        or item["format"] != "pdf"
        or item["path"] != path
        or item["technical"] != "passed"
        or item["blocking"]
    ):
        raise ConfigurationError("原件状态、位置或格式不符")
    target = v.file(path)
    if target != v.home / path or not target.is_relative_to(v.home / "objects" / "sha256"):
        raise ConfigurationError("对象路径存在重定向")
    current = target
    while current != v.home:
        if current.is_symlink() or current.is_junction():
            raise ConfigurationError("对象路径含链接")
        current = current.parent
    try:
        info = target.lstat()
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size != item["bytes"]
        or info.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
        or digest(target) != sha
        or info.st_mtime_ns != target.stat().st_mtime_ns
    ):
        raise ConfigurationError("对象不是独立只读文件、长度变化或摘要不符")
    return target


def guard(v, p, *, resume=False):
    sha, new = p["hash"], p["replacement"]
    if not v.scalar("SELECT 1 FROM priority_books WHERE hash=? AND build=?", (new, p["build"])):
        raise ConfigurationError("已核新版失效")
    target = object_guard(v, new)
    proof = p["detail"]["new"]
    checked = pagecheck.cached(target, pagecheck.cache_path(v, new), new, proof["pages"])
    if (
        not checked
        or checked["issues"]
        or checked["rendered"] != proof["pages"]
        or not eligible(v, sha, p["detail"]["term"])
    ):
        raise ConfigurationError("新版逐页检查失效或旧版仍有有效用途")
    return object_guard(v, sha, missing_ok=resume)


def finish(v, p):
    sha = p["hash"]
    at = now()
    with v.db:
        v.sql("UPDATE asset SET technical='retired',checked=? WHERE hash=?", (at, sha))
        v.sql(
            """UPDATE candidate SET state='retired',next_check=NULL,error=NULL,checked=?
            WHERE id IN (SELECT candidate_id FROM acquisition WHERE hash=?)
            AND NOT EXISTS(SELECT 1 FROM acquisition ac JOIN asset a ON a.hash=ac.hash
                    WHERE ac.candidate_id=candidate.id AND a.technical!='retired')""",
            (at, sha),
        )
        v.sql(
            """UPDATE job SET state='superseded',lease=NULL,next_check=NULL,updated=?
              WHERE (ref=? OR ref IN (SELECT ac.candidate_id FROM acquisition ac JOIN candidate c
              ON ac.candidate_id=c.id WHERE ac.hash=? AND c.state='retired'))
              AND state NOT IN ('done','superseded')""",
            (at, sha, sha),
        )
        v.sql("UPDATE review SET state='superseded',updated=? WHERE hash=? AND state='open'", (at, sha))
        v.sql("UPDATE priority_retired SET state='removed',at=? WHERE hash=?", (at, sha))
        v.event(
            "priority.removed", sha, replacement=p["replacement"], build=p["build"], region=p["region"]
        )


def execute(v, approved, notices, *, basis, print_region="", text_revision=False, print_series=False):
    """管理端仅接受逐册审过的当前计划。无自动清理模式，不接受任意路径。"""
    if not approved:
        return {}
    if v.readonly or v.scalar("SELECT 1 FROM job WHERE state='running'"):
        raise ConfigurationError("需要独占写入并暂停采集")
    live = {
        x["hash"]: x
        for x in plans(
            v,
            notices,
            basis=basis,
            print_region=print_region,
            text_revision=text_revision,
            print_series=print_series,
        )
    }
    if len({p["hash"] for p in approved}) != len(approved) or any(
        live.get(p["hash"]) != p for p in approved
    ):
        raise ConfigurationError("计划已变更或旧版不再满足换版条件")
    # 先验证整批。发生故障后可根据持久化的逐项记录判断中断点。
    for p in approved:
        guard(
            v,
            p,
            resume=bool(
                v.scalar("SELECT 1 FROM priority_retired WHERE hash=? AND state='planned'", (p["hash"],))
            ),
        )
    counts = Counter()
    for p in approved:
        sha = p["hash"]
        before = v.one("SELECT * FROM priority_retired WHERE hash=?", (sha,))
        if before and (
            before["replacement"] != p["replacement"]
            or before["build"] != p["build"]
            or before["detail"] != dump(p["detail"])
        ):
            raise ConfigurationError("已有不同的清理记录")
        path = guard(v, p, resume=bool(before and before["state"] == "planned"))
        with v.db:
            if not before:
                v.add(
                    "priority_retired", **{**p, "detail": dump(p["detail"])}, at=now(), state="planned"
                )
                v.event("priority.planned", sha, replacement=p["replacement"], build=p["build"])
            else:
                v.sql("UPDATE priority_retired SET state='planned' WHERE hash=?", (sha,))
        if path:
            try:
                if os.name == "nt":
                    path.chmod(stat.S_IREAD | stat.S_IWRITE)
                path.unlink()
            except OSError:
                if path.exists():
                    archive.seal_object(v, sha, "pdf")
                    with v.db:
                        v.sql("UPDATE priority_retired SET state='blocked' WHERE hash=?", (sha,))
                raise
            if path.exists():
                raise ConfigurationError("删除未生效")
        finish(v, p)
        counts["removed"] += 1
        counts["bytes"] += p["detail"]["bytes"]
    return dict(counts)


def receipt(v, proposals):
    value = dump(dict(vault=v.uuid, build=v.meta("priority.build"), pairs=proposals))
    ident = key(value)
    path = v.file("state/discovery/retirement-" + ident + ".json")
    atomic(path, value)
    return ident
