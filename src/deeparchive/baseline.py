"""冻结当前学期、原件范围和已生成的报告，重复运行只能复核同一个基线。"""

import os
import shutil
from collections import defaultdict

from .backup import backup
from .export import brief
from .query import CORE, Library, scope_test
from .storage import ConfigurationError, atomic, digest, dump, inside, now, parse, uid


def holding_roles(lib):
    roles = defaultdict(set)
    for r in lib.items.values():
        if not r["verified_pdf"] or r["kind"] not in ("student", "teacher", "standard"):
            continue
        versions = {x["id"] for x in r["versions"] if x["verified_pdf"]}
        for f in r["files"]:
            if (
                f["role"] in CORE
                and f["version"] in versions
                and f["match"] == "confirmed"
                and f["format"] == "pdf"
                and f["original"]
                and not f["blocking"]
                and f["technical"] == "passed"
            ):
                roles[f["hash"]].add(r["kind"])
    return {h: sorted(r) for h, r in roles.items()}


def scope(lib, term):
    return {r["id"]: r for r in lib.items.values() if scope_test(r, {"term": term}, True)}


def read_baseline(v, term, *, verify=False):
    folder = v.file(f"reports/baseline/{term}")
    file = folder / "baseline.json"
    if not file.is_file():
        return None
    if digest(file) != (folder / "baseline.sha256").read_text("ascii").strip():
        raise ConfigurationError("对照基线校验失败")
    b = parse(file.read_text("utf8"))
    if b["vault"] != v.uuid or b["term"] != term:
        raise ConfigurationError("对照基线与资料库或学期不符")
    if verify:
        for name, sha in b["reports"].items():
            if digest(inside(folder, name)) != sha:
                raise ConfigurationError(f"冻结的报表校验失败 {name}")
        if digest(v.file(f"backups/index/sets/{b['index']}/manifest.json")) != b["index_hash"]:
            raise ConfigurationError("基线索引清单校验失败")
    return b


def freeze(v, term):
    old = read_baseline(v, term, verify=True)
    if old:
        return old
    latest = v.file("reports/latest")
    dest = v.file(f"reports/baseline/{term}")
    if dest.exists() or v.scalar("SELECT 1 FROM run WHERE state='running'"):
        raise ConfigurationError("已有未完成的采集或基线目录")
    lib = Library(v)
    expected = lib.coverage(term=term)
    last = parse((latest / "coverage.json").read_text("utf8"))
    if any(
        last[k] != expected[k]
        for k in ("term", "by_kind", "denominator", "original_pdf", "verified_pdf")
    ):
        raise ConfigurationError("最新报表与当前资料库不一致，需先核对再冻结")
    reports = {p.name: digest(p) for p in latest.iterdir() if p.is_file() and not p.is_symlink()}
    v.room(sum((latest / f).stat().st_size for f in reports))
    work = v.file("reports/baseline/.pending-" + uid())
    work.mkdir(parents=True)
    for f, sha in reports.items():
        shutil.copyfile(latest / f, work / f)
        if digest(work / f) != sha:
            raise ConfigurationError(f"基线报表变动 {f}")
    backup(v)
    bid = (v.file("backups/index/LATEST")).read_text("ascii").strip()
    manifest = v.file(f"backups/index/sets/{bid}/manifest.json")
    obj = holding_roles(lib)
    data = dict(
        vault=v.uuid,
        term=term,
        at=now(),
        run=v.scalar("SELECT id FROM run WHERE ended IS NOT NULL ORDER BY ended DESC LIMIT 1"),
        reports=reports,
        index=bid,
        index_hash=digest(manifest),
        version=v.scalar("PRAGMA user_version"),
        items={i: brief(r) for i, r in scope(lib, term).items()},
        objects={
            sha: dict(
                active=sha in lib.active,
                roles=obj.get(sha, []),
                format=a["format"],
                technical=a["technical"],
            )
            for sha, a in lib.objects.items()
        },
        totals=lib.totals(),
        coverage=last,
        decisions=[r["id"] for r in v.all("select id from decision order by id")],
    )
    atomic(work / "baseline.json", dump(data))
    atomic(work / "baseline.sha256", digest(work / "baseline.json"))
    os.rename(work, dest)
    v.event("baseline.freeze", term, index=bid, sha256=digest(dest / "baseline.json"))
    return read_baseline(v, term, verify=True)
