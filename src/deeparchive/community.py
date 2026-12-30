"""公开仓库到本机原件库。只传送经过固定提交目录核对的文件，受限即止。"""

import contextlib
import hashlib
import os
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from urllib.parse import unquote, urlsplit

from . import archive, engine, jobs, sources, verify
from . import community_index as index
from .fetch import Response, Traffic, allowed, make_client, transfer
from .storage import ConfigurationError, Pause, atomic, digest, dump, key, now, parse, space

ROOT = "staging/community/"
TRANSPORT_ERRORS = frozenset(
    (
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "ReadError",
        "WriteError",
        "WriteTimeout",
        "RemoteProtocolError",
        "ProxyError",
    )
)


def exact(url):
    parsed = urlsplit(url)
    return {"allow": [parsed.netloc + unquote(parsed.path)]}


class FetchError(ValueError):
    def __init__(self, result):
        super().__init__(result.error or result.status)
        self.result = result


def interpret(sid, commit, files, read):
    if sid == index.UNIFIED:
        return index.unified(commit, files)
    if sid == index.SHANGHAI:
        from .shanghai_index import bookcase

        return bookcase(commit, files, read("books/bookcase.json"))
    if sid == index.HIGH:
        return index.senior(commit, files, read)
    if sid == index.NEW:
        return index.manifest(commit, files, read("catalog.json"), read("SHA256SUMS.txt"))
    if sid == index.TAP:
        return index.school_tree(commit, files)
    raise index.CatalogError("未支持的社区目录")


def get_index(v, sid, client, traffic, *, commit=None):
    """递归目录返回截断、丢字段或书目互相矛盾时，不用新目录覆盖旧结果。"""
    repo, branch = index.REPOS[sid]
    p = sources.policy_for(v, sid)
    api = "https://api.github.com/repos/" + repo + "/git/"
    artifacts = []

    def read(url, name, expected=None):
        if not allowed(url, p):
            raise index.CatalogError("目录不在来源白名单")
        # 目录和正文均限定到本次精确仓库。元数据不得跳转去文件主机。
        part = v.file(ROOT + key(url) + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)
        if expected and expected["size"] > 16 * 1024**2:
            raise index.CatalogError("书目清单过大，需复查格式")
        r = transfer(client, url, exact(url), part, traffic)
        if r.status != "saved":
            raise FetchError(r)
        if (
            r.size > 16 * 1024**2
            or not r.size
            or (expected and index.verify_stream(part, [expected]) != r.sha)
        ):
            raise index.CatalogError("书目清单长度或 Git 对象不符")
        data = part.read_bytes()
        artifacts.append((url, name, r, data))
        return data

    if commit is None:
        ref = index.checked_json(read(api + "ref/heads/" + branch, "ref.json"))
        target = ref.get("object")
        if (
            ref.get("ref") != "refs/heads/" + branch
            or not isinstance(target, dict)
            or target.get("type") != "commit"
        ):
            raise index.CatalogError("公开分支与配置不匹配")
        commit = index.revision(target.get("sha"))
    index.revision(commit)
    tree = read(api + "trees/" + commit + "?recursive=1", "tree.json")
    files = index.check_tree(tree, commit)

    def metadata(name):
        if name not in files:
            raise index.CatalogError("缺少 " + name)
        return read(index.source_url(sid, commit, name, raw=True), name, files[name])

    if sid != index.UNIFIED or "README.md" in files:
        metadata("README.md")
    rows = interpret(sid, commit, files, metadata)
    previous = parse(v.meta("community:" + sid))
    if previous.get("entries", 0) * 0.8 > len(rows):
        raise index.CatalogError("本次书目数明显下降，保留原目录待核")
    return dict(rows=rows, commit=commit, artifacts=artifacts, source=sid)


def register_index(v, bundle, term):
    sid = bundle["source"]
    commit = bundle["commit"]
    p = sources.policy_for(v, sid)
    rows = bundle["rows"]
    summary = dict(
        commit=commit, entries=len(rows), eligible=sum(not x["detail"]["exclusion"] for x in rows)
    )
    snapshots = {}
    for url, name, r, data in bundle["artifacts"]:
        dest = v.file("snapshots/community/" + r.sha + ".data")
        if not dest.exists() or digest(dest) != r.sha:
            atomic(dest, data)
        if digest(dest) != r.sha:
            raise ValueError("元数据摘要不符")
        r.path = dest
        snapshots[name] = sources.snapshot(v, p, url, r, name, summary)[0]
    page = index.source_url(sid, commit)
    snap = snapshots["tree.json"]
    units = []
    for row in rows:
        detail = {**row["detail"], "indexes": snapshots}
        excluded = detail["exclusion"]
        cid = sources.candidate(
            v,
            sid,
            row["url"],
            row["title"],
            row["kind"],
            row["role"],
            term,
            snap=snap,
            page=page,
            detail=detail,
            access="metadata_only" if excluded else "community",
            state="metadata_only" if excluded else "located",
        )
        if excluded:
            continue
        job = v.enqueue(
            "download",
            term,
            cid,
            dict(url=row["url"], kind=row["kind"], via="community", commit=commit),
            source=sid,
            priority=row["priority"],
        )
        if v.meta("priority.enabled") == "1":
            v.sql(
                "UPDATE job SET state='parked',updated=? WHERE id=? AND state='queued' AND run_id IS NULL",
                (now(), job),
            )
        units.append({**row, "detail": detail, "job": job, "cid": cid})
    v.setmeta("community:" + sid, dump({**summary, "indexes": snapshots, "checked": now()}))
    v.event("community.index", sid, **summary, indexes=snapshots)
    v.db.commit()
    return units


class Existing:
    """长度只用于缩小候选。每个 Git 分片和本地登记的完整 SHA-256 均须吻合。"""

    def __init__(self, v):
        self.by_size = defaultdict(dict)
        self.v = v
        for a in v.all("SELECT bytes,hash,path FROM asset WHERE format='pdf' AND technical='passed'"):
            self.by_size[a["bytes"]][a["hash"]] = a["path"]

    def find(self, u):
        d = u["detail"]
        for sha, name in self.by_size[d["expected_bytes"]].items():
            if d["expected_hash"] and d["expected_hash"] != sha:
                continue
            path = self.v.file(name)
            if index.verify_stream(path, d["parts"]) == sha:
                return Response("reused", u["url"], path, sha, d["expected_bytes"], attempts=0)

    def add(self, r):
        self.by_size[r.size][r.sha] = r.path.relative_to(self.v.home).as_posix()


def staged(v, oid):
    return v.file(ROOT + index.revision(oid) + ".part")


def assemble(v, u, parts):
    d = u["detail"]
    path = v.file(ROOT + key(d["parts"]) + ".joined")
    if sha := index.verify_stream(path, d["parts"]):
        return path, sha
    v.room(d["expected_bytes"])
    h = hashlib.sha256()
    with path.open("wb") as out:
        for part in parts:
            with part.open("rb") as f:
                while buf := f.read(1024**2):
                    v.room(len(buf))
                    out.write(buf)
                    h.update(buf)
        out.flush()
        os.fsync(out.fileno())
    sha = h.hexdigest()
    if index.verify_stream(path, d["parts"]) != sha:
        raise archive.InvalidAsset("合并文件与原始分片不一致")
    return path, sha


def acquire(v, u, traffic, client, existing, *, local_only=False):
    """仅接收实际列出的 Git PDF 或连续分片。只信任经复核的断点。"""
    sid = u["source"]
    d = u["detail"]
    if d["exclusion"] or u["url"] != index.source_url(sid, d["commit"], d["parts"][0]["path"]):
        raise ConfigurationError("已排除、来源或路径不符")
    if result := existing.find(u):
        return result
    validated = []
    attempts = transferred = 0
    for e in d["parts"]:
        url = index.source_url(sid, d["commit"], e["path"], raw=True)
        if e.get("lfs"):
            url = index.media_url(sid, d["commit"], e)
        path = staged(v, e["sha"])
        path.parent.mkdir(parents=True, exist_ok=True)
        sha = index.verify_stream(path, [e])
        if not sha:
            if local_only:
                return None
            if not allowed(url, sources.policy_for(v, sid)):
                raise ConfigurationError("文件超出来源许可路径")
            v.room(max(0, e["size"] - (path.stat().st_size if path.is_file() else 0)))
            r = transfer(client, url, exact(url), path, traffic)
            attempts += r.attempts
            transferred += r.transferred
            if r.status != "saved":
                r.attempts = attempts
                r.transferred = transferred
                return r
            sha = index.verify_stream(path, [e])
            if not sha or r.sha != sha:
                reason = archive.restriction(path)
                return Response(
                    "restricted" if reason else "quarantine",
                    url,
                    path,
                    r.sha,
                    r.size,
                    r.status_code,
                    error=reason or "文件与固定提交的 Git 对象或长度不符",
                    attempts=attempts,
                    transferred=transferred,
                )
        else:
            # 可由另一阶段先行预取，断点文件从不充当字节证据。
            meta = path.with_suffix(".resume")
            if meta.is_file():
                try:
                    state = parse(meta.read_text("utf8"))
                    if state.get("url") == url and state.get("hash") == sha:
                        attempts += 1
                        transferred += e["size"]
                except (ValueError, OSError, AttributeError):
                    pass
        validated.append(path)
    if len(validated) > 1:
        path, sha = assemble(v, u, validated)
        url = u["url"]
    r = Response(
        "saved", url, path, sha, path.stat().st_size, attempts=attempts, transferred=transferred
    )
    if r.size != d["expected_bytes"] or (d["expected_hash"] and d["expected_hash"] != sha):
        r.status, r.error = "quarantine", "整册 SHA-256 或长度与清单不符"
    return r


def internal_notice(path):
    """重复出现的整页页首内部资料标记。正文引用或单页词语不作此认定。"""
    import pymupdf as fitz

    found = []
    with fitz.open(path, filetype="pdf") as doc:
        for n, p in enumerate(doc, 1):
            text = verify.norm(p.get_text("text", flags=fitz.TEXTFLAGS_TEXT)[:140])
            if text.startswith(("[内部资料请勿外传]", "【内部资料请勿外传】", "内部资料请勿外传")):
                found.append(n)
                if len(found) >= 2:
                    return found
    return []


def discard_staged(v, r, parts):
    """只清除本次校验通过的下载临时件，不影响既有馆藏。"""
    chosen = [(staged(v, e["sha"]), [e]) for e in parts]
    if len(parts) > 1:
        chosen.append((v.file(ROOT + key(parts) + ".joined"), parts))
    if r.path not in {p for p, _ in chosen}:
        return
    for path, group in chosen:
        if (
            path.parent == v.home / "staging" / "community"
            and path.is_file()
            and not path.is_symlink()
            and path.stat().st_nlink == 1
            and index.verify_stream(path, group)
        ):
            path.unlink()


def record(v, u, j, r, existing):
    d = u["detail"]
    state = r.status
    error = r.error
    proof = dict(
        attempts=r.attempts,
        transferred=r.transferred,
        commit=d["commit"],
        path=d["git_path"],
        parts=len(d["parts"]),
        hash=r.sha,
        sha256=r.sha,
        bytes=r.size,
        http=r.status_code,
    )
    if state in ("saved", "reused"):
        try:
            fmt, pages = archive.inspect_file(r.path, "pdf")
            if fmt != "pdf" or (d["expected_pages"] and d["expected_pages"] != pages):
                raise archive.InvalidAsset("PDF 页数与清单不一致")
            proof.update(pages=pages, verified=True)
            marked = internal_notice(r.path) if state == "saved" else []
            if marked:
                from . import personal

                proof["internal_pages"] = marked
                c = v.one("SELECT * FROM candidate WHERE id=?", (u["cid"],))
                if (
                    c
                    and c["access"] == "community"
                    and c["kind"] == "student"
                    and c["role"] == "full"
                    and not d.get("exclusion")
                    and personal.permitted(v, c["source_id"], c["term"])
                ):
                    personal.annotate(v, c["id"], r.sha, marked)
                    proof["personal_only"] = True
            if marked and not proof.get("personal_only"):
                state, error = "restricted", "文件标有内部资料请勿外传，仅登记线索"
                discard_staged(v, r, d["parts"])
                v.update("candidate", u["cid"], access="metadata_only")
        except archive.InvalidAsset as exc:
            state, error = "quarantine", str(exc)
        except (RuntimeError, ValueError) as exc:
            state, error = "quarantine", "PDF 文本层无法复核 " + str(exc)[:70]
        else:
            if not marked or proof.get("personal_only"):
                try:
                    state = archive.store(v, u["cid"], r)
                    existing.add(r)
                except archive.InvalidAsset as exc:
                    error = str(exc)
                    state = "quarantine"
                    r.path = None  # store 已经完成隔离
    if state == "quarantine" and r.path:
        archive.quarantine(v, r.path, u["cid"], error, r.sha)
    jobs.record(
        v,
        j,
        state,
        evidence=proof,
        days=0 if state in jobs.SUCCESS else None,
        error=error or None,
        seconds=r.retry if r.retry > 30 else None,
    )
    if state in jobs.SUCCESS:
        for part in d["parts"]:
            path = staged(v, part["sha"])
            if path.is_file() and index.verify_stream(path, [part]):
                path.unlink()
            path.with_suffix(".resume").unlink(missing_ok=True)
    return state


def reload_index(v, sid):
    """离线恢复也要重新读封存快照并校验，不依靠可编辑的导出 CSV。"""
    saved = parse(v.meta("community:" + sid))
    if not saved:
        raise index.CatalogError("没有已封存的社区目录")
    commit = index.revision(saved["commit"])
    artifacts = []

    def read(name, expected=None):
        snap = v.one(
            "SELECT * FROM snapshot WHERE id=? AND source_id=?", (saved["indexes"].get(name), sid)
        )
        if not snap:
            raise index.CatalogError("缺少原目录快照")
        path = v.file(snap["path"])
        if (
            not path.is_file()
            or digest(path) != snap["hash"]
            or (expected and index.verify_stream(path, [expected]) != snap["hash"])
        ):
            raise index.CatalogError("已封存目录损坏")
        data = path.read_bytes()
        artifacts.append(
            (
                snap["url"],
                name,
                Response("reused", snap["final_url"], path, snap["hash"], len(data), attempts=0),
                data,
            )
        )
        return data

    if "ref.json" in saved["indexes"]:
        ref = index.checked_json(read("ref.json"))
        if ref.get("object", {}).get("sha") != commit:
            raise index.CatalogError("原分支快照不对应")
    files = index.check_tree(read("tree.json"), commit)
    if sid != index.UNIFIED or "README.md" in files:
        read("README.md", files["README.md"])
    rows = interpret(sid, commit, files, lambda name: read(name, files[name]))
    return dict(commit=commit, rows=rows, source=sid, artifacts=artifacts)


def scan(v, client, traffic, *, refresh=False, offline=False, selected=()):
    bundles = []
    errors = {}
    for sid in selected or (index.NEW, index.TAP):
        try:
            if not refresh or offline:
                if offline or v.meta("community:" + sid):
                    bundles.append(reload_index(v, sid))
                    continue
            bundles.append(get_index(v, sid, client, traffic))
        except (index.CatalogError, FetchError, UnicodeError, OSError, KeyError) as exc:
            errors[sid] = str(exc)[:160]
            if isinstance(exc, FetchError) and (
                exc.result.status == "restricted" or exc.result.status_code == 429
            ):
                break
    return bundles, errors


def describe(bundles):
    return {
        b["source"]: dict(
            commit=b["commit"],
            rows=len(b["rows"]),
            eligible=sum(not x["detail"]["exclusion"] for x in b["rows"]),
            split=sum(not x["detail"]["exclusion"] and len(x["detail"]["parts"]) > 1 for x in b["rows"]),
            gross_bytes=sum(
                x["detail"]["expected_bytes"] for x in b["rows"] if not x["detail"]["exclusion"]
            ),
        )
        for b in bundles
    }


def schedule(v, units, existing, counters):
    for u in sorted(
        units, key=lambda u: (u["priority"], len(u["detail"]["parts"]) > 1, u["detail"]["git_path"])
    ):
        j = v.one("SELECT * FROM job WHERE id=?", (u["job"],))
        if v.scalar(
            """SELECT 1 FROM priority_retired pr JOIN acquisition ac ON ac.hash=pr.hash
                       WHERE ac.candidate_id=? AND pr.state IN ('planned','removed')""",
            (u["cid"],),
        ):
            counters["retired"] += 1
            continue
        if j["state"] == "done":
            r = existing.find(u)
            if r and v.scalar(
                "SELECT 1 FROM acquisition WHERE candidate_id=? AND hash=? AND role!='excluded'",
                (u["cid"], r.sha),
            ):
                counters["verified_existing"] += 1
                continue
            v.issue("integrity", "既有社区文件与索引不符，重新校验下载", candidate=u["cid"])
            v.update("job", j["id"], state="queued", updated=now(), next_check=None)
        elif j["state"] not in ("queued", "paused", "blocked"):
            counters["held"] += 1
            continue
        yield u, j


class Prefetch:
    """利用网络等待时间预读刚到的 PDF。工作进程不读写正式 SQLite。"""

    def __init__(self, v, term, batch, stack, selected=None):

        import psutil

        self.v = v
        self.term = term
        self.pending = {}
        self.selected = selected
        self.batch = batch
        self.pool = None
        opts = v.cfg["verify"]
        self.workers = min(
            int(opts.get("analysis_workers", 3)),
            4,
            (os.cpu_count() or 1) // 2,
            (psutil.virtual_memory().available // 1024**2 - 2048) // (512 + opts.get("ocr_mib", 768)),
        )
        if self.workers > 0 and verify.spawn_ready() and not v.cfg.get("ai", {}).get("enabled"):
            self.pool = stack.enter_context(
                ProcessPoolExecutor(max_workers=self.workers, mp_context=get_context("spawn"))
            )

    def step(self, *, finish=False):
        if not self.pool:
            return
        v = self.v
        for sha, (job, future) in list(self.pending.items()):
            if finish or future.done():
                engine.execute(v, job, self.batch, prepared=future)
                del self.pending[sha]
        if finish or len(self.pending) >= self.workers * 2:
            return
        work = v.all(
            """SELECT j.*,a.path FROM job j JOIN asset a ON a.hash=j.ref
            JOIN source s ON s.id=j.source_id
            WHERE j.kind='analyze' AND j.term=? AND j.state='queued' AND s.adapter='community'
            AND a.format='pdf' AND a.technical='passed' AND a.evidence IS NULL ORDER BY j.created LIMIT ?""",
            (self.term, self.workers * 5),
        )
        for j in work:
            if self.selected is not None and parse(j["payload"]).get("candidate") not in self.selected:
                continue
            sha = j["ref"]
            if sha in self.pending:
                continue
            future = self.pool.submit(
                verify.read_chapter, v.file(j["path"]), sha, v.home / "cache", v.cfg["verify"]
            )
            self.pending[sha] = (j, future)
            if len(self.pending) >= self.workers * 2:
                break


def copy(v, term, bundles, client, traffic, *, offline=False, errors=None, selected=None):
    if v.meta("priority.enabled") == "1" and selected is None:
        raise ConfigurationError("当前使用新版主科索引，请按 priority 计划采集")
    errors = errors or {}
    summary = Counter()
    reason = None
    jobs.start_run(
        v,
        term,
        dict(
            profile="discovery",
            phase="community",
            targeted=selected is not None,
            indexes=describe(bundles),
            scope=index.USE,
            offline=offline,
        ),
        scoped=selected is not None,
    )

    def hook():
        engine.consume(v)
        if v.meta("paused") == "1":
            raise Pause("用户暂停")
        v.room()

    def checkpoint():
        atomic(
            v.file("state/community-progress.json"),
            dump(
                dict(
                    at=now(),
                    run=v.run_id,
                    results=dict(summary),
                    indexes=describe(bundles),
                    network_bytes=traffic.total,
                    disk=space(v.home, v.cfg),
                    issues=errors,
                    reason=reason,
                )
            ),
        )

    batch = jobs.Batches(v, checkpoint)
    try:
        archive.recover(v)
        for sid, error in errors.items():
            v.issue("community", "社区目录未完成，保留原快照", source=sid, error=error)
            summary["index_error"] += 1
        units = [u for bundle in bundles for u in register_index(v, bundle, term)]
        if selected is not None:
            units = [dict(u, priority=selected[u["cid"]]) for u in units if u["cid"] in selected]
            for u in units:
                row = v.one("SELECT state,error FROM job WHERE id=?", (u["job"],))
                if row["state"] in ("parked", "running") or (
                    row["state"] == "failed" and row["error"] in TRANSPORT_ERRORS
                ):
                    v.update(
                        "job",
                        u["job"],
                        state="queued",
                        priority=u["priority"],
                        updated=now(),
                        next_check=None,
                        lease=None,
                    )
            v.db.commit()
        existing = Existing(v)
        gate = parse(v.meta("restricted_host:raw.githubusercontent.com"))
        checkpoint()
        with contextlib.ExitStack() as stack:
            prefetch = Prefetch(v, term, batch, stack, selected)
            consecutive = 0
            for u, j in schedule(v, units, existing, summary):
                hook()
                prefetch.step()
                limited = gate.get("until", "") > now()
                jobs.claim(v, j)
                try:
                    r = acquire(v, u, traffic, client, existing, local_only=offline or limited)
                except Pause as exc:
                    r = Response("paused", u["url"], error=str(exc))
                except (OSError, archive.InvalidAsset) as exc:
                    r = Response("failed", u["url"], error=type(exc).__name__ + " " + str(exc)[:100])
                if r is None and offline:
                    v.update(
                        "job",
                        j["id"],
                        state="queued",
                        attempts=j["attempts"],
                        run_id=j["run_id"],
                        lease=None,
                        updated=now(),
                    )
                    summary["pending"] += 1
                    v.db.commit()
                    continue
                if r is None:
                    r = Response(
                        "restricted", u["url"], error="同一主机已触发限制，未请求本文件", attempts=0
                    )
                if not limited and (r.status == "restricted" or r.status_code == 429 or r.retry > 30):
                    gate = dict(
                        job=j["id"],
                        until=now(seconds=r.retry)
                        if r.retry
                        else now(days=1 if r.status_code == 429 else 30),
                        evidence=dict(http=r.status_code, error=r.error),
                    )
                    v.setmeta("restricted_host:raw.githubusercontent.com", dump(gate))
                state = record(v, u, j, r, existing)
                summary[state] += 1
                batch.add(state)
                consecutive = (
                    consecutive + 1 if (state == "failed" and r.error in TRANSPORT_ERRORS) else 0
                )
                if selected is not None and consecutive >= 3:
                    reason = "同一来源连续三次连接失败，保留未尝试任务及分片"
                    summary["network_paused"] += 1
                    break
                if selected is not None and gate.get("until", "") > now() and not offline:
                    reason = "来源暂时限制访问，保留其余任务"
                    summary["source_paused"] += 1
                    break
                if state == "paused":
                    if space(v.home, v.cfg)["available"] <= 0 or "用户" in (r.error or ""):
                        raise Pause(r.error)
                    continue
                if summary.total() % 10 == 0 or u["priority"] == 0:
                    checkpoint()
            prefetch.step(finish=True)
        if selected is not None:
            for j in v.all(
                """SELECT * FROM job WHERE term=? AND kind='analyze'
                AND state='queued' ORDER BY priority,created""",
                (term,),
            ):
                if parse(j["payload"]).get("candidate") in selected:
                    hook()
                    engine.execute(v, j, batch)
        else:
            engine.local_queue(v, term, engine.LOCAL, batch, hook)
            engine.rematch(v)
        batch.flush()
        if summary["paused"]:
            raise Pause("余量不足以容纳剩余原件，已保留分片")
    except BaseException as exc:
        reason = str(exc)[:160] or type(exc).__name__
        v.db.rollback()
        raise
    finally:
        v.sql("UPDATE job SET state='paused',lease=NULL WHERE state='running' AND run_id=?", (v.run_id,))
        jobs.close_run(v, term, dict(summary), reason=reason, selected=selected)
        checkpoint()
    return dict(summary)


def run(v, term, *, apply=False, refresh=False, offline=False, selected=()):
    if apply and v.meta("priority.enabled") == "1":
        raise ConfigurationError("整库采集已停用。请执行 priority --collect 定向获取新版学生整册")
    traffic = Traffic(v.home, v.cfg)
    if refresh and offline:
        raise ConfigurationError("离线模式不能刷新社区来源")
    with make_client(v.cfg) as client:
        bundles, errors = scan(v, client, traffic, refresh=refresh, offline=offline, selected=selected)
        data = dict(indexes=describe(bundles), errors=errors, scope=index.USE, apply=apply)
        if apply:
            data.update(copy(v, term, bundles, client, traffic, offline=offline, errors=errors))
    return data
