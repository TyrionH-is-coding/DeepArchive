"""采集周期与本地队列的唯一写入通道。"""

import contextlib
import logging
import math
import time
from logging.handlers import RotatingFileHandler

from . import archive, backup, catalog, jobs, review, sources, survey, verify
from .ingest import ingest
from .resolve import Resolver, admit_url, local_results, plan_search, product_pages, reconcile_near
from .storage import ConfigurationError, Pause, atomic, dump, key, now, parse, space, uid

log = logging.getLogger("archive")
LOCAL = ("analyze", "ocr", "unpack", "catalog", "lead")
SURVEY = ("survey", "publisher_lookup", "national_catalog")
RESOLVE = ("resolve", "companion")
SEASONS = {"spring": "春季", "autumn": "秋季"}


def initialize(v, term, *, remember=False):
    if not v.meta("term"):
        v.setmeta("term", term)
    sources.seed(v)
    if remember:
        v.remember()
    v.db.commit()
    return {
        "uuid": v.uuid,
        "home": str(v.home),
        "term": v.meta("term"),
        "schema": v.scalar("PRAGMA user_version"),
        "sources": v.scalar("SELECT count(*) FROM source WHERE access!='local_import'"),
        "space": space(v.home, v.cfg),
    }


def retry(v, term, *, job=None, ocr=False, source=None):
    cond = " AND term=?"
    args = [term]
    if job:
        cond = " AND id=?"
        args = [job]
    if ocr:
        cond += " AND kind='ocr'"
    if source:
        cond += " AND source_id=?"
        args.append(source)
    if v.meta("priority.enabled") == "1":
        from .priority_jobs import targeted

        ids = [r["job"] for r in targeted(v, term)]
        cond += " AND id IN (SELECT value FROM json_each(?))"
        args.append(dump(ids))
    changes = v.sql(
        """UPDATE job SET state='queued',next_check=NULL,updated=? WHERE state IN ('failed','blocked','gone','quarantine','restricted','paused')"""
        + cond,
        (now(), *args),
    ).rowcount
    if changes:
        v.event("retry.queued", job or term, count=changes)
    return {"queued": changes}


def operation(v, cmd):
    action = cmd.get("action")
    term = v.meta("term")
    if action in ("pause", "resume"):
        v.setmeta("paused", int(action == "pause"))
        v.event("run." + action, v.run_id or term)
        return {"paused": action == "pause"}
    if action == "retry":
        return retry(v, term, job=cmd.get("id"), source=cmd.get("source"))
    if action == "ingest":
        if not cmd.get("path"):
            raise ConfigurationError("请填写本地导入路径")
        return ingest(v, cmd["path"], term, dry=cmd.get("dry_run", False))
    if action == "decide":
        return {
            "decision": review.decide(
                v,
                cmd["id"],
                cmd["choice"],
                cmd.get("reason", ""),
                target=cmd.get("target") or None,
                source=cmd.get("source") or None,
            )
        }
    if action == "undo":
        return {"decision": review.undo(v, cmd["id"], cmd.get("reason", ""))}
    raise ConfigurationError("未知操作")


def submit(home, cmd):
    ident = uid()
    from .storage import inside

    path = inside(home, "state/commands/" + ident + ".json")
    atomic(path, dump(cmd))
    return ident


def consume(v):
    results = []
    folder = v.file("state/commands")
    if not folder.exists():
        return results
    for p in sorted(folder.glob("*.json"), key=lambda t: t.stat().st_mtime_ns):
        if p.is_symlink() or p.stat().st_size > 32768:
            continue
        ident = p.stem
        result = v.file("state/results/" + ident + ".json")
        try:
            old = v.meta("command." + ident)
            if old:
                reply = parse(old)
            else:
                cmd = parse(p.read_text(encoding="utf-8"))
                data = operation(v, cmd)
                reply = {"ok": True, "action": cmd["action"], "result": data}
                v.setmeta("command." + ident, dump(reply))
                v.db.commit()
        except (ConfigurationError, KeyError, ValueError, OSError, TypeError, Pause) as e:
            v.db.rollback()
            reply = {"ok": False, "error": str(e)}
        atomic(result, dump(reply))
        p.unlink(missing_ok=True)
        results.append(reply)
    return results


def local_task(v, j, resolver=None, *, prepared=None):
    term = j["term"]
    p = parse(j["payload"])
    kind = j["kind"]
    if kind in ("analyze", "ocr"):
        ev = verify.analyze(v, j["ref"], term, prepared=prepared)
        review.match_asset(v, j["ref"])
        error = ev.get("ocr_error") if kind == "ocr" else None
        return (
            "blocked" if error else "done",
            error,
            {"pages": ev["pages"], "ocr": ev["ocr_pages"], "blocking": ev["blocking"]},
        )
    if kind == "unpack":
        try:
            members = archive.unpack(v, j["ref"], p["candidate"], p.get("depth", 0))
        except archive.PackedUnavailable as exc:
            v.issue("format", str(exc), candidate=p["candidate"], sha=j["ref"])
            return "blocked", str(exc), {"container": j["ref"]}
        return "done", None, {"members": members}
    if kind == "catalog":
        from .sources import policy_for

        policy = policy_for(v, j["source_id"])
        if policy.get("adapter") == "edition_selection" and policy.get("style", "").startswith(
            "reference"
        ):
            from .adoption_catalog import register

            proof = register(v, j["ref"])
            if proof.get("conflicts"):
                return "blocked", "同一版次目录重复定位有冲突", proof
            return "done", None, {"reference": proof, "counted": 0}
        if policy.get("adapter") in {"tariff", "price_index"} and policy.get("price_table"):
            from .tariff import register_tariff

            rows = register_tariff(v, j["ref"])
            if rows:
                return "done", None, {"price_rows": len(rows), "counted": 0}
            return "blocked", "价格表未取得可靠列边界", {"price_rows": 0}
        added = catalog.parse_catalog(v, j["ref"], term)
        if added:
            v.setmeta("rematch", 1)
            return "done", None, {"entries": len(added)}
        return "blocked", "目录无可确认条目，需复查表头或附件", {"entries": 0}
    if kind == "lead":
        admitted = admit_url(v, term, p["url"], "复核补充线索", parent=j["id"])
        return "done", None, {"job": admitted}
    if kind == "survey":
        return survey.evaluate_region(v, j)
    if kind == "publisher_lookup":
        return survey.check_publisher(v, j)
    if kind == "national_catalog":
        return survey.resolve_catalog(v, term, j["ref"])
    if kind in RESOLVE:
        return resolver.resolve(j)
    raise ConfigurationError("未支持的任务类型")


def execute(v, j, batch, resolver=None, *, prepared=None):
    v.room()
    jobs.claim(v, j)
    try:
        status, error, ev = local_task(v, j, resolver, prepared=prepared)
    except (KeyboardInterrupt, Pause):
        v.db.rollback()
        jobs.record(v, j, "paused", error="中断前的本地任务待恢复")
        raise
    except Exception as e:
        v.db.rollback()
        status, error, ev = "failed", type(e).__name__ + " " + str(e)[:180], {}
        v.issue("processing", "单项处理出错", job=j["id"], error=error, source=j["source_id"])
        log.warning("local-job %s %s", j["id"], type(e).__name__)
    interval = (
        7
        if j["kind"] in SURVEY + RESOLVE
        else (1 if status == "failed" else 30 if status == "blocked" else 0)
    )
    jobs.record(v, j, status, error=error, evidence=ev, days=interval)
    batch.add(status)


def rematch(v):
    if v.meta("rematch") != "1":
        return
    for x in v.all(
        "SELECT hash FROM asset WHERE format='pdf' AND technical='passed' AND evidence IS NOT NULL"
    ):
        review.match_asset(v, x["hash"])
    v.setmeta("rematch", "0")
    v.db.commit()


def qa_sample(v):
    """覆盖未抽过的自动通过记录，最多每 50 条为一组。"""
    rows = v.all("""SELECT l.*,a.path,a.pages,a.id aid,c.source_id FROM asset_link l JOIN asset a ON a.hash=l.hash
         JOIN candidate c ON c.id=l.candidate_id WHERE l.match='confirmed' AND NOT l.manual AND a.format='pdf'
         AND NOT EXISTS(SELECT 1 FROM assessment q WHERE q.rule='sample.batch' AND json_extract(q.evidence,'$.link')=l.id)
         ORDER BY l.changed""")
    ratio = v.cfg["verify"].get("sample_percent", 5)
    selected = 0
    for idx in range(0, len(rows), 50):
        batch = rows[idx : idx + 50]
        count = max(1, math.ceil(len(batch) * ratio / 100))
        picked = sorted(batch, key=lambda r: key(r["hash"], v.run_id))[:count]
        issues = set()
        for r in picked:
            selected += 1
            try:
                from .storage import digest

                path = v.file(r["path"])
                _, pages = archive.inspect_file(path, "pdf")
                if pages != r["pages"] or digest(path) != r["hash"] or not r["basis"]:
                    raise ValueError("抽检数据不一致")
            except (ValueError, OSError):
                issues.add(r["source_id"])
        for r in batch:
            state = "review" if r["source_id"] in issues else "passed" if r in picked else "not_sampled"
            v.add(
                "assessment",
                id=uid(),
                hash=r["hash"],
                checked=now(),
                rule="sample.batch",
                state=state,
                evidence=dump(
                    {
                        "link": r["id"],
                        "batch": idx // 50,
                        "ratio": ratio,
                        "pages": r["pages"],
                        "basis": r["basis"],
                    }
                ),
                run_id=v.run_id,
            )
            if state == "review":
                v.issue(
                    "sample",
                    "同源抽检不通过，整批重新核定",
                    candidate=r["candidate_id"],
                    target=r["target_id"],
                    sha=r["hash"],
                    severity=0,
                )
                v.update("asset_link", r["id"], match="candidate", changed=now())
                v.event("match.reopened", r["target_id"], link=r["id"])
    v.db.commit()
    return selected


def local_queue(v, term, kinds, batch, hook=None, history=False):
    resolver = Resolver(v) if "resolve" in kinds else None
    handled = 0
    while True:
        if history:
            queue = v.all(
                "SELECT * FROM job WHERE state='queued' AND kind IN ("
                + ",".join("?" * len(kinds))
                + ") ORDER BY priority,created LIMIT 150",
                kinds,
            )
        else:
            queue = jobs.due(v, term, kinds, limit=150)
        if not queue:
            break
        with contextlib.closing(verify.analysis_jobs(v, queue)) as prepared_jobs:
            for j, prepared in prepared_jobs:
                if hook:
                    hook()
                execute(v, j, batch, resolver, prepared=prepared)
                handled += 1
    return handled


@contextlib.contextmanager
def logging_to(v):
    handler = RotatingFileHandler(
        v.file("logs/collection.log"), maxBytes=4 * 1024**2, backupCount=4, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        yield
    finally:
        log.removeHandler(handler)
        handler.close()


def pipeline(
    v,
    term,
    *,
    offline=False,
    only_catalog=False,
    max_files=None,
    max_mib=None,
    client=None,
    op="run",
    resume=True,
    open_report=False,
):
    from .reports import progress_receipt, report

    if v.meta("priority.enabled") == "1" and not only_catalog:
        from .priority_jobs import workflow

        _, code = workflow(
            v,
            term,
            download=not offline,
            scan=True,
            offline=offline,
            scheduled=not resume,
            max_files=max_files,
            max_mib=max_mib,
            open_report=open_report,
            full_report=True,
        )
        return code

    params = dict(
        profile="national",
        offline=offline,
        catalog_only=only_catalog,
        max_files=max_files,
        max_mib=max_mib,
        operation=op,
    )
    if resume:
        v.setmeta("paused", 0)
    jobs.start_run(v, term, params)
    reason = None
    stats = {}
    error = None
    clock = time.monotonic()
    last_tick = 0
    if offline:
        v.cfg["ai"]["enabled"] = False

    def checkpoint():
        nonlocal clock
        progress_receipt(v, term)
        if time.monotonic() - clock >= 180:
            report(v, history=False, light=True)
            clock = time.monotonic()

    batch = jobs.Batches(v, checkpoint)

    def hook():
        nonlocal last_tick
        if time.monotonic() - last_tick > 0.8:
            consume(v)
            last_tick = time.monotonic()
        if v.meta("paused") == "1":
            raise Pause("用户暂停")

    def local_one():
        row = jobs.due(v, term, ("analyze", "unpack", "catalog"), limit=1)
        if row:
            execute(v, row[0], batch)

    with logging_to(v):
        log.info("start %s %s", v.run_id, term)
        try:
            v.room()
            from .baseline import read_baseline

            scope = read_baseline(v, term)
            stats["recovered"] = archive.recover(v)
            archive.reconcile_restrictions(v)
            sources.reconcile_scope(v)
            stats["module_redirects"] = catalog.reconcile_modules(v)
            stats["inbox"] = ingest(v, v.file("inbox"), term)
            if op == "run" and (offline or v.meta("last_scan", "") < now(days=-30)):
                stats["scan"] = verify.verify_all(v)
            if not offline:
                sources.queue_seed(v, term)
                if scope:
                    from .price_survey import queue

                    queue(v, term)
                survey.plan_regions(v, term)
                survey.plan_publishers(v, term)
                local_results(v, term)
            progress_receipt(v, term)
            if open_report:
                from .shelf import launch

                report(v, history=False, light=True)
                launch(v.file("reports/latest/index.html"))
            hook()
            if not offline:
                traffic = jobs.Traffic(
                    v.home, v.cfg, None if max_mib is None else int(max_mib * 1024**2)
                )

                def drain_public():
                    hook()
                    if jobs.due(v, term, jobs.NETWORK, only_catalog, 1):
                        count = jobs.drain(
                            v,
                            term,
                            client=client,
                            only_catalog=only_catalog,
                            batch=batch,
                            hook=hook,
                            local=local_one,
                            max_files=max_files,
                            max_mib=max_mib,
                            traffic=traffic,
                            already=stats.get("saved", 0),
                        )
                        for k, n in count.items():
                            stats[k] = stats.get(k, 0) + n

                cycle = 0
                while True:
                    hook()
                    plan_search(v, term)
                    drain_public()
                    if scope and cycle == 0 and op == "run" and not only_catalog:
                        from .discovery import ordinary_recheck

                        stats["browser_updates"] = ordinary_recheck(v, term, drain_public, hook)
                    recovered = jobs.reuse_failed(v, term)
                    if recovered:
                        stats["reused"] = stats.get("reused", 0) + recovered
                    local_queue(v, term, LOCAL, batch, hook, True)
                    product_pages(v)
                    sources.reconcile_scope(v)
                    survey.plan_publishers(v, term)
                    plan_search(v, term)
                    if not jobs.due(v, term, jobs.NETWORK, only_catalog, 1):
                        if cycle == 0 and v.scalar(
                            "SELECT 1 FROM discovery_attempt WHERE run_id=? AND scope IN ('page','portal','catalog') LIMIT 1",
                            (v.run_id,),
                        ):
                            v.sql(
                                "UPDATE job SET state='queued',next_check=NULL WHERE term=? AND kind IN ('survey','national_catalog')",
                                (term,),
                            )
                        local_queue(v, term, SURVEY, batch, hook)
                        if not jobs.due(v, term, jobs.NETWORK, only_catalog, 1):
                            break
                    cycle += 1
                stats["transferred"] = traffic.total
            else:
                local_queue(v, term, LOCAL, batch, hook, True)
            rematch(v)
            reconcile_near(v)
            if not only_catalog and not offline and op != "discover":
                survey.schedule_all_gaps(v, term)
                stats["searches"] = local_queue(v, term, RESOLVE, batch, hook, True)
            if scope:
                from .discovery import close_index

                stats["discovery"] = close_index(
                    v, term, fresh=op == "run" and not only_catalog, hook=hook
                )
            stats["sampled"] = qa_sample(v)
            hook()
            batch.flush()
        except (KeyboardInterrupt, Pause) as exc:
            reason = str(exc) or "用户中断"
            v.db.rollback()
        except Exception as ex:
            v.db.rollback()
            error = ex
            reason = type(ex).__name__ + " " + str(ex)[:180]
            log.error("pipeline %s %s", v.run_id, type(ex).__name__)
        finally:
            v.sql(
                "UPDATE job SET state='paused',lease=NULL WHERE state='running' AND run_id=?",
                (v.run_id,),
            )
            code = jobs.close_run(v, term, stats, reason=reason, offline=offline)
            if error:
                code = 3 if isinstance(error, ConfigurationError) else 1
                v.update("run", v.run_id, state="failed", exit_code=code)
                v.db.commit()
            try:
                if op == "run":
                    backup.backup(v)
            except (OSError, Pause, ConfigurationError) as ex:
                v.issue("backup", "本次索引快照未完成", error=str(ex), severity=1)
                code = code or 2
                v.update(
                    "run",
                    v.run_id,
                    state="partial"
                    if code == 2
                    else v.scalar("SELECT state FROM run WHERE id=?", (v.run_id,)),
                    exit_code=code,
                )
                v.db.commit()
            progress_receipt(v, term)
            report(v, history=True)
            log.info("end %s code=%s", v.run_id, code)
    if error:
        raise error
    return code
