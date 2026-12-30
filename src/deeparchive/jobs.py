"""持久队列。网络工作线程不接触 SQLite，主线程逐个结账。"""

import logging
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urlsplit

from .archive import InvalidAsset, RestrictedAsset, store
from .fetch import Response, Traffic, allowed, make_client, transfer
from .sources import policy_for, save_page
from .storage import MIB, Pause, atomic, compact_evidence, dump, key, now, parse, uid

log = logging.getLogger("archive")
NETWORK = ("page", "download", "media", "portal", "publisher")
SUCCESS = ("saved", "reused", "done")
ACTIVE = ("queued", "running", "paused")


def start_run(v, term, params, *, scoped=False):
    v.sql("UPDATE run SET state='interrupted',ended=?,exit_code=2 WHERE state='running'", (now(),))
    if not scoped:
        v.sql(
            "UPDATE job SET state='queued',lease=NULL,updated=? WHERE state IN ('running','paused')",
            (now(),),
        )
        v.sql(
            """UPDATE job SET state='queued',updated=? WHERE term=? AND next_check<=? AND
           state IN ('done','failed','restricted','gone','blocked','quarantine')""",
            (now(), term, now()),
        )
    v.run_id = v.add("run", id=uid(), term=term, started=now(), state="running", params=dump(params))
    if not scoped or not v.meta("term"):
        v.setmeta("term", term)
    v.db.commit()
    return v.run_id


def claim(v, job):
    v.update(
        "job",
        job["id"],
        state="running",
        run_id=v.run_id,
        attempts=job["attempts"] + 1,
        updated=now(),
        lease=now(minutes=30),
    )
    v.db.commit()


def record(v, j, status, *, error=None, evidence=None, days=None, seconds=None, query=None):
    payload = parse(j["payload"])
    success = status in SUCCESS
    if days is None:
        days = 1 if status == "failed" else 30 if status in ("restricted", "gone", "quarantine") else 7
    next_due = (
        now(seconds=seconds) if seconds else now(days=days) if days and status != "paused" else None
    )
    state = "done" if success else status
    raw = (
        compact_evidence(v, evidence or {})
        if j["kind"] in ("resolve", "companion", "supplement")
        else dump(evidence or {})
    )
    v.update(
        "job",
        j["id"],
        state=state,
        next_check=next_due,
        error=error,
        updated=now(),
        lease=None,
        checkpoint=raw,
    )
    v.add(
        "discovery_attempt",
        id=uid(),
        job_id=j["id"],
        run_id=v.run_id,
        source_id=j["source_id"],
        term=j["term"],
        query=query or payload.get("query") or payload.get("label"),
        scope=j["kind"],
        url=payload.get("url"),
        checked=now(),
        outcome=status,
        evidence=raw,
        reason=error,
        next_check=next_due,
    )
    if j["kind"] in NETWORK:
        fields = dict(status=status, error=error, checked=now(), next_check=next_due)
        if success and (evidence or {}).get("attempts", 1):
            fields["success"] = now()
        v.update("source", j["source_id"], **fields)
    if j["kind"] in {"download", "media"}:
        data = evidence or {}
        v.sql(
            """INSERT INTO run_file VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(run_id,candidate_id) DO UPDATE SET outcome=excluded.outcome,
               requested=max(run_file.requested,excluded.requested),bytes=run_file.bytes+excluded.bytes,
               error=excluded.error,at=excluded.at""",
            (
                v.run_id,
                j["ref"],
                j["source_id"],
                status,
                int(data.get("attempts", 0) > 0),
                data.get("transferred", 0),
                error,
                now(),
            ),
        )
        v.sql(
            """UPDATE candidate SET next_check=?,checked=?,error=?,state=CASE
            WHEN EXISTS(SELECT 1 FROM acquisition ac JOIN asset a ON ac.hash=a.hash WHERE ac.candidate_id=candidate.id AND ac.role!='excluded' AND a.technical='passed') THEN 'local'
            ELSE ? END WHERE id=?""",
            (next_due, now(), error, state, j["ref"]),
        )
    v.db.commit()
    log.info("%s %s %s %s %s", v.run_id, j["id"], j["source_id"], status, error or "")


def due(v, term, kinds=None, only_catalog=False, limit=100):
    values = [term]
    condition = ""
    if kinds:
        condition = " AND kind IN (" + ",".join("?" * len(kinds)) + ")"
        values.extend(kinds)
    if kinds and "survey" in kinds:
        condition += """ AND (kind!='survey' OR NOT EXISTS (
          SELECT 1 FROM job p WHERE p.kind='portal' AND p.source_id=job.source_id
          AND p.term=job.term AND p.state IN ('queued','running','paused')))"""
    if only_catalog:
        condition += (
            " AND (kind NOT IN ('download','media') OR json_extract(payload,'$.kind')='catalog')"
        )
    return v.all(
        f"""SELECT * FROM job WHERE term=? AND state='queued' {condition}
         ORDER BY priority,created LIMIT ?""",
        (*values, limit),
    )


def stored_snapshot(v, sid, url, *, share_file=False):
    # Do not extend a server's revalidation date by following a chain of local reuses.
    if share_file:
        seen = v.one(
            """SELECT d.next_check, json_extract(d.evidence,'$.sha256') hash
            FROM discovery_attempt d
            WHERE d.url=? AND d.scope IN ('download','media') AND json_extract(d.evidence,'$.attempts')>0
            ORDER BY d.checked DESC LIMIT 1""",
            (url,),
        )
        if seen and seen["hash"] and (seen["next_check"] or "") > now():
            prior = v.one(
                """SELECT s.hash, a.path, s.etag,s.modified,s.final_url
                FROM snapshot s JOIN asset a ON a.hash=s.hash
                WHERE s.url=? AND s.hash=? AND a.technical='passed' AND a.path=s.path
                ORDER BY s.accessed DESC LIMIT 1""",
                (url, seen["hash"]),
            )
            if prior and allowed(prior["final_url"], policy_for(v, sid)):
                prior.update(path=v.file(prior["path"]), reuse_until=seen["next_check"])
                return prior
    last = v.one(
        """SELECT hash,path,etag,modified FROM snapshot WHERE source_id=? AND url=?
        AND path NOT LIKE 'snapshots/%.jsonl' ORDER BY accessed DESC LIMIT 1""",
        (sid, url),
    )
    if last and last["path"]:
        last["path"] = v.file(last["path"])
    return last


def reuse_failed(v, term):
    """另一入口后来取得完全相同 URL 的有效响应，补挂来源，无网络重试。"""
    count = 0
    for j in v.all(
        """SELECT j.*,c.url FROM job j JOIN candidate c ON c.id=j.ref
                         WHERE j.kind IN ('download','media') AND j.term=? AND j.state='failed'
                         AND c.state='failed' AND c.access='direct_file'
                         AND EXISTS (SELECT 1 FROM discovery_attempt d WHERE d.url=c.url AND d.checked>j.updated
                         AND d.outcome IN ('saved','reused') AND d.scope IN ('download','media')
                         AND d.next_check>? AND json_extract(d.evidence,'$.attempts')>0)""",
        (term, now()),
    ):
        policy = policy_for(v, j["source_id"])
        if policy["access"] != "direct_file" or not allowed(j["url"], policy):
            continue
        saved = stored_snapshot(v, j["source_id"], j["url"], share_file=True)
        if not saved or not saved.get("reuse_until") or not saved["path"].is_file():
            continue
        from .storage import digest

        if digest(saved["path"]) != saved["hash"]:
            continue
        v.room()
        result = Response(
            "reused",
            saved["final_url"],
            saved["path"],
            saved["hash"],
            saved["path"].stat().st_size,
            headers={
                k: saved[k2]
                for k, k2 in (("etag", "etag"), ("last-modified", "modified"))
                if saved.get(k2)
            },
            attempts=0,
        )
        claim(v, j)
        if settle(v, j, result, policy) == "reused":
            v.sql("UPDATE job SET next_check=? WHERE id=?", (saved["reuse_until"], j["id"]))
            v.update("candidate", j["ref"], next_check=saved["reuse_until"])
            v.event("source.recovered", j["ref"], sha256=saved["hash"], method="local_exact_url")
            count += 1
    if count:
        v.db.commit()
    return count


def settle(v, j, r, policy):
    payload = parse(j["payload"])
    meta = dict(attempts=r.attempts, http=r.status_code, transferred=r.transferred, sha256=r.sha)
    if r.status == "restricted":
        meta["restriction_scope"] = (
            "host" if r.host_limited else "source" if policy.get("stop_on_restriction") else "url"
        )
    status = r.status
    reason = r.error or None
    days = policy.get("days", 7)
    try:
        if r.status in SUCCESS:
            if j["kind"] in {"page", "portal", "publisher"}:
                snap, info = save_page(
                    v, policy, payload["url"], r, j["term"], j["id"], payload.get("depth", 0)
                )
                meta.update(snapshot=snap, title=info["title"], links=len(info["links"]))
                if policy["adapter"] == "jn" or policy.get("html_table") or info.get("price_html"):
                    v.enqueue(
                        "catalog", j["term"], snap, {"html": True}, source=policy["id"], priority=3
                    )
                if policy["access"] == "viewer_only":
                    status, reason = "restricted", "仅公开阅读入口，未取得下载许可"
                elif policy.get("access_note") and policy["access"] == "metadata_only" and info["links"]:
                    status, reason = "restricted", policy["access_note"]
            else:
                status = store(v, j["ref"], r)
                days = max(days, 30)
        elif status != "paused":
            v.issue(
                "restricted" if status == "restricted" else "source",
                reason or status,
                candidate=j["ref"] if j["kind"] in {"download", "media"} else None,
                source=j["source_id"],
                job=j["id"],
                severity=3,
            )
    except RestrictedAsset as e:
        status, reason = "restricted", str(e)
    except InvalidAsset as e:
        status, reason = "quarantine", str(e)
    except PermissionError as e:
        status, reason = "restricted", str(e)
    except Pause as e:
        status, reason = "paused", str(e)
    except (ValueError, OSError) as e:
        status, reason = "failed", str(e)[:200]
    if j["kind"] in ("portal", "publisher"):
        from .survey import finish_survey

        finish_survey(v, j, status, meta, reason)
    if status in SUCCESS:
        v.file(f"staging/{j['id']}.resume").unlink(missing_ok=True)
    record(
        v,
        j,
        status,
        error=reason,
        evidence=meta,
        days=days if status in SUCCESS else None,
        seconds=max(r.retry, 3600) if r.retry else None,
    )
    return status


class Batches:
    def __init__(self, v, callback=None):
        self.v = v
        self.start = time.monotonic()
        self.counts = Counter()
        self.number = 0
        self.callback = callback

    def add(self, status):
        self.counts[status] += 1
        if self.counts.total() >= 50 or time.monotonic() - self.start >= 900:
            self.flush()

    def flush(self):
        if not self.counts:
            return
        self.number += 1
        data = {"run_id": self.v.run_id, "batch": self.number, "counts": dict(self.counts), "at": now()}
        atomic(self.v.file(f"manifests/{self.v.run_id}-batch-{self.number:04d}.json"), dump(data))
        self.v.event("batch.closed", self.v.run_id, **data)
        self.v.db.commit()
        self.counts.clear()
        self.start = time.monotonic()
        if self.callback:
            self.callback()


def delivery_hold(v, sid, url):
    """同一来源暂停与全站要求验证分开。单册被拒时，其他目录也不能重试该地址。"""
    host = urlsplit(url).hostname
    if not host:
        return {}
    at = now()
    for selector in (
        "restricted_url:" + key(url),
        "restricted_source:" + sid + ":" + host,
        "restricted_host:" + host,
    ):
        gate = parse(v.meta(selector)) or {}
        if gate.get("until", "") <= at:
            continue
        # 兼容旧版仅记录「HTTP 403」的主机暂停。除非另一独立目录随后已有同域
        # 的可回读公开交付，否则按原暂停处理。原来源和被拒地址始终保持原决议。
        if (
            "scope" not in gate
            and selector == "restricted_host:" + host
            and gate.get("evidence") == "HTTP 403"
        ):
            origin = v.one(
                "SELECT source_id,payload,updated,state,checkpoint FROM job WHERE id=?",
                (gate.get("job"),),
            )
            if (
                origin
                and origin["state"] == "restricted"
                and origin["source_id"] != sid
                and parse(origin["payload"]).get("url") != url
                and (parse(origin["checkpoint"]) or {}).get("http") == 403
            ):
                after = v.one(
                    """SELECT s.path,a.bytes,s.url FROM snapshot s JOIN acquisition x ON x.snapshot_id=s.id
                         JOIN asset a ON a.hash=s.hash AND a.path=s.path AND x.hash=a.hash
                         WHERE s.source_id=? AND s.accessed>? AND s.url=s.final_url AND s.url LIKE ?
                           AND x.original=1 AND a.technical='passed' ORDER BY s.accessed DESC LIMIT 1""",
                    (sid, origin["updated"], "https://" + host + "/%"),
                )
                if (
                    after
                    and urlsplit(after["url"]).hostname == host
                    and v.file(after["path"]).is_file()
                    and v.file(after["path"]).stat().st_size == after["bytes"]
                ):
                    continue
        return gate
    return {}


def remember_hold(v, sid, url, r, reference, *, stop_source):
    host = urlsplit(url).hostname
    if not host or not r.attempts or r.error in ("主机或路径不在来源白名单", "跳转层数超限"):
        return
    host_wide = r.host_limited or r.status_code in (401, 407, 451)
    if not host_wide and not stop_source and r.status_code != 403:
        return
    scopes = {"url": "restricted_url:" + key(url)}
    if host_wide:
        scopes["host"] = "restricted_host:" + host
    elif stop_source:
        scopes["source"] = "restricted_source:" + sid + ":" + host
    until = max(now(days=30), now(seconds=r.retry)) if r.retry else now(days=30)
    for scope, name in scopes.items():
        if (parse(v.meta(name)) or {}).get("until", "") < until:
            v.setmeta(
                name,
                dump(
                    dict(
                        until=until,
                        job=reference,
                        scope=scope,
                        evidence=r.error or "站点要求验证",
                        source=sid,
                    )
                ),
            )


def drain(
    v,
    term,
    *,
    max_files=None,
    max_mib=None,
    only_catalog=False,
    client=None,
    hook=None,
    batch=None,
    local=None,
    traffic=None,
    already=0,
):
    traffic = traffic or Traffic(v.home, v.cfg, None if max_mib is None else int(max_mib * MIB))
    own = client is None
    client = client or make_client(v.cfg)
    workers = min(3, max(1, v.cfg["network"]["concurrency"]))
    occupied = {}
    results = Counter()
    last_host = ""
    stopped = None
    batch = batch or Batches(v)
    last_refresh = 0

    def finish(future):
        nonlocal last_host, stopped
        job, p, host = occupied.pop(future)
        last_host = host
        try:
            r = future.result()
        except Exception as e:
            r = Response("failed", parse(job["payload"])["url"], error=type(e).__name__)
        state = settle(v, job, r, p)
        if (
            state == "restricted"
            and (p.get("stop_on_restriction") or r.host_limited)
            and r.attempts
            and r.error not in ("主机或路径不在来源白名单", "跳转层数超限")
        ):
            remember_hold(
                v,
                job["source_id"],
                parse(job["payload"])["url"],
                r,
                job["id"],
                stop_source=bool(p.get("stop_on_restriction")),
            )
        # 大件放不下时先挂起它，仍可容纳的小件继续。全盘下限由 v.room() 判断。
        if state == "paused" and not stopped and r.error != "磁盘预留不足":
            stopped = r.error or "传输已暂停"
            traffic.cancel.set()
        if job["kind"] in ("download", "media"):
            results[state] += 1
        else:
            results["pages_" + state] += 1
        batch.add(state)

    try:
        v.room()
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="archive") as pool:
            try:
                while True:
                    tick = time.monotonic()
                    if tick - last_refresh >= 2:
                        with traffic.lock:
                            active = {
                                k: {"transferred": x[0], "expected": x[1]}
                                for k, x in traffic.active.items()
                            }
                        atomic(
                            v.file("state/progress.json"),
                            dump(
                                {
                                    "run_id": v.run_id,
                                    "bytes": traffic.total,
                                    "active": active,
                                    "at": now(),
                                    "results": dict(results),
                                }
                            ),
                        )
                        if hook:
                            hook()
                        last_refresh = tick
                    if v.meta("paused") == "1":
                        stopped = "用户暂停"
                    if max_files is not None and already + results["saved"] >= max_files:
                        stopped = "达到文件预算"
                    if traffic.max_bytes is not None and traffic.total >= traffic.max_bytes:
                        stopped = "达到传输预算"
                    if stopped:
                        traffic.cancel.set()
                        break
                    queued = due(v, term, NETWORK, only_catalog, limit=500)
                    if not queued and not occupied:
                        break
                    busy = {item[2] for item in occupied.values()}
                    has_discovery = any(
                        item[0]["kind"] in {"page", "portal", "publisher"} for item in occupied.values()
                    )
                    # 两类任务并存时给发现保留一位，单域串行时优先处理已发现原件。
                    if (
                        not has_discovery
                        and (
                            occupied
                            or len({urlsplit(parse(x["payload"])["url"]).hostname for x in queued}) > 1
                        )
                        and any(job["kind"] not in ("download", "media") for job in queued)
                    ):
                        queued.sort(key=lambda j: j["kind"] in ("download", "media"))
                    queued.sort(key=lambda j: urlsplit(parse(j["payload"])["url"]).hostname == last_host)
                    for job in queued:
                        if len(occupied) >= workers:
                            break
                        url = parse(job["payload"])["url"]
                        host = urlsplit(url).hostname
                        if host in busy:
                            continue
                        gate = (
                            delivery_hold(v, job["source_id"], url)
                            if job["kind"] in ("download", "media")
                            else {}
                        )
                        if gate:
                            record(
                                v,
                                job,
                                "restricted",
                                error={
                                    "url": "此地址已受限，未重新请求",
                                    "source": "此来源的附件已暂停，未请求本件",
                                }.get(gate.get("scope"), "同一主机已触发访问限制，未请求本附件"),
                                evidence={
                                    "attempts": 0,
                                    "reference": gate["job"],
                                    "restriction": gate["evidence"],
                                },
                            )
                            results["restricted"] += 1
                            continue
                        if traffic.times.get(host, 0) > time.monotonic() + 30:
                            record(
                                v,
                                job,
                                "failed",
                                error="遵守来源 Retry-After",
                                seconds=int(traffic.times[host] - time.monotonic()) + 1,
                            )
                            continue
                        if (
                            max_files is not None
                            and job["kind"] in ("download", "media")
                            and already
                            + results["saved"]
                            + sum(j["kind"] in ("download", "media") for j, _, _ in occupied.values())
                            >= max_files
                        ):
                            continue
                        v.room()
                        p = policy_for(v, job["source_id"])
                        if p.get("adapter") in ("school_library", "community") and job["kind"] in (
                            "download",
                            "media",
                        ):
                            # 限定用途的动态按钮绝不能降级成普通 GET，也不把目录地址当附件。
                            record(
                                v,
                                job,
                                "blocked",
                                error=(
                                    "需以学校教学用途明确启动浏览器下载阶段"
                                    if p["adapter"] == "school_library"
                                    else "请在社区采集阶段核对固定提交和分片"
                                ),
                                days=0,
                                evidence={"attempts": 0},
                            )
                            results["blocked"] += 1
                            continue
                        target = url
                        if urlsplit(url).fragment.startswith("price-attachment-"):
                            from .price_survey import button_location, button_policy

                            target = button_location(v, job, p, url)
                            if not target:
                                record(
                                    v,
                                    job,
                                    "blocked",
                                    error="原公告附件按钮不唯一或快照损坏，需复查",
                                    evidence={"attempts": 0},
                                )
                                results["blocked"] += 1
                                continue
                            p = button_policy(p, url)
                        claim(v, job)
                        part = v.file(f"staging/{job['id']}.part")
                        future = pool.submit(
                            transfer,
                            client,
                            target,
                            p,
                            part,
                            traffic,
                            stored_snapshot(
                                v,
                                job["source_id"],
                                url,
                                share_file=not job["attempts"] and job["kind"] in ("download", "media"),
                            ),
                        )
                        occupied[future] = (job, p, host)
                        busy.add(host)
                    if local and occupied:
                        local()
                    if occupied:
                        ready, _ = wait(occupied, timeout=0.5, return_when=FIRST_COMPLETED)
                        for future in ready:
                            finish(future)
            except (KeyboardInterrupt, Pause) as exc:
                stopped = str(exc) or "用户中断"
                traffic.cancel.set()
            finally:
                for future in list(occupied):
                    finish(future)
    finally:
        if own:
            client.close()
        atomic(
            v.file("state/progress.json"),
            dump(
                {
                    "run_id": v.run_id,
                    "bytes": traffic.total,
                    "active": {},
                    "at": now(),
                    "results": dict(results),
                }
            ),
        )
        batch.flush()
    if stopped or results["paused"] or results["pages_paused"]:
        raise Pause(stopped or "仍有超出可用空间的任务")
    return dict(results)


def close_run(v, term, stats, *, reason=None, offline=False, selected=None):
    """定向任务按选中的册子结账。另记同学期积压，避免把别批的工作算成失败。"""
    backlog = v.scalar(
        "SELECT count(*) FROM job WHERE term=? AND state IN ('queued','running','paused')", (term,)
    )
    remaining = backlog
    if selected is not None:
        remaining = v.scalar(
            """WITH chosen AS (SELECT value FROM json_each(?))
               SELECT count(*) FROM job WHERE term=? AND state IN ('queued','running','paused')
               AND (run_id=? OR (kind='download' AND ref IN chosen)
                    OR (kind='analyze' AND json_extract(payload,'$.candidate') IN chosen))""",
            (dump(sorted(selected)), term, v.run_id),
        )
        stats = {**stats, "term_backlog": backlog}
    failures = v.scalar(
        "SELECT count(*) FROM job WHERE run_id=? AND state IN ('failed','quarantine','gone','restricted','blocked')",
        (v.run_id,),
    )
    code = (2 if reason == "用户中断" else 4) if reason else 2 if failures or remaining else 0
    if offline and not reason and not failures:
        code = 0
    state = "paused" if reason else "offline" if offline else "partial" if code else "done"
    stats = {**stats, "remaining": remaining, "failures": failures, "reason": reason}
    v.update("run", v.run_id, ended=now(), state=state, stats=dump(stats), exit_code=code)
    v.db.commit()
    return code
