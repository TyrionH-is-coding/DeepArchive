"""主科整本 PDF 新索引。资料索引和国家平台目标集分别计数，保留历史判定。"""

from collections import Counter, defaultdict

from . import impressions, pagination
from . import pagecheck as pc
from . import priority_match as pm
from .adoption import MAIN, subject
from .archive import object_path
from .catalog import metadata
from .storage import ConfigurationError, digest, dump, key, now, parse, uid
from .verify import isbn_valid, norm


def sources(v):
    """按文件而非下载次数编目。保留同一原件的多条出处。"""
    rows = v.sql("""SELECT a.hash sha,a.path,a.bytes,a.pages,a.technical,a.blocking,
         c.id cid,c.source_id source,CASE WHEN c.source_id='SYN-DIR' THEN c.page ELSE c.url END url,c.title,c.kind,c.detail,ac.role,ac.part,ac.total,ac.original
         FROM asset a JOIN acquisition ac ON a.hash=ac.hash JOIN candidate c ON c.id=ac.candidate_id
         WHERE a.format='pdf' AND ac.role<>'excluded' AND a.technical IS NOT 'retired'
         ORDER BY a.hash,ac.original DESC,ac.role='full' DESC,c.id""")
    groups = defaultdict(list)
    for row in rows:
        r = dict(row)
        d = r["d"] = parse(r.pop("detail"))
        m = metadata({"title": r["title"]})
        r["stage"] = pm.school(d.get("stage") or m["stage"])
        r["subject"] = subject(d.get("subject") or m["subject"])
        r["series"] = d.get("series_label") or m["series"] or ""
        r["publisher"] = pm.house(d.get("book_publisher") or m["publisher"], r["series"])
        r["grade"] = pm.grade(d.get("grade")) or pm.grade(m["grade"])
        r["volume"] = d.get("volume") or m["volume"] or ""
        r["system"] = pm.teaching_system(
            str(d.get("system") or "") + r["title"] + r["series"], r["stage"]
        )
        if r["stage"] in ("义务教育", "") and r["grade"]:
            r["stage"] = "初中" if r["grade"] > (5 if r["system"] == "五四" else 6) else "小学"
        r["applicable"] = bool(
            r["kind"] == "student"
            and r["role"] == "full"
            and r["original"]
            and (r["total"] or 1) == 1
            and (r["part"] or 1) == 1
            and not d.get("exclusion")
            and pm.accepts(r)
        )
        groups[r["sha"]].append(r)
    for items in groups.values():
        items.sort(
            key=lambda r: (
                not r["applicable"],
                not bool(r["publisher"]),
                not bool(r["d"].get("expected_hash")),
            )
        )
        yield items[0], items


def scan(v, *, workers=None, hook=None, ocr=True):
    from . import collation

    selected = [
        r for r, _ in sources(v) if r["applicable"] and r["technical"] == "passed" and r["pages"]
    ]
    stats = pc.batch(v, selected, workers=workers, hook=hook)
    stats["supplemented"] = 0
    for item in selected:
        if hook:
            hook()
        sha = item["sha"]
        path = v.file(item["path"])
        a = pc.cached(path, pc.cache_path(v, sha), sha, item["pages"])
        if a and pagination.needed(a):
            try:
                out = pagination.supplement(v, path, a, ocr=ocr and v.cfg["verify"].get("ocr", True))
                stats["supplemented"] += bool(out.get("via"))
            except (RuntimeError, OSError, ValueError, TimeoutError) as exc:
                stats["failed"][sha] = str(exc)[:180]
    comparisons = collation.sync(v, selected, hook=hook)
    stats["collation"] = comparisons
    stats["failed"].update(comparisons["failed"])
    return stats


def record(v, sha, detail, operator):
    """记录一次按摘要定位的书内查验。机器记录与既有人工决定分表保存。"""
    asset = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    if (
        not operator.strip()
        or not isinstance(detail, dict)
        or not detail.get("basis")
        or not asset
        or asset["format"] != "pdf"
        or asset["path"] != object_path(sha, "pdf")
        or detail.get("pages") != asset["pages"]
        or not asset["pages"]
    ):
        raise ConfigurationError("查验记录缺少依据，或册次、页数、原件不符")
    if detail.get("edition") not in ("2022", "2017", "historical", "unknown"):
        raise ConfigurationError("缺少明确课标或历史属性")
    if detail.get("edition") in ("2022", "2017") and not detail.get("publisher"):
        raise ConfigurationError("修订版须核对出版者")
    if "origin" in detail and (type(detail["origin"]) is not int or detail["origin"] not in (0, 1, 3)):
        raise ConfigurationError("英语起点须为一、三年级或未知")
    for name in (
        "cover",
        "closing",
        "ordered",
        "identity",
        "complete",
        "missing",
        "conflict",
        "printed_isbn",
        "print_confirmed",
        "text_complete",
        "physical_cover",
        "physical_back_cover",
    ):
        if name in detail and type(detail[name]) is not bool:
            raise ConfigurationError("查验结果必须是布尔值")
    ident = key(sha, operator, dump(detail))
    if v.scalar("SELECT 1 FROM priority_proof WHERE id=?", (ident,)):
        return ident
    path = v.file(asset["path"])
    if not path.is_file() or digest(path) != sha:
        raise ConfigurationError("查验文件缺失或摘要不符")
    old = parse(
        v.scalar(
            "SELECT detail FROM priority_proof WHERE hash=? ORDER BY recorded DESC,id DESC LIMIT 1",
            (sha,),
        )
    )
    if old and (
        old.get("edition") not in ("unknown", detail["edition"])
        or (old.get("publisher") and old.get("publisher") != detail.get("publisher"))
    ):
        v.issue("conflict", "书内版次或出版者查验结果不一致", sha=sha, prior=old, observed=detail)
        detail = dict(detail, conflict=True)
    v.add("priority_proof", id=ident, hash=sha, recorded=now(), operator=operator, detail=dump(detail))
    return ident


def lacks_cover(proof):
    """内页完整和外封缺失可同时成立。不得仅据页数作出这一结论。"""
    return (
        all(proof.get(k) is True for k in ("text_complete", "identity", "ordered", "closing"))
        and proof.get("physical_cover") is False
        and proof.get("cover") is False
        and proof.get("complete") is False
        and not proof.get("conflict")
        and bool(proof.get("binding"))
    )


def page_quality(a, proof):
    if not a:
        return ["尚未逐页检查"]
    if a["issues"] or a["pages"] != a["rendered"]:
        return ["有页面无法渲染"]
    reasons = []
    seq = a["sequence"]
    body = lacks_cover(proof)
    if body:
        reasons.append("正文齐，缺外封")
    elif proof.get("missing"):
        reasons.append("发现缺页或缺封面")
    if a["repaired"]:
        reasons.append("文件结构需修复")
    if not body and not proof.get("cover"):
        reasons.append("封面待核")
    if not proof.get("closing"):
        reasons.append("末页待核")
    if proof.get("page_diff") and not proof.get("comparison"):
        reasons.append(str(proof["page_diff"]))
    if not proof.get("ordered"):
        if not seq or seq.get("hits", 0) < 0.68 * a["pages"] or seq["start"] > 2 or seq["offset"] < 0:
            reasons.append("连续页码依据不足")
        elif any(
            lo <= seq["last"] and hi >= seq["first"] or hi >= seq["last"] + 4
            for lo, hi, _ in seq["other_runs"]
        ):
            reasons.append("正文存在两组不同页序")
        elif len(seq["unknown"]) > max(2, int(0.10 * a["pages"])) or a["pages"] - seq["last"] > 10:
            reasons.append("未编号页或附页较多")
        elif any(seq["first"] <= n <= seq["last"] for n in a["blank"]):
            reasons.append("正文留白需核对")
        if a["duplicates"]:
            reasons.append("存在非空重复页")
    if not body and not proof.get("complete"):
        reasons.append("整册起止与内容待核")
    return reasons


def experimental(title, sample):
    """新书后记常追述实验版的编写过程。只采信题名或卷首书名，排除叙述中的引文。"""
    name = "普通高中课程标准实验教科书"
    if norm(title).startswith(name):
        return True
    front = [norm(sample.get(str(n)) or sample.get(n)) for n in (1, 2, 3)]
    if any("普通高中教科书" in p[:65] for p in front):
        return False
    return any(p.lstrip("·•|()《」").startswith(name) for p in front[:2])


def facts(v, r, proof):
    sha = r["sha"]
    ev = parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)))
    text = "|".join(norm(t) for t in ev.get("sample", {}).values())
    a = pagination.combined(v, pc.cached(v.file(r["path"]), pc.cache_path(v, sha), sha, r["pages"]))
    years = set(pc.STANDARD.findall(text))
    years.update(x["year"] for x in (a or {}).get("standards", []))
    note = parse(
        v.scalar("SELECT evidence FROM edition_note WHERE hash=? ORDER BY checked DESC LIMIT 1", (sha,))
    )
    if note.get("standard_year"):
        years.add(str(note["standard_year"]))
    title = r["title"]
    claimed = proof.get("edition")
    high = r["stage"] == "高中"
    current = "2017" if high else "2022"
    old = (
        claimed == "historical"
        or (not high and "2011" in years and "2022" not in years)
        or (high and experimental(title, ev.get("sample", {})))
    )
    latest = claimed == current or current in years
    conflict = bool(
        proof.get("conflict")
        or (latest and old)
        or (r["publisher"] and proof.get("publisher") and pm.house(proof["publisher"]) != r["publisher"])
    )
    return dict(
        ev=ev,
        text=text,
        pages=a,
        years=sorted(years),
        note=note,
        old=old,
        latest=latest,
        conflict=conflict,
    )


def check(
    v,
    r,
    items,
    cards,
    regions,
    proof,
    alerts,
    term,
    collation=None,
    approvals=None,
    comparison_entry=None,
):
    if pm.printed_level(r, proof):
        items = [{**item, **pm.printed_level(item, proof)} for item in items]
        r = items[0]
    primary = r["sha"]
    trail = [
        dict(
            cid=x["cid"],
            source=x["source"],
            url=x["url"],
            role=x["role"],
            scope=x["d"].get("use_scope") or "",
            title=x["title"],
        )
        for x in items
    ]
    private = bool(
        v.meta("personal:object:" + primary) or any(x["d"].get("personal_only") for x in items)
    )
    if private:
        from .personal import SCOPE

        for x in trail:
            if SCOPE not in x["scope"]:
                x["scope"] = SCOPE + " " + x["scope"]
    d = dict(
        stage=r["stage"],
        publisher=r["publisher"],
        system=r["system"],
        grade=r["grade"],
        personal_only=private,
        volume=r["volume"],
        series=r["series"],
        sources=trail,
        pages=r["pages"],
        size=r["bytes"],
    )
    row = dict(hash=primary, title=r["title"], subject=r["subject"], book_key="", detail=d)
    if not r["applicable"]:
        d["reasons"] = ["非主科学生整册或属配套资料"]
        return dict(row, tier="P3", state="secondary")
    f = facts(v, r, proof)
    a = f["pages"]
    d.update(
        proof=proof,
        standard=f["years"],
        isbn=f["ev"].get("isbn", []),
        publisher=r["publisher"] or pm.house(proof.get("publisher")),
        edition_note=f["note"],
    )
    if proof.get("series"):
        d["series"] = proof["series"]
    if a:
        d.update(
            rendered=a["rendered"],
            blank=a["blank"],
            repeated=a["duplicates"],
            sequence=a["sequence"],
            via=a.get("via", "印刷页码"),
            checked=a["checked"],
        )
    d["origin"] = pm.origin(d["series"] + r["title"] + proof.get("printed_title", ""))
    if (
        r["subject"] == "英语"
        and r["stage"] == "小学"
        and proof.get("origin") in (1, 3)
        and proof.get("origin_basis")
        and proof.get("identity")
        and not d["origin"]
    ):
        d.update(origin=proof["origin"], origin_basis=proof["origin_basis"])
    if (
        r["subject"] == "英语"
        and r["stage"] == "小学"
        and proof.get("origin") == 0
        and proof.get("printed_title")
        and proof.get("comparison")
        and proof.get("identity")
        and not pm.origin(proof["printed_title"])
    ):
        d.update(reported_origin=d["origin"], origin=0)
        row["title"] = proof["printed_title"]
    if proof.get("printed_isbn") is True and isbn_valid(proof.get("isbn")):
        # 版心偶尔留有旧书的隐藏文字层。保留机读候选，仅以可见条码绑定当前书目。
        extra_isbn = [i for i in d["isbn"] if i != proof["isbn"]]
        if extra_isbn:
            d.update(unverified_isbn=extra_isbn, isbn=[])
    if proof.get("blank_imprint") and not proof.get("isbn") and d["isbn"]:
        d.update(unverified_isbn=d["isbn"], isbn=[])
    d["isbn"] = list(dict.fromkeys([*d["isbn"], *([proof["isbn"]] if proof.get("isbn") else [])]))
    base = pm.basic({**r, **d})
    card = pm.select(cards, base, f["text"], d["series"] + proof.get("author", ""))
    press = pm.publisher_identity(v, primary, base, proof)
    # 对历史地区表的新增配对仍待原复核。这里只核对现行文件，不写回选用表。
    d["alert"] = [x["reason"] for x in alerts if not pm.historical_relation(v, x, press, term)]
    d["prior_relations"] = len(alerts) - len(d["alert"])
    if press:
        d["publisher_reference"] = press
    independent = (
        not cards.get(base)
        and bool(press)
        and proof.get("edition") == "2022"
        and proof.get("author")
        and proof.get("printing")
        and proof.get("press_revision") is True
    )
    extra = None
    if not cards.get(base) and not independent and approvals and proof.get("revision_row"):
        extra = pm.revision_identity(v, base, proof, items, approvals)
    if not cards.get(base) and not independent and not extra and proof.get("selection_row"):
        extra = pm.selection_identity(v, base, proof, term, regions, items)
    d["base"] = base
    d["regions"] = [] if independent or extra else pm.related(regions, base, card)
    if card and not (f["old"] and d["origin"] and not card["origin"]):
        row["book_key"] = card["book_key"]
        d.update(
            card=card["id"],
            reader=card["source_ref"],
            official_title=card["title"],
            label=card["label"],
            editor=card["editor"],
        )
        if card.get("aliases"):
            d["aliases"] = card["aliases"]
        if card.get("publisher_basis"):
            d.update(
                reported_publisher=card["reported_publisher"], publisher_basis=card["publisher_basis"]
            )
    elif independent:
        d.update(
            press_only=True, official_title=press["title"], reader=press["page"], editor=proof["author"]
        )
        row["book_key"] = dump((*base, proof["isbn"]))
    elif extra:
        d.update(
            revision_only=True,
            revision_reference=extra,
            official_title=extra["title"],
            reader=extra["page"],
            editor=proof["author"],
        )
        if extra.get("layer"):
            d.update(
                selection_only=True,
                regions=[x for x in pm.related(regions, base) if x["id"] == extra["row_id"]],
            )
        row["book_key"] = dump((*base, extra["target"]))
    elif pm.usable(base):
        row["book_key"] = dump((*base, d["origin"])) if d["origin"] else dump(base)
    if f["old"] and not f["conflict"]:
        d["reasons"] = [proof.get("basis") or "书内发现前一轮课标或实验版标记"]
        return dict(row, tier="P2", state="older")
    reasons = []
    if collation:
        d["collation"] = collation
        if collation["earlier"]:
            from .collation import page_review

            checks = page_review(v, primary, collation, proof)
            if checks:
                d["checked_differences"] = checks
            else:
                reasons.append("有较早正文命中，需查对照中的更新整册")
        elif not collation["later"]:
            from .collation import full_review

            checks = full_review(v, primary, collation, proof, comparison_entry, term)
            if checks:
                d["visual_checks"] = checks
            else:
                reasons.append("已知存在正文改动，本件尚未解析出可核对文字")
    if f["conflict"] or any(x["applicable"] and x["publisher"] and pm.basic(x) != base for x in items):
        reasons.append("同一原件的身份或版本证据冲突")
    if not card and not independent and not extra:
        reasons.append("未唯一对应当季国家平台修订版")
    if not f["latest"]:
        reasons.append("缺少书内本轮课标或审定依据")
    if not proof.get("identity"):
        reasons.append("书名、出版者和册次待核")
    if r["technical"] != "passed" or r["blocking"] or r["path"] != object_path(primary, "pdf"):
        reasons.append("技术检查未通过")
    for item in items:
        claim = item["d"].get("reported_book_publisher")
        if claim and pm.house(claim) != pm.house(item["d"].get("book_publisher")):
            if (
                proof.get("publisher_checked") is not True
                or not proof.get("comparison")
                or pm.house(proof.get("publisher")) != d["publisher"]
            ):
                reasons.append("第三方列出的合出单位与修订目录不一致，需核书内署名")
        expected = item["d"].get("expected_pages")
        if expected and expected != r["pages"]:
            reasons.append("原始清单登记页数不符")
        expected_hash = item["d"].get("expected_hash") or ""
        if len(expected_hash) == 64 and expected_hash != primary:
            reasons.append("原始清单登记的摘要不符")
    if d["alert"]:
        reasons.append("另有缺页、完整性或人工冲突记录")
    reasons.extend(page_quality(a, proof))
    d["reasons"] = list(dict.fromkeys(reasons))
    return dict(
        row,
        tier="P1" if reasons else "P0",
        state=("held" if not f["latest"] or f["conflict"] else "review") if reasons else "current",
    )


def rank(entry):
    d = entry["detail"]
    s = d.get("sequence") or {}
    stamp = impressions.stamp(d["proof"]) or (0, 0, 0, 0)
    return (
        tuple(-p for p in stamp),
        -bool(d["proof"].get("comparison")),
        -bool(d["proof"].get("preferred")),
        -bool(d.get("isbn")),
        -s.get("hits", 0) / max(d["pages"], 1),
        entry["hash"],
    )


def compute(v, term):
    from . import collation, reading_links, revision

    approvals = revision.indexes(v)
    comparison_keys = collation.catalog(v)
    text_checks = collation.latest(v)
    cards = pm.goals(v, term)
    try:
        reading = reading_links.current(v, term, cards)
        link_error = ""
    except (ConfigurationError, OSError, ValueError) as exc:
        reading = {}
        link_error = str(exc)[:180]
    from . import catalog_files

    catalog_error = ""
    try:
        lookup = {
            reading[g["id"]]["platform_id"]: dict(g, reading=reading[g["id"]])
            for seq in cards.values()
            for g in seq
            if g["id"] in reading
        }
        menu = catalog_files.saved(v, term, lookup)
    except (ConfigurationError, OSError, ValueError) as exc:
        menu = {}
        catalog_error = str(exc)[:180]
    regions = pm.references(v, term)
    proofs = {}
    for r in v.sql("SELECT hash,detail FROM priority_proof ORDER BY recorded,id"):
        proofs[r["hash"]] = parse(r["detail"])
    issues = defaultdict(list)
    for r in v.sql("""SELECT hash,reason,target_id,candidate_id,evidence FROM review WHERE state='open' AND hash IS NOT NULL
                AND (category IN ('excerpt','integrity','sample','corrupt')
                    OR (category='conflict' AND (severity=0 OR reason LIKE '书内版次%')))"""):
        issues[r["hash"]].append(dict(r))
    retired = {r["hash"]: dict(r) for r in v.sql("SELECT * FROM priority_retired WHERE state='removed'")}
    rows = []
    by_key = defaultdict(list)
    for r, group in sources(v):
        sha = r["sha"]
        if sha in retired:
            continue
        proof = proofs.get(sha, {})
        matched = text_checks.get(sha)
        entry = comparison_keys.get(
            pm.basic(
                {
                    **r,
                    "series": proof.get("series") or r["series"],
                    "publisher": r["publisher"] or proof.get("publisher"),
                }
            )
        )
        if entry and (
            not matched
            or matched.get("snapshot") != v.meta("priority.collation")
            or matched.get("label") != entry["label"]
        ):
            matched = dict(
                state="unknown",
                label=entry["label"],
                earlier=0,
                later=0,
                total=len(entry["groups"]),
                old_pages=[],
                new_pages=[],
                url="",
                pending=True,
            )
        item = check(v, r, group, cards, regions, proof, issues[sha], term, matched, approvals, entry)
        d = item["detail"]
        if "base" in d:
            d["national"] = revision.match(approvals, d["base"], d.get("editor"))
            authors = {x["author"] for x in d["national"]}
            for ref in d["regions"]:
                if (
                    authors
                    and ref["author"]
                    and not any(norm(ref["author"]) in norm(s) for s in authors)
                ):
                    ref["difference"] = "地方表主编与国家修订目录不同，不能作当季版次证明"
        rows.append(item)
        if item["detail"].get("card"):
            by_key[item["book_key"]].append(item)
    goals = []
    for group in cards.values():
        for card in group:
            candidates = by_key[card["book_key"]]
            current = sorted([i for i in candidates if i["tier"] == "P0"], key=rank)
            for extra in current[1:]:
                a, b = extra["detail"], current[0]["detail"]
                a.update(same_as=current[0]["hash"])
                if impressions.region(a, b, extra["hash"]):
                    extra.update(tier="P2", state="older")
                    a.update(earlier_print=True, reasons=["同范围已有较新印本，已核对两册版权页"])
                else:
                    extra.update(tier="P1", state="held")
                    a.update(reasons=["同册另有已核整本，保留不同来源"])
            if current:
                for alt in candidates:
                    d = alt["detail"]
                    if (
                        alt["tier"] == "P1"
                        and d["reasons"]
                        in (
                            ["有较早正文命中，需查对照中的更新整册"],
                            ["已知存在正文改动，本件尚未解析出可核对文字"],
                        )
                        and impressions.verified_pair(alt, current[0])
                    ):
                        alt.update(tier="P2", state="older")
                        d.update(
                            earlier_print=True,
                            same_as=current[0]["hash"],
                            reasons=["同一书系、主编和书号已有核过版权页的较新印本"],
                        )
                    elif (
                        alt["tier"] == "P1"
                        and d["reasons"] == ["有较早正文命中，需查对照中的更新整册"]
                        and impressions.revised_text(alt, current[0])
                    ):
                        alt.update(tier="P2", state="older")
                        d.update(
                            earlier_text=True,
                            same_as=current[0]["hash"],
                            reasons=["同书号已有逐处核过改文的较新整本"],
                        )
            state = (
                "current"
                if current
                else "review"
                if any(x["tier"] == "P1" for x in candidates)
                else "missing"
            )
            details = {
                k: card.get(k)
                for k in (
                    "title",
                    "publisher",
                    "subject",
                    "stage",
                    "label",
                    "source_ref",
                    "system",
                    "grade",
                    "volume",
                    "series",
                    "reported_publisher",
                    "publisher_basis",
                    "aliases",
                )
            }
            details.update(
                reading=reading.get(card["id"]),
                editor=card["editor"],
                current=current[0]["hash"] if current else "",
                candidates=[x["hash"] for x in candidates if x["tier"] != "P2"],
                regions=pm.related(regions, pm.basic(card), card),
                national=revision.match(approvals, pm.basic(card), card["editor"]),
            )
            if listing := menu.get(card["id"]):
                record = parse(v.meta(catalog_files.receipt_key(term, listing))) or {}
                details["spec"] = dict(
                    catalog_files.ref_info(listing),
                    status=catalog_files.status(v, term, listing),
                    sha=record.get("sha"),
                )
            goals.append(
                dict(card_id=card["id"], book_key=card["book_key"], state=state, detail=details)
            )
    extras = {}
    for x in sorted(
        (
            x
            for x in rows
            if x["tier"] == "P0" and (x["detail"].get("press_only") or x["detail"].get("revision_only"))
        ),
        key=rank,
    ):
        if x["book_key"] in extras:
            x.update(tier="P1", state="held")
            x["detail"].update(reasons=["同版另有已核整本，保留不同来源"], same_as=extras[x["book_key"]])
        else:
            extras[x["book_key"]] = x["hash"]
    revised = sum(1 for x in rows if x["tier"] == "P0" and x["detail"].get("revision_only"))
    local = sum(1 for x in rows if x["tier"] == "P0" and x["detail"].get("selection_only"))
    stats = {
        "assets": len(rows),
        "goals": len(goals),
        "removed": len(retired),
        "publisher_extra": len(extras) - revised,
        "revision_extra": revised - local,
        "selection_extra": local,
        "also_listed": sum(len(g["detail"]["aliases"] or []) for g in goals),
        "reading_links": len(reading),
        "reading_error": link_error,
        "menu_count": len(menu),
        "menu_error": catalog_error,
        "tiers": dict(Counter(x["tier"] for x in rows)),
        "coverage": dict(Counter(x["state"] for x in goals)),
        "subjects": {
            s: dict(Counter(g["state"] for g in goals if subject(g["detail"]["subject"]) == s))
            for s in MAIN
        },
    }
    return rows, goals, stats


def rebuild(v, term):
    from .priority_jobs import activate

    activate(v, term)
    items, goals, stats = compute(v, term)
    if (
        stats["tiers"].get("P0", 0)
        != stats["coverage"].get("current", 0)
        + stats["publisher_extra"]
        + stats["revision_extra"]
        + stats["selection_extra"]
    ):
        raise ConfigurationError("同一册出现了多份当前版")
    previous = v.meta("priority.build")
    if not goals and previous and v.scalar("SELECT 1 FROM priority_goal WHERE build=?", (previous,)):
        raise ConfigurationError("国家平台书目为空，继续使用原有索引")
    build = uid()
    with v.db:
        v.add("priority_build", id=build, term=term, built=now(), stats=dump(stats))
        for table, entries in (("priority_item", items), ("priority_goal", goals)):
            for row in entries:
                v.add(table, build=build, **{**row, "detail": dump(row["detail"])})
        v.setmeta("priority.build", build)
        v.event("priority.build", build, previous=previous, stats=stats)
    return dict(build=build, **stats)


def accept_layout(v, sha, blanks, basis, operator):
    """仅复核与读图记录完全相同的排版留白。未改变卷次、身份或其他阻断原因。"""
    r = v.one("SELECT * FROM asset WHERE hash=? AND technical='passed' AND format='pdf'", (sha,))
    if (
        not r
        or not r["blocking"]
        or not basis.strip()
        or not blanks
        or not operator.strip()
        or r["path"] != object_path(sha, "pdf")
        or digest(v.file(r["path"])) != sha
    ):
        raise ConfigurationError("缺少完整 PDF 或留白复核说明")
    x = parse(r["evidence"])
    a = pc.cached(v.file(r["path"]), pc.cache_path(v, sha), sha, r["pages"])
    check = parse(
        v.scalar("SELECT detail FROM priority_proof WHERE hash=? ORDER BY recorded DESC LIMIT 1", (sha,))
    )
    flags = ("sizes", "duplicates", "ocr_error", "printed_conflict", "toc_warnings", "visual_toc")
    if (
        not a
        or a["issues"]
        or a["repaired"]
        or a["duplicates"]
        or a["rendered"] != r["pages"]
        or a["blank"] != list(blanks)
        or x["blank"] != list(blanks)
        or any(x.get(k) for k in flags)
        or not (check.get("ordered") and check.get("complete") and check.get("identity"))
        or check.get("conflict")
        or check.get("missing")
    ):
        raise ConfigurationError("留白位置不一致或存在其他异常")
    alert = v.one(
        "SELECT id,evidence FROM review WHERE hash=? AND category='pages' AND state='open'", (sha,)
    )
    if not alert or parse(alert["evidence"]).get("pages") != list(blanks):
        raise ConfigurationError("缺少相同页序的复核项")
    proof = dict(
        operator=operator,
        basis=basis,
        pages=list(blanks),
        original=x.get("completeness"),
        review=alert["id"],
        checked=now(),
    )
    x.update(blocking=False, layout_check=proof, completeness="已逐页核验书内排版留白")
    with v.db:
        v.add(
            "assessment",
            id=uid(),
            hash=sha,
            checked=now(),
            rule="pdf.layout",
            state="passed",
            evidence=dump(proof),
            run_id=v.run_id,
        )
        v.sql("UPDATE asset SET evidence=?,blocking=0,checked=? WHERE hash=?", (dump(x), now(), sha))
        v.update("review", alert["id"], state="resolved", updated=now())
        v.event("priority.checked_layout", sha, **proof)
