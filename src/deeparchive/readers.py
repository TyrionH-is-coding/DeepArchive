"""将读取候选与实际可下载的正文分离。允许多个学期复用同一入口。"""

import csv
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from .catalog import metadata, pubname
from .fetch import Response, allowed
from .portal import SITES, group, platform_id
from .resolve import _module
from .sources import candidate, policy_for, snapshot
from .storage import ConfigurationError, atomic, digest, dump, key, now, parse
from .verify import isbn_valid, norm


def title_key(title):
    return re.sub(r"^\(根据\d{4}年版课程标准修订\)", "", norm(title)).translate(
        str.maketrans("", "", "·•．")
    )


def read_seed(v, path, expected=None):
    path = Path(path)
    if not path.is_file() or path.suffix.lower() != ".csv" or path.stat().st_size > 16 * 1024**2:
        raise ConfigurationError("逐册清单需要本机 UTF-8 CSV")
    sha = digest(path)
    if expected and sha.lower() != expected.lower():
        raise ConfigurationError("清单 SHA-256 与预期不符")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        required = "title_raw kind source_ref seed_id reader_url stage subject volume publisher import_as affects_denominator".split()
        if not set(required) <= set(fields) or len(set(fields)) != len(fields):
            raise ConfigurationError("缺少逐册字段或列名重复")
        rows = list(reader)
    p = policy_for(v, "PEP-READ")
    seen = set()
    for line, r in enumerate(rows, 2):
        code = platform_id(r.get("reader_url") or "")
        q = urlsplit(r.get("source_ref") or "")
        if (
            None in r
            or None in r.values()
            or any(not r[k].strip() for k in required)
            or not code
            or r["seed_id"] != "PEP-" + code
            or code in seen
            or r["kind"] not in ("student_textbook", "student")
            or r["import_as"] != "candidate_only"
            or r["affects_denominator"].lower() != "false"
            or r.get("pdf_url")
            or r.get("edition_match") not in ("", None, "unverified")
            or (
                r.get("publisher_list_page")
                and not re.fullmatch(r"[1-9][0-9]{0,5}", r["publisher_list_page"])
            )
            or pubname(r["publisher"]) != "人民教育出版社"
            or q.scheme != "https"
            or q.netloc != "jc.pep.com.cn"
            or not allowed(r["reader_url"], p)
            or not allowed(r["source_ref"], p)
            or group(r["source_ref"]) != (r["stage"], r["subject"])
        ):
            raise ConfigurationError(f"第 {line} 行不是唯一、安全的出版社候选")
        if r.get("price_source"):
            if not all(
                r.get(k, "").isdigit() for k in ("price_row", "price_pdf_page", "price_appendix")
            ) or not r["price_source"].startswith("https://"):
                raise ConfigurationError(f"第 {line} 行核价定位字段不完整")
        seen.add(code)
    if not rows:
        raise ConfigurationError("清单为空")
    return sha, rows


def field_values(card):
    data = metadata(dict(title=card["title"], publisher=card["publisher"], subject=card["subject"]))
    system = norm(card["system"]).replace("•", "").replace("·", "")
    if "五四" in system:
        data["system"] = "五四"
    elif "六三" in system or system in ("小学", "初中"):
        data["system"] = "六三"
    if "高中" in card["stage"]:
        data["stage"] = "普通高中"
    elif card["stage"] in ("小学", "初中") and data["stage"] in ("义务教育", None):
        data["stage"] = card["stage"]
    if m := re.search(r"(\d{4})年版课程标准", norm(card["title"])):
        data["standard_year"] = m[1]
    return data


def entry_key(card):
    return (
        card.get("platform_id")
        or card.get("url")
        or key(
            title_key(card["title"]),
            card["publisher"],
            card["system"],
            card["subject"],
            card.get("filters"),
            *([card["size"]] if card.get("size") else []),
        )
    )


def seed_card(r):
    return dict(
        title=r["title_raw"],
        url=r["reader_url"],
        platform_id=platform_id(r["reader_url"]),
        publisher=r["publisher"],
        system=r.get("school_system_view") or r["stage"],
        stage=r["stage"],
        subject=r["subject"],
        volume=r["volume"],
        source_ref=r["source_ref"],
    )


def write_card(v, batch, sid, term, snap, line, pos, card, observation, mode):
    entry = entry_key(card)
    ident = key(term, sid, entry)
    existing = v.one("SELECT * FROM reader_card WHERE id=?", (ident,))
    pub = pubname(card["publisher"])
    details = field_values(card)
    if not existing:
        url = card.get("url") or card["source_ref"]
        cid = v.scalar(
            "SELECT id FROM candidate WHERE source_id=? AND url=? AND role='reader' AND title=?",
            (sid, url, card["title"]),
        )
        if not cid and card.get("platform_id"):
            cid = v.scalar(
                "SELECT id FROM candidate WHERE source_id=? AND url=? AND role='reader'", (sid, url)
            )
        cid = cid or candidate(
            v,
            sid,
            url,
            card["title"],
            "student",
            "reader",
            term,
            page=card["source_ref"],
            snap=snap,
            access="viewer_only",
            state="located",
            detail={"platform_id": card.get("platform_id"), "reader_only": True},
        )
        v.add(
            "reader_card",
            id=ident,
            term=term,
            source_id=sid,
            entry_key=entry,
            platform_id=card.get("platform_id") or None,
            candidate_id=cid,
            source_ref=card["source_ref"],
            reader_url=card["url"] or None,
            title=card["title"],
            publisher=pub,
            stage=card["stage"],
            subject=card["subject"],
            volume=card.get("volume") or details.get("module") or details["volume"],
            system=card["system"],
            fields=dump(details),
        )
        v.add("reader_search", card_id=ident, state="queued")
    elif (
        title_key(existing["title"]) != title_key(card["title"])
        or existing["publisher"] != pub
        or existing["subject"] != card["subject"]
    ):
        v.issue(
            "identity",
            "同平台编号的题名、出版社或学科变化，保留两次记录",
            candidate=existing["candidate_id"],
            entry=entry,
            observed=card,
            previous=existing["title"],
            batch=batch,
        )
    v.add(
        "reader_evidence",
        batch_id=batch,
        line=line,
        position=pos,
        card_id=ident,
        observed=dump(observation),
    )
    if mode != "seed" and card.get("reader", {}).get("viewer_available") is True:
        v.update("reader_card", ident, viewer_available=1)
    return ident


def save_batch(v, sid, term, path, sha, mode, summary, entries, trace=None):
    bid = trace or key(sid, term, mode, sha)
    previous = v.one("SELECT * FROM discovery_batch WHERE id=?", (bid,))
    if previous:
        if previous["sha"] != sha or previous["term"] != term:
            raise ConfigurationError("批次校验冲突")
        return dict(batch=bid, added=0, duplicate=True, **summary)
    # 快照按内容寻址。整个批次的候选、证据和后续任务同一事务提交。
    if digest(path) != sha:
        raise ConfigurationError("写入前发现来源变更")
    target = v.file(f"snapshots/{sha}{path.suffix.lower()}")
    if not target.exists():
        v.room(path.stat().st_size)
        atomic(target, path.read_bytes())
    if digest(target) != sha:
        raise ConfigurationError("快照字节校验失败")
    before = v.scalar("SELECT count(*) FROM reader_card")
    with v.db:
        v.sql("SAVEPOINT reader_import")
        policy = policy_for(v, sid)
        url = ("local://reader-seed/" + sha) if mode == "seed" else policy["url"] + "#dom-" + trace
        snap, _ = snapshot(
            v,
            policy,
            url,
            Response("saved", url, target, sha, target.stat().st_size),
            "本地逐册候选" if mode == "seed" else policy["agency"] + " 可见目录",
            dict(mode=mode, trace=trace),
        )
        v.add(
            "discovery_batch",
            id=bid,
            term=term,
            source_id=sid,
            mode=mode,
            snapshot_id=snap,
            sha=sha,
            checked=now(),
            summary=dump(summary),
        )
        for line, pos, card, obs in entries:
            write_card(v, bid, sid, term, snap, line, pos, card, obs, mode)
        if sid == "WX-SC":
            v.update(
                "source",
                sid,
                checked=now(),
                status="saved" if entries else "failed",
                success=now() if entries else v.scalar("SELECT success FROM source WHERE id=?", (sid,)),
                next_check=now(days=policy.get("days", 7)),
                error=None if entries else "目录没有可保存的书目",
            )
        added = v.scalar("SELECT count(*) FROM reader_card") - before
        v.event("discovery.import", bid, source=sid, mode=mode, term=term, added=added)
        v.sql("RELEASE reader_import")
    return dict(batch=bid, added=added, duplicate=False, **summary)


def import_seed(v, path, term, *, apply=False, expected=None):
    sha, rows = read_seed(v, path, expected)
    cards = [seed_card(r) for r in rows]
    summary = dict(
        sha256=sha,
        entries=len(rows),
        price_refs=sum(bool(r.get("price_source")) for r in rows),
        price_files=len(set(r["price_source"] for r in rows if r.get("price_source"))),
        denominator_delta=0,
        verified_delta=0,
        assets_delta=0,
        download_jobs_delta=0,
    )
    existing = {
        r["entry_key"]
        for r in v.sql(
            "SELECT entry_key FROM reader_card WHERE source_id='PEP-READ' AND term=?", (term,)
        )
    }
    delta = sum(entry_key(c) not in existing for c in cards)
    if not apply:
        return dict(preview=True, new_cards=delta, **summary)
    return save_batch(
        v,
        "PEP-READ",
        term,
        Path(path),
        sha,
        "seed",
        summary,
        [(i, 0, c, r) for i, (c, r) in enumerate(zip(cards, rows, strict=True), 2)],
    )


def read_trace(v, trace, term):
    if not re.fullmatch("[0-9a-f-]{36}", trace):
        raise ConfigurationError("浏览批次编号非法")
    path = v.file(f"state/discovery/{trace}.jsonl")
    seal = path.with_suffix(".sha256")
    if not seal.exists() or not path.is_file():
        raise ConfigurationError("浏览记录尚未结束")
    sha = digest(path)
    if seal.read_text("ascii").strip() != sha:
        raise ConfigurationError("浏览记录校验失败")
    rows = [parse(s) for s in path.read_text("utf8").splitlines()]
    if (
        not rows
        or rows[0].get("event") != "start"
        or rows[-1].get("event") != "end"
        or rows[0].get("term") != term
        or rows[0].get("trace") != trace
        or rows[0].get("site") not in SITES
        or rows[0].get("scope") not in ("focus", "all")
        or rows[0].get("seeds_read") != 0
        or rows[0].get("index_rows_before") != 0
        or rows[-1].get("counts") != dict(Counter(r["event"] for r in rows[:-1]))
    ):
        raise ConfigurationError("不是该学期完整的独立发现记录")
    return path, sha, rows


def merge_trace(v, trace, term):
    path, sha, rows = read_trace(v, trace, term)
    sid = SITES[rows[0]["site"]]
    policy = policy_for(v, sid)
    interrupted = rows[-1].get("interrupted", False)
    mode = "probe" if interrupted else rows[0]["scope"]
    pages = [r for r in rows if r["event"] == "page"]
    entries = []
    for line, r in enumerate(rows, 1):
        if r["event"] != "page" or (r.get("reason") and r["reason"] != "卡片重复或字段不全"):
            continue
        if not allowed(r["url"], policy):
            raise ConfigurationError("目录超出白名单")
        for pos, c in enumerate(r["cards"], 1):
            if c["url"] and (
                not allowed(c["url"], policy) or c.get("platform_id") != platform_id(c["url"])
            ):
                raise ConfigurationError("阅读地址不符合登记的范围")
            if not c["title"] or not c["publisher"]:
                continue
            card = dict(c, source_ref=r["url"], filters=r["selected"])
            if sid == "PEP-READ" and mode == "focus" and r["requested"] != c["stage"]:
                continue
            entries.append((line, pos, card, dict(card=card, page=r["number"], checked=r["checked"])))
    summary = dict(
        entries=len(entries),
        distinct=len({entry_key(c) for _, _, c, _ in entries}),
        pages=len(pages),
        anchors=sum(p["anchors"] for p in pages),
        visible=sum(len(p["cards"]) for p in pages),
        turns=sum(r.get("number", 1) > 1 and not r.get("reason") for r in pages),
        warnings=sum(bool(r.get("reason") or r.get("error")) for r in rows),
        opened=sum(bool(r.get("viewer_available")) for r in rows if r["event"] == "reader"),
        steps=rows[-1]["counts"],
        seed_reads=0,
        interrupted=interrupted,
    )
    return save_batch(v, sid, term, path, sha, mode, summary, entries, trace)


SPECIAL = re.compile(
    "盲文|低视力|大字|盲校|聋校|培智|体育运动学校|少数民族|特教|特殊教育|实验部分|数学实验|教辅|同步练习|配套手册|教师用书|教学用书|活动手册|学生用图册|习题册|实验册"
)


def category(r):
    text = norm("".join(str(r.get(k) or "") for k in ("title", "variant", "system")))
    return tuple(sorted(set(SPECIAL.findall(text))))


def compatible(a, b, *, required_publisher=True):
    """能安全保留为同书线索的最小条件。绝不据此把版本改为已核。"""
    if not a or not b or not a.get("subject") or norm(a.get("subject")) != norm(b.get("subject")):
        return False
    if required_publisher and (
        not a.get("publisher") or pubname(a["publisher"]) != pubname(b.get("publisher"))
    ):
        return False
    if category(a) != category(b):
        return False
    for name in ("isbn", "system", "series", "standard_year", "edition", "printing", "revision_year"):
        if a.get(name) and b.get(name) and norm(a[name]) != norm(b[name]):
            return False
    for name in ("stage",):
        x, y = (norm(w.get(name)).replace("普通高中", "高中") for w in (a, b))
        if x and y and x != y and "义务教育" not in (x, y):
            return False
    primary = norm(a.get("title"))
    other = norm(b.get("title"))
    if ("课程标准实验" in primary) != ("课程标准实验" in other) and (a.get("module") or b.get("module")):
        return False
    for p in (r"[一二三四五六七八九]年级起点", "[ab]版", "全国版|北京版", "简谱|五线谱"):
        if re.findall(p, primary) != re.findall(p, other):
            return False

    def module(x):
        return _module(x.get("module")) or _module(x.get("title")) or _module(x.get("volume"))

    x, y = module(a), module(b)
    # 书号可缩小查找范围。录错书号、同一套书号及新旧模块仍须检查显式冲突。
    if a.get("grade") and b.get("grade") and norm(a["grade"]) != norm(b["grade"]):
        return False
    if a.get("volume") and b.get("volume") and norm(a["volume"]) != norm(b["volume"]):
        if not x or x != y or not x[1]:
            return False
    if x or y:
        return bool(x and x[1] and x == y)
    if a.get("isbn") and a.get("isbn") == b.get("isbn") and isbn_valid(a["isbn"]):
        return True
    if not a.get("grade") or a["grade"] != b.get("grade"):
        return False
    return bool(a.get("volume") and norm(a["volume"]) == norm(b.get("volume")))


def link_index(v, term, lib=None):
    from .query import Library

    lib = lib or Library(v)
    targets = defaultdict(list)
    for tid, item in lib.items.items():
        if (
            item["kind"] == "student"
            and any(e["term"] == term for e in item["evidence"])
            and item["scope"] in {"national_course", "special", "publisher_listing", "price_listing"}
        ):
            targets[pubname(item["publisher"]), item["subject"]].append((tid, item))
    previous = {
        (r["card_id"], r["target_id"])
        for r in v.sql(
            """SELECT l.* FROM reader_target l
        JOIN reader_card c ON c.id=l.card_id WHERE c.term=?""",
            (term,),
        )
    }
    current = set()
    for c in v.all("SELECT * FROM reader_card WHERE term=?", (term,)):
        fields = parse(c["fields"])
        for tid, t in targets[c["publisher"], fields.get("subject")]:
            if ("特殊" in c["system"] or any(s in c["system"] for s in ("盲校", "聋校", "培智"))) != (
                t["scope"] == "special"
            ):
                continue
            if compatible(fields, t):
                current.add((c["id"], tid))
    added = current - previous
    # 此表仅含派生关系。旧批次的观察、人工结论和各次检索时的关系另存。
    if previous - current:
        v.db.executemany(
            "DELETE FROM reader_target WHERE card_id=? AND target_id=?", sorted(previous - current)
        )
        v.event("reader.links.refreshed", term, expired=sorted(previous - current))
    v.db.executemany(
        "INSERT INTO reader_target VALUES(?,?,?)",
        [(cid, tid, "同季目录的出版者、学科和册次相符，不确认选用或版次") for cid, tid in sorted(added)],
    )
    return len(added)


def diff(v, term):
    def collected(site, mode):
        batch = v.one(
            "SELECT * FROM discovery_batch WHERE source_id=? AND term=? AND mode=? ORDER BY checked DESC LIMIT 1",
            (site, term, mode),
        )
        if not batch:
            return {}, {}
        return batch, {
            row["entry_key"]: dict(row, obs=parse(row["observed"]))
            for row in v.sql(
                """
            SELECT c.*,e.observed FROM reader_evidence e JOIN reader_card c ON c.id=e.card_id
            WHERE e.batch_id=? ORDER BY e.line,e.position""",
                (batch["id"],),
            )
        }

    seed, refs = collected("PEP-READ", "seed")
    focus, hits = collected("PEP-READ", "focus")
    other, nat = collected("NAT-01", "focus")
    attempts = defaultdict(list)
    failures = {}
    for src in v.all(
        """SELECT b.mode,s.path FROM discovery_batch b JOIN snapshot s ON s.id=b.snapshot_id
               WHERE b.source_id='PEP-READ' AND b.term=? AND (b.id=? OR b.mode='probe') ORDER BY b.checked""",
        (term, focus.get("id")),
    ):
        for raw in v.file(src["path"]).read_text("utf8").splitlines():
            r = parse(raw)
            if r["event"] == "reader":
                attempts[platform_id(r["url"])].append(r)
            elif src["mode"] == "focus" and (r.get("reason") or r["event"] == "error"):
                failures[(r.get("requested"), r.get("subject"))] = r.get("reason") or r.get("step")
    peers = {
        (title_key(n["obs"]["card"]["title"]), pubname(n["obs"]["card"]["publisher"])): n
        for n in nat.values()
    }
    inspections = {}
    for row in v.sql(
        """SELECT checked,evidence,reason,next_check FROM search_record
                WHERE term=? AND subject_type='inspection' AND ref='NAT-01' ORDER BY checked""",
        (term,),
    ):
        info = parse(row["evidence"])
        if info.get("card_id"):
            inspections[info["card_id"]] = dict(
                info, checked=row["checked"], error=row["reason"], next_check=row["next_check"]
            )
    tariffs = {
        (r["card_id"], r["url"], r["sheet"], str(r["page"]), r["serial"]): r
        for r in v.all(
            """SELECT l.*,s.hash,s.url,t.sheet,t.page,t.serial,t.price FROM tariff_link l
                JOIN tariff t ON t.id=l.tariff_id JOIN snapshot s ON s.id=t.snapshot_id
                WHERE t.active=1 AND t.term=? AND l.verdict='verified_row'""",
            (term,),
        )
    }
    for k in dict.fromkeys([*refs, *hits]):
        ref = refs.get(k, {}).get("obs", {})
        c = hits.get(k, {}).get("obs", {})
        raw = c.get("card", {})
        info = hits.get(k) or refs[k]
        title = raw.get("title") or ref["title_raw"]
        result = "自动发现"
        reason = ""
        if not ref:
            result = "新发现"
        elif not raw:
            reason = (
                failures.get((ref["stage"], ref["subject"]))
                or failures.get((None, None))
                or ("尚未执行空索引测试" if not focus else "")
            )
            result = "未能访问" if reason else "仅种子可见"
        elif (
            title_key(title) != title_key(ref["title_raw"])
            or raw["url"] != ref["reader_url"]
            or c["page"] != int(ref.get("publisher_list_page") or c["page"])
            or raw["subject"] != ref["subject"]
        ):
            result = "来源变化"
            reason = "当前题名、入口、页次或学科与清单不一致"
        visited = attempts.get(k, [])
        opened = next((r for r in reversed(visited) if r.get("viewer_available")), None)
        ev = opened or (visited[-1] if visited else {})
        linked = v.all("SELECT target_id FROM reader_target WHERE card_id=?", (info["id"],))
        external = peers.get((title_key(title), info["publisher"]), {})
        national = external.get("obs", {}).get("card", {})
        national_click = national.get("reader") or inspections.get(external.get("id"), {})
        price = tariffs.get(
            (
                info["id"],
                ref.get("price_source"),
                "附件" + str(ref.get("price_appendix")),
                ref.get("price_pdf_page"),
                ref.get("price_row"),
            ),
            {},
        )
        error = (
            " · ".join(s for s in (ev.get("reader_title"), ev.get("error")) if s) if not opened else ""
        )
        yield dict(
            platform_id=k,
            title=title,
            stage=info["stage"],
            subject=info["subject"],
            publisher=info["publisher"],
            result=result,
            reason=reason,
            source_ref=info["source_ref"],
            catalog_page=c.get("page"),
            reader_url=info["reader_url"],
            seed_title=ref.get("title_raw"),
            seed_page=ref.get("publisher_list_page"),
            seed_observation=ref.get("reader_check"),
            seed_pages=ref.get("observed_reader_total"),
            auto=bool(raw),
            seed=bool(ref),
            catalog_trace=focus.get("id"),
            smartedu_title=external.get("title"),
            smartedu_card=external.get("id"),
            smartedu_standard=parse(external.get("fields")).get("standard_year"),
            smartedu_reader=national_click.get("error"),
            smartedu_login=national_click.get("login_prompt"),
            smartedu_checked=national_click.get("checked"),
            smartedu_next_check=national_click.get("next_check"),
            smartedu_downloads=national_click.get("downloads"),
            smartedu_filter=external.get("source_ref"),
            smartedu_selection=external.get("obs", {}).get("card", {}).get("filters"),
            smartedu_trace=other.get("id"),
            reader_clicked=bool(visited),
            via=ev.get("via"),
            checked=ev.get("checked"),
            viewer_available=True if opened else None,
            displayed_pages=ev.get("pages"),
            reader_result=error
            or ("阅读器显示封面和页码" if opened else "仅见目录，未点击" if raw else "待查入口"),
            download_controls=ev.get("downloads"),
            pdf_available=info["pdf_available"],
            pdf_candidate=info["pdf_candidate"],
            price_source=ref.get("price_source"),
            price_sheet=ref.get("price_appendix"),
            price_page=ref.get("price_pdf_page"),
            price_row=ref.get("price_row"),
            price_check=price.get("verdict")
            or ("待核" if ref.get("price_source") else "本表无证据" if ref else "未查"),
            price_hash=price.get("hash"),
            price_observed=price.get("price"),
            price_checked=parse(price.get("corrected")).get("price"),
            price_review=price.get("corrected"),
            targets=[r["target_id"] for r in linked],
            affects_denominator=False,
            note="阅读器页数不证明 PDF 完整性，发行核价不证明当地选用或当季版次",
        )
