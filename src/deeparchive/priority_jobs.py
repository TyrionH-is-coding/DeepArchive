"""新版主科队列。对旧队列只改变调度状态，保留来源、尝试记录和断点。"""

import re
from collections import Counter

from . import community, community_index, engine
from .adoption import MAIN, subject
from .catalog import pubname
from .fetch import Traffic, make_client
from .resolve import _module
from .storage import ConfigurationError, Pause, atomic, dump, now, parse
from .verify import norm


def module(title):
    raw = norm(title)
    if m := re.search(r"中外历史纲要\(?([上下])", raw):
        return "必修" + m[1]
    unit = _module(raw)
    if unit and unit[1]:
        return "".join(unit)
    return ""


def series(text):
    if m := re.search(r"([ab])版", norm(text)):
        return m[1].upper() + "版"
    return ""


def key_high(item):
    text = item["title"]
    return (
        subject(item.get("subject")),
        pubname(item.get("publisher")),
        module(text),
        series(text + (item.get("series") or "")),
    )


def fingerprint(detail):
    """文件内容不变时，分支指向的新提交不会唤醒已处理或受限文件。"""
    return tuple((part.get("sha"), part.get("size")) for part in detail.get("parts", []))


def candidates(v, term, *, retry_network=True, repositories=()):
    """以已封存的候选为起点。手动请求可以重试连接故障，HTTP 限制保留原状态。"""
    pinned = {
        sid: parse(v.meta("community:" + sid)).get("commit")
        for sid in repositories or community_index.REPOS
    }
    seen = set()
    for row in v.sql("""SELECT c.source_id,c.detail FROM candidate c JOIN job j
        ON j.ref=c.id AND j.kind='download' WHERE c.access='community'
        AND (j.state IN ('done','superseded','restricted','quarantine') OR c.state IN ('local','retired','restricted'))"""):
        if row["source_id"] in pinned:
            seen.add((row["source_id"], fingerprint(parse(row["detail"]))))
    retired = {r[0] for r in v.sql("SELECT hash FROM asset WHERE technical='retired'")}
    for c in v.sql(
        """SELECT c.id,c.title,c.source_id,c.detail,j.id jid,j.state,c.term,j.error,j.next_check
        FROM candidate c JOIN job j ON j.ref=c.id AND j.kind='download' AND j.term=c.term
        WHERE c.kind='student' AND c.access='community' AND c.term=? AND c.role='full'
          AND j.state IN ('parked','paused','queued','running','failed')
          AND NOT EXISTS(SELECT 1 FROM priority_retired pr WHERE pr.state IN ('planned','removed') AND
                          EXISTS(SELECT 1 FROM acquisition ac WHERE ac.hash=pr.hash AND ac.candidate_id=c.id))
          """,
        (term,),
    ):
        sid = c["source_id"]
        if sid not in community_index.REPOS or not pinned.get(sid):
            continue
        if c["state"] == "failed" and (
            c["error"] not in community.TRANSPORT_ERRORS
            or (not retry_network and (c["next_check"] or "") > now())
        ):
            continue
        d = parse(c["detail"])
        if (
            d.get("commit") == pinned[sid]
            and not d.get("exclusion")
            and d.get("expected_hash") not in retired
            and fingerprint(d)
            and (sid, fingerprint(d)) not in seen
            and subject(d.get("subject")) in MAIN
        ):
            yield dict(c), d


def targeted(v, term, *, retry_network=True, repositories=()):
    from . import priority_match as pm
    from .catalog import metadata

    cards = pm.goals(v, term)
    regions = pm.references(v, term)
    current = {i["book_key"]: i["hash"] for i in v.sql("SELECT book_key,hash FROM priority_books")}
    previous = set()
    for p in v.sql("""SELECT ac.hash,c.source_id,c.detail FROM acquisition ac JOIN candidate c
              ON ac.candidate_id=c.id JOIN priority_books b ON b.hash=ac.hash WHERE c.access='community'"""):
        item = parse(p["detail"])
        previous.add((p["hash"], p["source_id"], item.get("git_path")))
    for c, d in candidates(v, term, retry_network=retry_network, repositories=repositories):
        title = c["title"]
        stage = pm.school(d.get("stage"))
        f = metadata({"title": title})
        fields = dict(
            title=title,
            subject=d["subject"],
            stage=stage,
            publisher=d["book_publisher"],
            series=d["series_label"],
            system=d.get("system"),
            grade=d.get("grade") or f["grade"],
            volume=d.get("volume") or f["volume"],
        )
        if not pm.accepts(fields):
            continue
        if stage == "高中":
            if "普通高中教科书" not in title or "实验教科书" in title:
                continue
        elif (
            "2022" not in title + (d.get("upstream_status") or "")
            and c["source_id"] != community_index.UNIFIED
            and not (c["source_id"] == community_index.SHANGHAI and d.get("use_year", "") >= "2024")
        ):
            continue
        base = pm.basic(fields)
        card = pm.select(cards, base, label=fields["series"] or "")
        if not card:
            continue
        held = current.get(card["book_key"])
        if held and (
            d.get("expected_hash") == held
            or not d.get("git_path")
            or (held, c["source_id"], d["git_path"]) not in previous
        ):
            continue
        matches = pm.related(regions, base, card)
        local = any(r["layer"] == "local_selection" and not r.get("difference") for r in matches)
        yield dict(
            cid=c["id"],
            job=c["jid"],
            title=title,
            subject=fields["subject"],
            stage=stage,
            publisher=base[1] if stage == "高中" else base[2],
            source=c["source_id"],
            module=base[2] if stage == "高中" else base[5],
            region=local,
            card=card["id"],
            retry=c["state"] == "failed",
            priority=3 if held else 1 if local else 2,
            bytes=d["expected_bytes"],
            reason="同一来源整册内容有变，需比较印次"
            if held
            else "地区选用表和国家平台"
            if local
            else "国家平台同社同册",
        )


def high_plan(v, term):
    return (r for r in targeted(v, term) if r["stage"] == "高中")


def plan(v, term, *, max_files=None, scheduled=False, repositories=()):
    choices = sorted(
        targeted(v, term, retry_network=not scheduled, repositories=repositories),
        key=lambda x: (
            x["priority"],
            x["retry"],
            x["source"] != community_index.NEW,
            MAIN.index(subject(x["subject"])),
            x["title"],
        ),
    )
    selected = {}
    for row in choices:
        selected.setdefault(row["card"], row)
    rows = list(selected.values())[:max_files]
    return dict(
        profile="priority",
        term=term,
        selected=len(rows),
        estimated_bytes=sum(r["bytes"] for r in rows),
        subjects=dict(Counter(r["subject"] for r in rows)),
        retries=sum(r["retry"] for r in rows),
        items=rows,
    )


def activate(v, term):
    if v.meta("priority.enabled") == "1":
        return
    if v.scalar("SELECT 1 FROM job WHERE state='running'"):
        raise Pause("仍有运行中的任务")
    pending = v.all(
        """SELECT id,source_id,kind,priority,ref,state,term FROM job
                   WHERE state IN ('queued','paused') AND term=?""",
        (term,),
    )
    atomic(v.file("state/discovery/parked-" + term + ".json"), dump(dict(at=now(), jobs=pending)))
    v.sql(
        "UPDATE job SET state='parked',updated=? WHERE term=? AND state IN ('queued','paused')",
        (now(), term),
    )
    v.setmeta("priority.enabled", 1)
    v.event("priority.activated", term, parked=len(pending))
    v.db.commit()


def collect(v, term, *, max_files=None, max_mib=None, offline=False, scheduled=False, repositories=()):
    if v.meta("priority.enabled") != "1":
        raise ConfigurationError("先建立主科索引")
    if scheduled and v.meta("paused") == "1":
        raise Pause("用户已暂停")
    if not scheduled:
        engine.operation(v, {"action": "resume"})
    engine.consume(v)
    if v.meta("paused") == "1":
        raise Pause("用户已暂停")
    batch = plan(v, term, max_files=max_files, scheduled=scheduled, repositories=repositories)
    items = batch.pop("items")
    selected = {x["cid"]: x["priority"] for x in items}
    if not selected:
        return batch
    t = Traffic(v.home, v.cfg, max_bytes=max_mib * 1024**2 if max_mib else None)
    with make_client(v.cfg) as client:
        ids = [x["source"] for x in items]
        bundles = [community.reload_index(v, sid) for sid in sorted(set(ids))]
        outcome = community.copy(v, term, bundles, client, t, offline=offline, selected=selected)
    return dict(**batch, **outcome, network_bytes=t.total)


def process_downloaded(v, term):
    """只核读已取得的主科学生整册。中断网络后不唤醒旧的全库队列。"""
    import contextlib

    from . import jobs, verify

    queue = v.all(
        """SELECT j.* FROM job j JOIN candidate c ON json_extract(j.payload,'$.candidate')=c.id
          WHERE j.kind='analyze' AND j.term=? AND j.state IN ('queued','paused')
          AND c.kind='student' AND c.role='full' AND (c.access='community'
              OR (c.access='public_download' AND json_extract(c.detail,'$.via') IN ('open_directory','keben','sun_library','catalog_files')))
          AND NOT EXISTS(SELECT 1 FROM priority_retired pr WHERE pr.hash=j.ref)
          ORDER BY j.priority,j.created""",
        (term,),
    )
    queue = [
        j
        for j in queue
        if subject(
            parse(
                v.scalar("SELECT detail FROM candidate WHERE id=?", (parse(j["payload"])["candidate"],))
            ).get("subject")
        )
        in MAIN
    ]
    if not queue:
        return {}
    jobs.start_run(v, term, dict(profile="priority", phase="analyze", offline=True), scoped=True)
    batch = jobs.Batches(v, lambda: None)
    counts = Counter()
    reason = None
    try:
        with contextlib.closing(verify.analysis_jobs(v, queue)) as stream:
            for j, prepared in stream:
                engine.consume(v)
                if v.meta("paused") == "1":
                    raise Pause("核读暂停")
                engine.execute(v, j, batch, prepared=prepared)
                counts[v.scalar("SELECT state FROM job WHERE id=?", (j["id"],))] += 1
        batch.flush()
    except BaseException as exc:
        reason = str(exc)[:180] or type(exc).__name__
        v.db.rollback()
        raise
    finally:
        v.sql("UPDATE job SET state='paused',lease=NULL WHERE state='running' AND run_id=?", (v.run_id,))
        jobs.close_run(
            v,
            term,
            dict(counts),
            reason=reason,
            selected={parse(j["payload"])["candidate"] for j in queue},
        )
    return dict(counts)


def refresh_catalogs(v, term, repositories=(), *, offline=False):
    """按项目更新公开目录。部分失败保留原快照，不激活旧队列。"""
    from . import sources

    requested = tuple(dict.fromkeys(repositories or community_index.REPOS))
    if set(requested) - set(community_index.REPOS):
        raise ConfigurationError("未知社区项目")
    if v.meta("priority.enabled") != "1":
        raise ConfigurationError("请先建立主科索引")
    engine.consume(v)
    if v.meta("paused") == "1" and not offline:
        raise Pause("用户已暂停")
    sources.seed(v)
    traffic = Traffic(v.home, v.cfg)
    with make_client(v.cfg) as client:
        bundles, errors = community.scan(
            v, client, traffic, refresh=True, offline=offline, selected=requested
        )
    completed = {b["source"] for b in bundles}
    for sid in requested:
        if sid not in completed:
            errors.setdefault(sid, "前序请求受限，本轮未访问")
    for bundle in bundles:
        community.register_index(v, bundle, term)
    with v.db:
        for sid, error in errors.items():
            v.issue("community", "主科书目更新未完成，保留已有快照", source=sid, error=error)
    return dict(indexes=community.describe(bundles), errors=errors, network_bytes=traffic.total)


def workflow(
    v,
    term,
    *,
    download=False,
    scan=False,
    offline=False,
    scheduled=False,
    refresh=False,
    repositories=(),
    max_files=None,
    max_mib=None,
    open_report=False,
    full_report=False,
):
    """默认只读本机材料重建书目。更新项目和下载各自显式启用。"""
    from time import monotonic

    from . import priority, priority_reports, reports, shelf
    from .storage import local

    if v.meta("term") != term:
        raise ConfigurationError("请先建立该学期的国家平台目录和正式库")
    result = {"profile": "priority", "term": term}
    if not v.meta("priority.build"):
        if not v.scalar("SELECT 1 FROM reader_card WHERE term=? AND source_id='NAT-01'", (term,)):
            raise ConfigurationError("未发现国家平台书目，先采集当期目录")
        priority.rebuild(v, term)
    if refresh:
        result["catalogs"] = refresh_catalogs(v, term, repositories, offline=offline)
        repositories = tuple(result["catalogs"]["indexes"])
        result["plan"] = (
            plan(v, term, max_files=max_files, repositories=repositories)
            if repositories
            else {"selected": 0}
        )
    if download and (not refresh or repositories):
        result["network"] = collect(
            v,
            term,
            max_files=max_files,
            max_mib=max_mib,
            offline=offline,
            scheduled=scheduled,
            repositories=repositories,
        )
    if scan or download:
        tick = 0

        def hook():
            nonlocal tick
            if monotonic() - tick > 0.6:
                engine.consume(v)
                if v.meta("paused") == "1":
                    raise Pause("用户暂停")
                tick = monotonic()

        hook()
        result["analysis"] = process_downloaded(v, term)
        result["pages"] = priority.scan(v, hook=hook)
    result["index"] = priority.rebuild(v, term)
    if full_report:
        reports.report(v)
    else:
        priority_reports.write(v)
    result.update(path=str(v.file("shelf/index.html")), at=local())
    if open_report:
        shelf.launch(v.file("shelf/index.html"))
    net = result.get("network", {})
    if net.get("network_paused") or net.get("source_paused"):
        return result, 4
    if (
        result.get("catalogs", {}).get("errors")
        or result.get("pages", {}).get("failed")
        or any(net.get(k) for k in ("failed", "gone", "quarantine", "restricted", "held", "pending"))
    ):
        return result, 2
    return result, 0
