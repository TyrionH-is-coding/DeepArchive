"""出版物身份、来源行与选用证据。原文与规范值分开，多个地区共用同一出版物。"""

import csv
import functools
import re
from collections import Counter
from dataclasses import replace

from .sources import classify
from .storage import RES, dump, key, now, parse, uid
from .tables import Row, parse_file
from .verify import isbn_valid, norm

NUMS = "零一二三四五六七八九十"
SUBJECTS = "道德与法治 思想政治 体育与健康 中国历史 世界历史 历史与社会 信息科技 信息技术 义务教育劳动 通用技术 生物学 数学 语文 英语 日语 俄语 德语 西班牙语 法语 科学 地理 物理 化学 生物 历史 美术 音乐 艺术 体育 劳动 综合实践活动 书法".split()
EDITION_KEYS = "title stage system grade subject volume module series publisher author standard_year revision_year edition printing printed_term isbn variant language course medium".split()
KINDS = {
    "student",
    "teacher",
    "standard",
    "plan",
    "catalog",
    "exercise",
    "poster",
    "atlas",
    "slides",
    "guidance",
    "exam",
    "audio",
    "video",
    "other",
    "sample",
    "notice",
    "bundle",
    "errata",
    "portal",
}


@functools.lru_cache
def publishers():
    with (RES / "config/publishers.csv").open(encoding="utf-8-sig") as f:
        return {
            norm(a): p
            for p in csv.DictReader(f)
            for a in [p["name"], *p.get("aliases", "").split("|")]
            if a
        }


def pubname(name):
    return publishers().get(norm(name), {}).get("name") or name or None


def joint_publishers(name):
    """Keep both credited houses when two known designations are joined."""
    labels = publishers()
    label = norm(name)
    if label in labels:
        return ()
    # Require two known names. A short, ambiguous abbreviation stays unresolved.
    options = set()
    for n in range(2, len(label) - 1):
        left, right = label[:n], label[n:].lstrip(".·•")
        if len(right) < 2 or left not in labels or right not in labels:
            continue
        a, b = labels[left]["name"], labels[right]["name"]
        if a != b:
            options.add((a, b))
    return next(iter(options)) if len(options) == 1 else ()


def publisher_ledger(v):
    """保留旧条目的依据。只有无独立入口、且有明确对应关系的简称才归并。"""
    rows = {r["name"]: r for r in v.all("SELECT * FROM publisher ORDER BY name")}
    corrected = {
        r["ref"]: parse(r["detail"])
        for r in v.all(
            "SELECT ref,detail FROM change_event WHERE kind='publisher.corrected' ORDER BY seq"
        )
    }
    result = {}
    for name, row in rows.items():
        if not row["source_id"] and not row["url"]:
            if (edit := corrected.get(name)) and edit.get("basis") == row["basis"]:
                parts = edit.get("units")
                if parts and all(u in rows and u != name for u in parts):
                    for unit in parts:
                        result.setdefault(unit, {**rows[unit], "aliases": {}})["aliases"][name] = row[
                            "basis"
                        ]
                    continue
            parts = joint_publishers(name) or re.split(r"(?<=出版社)(?=[一-鿿]+出版社)", name)
            if len(parts) > 1 and all(pubname(part) in rows for part in parts):
                for part in parts:
                    unit_name = pubname(part)
                    result.setdefault(unit_name, {**rows[unit_name], "aliases": {}})["aliases"][name] = (
                        row["basis"]
                    )
                continue
        canonical = pubname(name)
        if canonical not in rows or row["source_id"] or row["url"]:
            canonical = name
        unit = result.setdefault(canonical, {**rows[canonical], "aliases": {}})
        if name != canonical:
            unit["aliases"][name] = row["basis"]
    for name in sorted(result):
        row = result[name]
        config = publishers().get(norm(name), {})
        row["website_basis"] = config.get("evidence") if config.get("entry") == row["url"] else None
        yield row


def catalog_ledger(v, term=None):
    """同一辖区同层级同表的镜像不重复算行数，保留各下载入口。"""
    grouped = {}
    for r in v.all(
        """SELECT c.*,s.hash,s.source_id,s.url,s.title,so.region,so.level
           FROM catalog c JOIN snapshot s ON c.snapshot_id=s.id JOIN source so ON so.id=s.source_id
           WHERE c.kind NOT IN ('publication','superseded') AND (? IS NULL OR c.term=?)
           ORDER BY c.term DESC,so.region,c.scope,s.source_id""",
        (term, term),
    ):
        ident = (
            r["term"],
            r["kind"],
            r["region"],
            r["level"],
            r["scope"],
            r["hash"] or r["snapshot_id"],
        )
        book = grouped.setdefault(ident, {**r, "provenance": []})
        book["provenance"].append({k: r[k] for k in ("id", "snapshot_id", "source_id", "title", "url")})
        if any(book[k] != r[k] for k in ("parsed", "pending", "excluded")):
            book["state"] = "partial"
            book["issue"] = "同一原件的多次解析计数不同，按较保守的行数待复核"
            book["parsed"] = min(book["parsed"] or 0, r["parsed"] or 0)
            book["pending"] = max(book["pending"] or 0, r["pending"] or 0)
        elif r["state"] != "complete":
            book["state"] = "partial"
            book["issue"] = book.get("issue") or r.get("issue")
    for r in grouped.values():
        r["observed"] = sum(r[k] or 0 for k in ("parsed", "pending", "excluded"))
        yield r


def grade_num(x):
    return int(x) if x.isdigit() else NUMS.index(x)


def publishing_unit(combined):
    """编写单位和出版单位可能分行，同一出版社也会在版心处折行。"""
    chunks = [x.strip() for x in re.split(r"\s{2,}|\n", combined.strip()) if x.strip()]
    if not chunks:
        return combined
    last = chunks.pop()
    while chunks and (
        last.startswith(("出版社", "版社", "社、", "、")) or last == "社" or chunks[-1].endswith("、")
    ):
        last = chunks.pop() + last
    return last


def expand(row):
    d = row.data
    volumes = re.sub(r"\s+", "", str(d.get("volume") or ""))
    grades = "一二三四五六七八九1-9"
    if volumes:
        dual = re.fullmatch(f"([{grades}])(?:年级)?至([{grades}])年级(?:各)?上下册", volumes)
        if dual and grade_num(dual[1]) <= grade_num(dual[2]):
            for n in range(grade_num(dual[1]), grade_num(dual[2]) + 1):
                for half in ("上册", "下册"):
                    yield replace(row, data={**d, "grade": NUMS[n] + "年级", "volume": half})
            return
        alpha = volumes.split("、")
        ranges = [re.fullmatch(r"([A-Z])(\d{1,2})[-—~至]\1(\d{1,2})", x) for x in alpha]
        if all(m and 0 < int(m[2]) <= int(m[3]) for m in ranges):
            for m in ranges:
                for n in range(int(m[2]), int(m[3]) + 1):
                    yield replace(
                        row,
                        data={**d, "stage": "初高中", "module": m[1] + str(n), "volume": m[1] + str(n)},
                    )
            return
        modules = [
            re.fullmatch(r"((?:选择性)?必修[ⅠⅡⅢⅣⅤⅥIVX]*)[（(](上下册|\d{1,2}-\d{1,2})[）)]", a)
            for a in alpha
        ]
        if all(modules) and all(
            m[2] == "上下册" or int(m[2].split("-")[0]) <= int(m[2].split("-")[1]) for m in modules
        ):
            for m in modules:
                if m[2] == "上下册":
                    items = ("上册", "下册")
                else:
                    low, high = map(int, m[2].split("-"))
                    items = [str(i) for i in range(low, high + 1)]
                for part in items:
                    yield replace(
                        row,
                        data={
                            **d,
                            "module": m[1],
                            "volume": m[1] + part,
                            "course": "选择性必修" if m[1].startswith("选择性") else "必修",
                        },
                    )
            return
        multi = re.fullmatch(
            r"[一二三四五六七八九]年级至[一二三四五六七八九]年级[（(]共([一二三四五六七八九十])册[）)]",
            volumes,
        )
        if multi:
            for n in range(1, grade_num(multi[1]) + 1):
                yield replace(row, data={**d, "volume": "第" + NUMS[n] + "册"})
            return
        each = re.fullmatch(f"([{grades}])(?:年级)?至([{grades}])年级[（(]各全一册[）)]", volumes)
        if each and grade_num(each[1]) <= grade_num(each[2]):
            for n in range(grade_num(each[1]), grade_num(each[2]) + 1):
                yield replace(row, data={**d, "grade": NUMS[n] + "年级", "volume": "全一册"})
            return
        if re.fullmatch(f"(?:[{grades}]年级(?:上下册|全一册|上册|下册)[、,，]?)+", volumes):
            for grade, sub in re.findall(f"([{grades}]年级)(上下册|全一册|上册|下册)", volumes):
                for vol in ("上册", "下册") if sub == "上下册" else (sub,):
                    yield replace(row, data={**d, "grade": grade, "volume": vol})
            return
        sections = re.fullmatch(r"第([一二三四五六七八九十])册至第([一二三四五六七八九十])册", volumes)
        if sections and grade_num(sections[1]) <= grade_num(sections[2]):
            for n in range(grade_num(sections[1]), grade_num(sections[2]) + 1):
                yield replace(row, data={**d, "volume": "第" + NUMS[n] + "册"})
            return
        languages = re.fullmatch(r"([^（）()]+(?:、[^（）()]+)+)[（(]各上下册[）)]", volumes)
        if languages:
            for module in languages[1].split("、"):
                for half in ("上册", "下册"):
                    yield replace(row, data={**d, "module": module, "volume": half})
            return
    if "盲文版/低视力版" in str(d.get("title_raw")):
        for edition in ("盲文版", "低视力版"):
            yield from expand(
                replace(row, data={**d, "title_raw": d["title_raw"].replace("盲文版/低视力版", edition)})
            )
        return
    for col in ("volume", "title_raw", "usage"):
        text = d.get(col)
        if not text:
            continue
        m = re.search(
            r"([一二三四五六七八九1-9])年级(上|下)册\s*(?:至|到|[-~—～])\s*([一二三四五六七八九1-9])年级(上|下)册",
            str(text),
        )
        if not m:
            continue
        start = grade_num(m[1]) * 2 + (m[2] == "下")
        end = grade_num(m[3]) * 2 + (m[4] == "下")
        if start > end:
            break
        tail = str(text)[m.end() :]
        for idx in range(start, end + 1):
            grade = NUMS[idx // 2] + "年级"
            vol = ("上", "下")[idx % 2] + "册"
            fields = {
                **d,
                col: str(text)[: m.start()] + grade + vol + tail,
                "grade": grade,
                "volume": grade + vol,
            }
            yield replace(row, data=fields)
        for more in re.finditer(r"([一二三四五六七八九1-9]年级)全一册", tail):
            yield replace(row, data={**d, "grade": more[1], "volume": "全一册"})
        return
    yield row


def metadata(raw):
    title = str(raw.get("title_raw") or raw.get("title") or "").strip()
    text = norm(
        " ".join(
            str(raw.get(k) or "")
            for k in ("title_raw", "title", "volume", "usage", "grade", "subject", "stage", "system")
        )
    )
    result = {k: raw.get(k) or None for k in EDITION_KEYS}
    result["title"] = title

    def take(name, val):
        if not result.get(name):
            result[name] = val

    def match(pattern):
        r = re.search(pattern, text)
        return r[0] if r else None

    take(
        "system",
        "五四"
        if re.search(r"五[·•.、]?四|五年制小学|五制小学|四年制初中|四制初中|54学制", text)
        else "六三"
        if re.search(r"六[·•.、]?三|六年制小学|三年制初中|63学制", text)
        else None,
    )
    # 外语教材常把「三年级起点」置于实际册次之前，它不能充当本册年级。
    grade = match(r"(?:[一二三四五六七八九1-9]|十[一二]?)年级(?!起点|起始|开始)")
    if not grade and (m := re.search(r"[(·]([一二三四五六七八九])(?:上|下|/一|/二)", text)):
        grade = m[1] + "年级"
    take("grade", grade)
    if "至高" in str(result["grade"]):
        take("stage", "初高中")
    elif "高中" in text:
        take("stage", "普通高中")
    elif "小学" in text:
        take("stage", "小学")
    elif "初中" in text:
        take("stage", "初中")
    elif "至" in str(result["grade"]) and "义务教育" in text:
        take("stage", "义务教育")
    elif result["grade"] and (m := re.search("[一二三四五六七八九1-9]", result["grade"])):
        level = grade_num(m[0])
        take(
            "stage",
            "小学"
            if level < 6 or (level == 6 and result["system"] == "六三")
            else "初中"
            if level > 6 or result["system"] == "五四"
            else "义务教育",
        )
    elif "义务教育" in text:
        take("stage", "义务教育")
    take("subject", next((s for s in SUBJECTS if s in text), None))
    if result["subject"] == "生物":
        result["subject"] = "生物学"
    take("variant", match("大字版|低视力版|盲文版|少数民族文字版|小字版|特殊教育") or "普通")
    variant = match("[ab]版")
    if variant:
        take("series", variant.upper())
    take("volume", match("全一册|[上下中]册|第[一二三四五六七八九十0-9]+册"))
    if not result["volume"] and (m := re.search(r"年级([上下全])", text)):
        result["volume"] = m[1] + "册" if m[1] != "全" else "全一册"
    if result.get("volume"):
        volume = re.sub("^[一二三四五六七八九1-9]年级(?!至)", "", str(result["volume"]))
        result["volume"] = {"上": "上册", "下": "下册", "全": "全一册"}.get(volume, volume or None)
    take("course", match("选择性必修|必修|选修"))
    if result["course"]:
        take(
            "module",
            match(
                r"(?:选择性必修|必修|选修)(?:第?[一二三四五六七八九十\d]+(?:[-－—]\d+)?册?|上册?|中册?|下册?|全一册)?"
            ),
        )
    take("medium", match("光盘|附盘|听力材料|u盘|音频|数字演示资源|配套视频|(?:融媒体)?学习卡"))
    result["publisher"] = pubname(result.get("publisher"))
    if result["isbn"]:
        result["isbn"] = (
            re.sub(r"[-\s]", "", str(result["isbn"])) if isbn_valid(result["isbn"]) else None
        )
    return result


def edition_id(v, data, kind):
    fields = metadata(data)
    if not fields["title"] or kind not in KINDS:
        raise ValueError("缺少题名或资料类型不合法")
    raw = {k: norm(value).replace("*", "") for k, value in fields.items() if k not in {"medium"}}
    # A credited writing unit may distinguish otherwise identical subject-only
    # listings from different curricula. Never infer authorship from its position.
    if data.get("credited_unit"):
        raw["credited_unit"] = norm(data["credited_unit"])
    if data.get("unresolved_credit"):
        raw["unresolved_credit"] = norm(data["unresolved_credit"])
    if data.get("unresolved_card"):
        raw["unresolved_card"] = data["unresolved_card"]
    normalized = {k: v.replace("•", "·") for k, v in raw.items()}
    fp = key(normalized)
    edition = v.scalar(
        "SELECT id FROM edition WHERE fingerprint IN (?,?) ORDER BY fingerprint=? DESC LIMIT 1",
        (fp, key(raw), fp),
    )
    if not edition:
        edition = v.add(
            "edition",
            id=uid(),
            fingerprint=fp,
            extra=dump(
                {
                    k: x
                    for k, x in data.items()
                    if k not in fields and k not in ("source_ref", "file", "path", "relative_path")
                }
            ),
            **fields,
        )
    return edition


def create_target(v, data, kind, scope, *, total=1, pending=None):
    edition = edition_id(v, data, kind)
    target = v.scalar(
        "SELECT id FROM target WHERE edition_id=? AND kind=? AND scope=?", (edition, kind, scope)
    )
    if not target:
        target = v.add(
            "target",
            id=uid(),
            edition_id=edition,
            kind=kind,
            scope=scope,
            total=total,
            pending=pending,
            created=now(),
        )
        v.event("target.created", target, kind_name=kind, edition=edition)
    else:
        target = canonical_target(v, target)
        v.sql("UPDATE target SET total=max(?,total) WHERE id=?", (total, target))
    return target


def evidence(v, tid, rid, term, region, layer, counted, basis, code=None, approval=None):
    result = v.sql(
        "INSERT OR IGNORE INTO target_evidence VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, rid, term, region, layer, int(counted), code, approval, basis),
    )
    if result.rowcount:
        v.event("evidence.added", tid, row=rid, term=term, region=region, counted=bool(counted))


def relate(v, src, dst, kind, basis, state="confirmed"):
    if not basis or src == dst:
        raise ValueError("关系需要两份不同资料及依据")
    old = v.one("SELECT * FROM relation WHERE src=? AND dst=? AND kind=?", (src, dst, kind))
    if old:
        return old["id"]
    ident = v.add("relation", id=uid(), src=src, dst=dst, kind=kind, state=state, evidence=basis)
    if kind == "companion" and state == "confirmed":
        v.sql("UPDATE target SET companion='known' WHERE id=?", (src,))
    v.event("relation.created", src, related=dst, relation=kind, state=state)
    return ident


def canonical_target(v, tid):
    return (
        v.scalar("SELECT dst FROM relation WHERE src=? AND kind='alias' AND state='confirmed'", (tid,))
        or tid
    )


def reconcile_modules(v):
    """Redirect the legacy truncated elective field only when an exact twin exists."""
    fields = [k for k in (*EDITION_KEYS, "extra") if k != "module"]
    same = " AND ".join(f"a.{k} IS b.{k}" for k in fields)
    rows = v.all(f"""
        SELECT t.id old, u.id canonical, a.volume, a.module FROM edition a
        JOIN edition b ON b.module=a.volume AND {same}
        JOIN target t ON t.edition_id=a.id
        JOIN target u ON u.edition_id=b.id AND t.kind=u.kind AND t.scope=u.scope
        WHERE a.volume GLOB '选修[0-9]*-[0-9]*' AND a.module=substr(a.volume,1,instr(a.volume,'-')-1)
          AND a.isbn IS NULL AND a.course='选修' AND a.stage='普通高中'
          AND t.total=u.total AND t.companion=u.companion AND t.pending IS NULL AND u.pending IS NULL
          AND EXISTS(SELECT 1 FROM target_evidence WHERE target_id=t.id)
          AND EXISTS(SELECT 1 FROM target_evidence WHERE target_id=u.id)
          AND NOT EXISTS(SELECT 1 FROM target_evidence x JOIN target_evidence y ON x.term=y.term
              WHERE x.target_id=t.id AND y.target_id=u.id)
          AND NOT EXISTS(SELECT 1 FROM relation WHERE src=t.id OR dst=t.id
              OR (src=u.id AND kind='alias'))
          AND NOT EXISTS(SELECT 1 FROM review r WHERE r.target_id=t.id AND
              (r.category!='identity' OR r.state!='open' OR NOT EXISTS(
                SELECT 1 FROM review p WHERE p.target_id=u.id AND p.candidate_id=r.candidate_id
                AND p.hash IS r.hash AND p.reason=r.reason AND p.category=r.category
                AND p.state=r.state AND p.severity=r.severity AND p.evidence=r.evidence)))
          AND NOT EXISTS(SELECT 1 FROM asset_link l WHERE l.target_id=t.id AND
              (l.manual OR l.match!='candidate' OR NOT EXISTS(
                SELECT 1 FROM asset_link p WHERE p.target_id=u.id AND p.candidate_id=l.candidate_id
                AND p.hash IS l.hash AND p.role=l.role AND p.version=l.version AND p.part=l.part
                AND p.total=l.total AND p.original=l.original AND p.basis=l.basis AND p.match=l.match)))
    """)
    multiplicity = Counter(r["old"] for r in rows)
    changes = 0
    for pair in rows:
        old, current = pair["old"], pair["canonical"]
        if multiplicity[old] != 1 or not re.fullmatch(r"选修[0-9]+-[0-9]+", pair["volume"]):
            continue
        jobs = v.all("SELECT id,source_id,kind,term,state FROM job WHERE ref=?", (old,))
        if any(j["state"] == "running" or j["kind"] not in ("resolve", "companion") for j in jobs):
            continue
        keys = {j["id"]: key(j["kind"], j["term"], current, j["source_id"]) for j in jobs}
        if any(v.scalar("SELECT 1 FROM job WHERE key=?", (k,)) for k in keys.values()):
            continue
        # Keep the prior ID, link and review records inspectable. Only identical
        # automatic suggestions can be superseded. The source rows do not change.
        basis = f"旧模块字段{pair['module']}被截短，册次为{pair['volume']}，其余书目与编写单位字段一致。"
        with v.db:
            relate(v, old, current, "alias", basis)
            v.sql("UPDATE target_evidence SET target_id=? WHERE target_id=?", (current, old))
            for jid, k in keys.items():
                v.update("job", jid, ref=current, key=k)
            v.sql(
                "UPDATE review SET state='superseded',updated=? WHERE target_id=? AND state='open'",
                (now(), old),
            )
            v.event("target.redirected", old, canonical=current, jobs=list(keys), reason=basis)
        changes += 1
    return changes


def catalog_id(v, snapshot, term, kind, scope):
    existing = v.scalar(
        "SELECT id FROM catalog WHERE snapshot_id=? AND term=? AND kind=? AND scope=?",
        (snapshot, term, kind, scope),
    )
    if existing:
        return existing
    return v.add(
        "catalog",
        id=uid(),
        term=term,
        kind=kind,
        scope=scope,
        snapshot_id=snapshot,
        state="partial",
        parsed=0,
        excluded=0,
        pending=0,
    )


def register_row(v, cat, row, state="parsed", reason=None):
    prior = v.scalar("SELECT id FROM catalog_row WHERE catalog_id=? AND locator=?", (cat, row.locator))
    if prior:
        return prior
    return v.add(
        "catalog_row",
        id=uid(),
        catalog_id=cat,
        page=row.page,
        sheet=row.sheet,
        locator=row.locator,
        cells=dump(row.cells),
        normal=dump(row.data),
        state=state,
        reason=reason,
    )


def classify_row(raw, section, level):
    title = str(raw.get("title_raw") or "")
    kind = raw.get("kind") or (
        "student"
        if "教科书" in title and not re.search("教师|教学用书|参考资料|练习部分|活动册|挂图", title)
        else classify(title)
    )
    scope = raw.get("scope") or "national_course"
    reason = None
    text = norm(section + title + (raw.get("category") or ""))
    if "体育运动学校" in text:
        scope = "sports_school"
    elif re.search("特殊教育|盲校|聋校|培智学校|盲文版", text):
        scope = "special"
    elif "教辅" in section or re.search("同步练习|探究报告|[寒暑]假(?:生活指导|作业)", title):
        scope, kind = "supplement", "atlas" if kind == "atlas" else "exercise"
    elif re.search("地方课程|地方教材", text):
        scope = "local_course"
    elif re.search("词典|字典|读本|劳动实践指导手册", title):
        scope, kind = "supplement", "other"
    elif raw.get("language") and raw["language"] != "中文":
        scope = "minority"
    if "活动册" in title:
        kind = "exercise"
    if "教学大纲" in title or "教师大纲" in title:
        kind, reason = "other", "大纲适用范围和资料类型待核"
    if "待审" in str(raw.get("approval", "")):
        reason = "待审，尚未准用"
    if raw.get("isbn") and not isbn_valid(raw["isbn"]):
        reason = "ISBN 校验位不符"
    if not title or kind not in KINDS:
        reason = "缺失标题或类型未知"
    if (
        kind == "student"
        and level == "school"
        and re.search("教师|课件|配套|教学", re.sub("含配套光盘", "", title))
        and "教科书" not in title
    ):
        kind, reason = "other", "学校征订配套材料类型待核"
    return kind, scope, reason


def parse_catalog(v, snap, term, *, template=False, rows=None, certified=False):
    s = v.one(
        """SELECT sn.*,so.region,so.level,so.policy,so.adapter,so.term source_term
        FROM snapshot sn JOIN source so ON so.id=sn.source_id WHERE sn.id=?""",
        (snap,),
    )
    if not s:
        raise ValueError("目录快照不存在")
    policy = parse(s["policy"])
    trade = s["level"] == "publisher" and bool(re.search("零售价格|教材价格|教材定价", s["title"] or ""))
    if trade:
        period = re.search(r"(20\d\d)年?(春|秋)", s["title"])
        term = f"{period[1]}-" + ("spring" if period[2] == "春" else "autumn") if period else "unknown"
    if s["source_term"] not in (None, "unknown", "historical", ""):
        term = s["source_term"]
    elif policy.get("unassigned_term") or (s["adapter"] == "publisher" and not trade):
        term = "unknown"
    selection = policy.get("selection") or (
        s["adapter"] == "portal"
        and v.scalar(
            """SELECT 1 FROM acquisition a JOIN candidate c ON c.id=a.candidate_id
           WHERE a.snapshot_id=? AND json_extract(c.detail,'$.selection')=1 LIMIT 1""",
            (snap,),
        )
    )
    if selection:
        from .selection import attachment_term, selection_rows

        term = attachment_term(v, s)
    if rows is None:
        analysis = parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (s["hash"],)))
        ocr = analysis.get("sample", {})
        if (
            policy.get("supplement_scopes")
            and s["path"].lower().endswith(".pdf")
            and "教辅材料推荐选用目录" in norm(s["title"])
        ):
            from .bulletins import supplement_scopes

            rows = supplement_scopes(v.file(s["path"]), {**policy, "title": s["title"]})
        elif policy.get("auxiliary_register") and s["path"].lower().endswith((".xls", ".xlsx")):
            from .bulletins import auxiliary_register

            rows = auxiliary_register(v.file(s["path"]), policy, s["title"])
        elif policy.get("grouped_prices") and s["path"].lower().endswith((".xls", ".xlsx")):
            from .bulletins import grouped_prices

            rows = grouped_prices(v.file(s["path"]), policy)
        elif selection and s["path"].lower().endswith((".docx", ".xlsx")):
            rows = selection_rows(v.file(s["path"]), policy, term)
        elif s["adapter"] == "school_table" and s["path"].endswith(".html"):
            from .tables import school_rows

            rows = school_rows(v.file(s["path"]))
        elif s["adapter"] == "bulletin" and s["path"].endswith(".html"):
            from .bulletins import bulletin_rows, district_rows

            parser = (
                district_rows
                if policy.get("subject_listing") or policy.get("stage_listings")
                else bulletin_rows
            )
            rows = parser(v.file(s["path"]), policy)
        elif s["adapter"] == "publisher" and s["path"].endswith(".xlsx") and not trade:
            rows = publisher_rows(v.file(s["path"]), policy)
        else:
            rows = parse_file(
                v.file(s["path"]), template=template, ocr=ocr, grids=analysis.get("grids", {})
            )
    groups = {}
    added = []
    for row in rows:
        if s["adapter"] == "jn" and row.issue and "当前位置" in str(row.cells):
            continue
        label = (
            row.sheet
            if s["adapter"] == "history"
            else row.section or policy.get("file_title") or s["title"] or s["region"]
        )
        if label not in groups:
            groups[label] = catalog_id(v, snap, term, "template" if template else "catalog", label)
        cat = groups[label]
        raw = row.data
        if row.exclusion:
            register_row(v, cat, row, "excluded", row.exclusion)
            continue
        if row.sheet == "text" and row.issue and policy.get("supplement_scopes"):
            rid = register_row(v, cat, row, "pending", row.issue)
            v.issue(
                "catalog_row",
                row.issue,
                row=rid,
                snapshot=snap,
                page=row.page,
                location=row.locator,
                severity=3,
            )
            continue
        if policy.get("provisional"):
            raw["counted"] = 0
            if policy.get("local_course"):
                raw["scope"] = "local_course"
        if trade and not policy.get("grouped_prices"):
            if (
                not raw.get("title_raw")
                and not raw.get("code")
                and any(
                    x in norm("".join(str(c or "") for c in row.cells)) for x in ("色数", "印张", "价格")
                )
            ):
                register_row(v, cat, row, "excluded", "多级表头")
                continue
            if isbn_valid(raw.get("code")):
                raw["isbn"] = raw.pop("code")
            raw["term"] = term
            raw["region"] = re.split(r"20\d\d", s["title"])[0].strip("－— -") or s["region"]
            raw["scope"] = "publisher_listing"
            if raw.get("title_raw") and not re.search(
                "教科书|教材|教师用书|教学参考资料", raw["title_raw"]
            ):
                raw["kind"] = classify(raw["title_raw"], "other")
        if s["adapter"] == "history":
            std = re.search(r"(20\d{2})年版课程标准", row.sheet + " " + (s["title"] or ""))
            if policy.get("standard_year") or std:
                raw["standard_year"] = policy.get("standard_year") or std[1]
            if raw.get("used_by"):
                raw["source_ref"] = label + " · 选用地市 " + raw["used_by"]
            if raw.get("subject"):
                raw["subject"] = re.sub(r"\s+", "", raw["subject"])
            if raw.get("publisher"):
                combined = next(
                    (
                        str(x)
                        for x in [*row.cells, *row.merged.values()]
                        if x and re.sub(r"[\r\n\t]+", "", str(x)).strip() == raw["publisher"]
                    ),
                    raw["publisher"],
                )
                raw["publisher"] = publishing_unit(combined)
            if "普通高中" in row.sheet:
                raw["stage"] = "普通高中"
                raw["grade"] = None
                if re.search("年版|版课标|年修订", row.sheet):
                    raw["standard_year"] = next(iter(re.findall(r"20\d\d", row.sheet)), None)
            if (
                row.issue
                and len([x for x in row.cells if x]) == 1
                and row.cells[0]
                and re.match(r"^\s*(?:注|[（(]|.*教科书[（(])", str(row.cells[0]))
            ):
                register_row(v, cat, row, "excluded", "小标题或注释行，不产生出版物")
                continue
        if row.sheet == "ocr-grid":
            if not policy.get("ocr_certified"):
                raw["pending_ocr"] = True
            if "教辅" in label:
                raw["scope"] = "supplement"
        if s["level"] == "school" and "教辅" in label and raw.get("grade"):
            grade = raw["grade"]
            if grade.startswith("初") and len(grade) > 1 and grade[1] in "一二三":
                raw["stage"] = "初中"
                raw["grade"] = NUMS[6 + grade_num(grade[1])] + "年级"
            elif grade.startswith("高"):
                raw["stage"] = "普通高中"
        if s["adapter"] == "publisher" and raw.get("title_raw"):
            raw["publisher"] = policy["agency"]
            raw["term"] = raw.get("term") or "unknown"
        if template and not all(raw.get(k) for k in ("title_raw", "kind", "source_ref")):
            row.issue = "模板必填 title_raw、kind、source_ref"
        if s["adapter"] == "qd" and "普通高中" in row.section:
            raw["stage"] = "普通高中"
        if s["adapter"] == "qd" and "义务教育" in row.section and "六年级" in str(raw.get("grade")):
            raw["stage"] = "小学"
        if "四年制初中" in label:
            raw.setdefault("system", "五四")
        kind, scope, reason = classify_row(raw, label, s["level"])
        if raw.get("pending_ocr"):
            reason = "扫描目录单元格待校对"
            raw["stage"] = next((x for x in ("小学", "初中", "高中") if x in label), None)
            if raw["stage"] == "高中":
                raw["stage"] = "普通高中"
        if (
            not template
            and s["adapter"] in {"portal", "index", "publisher", "notice"}
            and not selection
            and not policy.get("scope_verified")
            and not (trade and raw.get("isbn") and isbn_valid(raw["isbn"]))
        ):
            reason = reason or "目录管辖范围或表头待核"
        issue = row.issue or reason
        state = "pending" if issue else "parsed"
        if row.issue and not any(row.cells):
            state = "excluded"
        rid = register_row(v, cat, row, state, issue)
        if row.issue or kind not in KINDS or not raw.get("title_raw"):
            v.issue(
                "catalog_row",
                issue or "类型未知",
                row=rid,
                snapshot=snap,
                page=row.page,
                location=row.locator,
                severity=3,
            )
            continue
        for expanded in expand(row):
            data = expanded.data
            total = int(data.get("total") or 1)
            if not 0 < total <= 10000:
                raise ValueError("分卷总数不合法")
            target = create_target(v, data, kind, scope, total=total, pending=issue)
            layer = data.get("layer") or s["level"]
            confirmed = (
                not issue
                and layer not in ("school", "publisher", "platform")
                and str(data.get("counted", "1")).lower() not in ("0", "false", "no")
            )
            evidence(
                v,
                target,
                rid,
                data.get("term") or term,
                data.get("region") or s["region"],
                layer,
                confirmed,
                data.get("source_ref") or label,
                data.get("code"),
                data.get("approval"),
            )
            if raw.get("pending_ocr"):
                v.issue("ocr_table", issue, snapshot=snap, page=row.page, scope=label, severity=3)
            elif issue:
                v.issue(
                    "catalog_row",
                    issue,
                    target=target,
                    row=rid,
                    snapshot=snap,
                    page=row.page,
                    location=row.locator,
                    severity=3,
                )
            added.append(target)
            if data.get("publisher") and (
                not data.get("pending_ocr") or norm(data["publisher"]) in publishers()
            ):
                for unit in re.split(r"[、，,；;]", str(data["publisher"])):
                    name = pubname(unit.strip())
                    if name:
                        v.sql(
                            "INSERT OR IGNORE INTO publisher(name,basis) VALUES(?,?)",
                            (name, "row:" + rid),
                        )
            if kind == "student" and "配套教师用书" in str(data.get("notes")):
                v.enqueue("companion", term, target, {"row": rid}, source=s["source_id"], priority=6)
    if not groups:
        cat = catalog_id(v, snap, term, "catalog", s["title"] or s["region"])
        v.update("catalog", cat, state="partial", issue="零行或表头变化，旧快照仍有效")
        v.issue("catalog", "目录解析为零行，需核对附件或表头", snapshot=snap, severity=1)
        return []
    for label, cat in groups.items():
        counts = dict(
            v.sql("SELECT state,count(*) FROM catalog_row WHERE catalog_id=? GROUP BY state", (cat,))
        )
        n = counts.get("parsed", 0)
        prev = (
            v.scalar(
                "SELECT max(parsed) FROM catalog WHERE snapshot_id=? AND scope=?", (s["previous"], label)
            )
            or 0
        )
        expected = policy.get("expected_rows")
        issue = "行数骤减或空表，保留原有快照" if not n or n < 0.8 * prev else None
        if issue:
            v.issue("catalog", issue, snapshot=snap, scope=label, before=prev, after=n, severity=1)
        complete = (
            bool(n)
            and not issue
            and not counts.get("pending")
            and (certified or (expected and n + counts.get("excluded", 0) == expected))
        )
        v.update(
            "catalog",
            cat,
            state="complete" if complete else "partial",
            expected=expected or (n if certified else None),
            parsed=n,
            excluded=counts.get("excluded", 0),
            pending=counts.get("pending", 0),
            issue=issue or (None if complete else "未独立核定逻辑总行数或仍有待审行"),
        )
        v.event("catalog.parsed", cat, rows=n, scope=label, state="complete" if complete else "partial")
    return list(dict.fromkeys(added))


def publisher_rows(path, policy):
    """大类订货表版心会左右交替，每个标题行重新定位书名与书号。"""
    from .tables import clean_cell, xlsx_rows

    header = {}
    for row in xlsx_rows(path):
        cells = [norm(x) for x in row.cells]
        if "书名" in cells and ("书号" in cells or "isbn" in cells):
            header = {k: cells.index(k) for k in ("书名", "书号", "isbn", "作者") if k in cells}
            continue
        if not header:
            continue
        title = clean_cell(row.cells[header["书名"]])
        if not re.search(
            r"义务教育|普通高中|[一二三四五六七八九]年级|小学英语教|初中英语教|高中英语教", title
        ):
            continue
        identifier = clean_cell(row.cells[header.get("书号", header.get("isbn"))])
        if not identifier:
            continue
        row.data = {
            "title_raw": title,
            "isbn": identifier,
            "publisher": policy["agency"],
            "kind": classify(title, "student" if "教科书" in title else "other"),
        }
        if "作者" in header:
            row.data["author"] = clean_cell(row.cells[header["作者"]])
        row.section = "出版社在售目录中的中小学资料线索"
        yield row


def listed_publication(v, c, fields, *, term, scope="publisher_listing", basis="", counted=False):
    """将出版社或发文机关列明的具体出版物关联到临时发现或历史版次。"""
    source = v.one("SELECT * FROM source WHERE id=?", (c["source_id"],))
    snap = c["snapshot_id"] or v.scalar(
        "SELECT snapshot_id FROM acquisition WHERE candidate_id=? ORDER BY acquired LIMIT 1", (c["id"],)
    )
    cat = catalog_id(v, snap, term, "publication", scope)
    row = Row([c["title"], c["page"], basis], 1, c["source_id"], c["id"], data=fields)
    rid = register_row(v, cat, row)
    previous = v.scalar("SELECT target_id FROM target_evidence WHERE row_id=?", (rid,))
    if previous:
        return previous
    if not counted and (
        (scope == "publisher_listing" and c.get("access") == "school_only" and not fields.get("isbn"))
        or (scope == "community_listing" and not fields.get("isbn"))
    ):
        # “语文选修全一册”之类的同名下载可能分别交付十几本书，待核读后再判断是否同册。
        fields = {**fields, "unresolved_card": c["id"]}
    tid = create_target(v, fields, c["kind"], scope)
    evidence(v, tid, rid, term, source["region"], source["level"], counted, basis or c["title"])
    v.sql(
        "UPDATE catalog SET parsed=(SELECT count(*) FROM catalog_row WHERE catalog_id=?) WHERE id=?",
        (cat, cat),
    )
    return tid
