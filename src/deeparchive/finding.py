"""逐册在已经取回的公开索引和获准的本地范围里找原件，不改选用或版本结论。"""

import re
from collections import Counter, defaultdict

from . import audit, baseline, readers
from .catalog import metadata, publishers, pubname
from .ingest import _walk
from .query import Library
from .resolve import _module, edition_mismatch
from .sources import classify
from .storage import dump, key, now, parse
from .verify import isbn_valid, norm

TERMS = (
    "title",
    "publisher",
    "stage",
    "system",
    "grade",
    "volume",
    "module",
    "series",
    "variant",
    "subject",
    "standard_year",
    "revision_year",
    "isbn",
    "edition",
    "printing",
    "kind",
)
ALLOW = {"full", "part", "companion"}
MATERIALS = {"student", "teacher", "atlas", "exercise"}
LABELS = {
    "inbox": "收件箱文件名",
    "local": "本地对象与授权导入",
    "publisher": "出版社公开区",
    "education": "教育部门与学校公开附件",
    "community": "社区书库",
    "other": "其他登记索引",
}


def channel(row):
    if row.get("level") == "community":
        return "community"
    if row.get("level") == "inbox":
        return "inbox"
    if row.get("level") == "local":
        return "local"
    if row.get("level") == "publisher":
        return "publisher"
    if row.get("level") in {"national", "province", "city", "district", "school", "education"}:
        return "education"
    return "other"


def publication(r):
    detail = parse(r.get("detail"))
    name = detail.get("publisher_label") or detail.get("book_publisher") or detail.get("publisher")
    if not name and r.get("level") == "publisher":
        name = r["agency"]
    if not name:
        labels = {
            p["name"]
            for s, p in publishers().items()
            if len(s) > 1 and (s.endswith(("版", "出版社")) or len(s) > 4) and s in norm(r["title"])
        }
        if len(labels) == 1:
            name = next(iter(labels))
    return pubname(name)


def described(r, reviewed, inspected=None):
    detail = parse(r.get("detail"))
    label = reviewed.get("printed_title") or detail.get("book_title") or r["title"]
    fields = metadata(dict(title=label, publisher=publication(r), isbn=detail.get("isbn")))
    if not fields["standard_year"] and (m := re.search(r"(\d{4})年版课程标准", norm(label))):
        fields["standard_year"] = m[1]
    for k in TERMS:
        if reviewed.get(k) and k not in ("title", "kind"):
            fields[k] = reviewed[k]
    if not fields["stage"] and detail.get("stage"):
        fields["stage"] = detail["stage"]
    if detail.get("via") == "community":
        fields["subject"] = fields["subject"] or detail.get("subject")
        if detail.get("system") == "五四制":
            fields["system"] = "五四"
    if not fields.get("isbn"):
        found = [
            x for x in (inspected or {}).get("isbn") or parse(r.get("observed"), []) if isbn_valid(x)
        ]
        if len(found) == 1:
            fields["isbn"] = re.sub(r"[-\s]", "", found[0])
    if inspected and inspected.get("ok"):
        # 仅对照出版、印刷日期。审定年份与课标年份含义不同。
        dates = [
            m[1]
            for s in (inspected.get("editions") or []) + (inspected.get("revision") or [])
            if (m := re.match(r"((?:19|20)\d{2})年\d{1,2}月第", s))
        ]
        if dates:
            fields["last_observed_date"] = max(dates)
    fields["kind"] = r["kind"]
    return fields


def matches_volume(a, b):
    """生成待判别的近似命中，冲突仍需在下游明确列出。"""
    if a.get("isbn") and b.get("isbn") == a["isbn"]:
        return True
    if not a.get("subject") or a["subject"] != b.get("subject"):
        return False
    units = [
        _module(r.get("module")) or _module(r.get("volume")) or _module(r.get("title")) for r in (a, b)
    ]
    if any(units):
        return all(units) and bool(units[0][1]) and units[0][1] == units[1][1]
    if a.get("grade") and a["grade"] == b.get("grade"):
        return not (a.get("volume") and b.get("volume") and a["volume"] != b["volume"])
    return bool(
        readers.title_key(a["title"]) and readers.title_key(a["title"]) == readers.title_key(b["title"])
    )


def reject(t, r):
    x = r["fields"]
    if t.get("scope") == "sports_school" and "体育运动学校" not in x.get("title", ""):
        return "未见体育运动学校适用证据"
    if r["kind"] != t["kind"]:
        return "资料类型不同"
    if x["publisher"] and t.get("publisher") and pubname(t["publisher"]) != x["publisher"]:
        return "出版社不符"
    if r.get("role") not in ALLOW:
        return "仅书目、目录、片段或章节"
    if not x["publisher"] or not t.get("publisher"):
        return "出版者未核定"
    if t.get("isbn") and x["isbn"] and t["isbn"] != x["isbn"]:
        return "ISBN 不同"
    if norm(t.get("subject")) != norm(x.get("subject")):
        return "学科冲突或不明"
    conflict = edition_mismatch(t, {**r, "title": x["title"]})
    if conflict:
        return conflict
    if (
        t.get("standard_year")
        and x.get("last_observed_date")
        and x["last_observed_date"] < str(t["standard_year"])[:4]
    ):
        return "可见版印日期早于目标课标，需另查新版"
    if not readers.compatible(t, x):
        return "册次、学制、课标、版本或适用范围不符或不详"
    if r.get("hash") and (r.get("blocking") or r.get("technical") != "passed"):
        return "本地文件待复核"
    if r.get("hash") and (r.get("format") != "pdf" or not r.get("original")):
        return "非原始 PDF"
    if r.get("state") == "restricted":
        return "访问受限"
    if r.get("state") in ("gone", "failed", "quarantine", "blocked"):
        return "原件未取回"
    return ""


class Index:
    def __init__(self, v, lib, inspections):
        self.v = v
        self.inspections = inspections
        self.slices = defaultdict(list)
        self.by_isbn = defaultdict(list)
        self.counts = Counter()
        self.channels = defaultdict(Counter)
        self.rows = []
        self.issues = []
        self.known = defaultdict(dict)
        self.notes = {}
        self.direct = {}
        for n in v.sql("SELECT hash,evidence FROM edition_note ORDER BY checked DESC"):
            note = parse(n["evidence"])
            if note.get("printed_title"):
                self.notes.setdefault(n["hash"], note)
        self.rules = []
        self.sources = v.all("""SELECT id,agency,level,adapter,access,url,checked,status,error,next_check
           FROM source WHERE access='local_import' OR checked IS NOT NULL ORDER BY id""")
        for item in lib.items.values():
            if item["kind"] not in MATERIALS:
                continue
            for f in item["files"]:
                if f.get("match") == "confirmed" and f.get("hash"):
                    self.known[f["candidate_id"], f["hash"]] = item
        for r in v.all("""SELECT c.*,s.level,s.agency,ac.hash,ac.original,ac.part,ac.total,a.format,a.blocking,a.technical,
                j.id AS job,j.attempts,a.path,json_extract(a.evidence,'$.isbn') observed,ac.acquired
                FROM candidate c JOIN source s ON s.id=c.source_id LEFT JOIN acquisition ac ON ac.candidate_id=c.id
                LEFT JOIN asset a ON a.hash=ac.hash LEFT JOIN job j ON j.ref=c.id AND j.term=c.term AND j.kind='download'
                WHERE c.kind IN ('student','teacher','exercise','atlas','other')
                  AND c.role NOT IN ('reader','excluded','price_catalog','catalog')
                  AND (ac.hash IS NULL OR ac.role!='excluded' OR ac.hash=json_extract(c.detail,'$.mismatch.hash'))
                  ORDER BY c.id,ac.acquired DESC,ac.hash"""):
            mismatch = parse(r.get("detail")).get("mismatch", {})
            if r.get("hash") and r["hash"] not in lib.active and r["hash"] != mismatch.get("hash"):
                continue
            self.add(r)
        for s in v.sql("""SELECT sn.id,sn.info,sn.source_id,so.level,so.agency
            FROM snapshot sn JOIN source so ON so.id=sn.source_id WHERE sn.path LIKE 'snapshots/%.html'
            AND so.level IN ('national','province','city','district','publisher','school') ORDER BY sn.id"""):
            info = parse(s["info"])
            for label, url in info.get("nav", []) + info.get("external", []):
                if not label or not re.search("年级|必修|选修|全一册|[上下]册", label):
                    continue
                self.add(
                    dict(
                        title=label,
                        url=url,
                        page=url,
                        source_id=s["source_id"],
                        level=s["level"],
                        agency=s["agency"],
                        snapshot_id=s["id"],
                        role="entry",
                        kind=classify(label),
                    )
                )
        root = v.file("inbox")
        for path in _walk(root, self.issues):
            if path.suffix.lower() != ".pdf":
                continue
            self.add(
                dict(
                    title=path.stem,
                    url=path.relative_to(root).as_posix(),
                    source_id="INBOX",
                    level="inbox",
                    kind=classify(path.stem),
                    role="full",
                    state="awaiting_import",
                    error="收件箱命中仅按文件名，需在导入后复核",
                )
            )
        self.held = sum(1 for h in lib.active if lib.objects[h]["format"] == "pdf")

    def add(self, r):
        k = r.get("id"), r.get("hash")
        note = self.notes.get(k[1], {})
        reviewed = dict(self.known.get(k, {}))
        if note:
            reviewed.update(
                {
                    name: note[name]
                    for name in (
                        "printed_title",
                        "publisher",
                        "isbn",
                        "standard_year",
                        "system",
                        "edition",
                        "printing",
                    )
                    if note.get(name) and not re.search("留空|未核|待核|未见", str(note[name]))
                }
            )
        x = described(r, reviewed, self.inspections.get(r.get("hash")))
        detail = parse(r.get("detail"))
        if (
            r.get("access") == "school_only"
            and detail.get("card_id")
            and detail.get("via") == "visible_download"
            and detail.get("receipt")
            and self.v.meta("school:" + detail["receipt"])
        ):
            self.direct.setdefault((r["source_id"], r["term"], detail["card_id"]), r)
            if r.get("hash") and detail.get("mismatch", {}).get("hash") == r["hash"]:
                return
        r.update(fields=x, channel=channel(r))
        self.rows.append(r)
        self.counts[r["channel"]] += 1
        self.channels[r["source_id"]][r.get("state") or "index"] += 1
        if r.get("hash") and r["channel"] != "local":
            self.counts["local"] += 1
        if x.get("subject"):
            self.slices[x["subject"]].append(r)
        if x.get("isbn"):
            self.by_isbn[x["isbn"]].append(r)

    def save_scope(self, term, stamp):
        """将实际使用的来源、上次访问日、条数和失败原因只保存一次。"""
        scopes = [dict(**r, entries=dict(self.channels[r["id"]])) for r in self.sources]
        data = dict(
            counts=dict(self.counts),
            active_pdfs=self.held,
            sources=scopes,
            inbox_warnings=self.issues,
            inbox="只检查本库 inbox 和已导入的授权文件，不扫描其他目录",
        )
        return self.record(
            term,
            "index",
            "all",
            stamp,
            {},
            "registered",
            "indexed",
            data,
            "对照本机对象、授权收件箱和已取得的公开来源快照；未请求每本书的外部搜索服务",
            None,
        )

    def record(self, term, typ, ref, stamp, query, scope, result, evidence, reason, due):
        ident = key(term, typ, ref, stamp, scope)
        self.v.add(
            "search_record",
            id=ident,
            term=term,
            subject_type=typ,
            ref=ref,
            checked=stamp,
            query=dump(query),
            scope=scope,
            result=result,
            evidence=dump(evidence),
            reason=reason,
            next_check=due,
        )
        return ident

    def button(self, site, term, ref):
        """只认这个入口的授权交付记录，不能把同名文件反填给别的平台。"""
        r = self.direct.get((site, term, ref))
        if not r:
            return None
        h = r.get("hash")
        doc = self.notes.get(h, {})
        detail = parse(r["detail"])
        wrong = bool(h and detail.get("mismatch", {}).get("hash") == h)
        ok = bool(
            h
            and r["technical"] == "passed"
            and r["format"] == "pdf"
            and r["original"]
            and r["total"] == 1
            and r["role"] == "full"
            and self.inspections.get(h, {}).get("ok")
            and not doc.get("wrong_delivery")
            and not wrong
            and not doc.get("not_whole")
        )
        return dict(
            available=ok,
            mismatch=wrong,
            bundle=bool(r["format"] in {"zip", "rar"} and r["technical"] == "passed" and h),
            candidate=r["id"],
            title=r["title"],
            printed_title=doc.get("printed_title"),
            use_scope=detail["use_scope"],
            rights=detail["rights"],
            hash=h,
            state=r["state"],
            job=r["job"],
            attempts=r["attempts"],
            checked=r["acquired"] or r["checked"],
            next_check=r["next_check"],
            error=r["error"],
            blocking=r.get("blocking"),
            review=doc.get("conclusion"),
            not_whole=bool(doc.get("not_whole") or r["role"] == "excerpt"),
        )

    def search(self, t):
        hits = []
        excluded = Counter()
        per_channel = Counter()
        examples = {}
        seen = set()
        for r in self.by_isbn.get(t.get("isbn"), []) + self.slices.get(t.get("subject"), []):
            k = (r["source_id"], r.get("id") or r.get("url"), r.get("hash"))
            if k in seen or not matches_volume(t, r["fields"]):
                continue
            seen.add(k)
            reason = reject(t, r)
            doc = self.notes.get(r.get("hash"), {})
            detail = parse(r.get("detail"))
            if doc.get("not_whole"):
                reason = "书内核读已排除整册身份"
            brief = dict(
                source=r["source_id"],
                agency=r.get("agency"),
                page=r.get("page"),
                access=r.get("access"),
                role=r.get("role"),
                title=r["title"],
                printed_title=doc.get("printed_title"),
                standard=doc.get("standard"),
                conclusion=doc.get("conclusion"),
                use_scope=detail.get("use_scope"),
                rights=detail.get("rights"),
                candidate=r.get("id"),
                job=r.get("job"),
                snapshot=r.get("snapshot_id"),
                url=r.get("url"),
                publisher=r["fields"].get("publisher"),
                isbn=r["fields"].get("isbn"),
                edition=r["fields"].get("edition") or detail.get("book_edition"),
                state=r.get("state"),
                reason=reason,
                access_error=r.get("error"),
            )
            if reason and reason not in {"访问受限", "原件未取回", "本地文件待复核"}:
                excluded[reason] += 1
                examples.setdefault(reason, brief)
                continue
            h = r.get("hash")
            audited = self.inspections.get(h, {})
            local = bool(
                h
                and r.get("format") == "pdf"
                and r.get("technical") == "passed"
                and r.get("original")
                and audited.get("ok")
                and not r.get("blocking")
                and not reason
            )
            by_isbn = bool(t.get("isbn") and t["isbn"] == r["fields"].get("isbn"))
            per_channel[r["channel"]] += 1
            if local and r["channel"] != "local":
                per_channel["local"] += 1
            hits.append(
                dict(
                    **brief,
                    hash=h,
                    channel=r["channel"],
                    next_check=r.get("next_check"),
                    checked=r.get("checked") or r.get("discovered"),
                    attempts=r.get("attempts"),
                    original_pdf=local,
                    by="ISBN 与版别" if by_isbn else "书目与册次",
                    verified=bool(
                        local and by_isbn and r.get("total") == 1 and self.known.get((r.get("id"), h))
                    ),
                )
            )
        hits.sort(key=lambda x: (not x["verified"], not x["original_pdf"], bool(x["reason"])))
        return dict(
            hits=hits,
            excluded=dict(excluded),
            sample=list(examples.values()),
            per_channel=dict(per_channel),
        )


def decision(item, ev, linked):
    if item.get("verified_pdf"):
        return "verified", "已核验本地原件", "保留证据，按期检查"
    if item.get("original_pdf"):
        return (
            "edition_review",
            "本地有原始 PDF，待核所用版本或完整性",
            "复查版权页、版次、地区编号、分卷及页码",
        )
    if any(x["original_pdf"] for x in ev["hits"]):
        return "local_candidate", "书目相符的原件待匹配", "将书内出版信息与目标逐项对照"
    if any(x["state"] == "awaiting_import" for x in ev["hits"]):
        return "inbox", "收件箱文件名命中，未证明内容", "复核导入与授权"
    if any(x["hash"] for x in ev["hits"]):
        return "local_review", "已有文件，完整性或技术复核尚未通过", "核查首末页、页码、版本与技术告警"
    if any(x["state"] == "restricted" for x in ev["hits"]):
        return "restricted", "附件要求验证、登录或访问受限", "查其他公开来源或核对已有本地导出"
    if any(x["state"] in ("gone", "failed", "quarantine", "blocked") for x in ev["hits"]):
        return "fetch_failed", "发现附件，下载或结构检查未通过", "核查网络、公告更新、来源变动或隔离记录"
    if ev["hits"]:
        return "located", "发现独立原件线索，尚未取得可用 PDF", "按附件任务状态和下次检查日期跟进"
    if linked:
        return (
            "reader_only",
            "仅定位书目或阅读入口，没有可核对的原件",
            "复查出版单位下载区和教育部门公开附件",
        )
    if ev["excluded"]:
        return "excluded", "相近结果均未通过书目或文件角色检查", "核对不同版别、学制与册次，继续查原件"
    return "no_hit", "已查索引内未见同册原件，不能据此认定不存在", "补充出版单位与地区正式附件后再查"


def run(v, term, lib=None):
    from .tariff import propose

    lib = lib or Library(v)
    readers.link_index(v, term, lib)
    prices = propose(v, term)
    index = Index(v, lib, audit.audits(v))
    stamp = now()
    scope = index.save_scope(term, stamp)
    links = defaultdict(list)
    for x in v.sql(
        """SELECT rt.* FROM reader_target rt JOIN reader_card c ON c.id=rt.card_id WHERE c.term=?""",
        (term,),
    ):
        links[x["target_id"]].append(x["card_id"])
    counts = Counter()
    items = baseline.scope(lib, term)
    frozen = baseline.read_baseline(v, term)
    if frozen:
        for tid in frozen["items"]:
            if lib.lookup(tid):
                items.setdefault(tid, lib.lookup(tid))
    due = now(days=7)

    def save(kind, ref, item, linked):
        ev = index.search(item)
        ev.update(readers=linked)
        status, reason, action = decision(item, ev, kind == "reader" or bool(linked))
        direct = index.button(item.get("_site"), term, ref) if kind == "reader" else None
        if direct:
            ev["button"] = direct
            if direct["available"]:
                status, reason, action = (
                    "button_pdf",
                    "该目录下载按钮已交付独立 PDF，限校内教学",
                    "另核书名、分册、完整性和适用版次",
                )
                if direct["blocking"] or direct["not_whole"]:
                    status, reason, action = (
                        "local_review",
                        "按钮交付了 PDF，未通过整册复查",
                        "复查技术告警和书内页码",
                    )
            elif direct["mismatch"]:
                status, reason, action = (
                    "wrong_delivery",
                    direct["error"] or "该下载按钮实际交付了另一册",
                    "保留原始回执，另查正确册次",
                )
            elif direct["not_whole"]:
                status, reason, action = (
                    "local_excerpt",
                    "按钮交付的 PDF 仅有部分内容，仍缺独立整册",
                    "核对印刷页码、目录和尾页，继续寻找完整版本",
                )
            elif direct["bundle"]:
                status, reason, action = (
                    "chapter_bundle",
                    "已保存原始压缩包，单元 PDF 另计",
                    "按包内清单核对各章，继续查独立整册",
                )
            elif direct["error"]:
                status = "restricted" if direct["state"] == "restricted" else "fetch_failed"
                reason, action = direct["error"], "保留回执，按复查日期检查公开按钮或其他来源"
        elif kind == "reader" and item.get("_site") == "WX-SC" and status == "reader_only":
            status, reason, action = (
                "use_limited",
                "目录列有下载功能，限学校教学用途",
                "核对使用范围及站点条款，另查出版社和公开附件",
            )
        ev["action"] = action
        review = min((h["next_check"] for h in ev["hits"] if h["next_check"]), default=due)
        if direct and direct.get("next_check"):
            review = direct["next_check"]
        query = {k: item[k] for k in TERMS if item.get(k)}
        record = index.record(term, kind, ref, stamp, query, scope, status, ev, reason, review)
        counts[kind] += 1
        counts[status] += 1
        if kind == "reader":
            verified = next((h for h in ev["hits"] if h["verified"]), None)
            if direct:
                v.update(
                    "reader_card",
                    ref,
                    pdf_candidate=direct["candidate"]
                    if not (direct["bundle"] or direct["mismatch"] or direct["not_whole"])
                    else None,
                    pdf_available=1 if direct["available"] else None,
                )
            elif verified:
                v.update("reader_card", ref, pdf_candidate=verified["candidate"], pdf_available=1)
            elif v.scalar("SELECT pdf_available FROM reader_card WHERE id=?", (ref,)):
                # 旧记录仍在 search_record，失效路径或新发现的冲突不能继续显示为可用。
                v.update("reader_card", ref, pdf_candidate=None, pdf_available=None)
            v.sql(
                "UPDATE reader_search SET state=?,checked=?,next_check=?,evidence=?,reason=? WHERE card_id=?",
                (status, stamp, review, dump(dict(record=record, scope=scope)), reason, ref),
            )

    with v.db:
        for tid, t in items.items():
            save("target", tid, t, sorted(links[tid]))
        for c in v.all("SELECT * FROM reader_card WHERE term=? ORDER BY id", (term,)):
            item = parse(c["fields"])
            item["kind"] = classify(c["title"])
            item["_site"] = c["source_id"]
            save("reader", c["id"], item, [])
        v.event("discovery.search", scope, term=term, counts=dict(counts), price_links=prices)
    return dict(counts)


def latest(v, term, typ):
    return {
        r["ref"]: dict(r, ev=parse(r["evidence"]))
        for r in v.sql(
            """
       SELECT * FROM search_record a WHERE term=? AND subject_type=? AND checked=(
           SELECT max(checked) FROM search_record b WHERE b.term=a.term
           AND b.subject_type=a.subject_type AND b.ref=a.ref)""",
            (term, typ),
        )
    }
