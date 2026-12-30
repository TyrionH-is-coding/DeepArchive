"""管理一轮浏览器发现、公开原件采集、同口径核对与异常复查。"""

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import (
    audit,
    baseline,
    engine,
    finding,
    jobs,
    portal,
    price_pages,
    price_survey,
    products,
    readers,
    sources,
    tariff,
)
from .storage import ConfigurationError, Pause, now, parse


def observe(v, term, site, scope, *, list_only=False, checkpoint=None):
    """采集器从可见目录开始，不读用户清单、目标集或本地书名。"""
    v.room()
    if site == "products":
        return products.merge(v, products.observe(v.home, term, checkpoint=checkpoint), term)
    capture = portal.capture(
        v.home,
        site,
        scope,
        term,
        open_books=site in {"pep", "smartedu"} and scope == "focus" and not list_only,
        checkpoint=checkpoint,
    )
    return readers.merge_trace(v, capture["trace"], term)


def revisit_plan(v, term):
    """仅复查本学期已启用的浏览批次。状态基于独立目录实测时间，与静态 HTTP 分开。"""
    last = {
        (r["source_id"], r["mode"]): r["checked"]
        for r in v.sql(
            """SELECT source_id,mode,max(checked) checked FROM discovery_batch
           WHERE term=? AND mode IN ('focus','all') GROUP BY source_id,mode""",
            (term,),
        )
    }
    for s in v.sql("""SELECT accessed,info,path FROM snapshot WHERE source_id='PEP-01'
                 AND json_extract(info,'$.mode')='products' ORDER BY accessed DESC"""):
        when = parse(s["info"]).get("term")
        if not when:
            path = v.file(s["path"])
            if not path.is_file():
                continue
            with path.open(encoding="utf8") as f:
                when = parse(f.readline()).get("term")
        if when == term:
            last["PEP-01", "all"] = s["accessed"]
            break
    policies = portal.policies()
    for mode, sites in [
        ("focus", ["pep", "smartedu"]),
        ("all", ["pep", "wenxuan", "products", "smartedu"]),
    ]:
        for site in sites:
            sid = portal.SITES.get(site, "PEP-01")
            if not (checked := last.get((sid, mode))):
                continue
            due = datetime.fromisoformat(checked) + timedelta(days=policies[sid].get("days", 7))
            yield dict(
                site=site,
                source_id=sid,
                scope=mode,
                checked=checked,
                next_check=due.isoformat(timespec="microseconds"),
            )


def ordinary_recheck(v, term, flush, hook):
    """由用户启动的全国采集复查已启用来源，沿用该次采集的同一队列和传输限额。"""
    results = {}
    for sid, p in portal.policies().items():
        if p["adapter"] != "download_rows":
            continue
        entry = v.one("SELECT next_check FROM source WHERE id=?", (sid,))
        if entry and entry["next_check"] and entry["next_check"] <= now():
            hook()
            results[sid] = portal.offer_rendered(v, sid, term)
            flush()
    if v.scalar(
        "SELECT 1 FROM search_record WHERE subject_type='price_page' AND term=? LIMIT 1", (term,)
    ):
        gov = price_survey.scan_rendered(v, term, hook=flush)
        if gov:
            results["government_pages"] = len(gov)
            flush()
        if v.scalar(
            "SELECT 1 FROM search_record WHERE subject_type='price_directory' AND term=? LIMIT 1",
            (term,),
        ):
            walked = price_pages.survey(v, term, hook=flush)
            if walked:
                results["government_directories"] = len(walked)
                flush()
    for entry in revisit_plan(v, term):
        if entry["next_check"] > now():
            continue
        hook()
        res = observe(v, term, entry["site"], entry["scope"], checkpoint=hook)
        results[entry["site"] + "_" + entry["scope"]] = res
        if entry["site"] == "products":
            flush()
    return results


def close_index(v, term, *, fresh=False, hook=None):
    base = baseline.read_baseline(v, term)
    if not base:
        return {}
    if hook:
        hook()
    checked = audit.audit(v, since=None if fresh else base["at"], hook=hook)
    if hook:
        hook()
    catalog_prices = tariff.catalog_prices(v)
    survey = price_survey.summarize(v, term)
    indexed = finding.run(v, term)
    return dict(audit=checked, prices=survey, catalog_prices=catalog_prices, search=indexed)


def run_public(v, term, *, dynamic=False, refresh=False):
    """限定在现有公共来源。文件优先，在进入下个长分组前处理已发现附件。"""
    catalogs_only = v.meta("priority.enabled") == "1"
    jobs.start_run(v, term, {"profile": "discovery", "phase": "public"}, scoped=catalogs_only)
    batch = jobs.Batches(v)
    counts = Counter()
    traffic = jobs.Traffic(v.home, v.cfg)
    why = None
    details = []

    def check():
        engine.consume(v)
        if v.meta("paused") == "1":
            raise Pause("用户暂停")

    def flush():
        check()
        if jobs.due(v, term, jobs.NETWORK, limit=1, only_catalog=catalogs_only):
            counts.update(
                jobs.drain(v, term, batch=batch, hook=check, traffic=traffic, only_catalog=catalogs_only)
            )
            engine.local_queue(v, term, engine.LOCAL, batch, check)

    try:
        for sid, p in portal.policies().items():
            if p["adapter"] != "download_rows":
                continue
            info = v.one("SELECT status,next_check FROM source WHERE id=?", (sid,))
            if (info["next_check"] or "") > now() and (not refresh or info["status"] == "restricted"):
                continue
            details.append(portal.offer_rendered(v, sid, term))
            flush()
        price_survey.queue(v, term)
        sources.queue_seed(v, term)
        flush()
        if dynamic:
            details.extend(price_survey.scan_rendered(v, term, hook=flush, refresh=refresh))
            flush()
            details.extend(price_pages.survey(v, term, hook=flush, refresh=refresh))
            flush()
        engine.local_queue(v, term, engine.LOCAL, batch, check)
        batch.flush()
    except BaseException as exc:
        why = type(exc).__name__
        v.db.rollback()
        raise
    finally:
        v.sql("UPDATE job SET state='paused',lease=NULL WHERE state='running' AND run_id=?", (v.run_id,))
        jobs.close_run(v, term, dict(counts), reason=why)
    return dict(attachments=dict(counts), rendered=details)


def manual(v, path, term):
    """本地复核只补充证据，不变更原件匹配或应收决定。"""
    if not path or not path.is_file() or path.stat().st_size > 16 * 1024**2:
        raise ConfigurationError("请提供本地复核 JSON 文件")
    try:
        data = json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigurationError("无法读取复核文件") from exc
    if (
        not isinstance(data, dict)
        or data.get("term") != term
        or not data.get("reviewer")
        or not isinstance(data.get("reviews"), list)
        or not data["reviews"]
    ):
        raise ConfigurationError("复核需注明当前学期、复核人和非空列表")
    count = 0
    verified_hashes = set()
    with v.db:
        for item in data["reviews"]:
            if not isinstance(item, dict) or not isinstance(item.get("details"), dict):
                raise ConfigurationError("复核缺少证据明细")
            if item.get("type") == "edition":
                audit.annotate(
                    v, item.get("hash"), item["details"], data["reviewer"], target=item.get("target")
                )
            elif item.get("type") == "transcription":
                snap = item.get("snapshot_id")
                items = item["details"].get("rows")
                source_term = v.scalar(
                    "SELECT so.term FROM source so JOIN snapshot s ON so.id=s.source_id WHERE s.id=?",
                    (snap,),
                )
                if not isinstance(items, list) or source_term != term:
                    raise ConfigurationError("核价转录需指定学期内的快照和记录列表")
                tariff.transcribe(v, snap, item.get("hash"), items, data["reviewer"], nested=True)
            elif item.get("type") == "readback":
                if not tariff.readback(v, term, item, data["reviewer"], verified_hashes):
                    continue
            elif item.get("type") == "price":
                source = v.scalar("SELECT term FROM reader_card WHERE id=?", (item.get("card_id"),))
                if source != term:
                    raise ConfigurationError("复核行不属于该学期")
                if not tariff.review_price(
                    v,
                    item["card_id"],
                    item.get("tariff_id"),
                    dict(item["details"], checked_by=data["reviewer"]),
                    item.get("basis"),
                ):
                    continue
            else:
                raise ConfigurationError("复核类型应为 edition、price、readback 或 transcription")
            count += 1
    return dict(accepted=count, conflicts=len(data["reviews"]) - count)


def import_file(v, term, args):
    if not args.seed:
        raise ConfigurationError("需要 --seed 指定本地逐册 CSV")
    delta = readers.import_seed(v, args.seed, term, expected=args.sha256)
    if not args.apply:
        return delta
    return dict(
        preview=delta,
        commit=readers.import_seed(v, args.seed, term, apply=True, expected=delta["sha256"]),
    )


def workflow(v, term, args):
    from . import reports, shelf

    phase = args.phase
    if term != v.meta("term"):
        raise ConfigurationError("本轮对照需在库当前学期进行")
    if phase == "seed":
        return import_file(v, term, args), 0
    if phase == "note":
        return manual(v, args.notes, term), 0
    if phase in ("full", "focus", "expand", "public", "products", "school") and args.offline:
        raise ConfigurationError("浏览器和网络采集不能在 --offline 下运行，可离线合并批次或复查")
    if phase in ("freeze", "full"):
        b = baseline.freeze(v, term)
        if phase == "freeze":
            return dict(
                at=b["at"], index=b["index"], items=len(b["items"]), reports=len(b["reports"])
            ), 0
    if not baseline.read_baseline(v, term, verify=True):
        raise ConfigurationError("请先用 --phase freeze 冻结当前报告")
    sources.seed(v)
    if phase == "merge":
        if not args.trace:
            raise ConfigurationError("需要 --trace 给出已封口的本地浏览批次")
        return (products.merge if args.site == "products" else readers.merge_trace)(
            v, args.trace, term
        ), 0
    result = {}
    if args.seed and phase == "full":
        if not args.apply:
            raise ConfigurationError("附带清单时先用 --phase seed 预览，提交时加 --apply")
        result["seed"] = import_file(v, term, args)

    def run(site, scope):
        return observe(v, term, site, scope, list_only=args.list_only)

    if phase in ("focus", "full"):
        for site in ["pep", "smartedu"] if args.site == "all" else [args.site]:
            if site == "products":
                raise ConfigurationError("产品库使用 --phase products")
            result[site + "_focus"] = run(site, "focus")
        result["comparison"] = dict(Counter(x["result"] for x in readers.diff(v, term)))
    if phase in ("public", "full"):
        result["public"] = run_public(v, term, dynamic=True, refresh=args.refresh)
    if phase in ("expand", "full"):
        for site in ["pep", "wenxuan", "products", "smartedu"] if args.site == "all" else [args.site]:
            result[site + "_all"] = run(site, "all")
            if site == "products":
                result["products_public"] = run_public(v, term)
    if phase == "products":
        result[phase] = run("products", "all")
        result["public"] = run_public(v, term)
    if phase == "community":
        from . import community

        choice = getattr(args, "repository", None)
        result[phase] = community.run(
            v,
            term,
            apply=args.apply,
            refresh=args.refresh,
            offline=args.offline,
            selected=[choice] if choice else (),
        )
        if not args.apply:
            return result, 2 if result[phase]["errors"] else 0
        if result[phase].get("saved") and not args.offline:
            from . import backup

            result["index_backup"] = backup.backup(v)
    if phase == "school":
        from . import school

        if not args.school_teaching:
            deck = school.plan(v, term)
            return dict(
                scope=school.USE,
                approval=False,
                eligible=len(deck),
                estimated_bytes=sum(u["expected"] for u in deck),
                rights=portal.policies()[school.SITE]["rights"],
            ), 0
        result[phase] = school.copy(v, term, confirm=True)
    if phase == "full":
        code = engine.pipeline(v, term, op="run")
    else:
        result.update(close_index(v, term, fresh=args.fresh or phase == "audit"))
        reports.report(v)
        code = (
            2
            if result["audit"].get("failed")
            or any(
                result.get("community", {}).get(k)
                for k in (
                    "failed",
                    "held",
                    "quarantine",
                    "restricted",
                    "gone",
                    "pending",
                    "index_error",
                    "errors",
                )
            )
            or any(
                result.get("school", {}).get(k)
                for k in ("failed", "restricted", "quarantine", "not_attempted", "held")
            )
            else 0
        )
    result["path"] = str(v.file("reports/latest/discovery.html"))
    if args.open:
        shelf.launch(Path(result["path"]))
    return result, code
