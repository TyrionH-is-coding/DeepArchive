"""统一查询口径。出版物、可读对象、选用证据、任务分别计数。"""

import re
from collections import Counter, defaultdict
from pathlib import Path

from .catalog import EDITION_KEYS, KINDS, catalog_ledger, metadata, publisher_ledger
from .sections import progress as section_progress
from .storage import ConfigurationError, expand_evidence, key, local, now, parse, space
from .verify import norm

LABELS = dict(
    student="学生教材",
    teacher="教师用书",
    standard="课程标准",
    plan="课程方案",
    catalog="用书目录",
    exercise="练习与活动",
    poster="教学挂图",
    atlas="图册",
    slides="课件",
    guidance="教学指导",
    exam="考试资料",
    audio="音频",
    video="视频",
    other="其他资料",
    sample="样章",
    notice="通知",
    bundle="压缩包",
    errata="勘误",
    portal="入口",
)
FILTERS = {
    "q",
    "term",
    "stage",
    "grade",
    "subject",
    "publisher",
    "kind",
    "has_pdf",
    "region",
    "scope",
    "system",
    "isbn",
    "edition",
    "variant",
    "volume",
    "course",
    "status",
    "counted",
}
CORE = ("full", "part", "companion")
INITIAL = ("ECNU-01", "CN-01", "SH-01", "QD-01")


def check_filters(filters):
    for field, value in filters.items():
        if field not in FILTERS or not isinstance(value, (str, bool)) or len(str(value)) > 256:
            raise ConfigurationError("非法筛选字段或值")
        if field in ("has_pdf", "counted") and str(value).lower() not in ("true", "false", "1", "0"):
            raise ConfigurationError("布尔筛选值须为 true 或 false")
        if field == "kind" and value not in KINDS:
            raise ConfigurationError("资料类型无效")
        if field == "term" and not re.fullmatch(
            r"(\d{4}-(?:spring|autumn)|unknown|historical)", str(value)
        ):
            raise ConfigurationError("学期格式应为 YYYY-spring 或 YYYY-autumn")
        if field == "status" and value not in (
            "verified",
            "missing",
            "restricted",
            "located",
            "local",
            "incomplete",
            "pending",
            "review",
            "failed",
            "unconfirmed",
        ):
            raise ConfigurationError("无效的状态")


def scope_test(row, filters, confirmed=False):
    return any(
        (not confirmed or x["counted"])
        and all(not filters.get(k) or x[k] == filters[k] for k in ("term", "region"))
        for x in row["evidence"]
    )


def accepts(row, filters):
    for field, val in filters.items():
        if field in ("region", "term"):
            continue
        if field in ("has_pdf", "counted"):
            result = scope_test(row, filters, True) if field == "counted" else row["has_pdf"]
            if bool(result) != (str(val).lower() in ("true", "1")):
                return False
        elif field == "q":
            if not all(norm(word) in row["keywords"] for word in str(val).split()):
                return False
        elif field == "status":
            if val == "verified":
                if not row["verified_pdf"]:
                    return False
            elif val == "unconfirmed":
                if row["verified_pdf"]:
                    return False
            elif val == "incomplete":
                if not row["missing_parts"]:
                    return False
            elif val not in (row["access"], row["check"]):
                return False
        elif field == "stage" and val == "义务教育":
            if row["stage"] not in ("小学", "初中", "义务教育"):
                return False
        elif norm(row.get(field)) != norm(val):
            return False
    return not (filters.get("term") or filters.get("region")) or scope_test(row, filters)


def progress(row):
    """只在同一版本内汇总分卷，非原始件不能补齐原始 PDF。"""
    groups = defaultdict(list)
    for f in row["files"]:
        if f["match"] != "rejected" and f["role"] in CORE:
            groups[f["version"]].append(f)
    row.update(
        located=bool(groups),
        arrived=False,
        original_pdf=False,
        verified=False,
        verified_pdf=False,
        missing_parts=list(range(1, row["total"] + 1)),
        versions=[],
    )
    for name, files in groups.items():
        need = set(range(1, max(row["total"], max(f["total"] for f in files)) + 1))
        valid = [f for f in files if f["technical"] == "passed"]
        full = {f["part"] for f in valid}
        pdf = {f["part"] for f in valid if f["original"] and f["format"] == "pdf"}
        good = [f for f in valid if f["match"] == "confirmed" and not f["blocking"]]
        confirmed = {f["part"] for f in good}
        verified_pdf = {f["part"] for f in good if f["original"] and f["format"] == "pdf"}
        gap = sorted(need - full)
        if not row["versions"] or len(gap) < len(row["missing_parts"]):
            row["missing_parts"] = gap
        row["versions"].append(
            dict(
                id=name,
                missing=gap,
                missing_pdf=sorted(need - pdf),
                verified_pdf=not (need - verified_pdf),
            )
        )
        for k, parts in [
            ("arrived", full),
            ("original_pdf", pdf),
            ("verified", confirmed),
            ("verified_pdf", verified_pdf),
        ]:
            if need <= parts:
                row[k] = True
    valid = [f for f in row["files"] if f["match"] != "rejected"]
    row["sections"] = section_progress(valid)
    row["has_pdf"] = any(f["technical"] == "passed" and f["format"] == "pdf" for f in valid)
    row["access"] = (
        "local"
        if any(f["technical"] == "passed" for f in valid)
        else "restricted"
        if any(f["state"] == "restricted" for f in valid)
        else "located"
        if groups or valid
        else "missing"
    )
    row["located"] = bool(valid)
    row["check"] = (
        "passed"
        if row["verified"]
        else "review"
        if row["access"] == "local"
        else "failed"
        if any(f["technical"] == "failed" for f in valid)
        else "pending"
    )
    row["match"] = (
        "confirmed"
        if row["verified"]
        else "candidate"
        if valid
        else "rejected"
        if row["files"]
        else "unmatched"
    )
    if row["access"] == "local" and not groups:
        row["missing_parts"] = []
    row["set_complete"] = bool(row["verified"] and not row.get("medium"))
    tokens = [row.get(k) for k in EDITION_KEYS] + [LABELS.get(row["kind"])]
    tokens.extend(x["code"] for x in row["evidence"])
    tokens.extend(f["name"] for f in valid)
    row["keywords"] = norm(" ".join(str(t) for t in tokens if t))
    row["files"].sort(
        key=lambda x: (x["match"] != "confirmed", x["technical"] != "passed", x["version"], x["part"])
    )


def _stub(ident, title, kind, scope, fields=None):
    f = fields or metadata({"title_raw": title})
    return {
        **f,
        "id": ident,
        "title": title,
        "kind": kind,
        "scope": scope,
        "total": 1,
        "pending": None,
        "companion": "unknown",
        "evidence": [],
        "files": [],
        "reviews": [],
        "relations": [],
        "attempts": [],
    }


def _asset(v):
    objects = {}
    for a in v.all("""SELECT id,hash,format,path,pages,bytes,technical,blocking,acquired,checked,
                       json_extract(evidence,'$.type') style,json_extract(evidence,'$.completeness') integrity
                       FROM asset WHERE technical IS NOT 'retired'"""):
        if a["technical"] == "passed":
            try:
                if v.file(a["path"]).stat().st_size != a["bytes"]:
                    a["technical"] = "failed"
            except (OSError, ConfigurationError):
                a["technical"] = "failed"
        objects[a["hash"]] = a
    # 同一哈希可能从不止一个入口取得。导出原件时始终携带已有用途说明。
    for rec in v.sql("""SELECT DISTINCT ac.hash,json_extract(c.detail,'$.use_scope') use_scope,
            json_extract(c.detail,'$.rights') rights FROM acquisition ac JOIN candidate c ON c.id=ac.candidate_id
            WHERE json_extract(c.detail,'$.use_scope') IS NOT NULL ORDER BY ac.hash,c.id"""):
        obj = objects.get(rec["hash"])
        if obj:
            for k in ("use_scope", "rights"):
                if rec[k]:
                    obj[k] = " | ".join(dict.fromkeys([*obj.get(k, "").split(" | "), rec[k]])).lstrip(
                        " |"
                    )
    return objects


class Library:
    def __init__(self, v, *, objects=None):
        self.v = v
        # 界面和只读检查可能与入库并行。目录、证据、原件和配对应来自同一 SQLite 快照。
        owns = v.readonly and not v.db.in_transaction
        if owns:
            v.sql("BEGIN")
        try:
            self._snapshot(v, objects)
        finally:
            if owns:
                v.db.rollback()

    def _snapshot(self, v, objects):
        self.at = now()
        self.seq = v.scalar("SELECT coalesce(max(seq),0) FROM change_event")
        self.items = {}
        self.objects = _asset(v) if objects is None else objects
        self.unavailable = sorted(
            k for k, value in self.objects.items() if value["technical"] == "failed"
        )
        self.active = set()
        self.by_cid = defaultdict(set)
        self._load()

    def _load(self):
        v = self.v
        self.aliases = {
            r["src"]: r["dst"]
            for r in v.all("SELECT src,dst FROM relation WHERE kind='alias' AND state='confirmed'")
        }
        for raw in v.sql(
            "SELECT t.*,e.* FROM target t JOIN edition e ON t.edition_id=e.id ORDER BY t.id"
        ):
            r = dict(raw)
            if r["id"] in self.aliases:
                continue
            r.pop("fingerprint")
            r.pop("extra")
            self.items[r["id"]] = {**_stub(r["id"], r["title"], r["kind"], r["scope"], r), **r}
        for x in v.all("""SELECT te.*,r.locator,r.page,c.snapshot_id,s.source_id,s.title source_title,s.url,s.published,s.doc_no
              FROM target_evidence te JOIN catalog_row r ON te.row_id=r.id JOIN catalog c ON r.catalog_id=c.id JOIN snapshot s ON s.id=c.snapshot_id ORDER BY te.row_id"""):
            self.items[x.pop("target_id")]["evidence"].append(x)
        linked = set()
        for f in v.all("""SELECT l.*,c.source_id,c.title name,c.page,c.url,c.state,c.error,c.next_check,c.access permission,
                ac.parent,ac.member FROM asset_link l JOIN candidate c ON c.id=l.candidate_id
                LEFT JOIN acquisition ac ON ac.candidate_id=l.candidate_id AND ac.hash=l.hash
                WHERE c.role!='excluded' AND NOT EXISTS
                (SELECT 1 FROM asset a WHERE a.hash=l.hash AND a.technical='retired') ORDER BY l.id"""):
            tid = f.pop("target_id")
            if tid in self.aliases:
                continue
            sha = f["hash"]
            if sha and f["match"] != "rejected":
                linked.add((f["candidate_id"], sha))
            info = self.objects.get(
                sha,
                {
                    "id": None,
                    "technical": "pending",
                    "format": None,
                    "pages": None,
                    "bytes": 0,
                    "blocking": 0,
                    "acquired": None,
                    "path": None,
                    "style": None,
                    "integrity": None,
                },
            )
            self.items[tid]["files"].append({**f, **info, "link_id": f["id"]})
            self.by_cid[f["candidate_id"]].add(tid)
        for ac in v.all("""SELECT ac.*,c.title name,c.source_id,c.kind,c.state,c.page,c.url,c.error,c.next_check,c.term,c.access permission
               FROM acquisition ac JOIN candidate c ON c.id=ac.candidate_id WHERE c.role!='excluded' AND ac.role!='excluded'
               AND NOT EXISTS (SELECT 1 FROM asset a WHERE a.hash=ac.hash AND a.technical='retired') ORDER BY ac.acquired"""):
            sha = ac["hash"]
            self.active.add(sha)
            if (ac["candidate_id"], sha) in linked:
                continue
            info = self.objects[sha]
            tid = info["id"]
            if tid not in self.items:
                self.items[tid] = _stub(tid, ac["name"], ac["kind"], "unassigned")
            obj = self.items[tid]
            obj["total"] = max(obj["total"], ac["total"])
            obj["files"].append(
                {
                    **ac,
                    **info,
                    "version": ac["version"] or sha,
                    "match": "unmatched",
                    "basis": "可读原件，未核定归属",
                    "manual": 0,
                }
            )
            obj["evidence"].append(
                dict(
                    term=ac["term"],
                    region="待核",
                    layer="acquisition",
                    counted=0,
                    code=None,
                    source_id=ac["source_id"],
                    url=ac["page"],
                    basis="来源记录，非选用依据",
                )
            )
            self.by_cid[ac["candidate_id"]].add(tid)
        for it in self.items.values():
            for k in ("use_scope", "rights"):
                notices = dict.fromkeys(f[k] for f in it["files"] if f.get(k))
                if notices:
                    it[k] = " | ".join(notices)
            progress(it)
        for rel in v.all("SELECT * FROM relation ORDER BY id"):
            if rel["kind"] == "alias":
                continue
            for a, b in (("src", "dst"), ("dst", "src")):
                other = self.items[rel[b]]
                self.items[rel[a]]["relations"].append(
                    {
                        **rel,
                        "other": other["id"],
                        "title": other["title"],
                        "verified": other["verified"],
                        "kind_other": other["kind"],
                    }
                )
        for r in v.all(
            "SELECT id,category,reason,state,target_id,candidate_id,hash,severity FROM review WHERE state IN ('open','deferred') ORDER BY severity,created"
        ):
            targets = {r["target_id"]} if r["target_id"] else self.by_cid[r["candidate_id"]]
            if not targets and r["hash"] in self.objects:
                targets = {self.objects[r["hash"]]["id"]}
            for tid in targets:
                if tid in self.items:
                    self.items[tid]["reviews"].append(r)
        scopes = {}
        for j in v.all("""SELECT ref,kind,term,state,error,next_check,updated,checkpoint FROM job
                    WHERE kind IN ('resolve','companion','supplement') AND attempts>0 ORDER BY updated DESC"""):
            if j["ref"] in self.items:
                j["evidence"] = expand_evidence(v, j.pop("checkpoint"), scopes)
                self.items[j.pop("ref")]["attempts"].append(j)
        for it in self.items.values():
            it["paired"] = any(
                x["kind"] == "companion"
                and x["kind_other"] == "teacher"
                and x["state"] == "confirmed"
                and x["verified"]
                for x in it["relations"]
            )
            if it["kind"] == "student" and it["paired"]:
                it["companion"] = "paired"

    def lookup(self, ident):
        return self.items.get(self.aliases.get(ident, ident))

    def select(self, **filters):
        check_filters(filters)
        return [r for r in self.items.values() if accepts(r, filters)]

    def search(self, filters, cursor=None, limit=30):
        if not 1 <= limit <= 200:
            raise ConfigurationError("limit 范围 1 至 200")
        rows = self.select(**filters)
        rows.sort(key=lambda x: (not x["has_pdf"], not x["verified_pdf"], x["title"], x["id"]))
        token = key(self.v.uuid, self.seq, filters, self.unavailable)[:20]
        offset = 0
        if cursor:
            try:
                h, n = cursor.split(".")
                offset = int(n)
            except (ValueError, AttributeError) as e:
                raise ConfigurationError("非法游标") from e
            if h != token or offset < 0 or offset >= len(rows):
                raise CursorExpired("检索快照已更新，请从第一页开始")
        end = offset + limit
        return dict(
            total=len(rows),
            items=rows[offset:end],
            cursor=f"{token}.{end}" if end < len(rows) else None,
            message="" if rows else "未找到符合指定条件的版本",
        )

    def verified_holdings(self):
        used = set()
        counts = {}
        for kind in ("student", "teacher", "standard"):
            targets = [r for r in self.items.values() if r["kind"] == kind and r["verified_pdf"]]
            counts[kind] = len(targets)
            for r in targets:
                versions = {x["id"] for x in r["versions"] if x["verified_pdf"]}
                used.update(
                    f["hash"]
                    for f in r["files"]
                    if f["version"] in versions
                    and f["role"] in CORE
                    and f["match"] == "confirmed"
                    and f["format"] == "pdf"
                    and f["technical"] == "passed"
                    and not f["blocking"]
                    and f["original"]
                )
        return counts, used

    def totals(self):
        assets = [a for sha, a in self.objects.items() if sha in self.active]
        pdf = [a for a in assets if a["format"] == "pdf" and a["technical"] == "passed"]
        counts, used = self.verified_holdings()
        all_bytes = sum(x["bytes"] for x in self.objects.values())
        protected = protected_objects(self.v)
        return {
            **counts,
            "other_pdf": len(pdf) - len(used),
            "pdf": len(pdf),
            "objects": len(assets),
            "pdf_bytes": sum(a["bytes"] for a in pdf),
            "bytes": sum(a["bytes"] for a in assets),
            "all_bytes": all_bytes,
            "all_objects": len(self.objects),
            "excluded": len(self.objects) - len(assets),
            "unprotected_pdf": sum(a["hash"] not in protected for a in pdf),
            "unprotected_objects": len(self.objects.keys() - protected),
            "failed": sum(x["technical"] == "failed" for x in assets),
        }

    def coverage(self, **filters):
        term = filters.get("term") or self.v.meta("term", "unknown")
        filters = {**filters, "term": term}
        scoped = self.select(**filters)
        d = [r for r in scoped if scope_test(r, filters, True)]

        def table(items):
            return {
                "denominator": len(items),
                **{
                    k: sum(bool(i[k]) for i in items)
                    for k in ("located", "arrived", "original_pdf", "verified", "verified_pdf")
                },
                "partial_volumes": sum(
                    i["access"] == "local" and bool(i["missing_parts"]) for i in items
                ),
                "inactive_medium": sum(bool(i["medium"]) and not i["set_complete"] for i in items),
            }

        kinds = sorted(set(x["kind"] for x in scoped) | {"student", "teacher", "standard"})
        students = [x for x in d if x["kind"] == "student"]
        pairs = Counter(x["companion"] for x in students)
        surveys = self.v.all(
            "SELECT region,stage,layer,outcome,checked FROM survey WHERE term=?", (term,)
        )
        missing = [x for x in surveys if x["outcome"] != "已确认附件" or not x["checked"]]
        complete = (
            self.v.scalar(
                "SELECT count(*) FROM job WHERE term=? AND kind='national_catalog' AND state='done'",
                (term,),
            )
            == 2
        )
        cats = list(catalog_ledger(self.v, term))
        # 一份地区自编表不能证明该地国家课程选用清单已齐。
        certified = bool(
            complete
            and len(surveys) >= 66
            and not missing
            and cats
            and all(c["state"] == "complete" for c in cats)
            and self.v.meta("scope_verified:" + term)
        )
        return dict(
            schema_version=1,
            term=term,
            as_of=self.at,
            changes=self.seq,
            filters=filters,
            **table(d),
            unconfirmed=len(scoped) - len(d),
            by_kind={k: table([r for r in d if r["kind"] == k]) for k in kinds},
            companion=dict(
                verified=pairs["paired"],
                known=pairs["known"] + pairs["paired"],
                unknown=pairs["unknown"],
                exempt=pairs["none"],
            ),
            national_rate=sum(r["verified_pdf"] for r in d) / len(d) if certified and d else None,
            confidence="已核定" if certified else "分母未确认",
            unresolved=missing,
            catalogs=dict(
                planned=len(surveys),
                attempted=sum(bool(s["checked"]) for s in surveys),
                complete=sum(c["state"] == "complete" for c in cats),
                partial=sum(c["state"] != "complete" for c in cats),
                pending=sum(c["pending"] or 0 for c in cats),
                rows=sum(c["parsed"] or 0 for c in cats),
            ),
            completeness="无独立页数依据时仅说明未发现阻断异常",
        )


class CursorExpired(ConfigurationError):
    pass


def protected_objects(v):
    good = set()
    for x in v.all(
        "SELECT manifest FROM backup_set WHERE kind='full' AND verified IS NOT NULL ORDER BY at DESC"
    ):
        try:
            manifest = Path(x["manifest"])
            entries = parse(manifest.read_text(encoding="utf-8"))
            good.update(
                o["hash"]
                for o in entries["objects"]
                if (manifest.parents[2] / o["path"]).stat().st_size == o["bytes"]
            )
        except (OSError, KeyError, ValueError):
            continue
    return good


def reconciliation(v, term):
    result = {}
    for sid in INITIAL:
        rows = v.all(
            """SELECT c.url,c.kind,c.state,c.role, max(coalesce(r.requested,0)) requested,
          max(r.outcome='saved') saved,max(r.outcome='reused') reused, max(a.technical='passed') local
          FROM candidate c LEFT JOIN acquisition ac ON c.id=ac.candidate_id LEFT JOIN asset a ON a.hash=ac.hash
          LEFT JOIN run_file r ON r.candidate_id=c.id WHERE c.source_id=? AND c.role IN ('full','catalog')
          AND c.access='direct_file' GROUP BY c.url""",
            (sid,),
        )
        result[sid] = {
            "candidates": len(rows),
            "kinds": dict(Counter(r["kind"] for r in rows)),
            **{k: sum(bool(r[k]) for r in rows) for k in ("requested", "saved", "reused", "local")},
            "failed": sum(not r["local"] and r["requested"] for r in rows),
            "unattempted": sum(not r["requested"] and not r["local"] for r in rows),
        }
    return result


def status(v, lib=None, term=None):
    lib = lib or Library(v)
    term = term or v.meta("term")
    run = v.one("SELECT * FROM run ORDER BY started DESC LIMIT 1") or {}
    for k in ("params", "stats"):
        run[k] = parse(run.get(k))
    states = dict(v.sql("SELECT state,count(*) FROM job WHERE term=? GROUP BY state", (term,)))
    due = v.scalar(
        """SELECT count(*) FROM job WHERE term=? AND (state IN ('queued','running','paused') OR
      (next_check<=? AND state IN ('failed','restricted','gone','quarantine','blocked','done')))""",
        (term, now()),
    )
    today = local()[:10]
    first = reconciliation(v, term)
    sources = v.one("""SELECT count(*) registered, count(success) success,sum(checked IS NOT NULL) checked,
       sum(status='restricted' OR access='viewer_only') restricted,
       sum(status IN ('failed','gone','quarantine')) other_error FROM source WHERE access!='local_import'""")
    sources["ever_restricted"] = v.scalar(
        "SELECT count(DISTINCT source_id) FROM discovery_attempt WHERE outcome='restricted' AND term=?",
        (term,),
    )
    uploads = v.all("SELECT outcome,requested,bytes FROM run_file WHERE run_id=?", (run.get("id"),))
    backup = v.one("SELECT at,kind,count,verified,independent FROM backup_set ORDER BY at DESC LIMIT 1")
    units = list(publisher_ledger(v))
    main = {}
    if v.meta("priority.enabled") == "1":
        build = v.one(
            "SELECT * FROM priority_build WHERE id=? AND term=?", (v.meta("priority.build"), term)
        )
        if build:
            main = dict(build=build["id"], built=build["built"], **parse(build["stats"]))
            main["available"] = v.scalar("SELECT count(*) FROM priority_books")
            main["pages"] = v.scalar(
                "SELECT coalesce(sum(a.pages),0) FROM priority_books p JOIN asset a ON p.hash=a.hash"
            )
            main["removed"] = v.scalar("SELECT count(*) FROM priority_retired WHERE state='removed'")
    return dict(
        schema_version=1,
        priority=main,
        as_of=lib.at,
        term=term,
        library=lib.totals(),
        coverage=lib.coverage(term=term),
        run=run,
        queue=states,
        due=due,
        sources=sources,
        initial=first,
        disk=space(v.home, v.cfg),
        run_files=dict(Counter(x["outcome"] for x in uploads)),
        backup=backup,
        review=v.scalar("SELECT count(*) FROM review WHERE state='open'"),
        quarantine=v.scalar("SELECT count(*) FROM quarantine"),
        paused=v.meta("paused") == "1",
        new_today=sum(
            a["format"] == "pdf" and h in lib.active and local(a["acquired"])[:10] == today
            for h, a in lib.objects.items()
        ),
        publishers=dict(
            planned=len(units),
            attempted=sum(bool(p["checked"]) for p in units),
            unknown=sum(not p["url"] for p in units),
        ),
    )
