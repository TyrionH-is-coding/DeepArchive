"""新书架校对所用的册次、选用范围与国家平台入口。书系匹配不自动变为地区采用。"""

import re
from collections import defaultdict

from . import adoption, readers
from .priority_jobs import key_high
from .storage import dump, parse
from .verify import norm

SKIP = re.compile(
    "读本|练习|图册|地图|地理填图|教师|教参|教辅|书法|指导用书|实验手册|活动册|课标解读|教学参考|辅导|习题|复习|学案|课本剧"
)
LABELS = {
    "人教版": "人民教育出版社",
    "统编版": "人民教育出版社",
    "译林版": "译林出版社",
    "北京版": "北京出版社",
    "苏教版": "江苏凤凰教育出版社",
    "沪教版": "上海教育出版社",
    "北师大版": "北京师范大学出版社",
    "华东师大版": "华东师范大学出版社",
}
AUTHOR = re.compile(r"主编[:：]([^()（）,，、/]{2,10})")


def grade(raw):
    m = re.fullmatch(r"([1-9一二三四五六七八九])(?:年级)?", norm(raw))
    if not m:
        return 0
    return int(m[1]) if m[1].isdigit() else adoption.NUMS.index(m[1])


def school(value):
    return {"普通高中": "高中"}.get(value, value) or ""


def house(value, label=""):
    if value:
        return adoption.agency(value)
    return next((name for k, name in LABELS.items() if norm(label).startswith(k)), "")


def publication(card):
    """保留平台原字段，用版本筛选项区分同名的单社和联合出版书系。"""
    label = norm(card.get("label") or "")
    reported = card.get("publisher") or ""
    if adoption.subject(card["subject"]) != "地理":
        return {}
    single = "中国地图出版社"
    partner = "中华地图学社"
    joint = single + "、" + partner
    if (
        school(card["stage"]) == "初中"
        and card.get("system") == "五四"
        and label == "中华中图版"
        and reported in (partner, single)
    ):
        return dict(
            publisher=partner + "、" + single,
            reported_publisher=reported,
            publisher_basis="国家平台原值为"
            + reported
            + "，2024 年国家修订目录第 11 页与书内版权页均标中华地图学社、中国地图出版社合出。",
        )
    if school(card["stage"]) != "高中":
        return {}
    if label not in ("中图版", "中图中华地图版") or reported not in (single, partner, joint):
        return {}
    combined = label == "中图中华地图版"
    publication = joint if combined else single
    return dict(
        publisher=publication,
        reported_publisher=reported,
        publisher_basis="高中地理同名分册按版本筛选项和教学用书目录区分。平台出版者原值为"
        + reported
        + "，"
        + label
        + "对应"
        + ("段玉山主编、联合出版" if combined else "王民主编、中国地图出版社单独出版")
        + "。",
    )


def teaching_system(raw, stage):
    if stage == "高中":
        return ""
    return "五四" if re.search("五[·•.・-]?四|54制", norm(raw)) else "六三"


def lower(r):
    level = grade(r.get("grade"))
    v = norm(r.get("volume"))
    if v in ("全册", "全", "全一", "全1册"):
        v = "全一册"
    if v in ("上", "下"):
        v += "册"
    if v not in ("上册", "下册", "全一册") and not re.fullmatch(r"第[一二三四五六七八九十1-9]册", v):
        v = ""
    # 五四制的中国历史第一册与世界历史第一册分别定位。
    unit = next((s for s in ("中国历史", "世界历史") if s in r["title"]), "") if not level else ""
    return (
        school(r["stage"]),
        adoption.subject(r["subject"]),
        house(r["publisher"]),
        teaching_system(str(r.get("system") or "") + r["title"], r["stage"]),
        level,
        v,
        unit,
    )


def basic(r):
    return key_high(r) if school(r["stage"]) == "高中" else lower(r)


def usable(b):
    return all(b[:3]) if len(b) == 4 else all(b[:4]) and bool(b[5]) and bool(b[4] or b[6])


def accepts(r):
    return (
        school(r["stage"]) in ("高中", "初中", "小学")
        and adoption.subject(r["subject"]) in adoption.MAIN
        and not readers.category(r)
        and not SKIP.search(r["title"])
    )


def editor(label):
    m = AUTHOR.search(norm(label))
    return m[1] if m else ""


def origin(text):
    m = re.search("([一三13])年级起点", norm(text))
    return grade(m[1]) if m else 0


def printed_level(r, proof):
    """仅补全在题名页和来源简称中分别读到、且无歧义的年级和册次。"""
    if (
        r["stage"] not in ("小学", "初中")
        or r.get("grade")
        or r.get("volume")
        or not proof.get("identity")
        or not proof.get("printed_title")
        or not proof.get("publisher")
        or (r.get("publisher") and house(proof["publisher"]) != r["publisher"])
    ):
        return {}
    printed = norm(proof["printed_title"])
    match = re.fullmatch(r"(.+?)([一二三四五六七八九])年级([上下])册", printed)
    if not match or r["subject"] not in match[1]:
        return {}
    short = match[2] + match[3]
    if not norm(r["title"]).endswith(r["subject"] + short):
        return {}
    level = grade(match[2])
    if (level <= (5 if r["system"] == "五四" else 6)) != (r["stage"] == "小学"):
        return {}
    return dict(grade=level, volume=match[3] + "册")


def co_publishers(v):
    """仅在同课标、学段、学制、年级和学科内查找合出单位，保留单独出版的歧义。"""
    from .revision import volumes

    links = defaultdict(dict)
    for row in v.all("""SELECT r.*,s.source_id FROM priority_region r JOIN snapshot s
        ON r.snapshot_id=s.id JOIN source so ON so.id=s.source_id
        WHERE r.layer='national_revision' AND so.level='national'"""):
        meta = parse(row["detail"])
        if meta.get("edition") != "2022":
            continue
        pub = row["publisher"]
        for level in meta.get("grade_numbers", []):
            for volume in volumes(meta.get("unit", ""), level):
                for member in pub.split("、"):
                    links[row["stage"], row["subject"], meta["system"], level, volume, house(member)][
                        pub
                    ] = row["source_id"] + " " + row["locator"]
    return links


def normalized_publisher(card, partners):
    previous = publication(card)
    if previous or school(card["stage"]) == "高中":
        return previous
    b = basic(card)
    found = partners.get((b[0], b[1], b[3], b[4], b[5], b[2]), {})
    if len(found) != 1:
        return {}
    name, locator = next(iter(found.items()))
    if "、" not in name:
        return {}
    return dict(
        publisher=name,
        reported_publisher=card["publisher"],
        publisher_basis=(
            "平台出版者原值为"
            + card["publisher"]
            + "。国家修订目录 "
            + locator
            + " 列明合出单位为"
            + name
            + "。"
        ),
    )


def joint_goal(base, items, approvals):
    """合出书按册计。同册挂在合出方不同筛选项时，保留所有平台入口。"""
    from . import revision

    if len(base) != 7 or not usable(base) or "、" not in base[2] or len(items) < 2:
        return None
    publishers = base[2].split("、")
    if (
        len(publishers) != len(items)
        or set(publishers) != {r.get("reported_publisher") for r in items}
        or not all(r.get("publisher_basis") and r.get("label") for r in items)
    ):
        return None
    # 即使册次相同，编写者、语种、起点、版本等有差异时也不折叠。
    matches = revision.match(approvals, base)
    if len(matches) != 1 or matches[0]["year"] != "2022" or not matches[0].get("author"):
        return None
    row = matches[0]
    signatures = set()
    for r in items:
        if r["editor"] and norm(r["editor"]) not in norm(row["author"]):
            return None
        fields = parse(r["fields"])
        title = re.sub(r"[·•・]", "", norm(r["title"]))
        if base[3] == "五四":
            title = title.replace("(五四学制)", "")
        signatures.add(
            (
                title,
                r["origin"],
                r["editor"],
                dump({k: v for k, v in fields.items() if k not in ("title", "publisher") and v}),
            )
        )
    if len(signatures) != 1:
        return None
    ordered = sorted(items, key=lambda r: (-len(r["label"]), r["id"]))
    aliases = [
        {
            k: r.get(k)
            for k in ("id", "label", "title", "source_ref", "reported_publisher", "platform_id")
        }
        for r in ordered[1:]
    ]
    return dict(
        ordered[0],
        aliases=aliases,
        publisher_basis=ordered[0]["publisher_basis"]
        + "该册另有"
        + "、".join(r["label"] for r in aliases)
        + "入口，国家修订目录同册仅列"
        + row["author"]
        + "主编的一套合出教材，按一册计。",
    )


def goals(v, term):
    from . import revision

    by_key = defaultdict(list)
    partners = co_publishers(v)
    approvals = None
    sql = """SELECT r.*, (SELECT json_extract(e.observed,'$.card.filters.版本') FROM reader_evidence e
            WHERE e.card_id=r.id AND json_extract(e.observed,'$.card.filters.版本') IS NOT NULL
            ORDER BY e.batch_id,e.line,e.position LIMIT 1) label
           FROM reader_card r WHERE r.term=? AND r.source_id='NAT-01' ORDER BY r.id"""
    for card in v.all(sql, (term,)):
        f = parse(card["fields"])
        if not accepts(card) or readers.category(f):
            continue
        if card["stage"] == "高中":
            if "普通高中教科书" not in card["title"]:
                continue
        elif str(f.get("standard_year")) != "2022" or "义务教育教科书" not in norm(card["title"]):
            continue
        card["system"] = f.get("system") or card["system"]
        card.update(
            grade=f.get("grade"), volume=f.get("volume") or card["volume"], series=f.get("series")
        )
        card.update(normalized_publisher(card, partners))
        base = basic(card)
        if len(base) == 4 and not base[2]:
            continue
        card["editor"] = editor(card["label"])
        card["origin"] = origin(card["title"] + (card["label"] or ""))
        by_key[base].append(card)
    for base, items in by_key.items():
        if len(items) > 1 and len(base) == 7 and "、" in base[2]:
            if approvals is None:
                approvals = revision.indexes(v)
            if combined := joint_goal(base, items, approvals):
                items[:] = [combined]
        for item in items:
            item["book_key"] = dump(base if usable(base) and len(items) == 1 else (*base, item["id"]))
    return by_key


def select(by_key, base, text="", label=""):
    if not usable(base):
        return None
    possible = []
    for card in by_key.get(base, []):
        if card["editor"] and card["editor"] not in norm(text + label):
            continue
        if card["origin"] and origin(label) and card["origin"] != origin(label):
            continue
        possible.append(card)
    if len(possible) != 1:
        return None
    return possible[0]


def references(v, term):
    """地区原行和当季逐册书目分层。只在明示学制、年级和册次时做逐册映射。"""
    from . import revision

    index = defaultdict(list)
    for r in v.all(
        """SELECT r.*,s.url,s.source_id FROM priority_region r
                       JOIN snapshot s ON r.snapshot_id=s.id WHERE term=?""",
        (term,),
    ):
        info = parse(r["detail"])
        publisher = house(r["publisher"])
        if (
            r["stage"] != "高中"
            and r["layer"] == "local_selection"
            and info["author"]
            and "、" not in publisher
        ):
            # 有些书表把编写机构和出版者放在同一格。仅分离清晰的机构前缀，原值仍留在行中。
            single = revision.house(r["publisher"])
            if (
                single
                and publisher.endswith(single)
                and publisher.removesuffix(single).endswith(("研究院", "研究所", "大学", "教研室"))
            ):
                publisher = single
        if r["stage"] == "高中":
            b = basic(dict(r, title=info["unit"], series=info["course"]))
            groups = [b] if usable(b) else []
        elif (
            r["subject"] == "历史"
            and info["course"] in ("中国历史", "世界历史")
            and info["unit"].startswith("第")
        ):
            groups = [
                (r["stage"], r["subject"], publisher, info["system"], 0, info["unit"], info["course"])
            ]
        else:
            groups = [
                (r["stage"], r["subject"], publisher, info["system"], g)
                for g in info["grade_numbers"]
                if info["system"]
            ]
        for base in groups:
            index[base].append(
                dict(
                    id=r["id"],
                    url=r["url"],
                    source=r["source_id"],
                    locator=r["locator"],
                    layer=r["layer"],
                    region=r["region"],
                    unit=info["unit"],
                    author=info["author"],
                    edition=info["edition"],
                    term=term,
                )
            )
    sql = """SELECT e.*,te.region,te.layer,te.row_id,te.code,te.target_id,te.counted,c.locator,s.url,s.source_id,s.hash,
           so.policy
        FROM target_evidence te JOIN target t ON t.id=te.target_id JOIN edition e ON t.edition_id=e.id
        JOIN catalog_row c ON c.id=te.row_id JOIN catalog ca ON ca.id=c.catalog_id
        JOIN snapshot s ON s.id=ca.snapshot_id JOIN source so ON so.id=s.source_id
        WHERE te.term=? AND t.kind='student' AND te.layer IN ('province','city','school')
        AND (te.counted=1 OR (json_extract(so.policy,'$.regional_recommendation')=1
           AND json_extract(so.policy,'$.scope_verified')=1))
        AND t.pending IS NULL ORDER BY te.target_id,te.row_id"""
    seen = set()
    for r in v.all(sql, (term,)):
        policy = parse(r["policy"])
        if (
            not accepts(r)
            or (r["variant"] or "普通") != "普通"
            or policy.get("price_table")
            or re.search(
                "体育运动学校|低视力|大字版|特殊教育|实验与活动|配套材料|作业本|活动手册|盲文",
                r["title"],
            )
        ):
            continue
        if (
            not r["system"]
            and policy.get("selection_system") in ("六三", "五四")
            and policy.get("system_basis")
        ):
            r["system"] = policy["selection_system"]
        if school(r["stage"]) != "高中" and not r["system"]:
            # 学制不明者仅在上下册与年龄段排除歧义后提供线索，不映射为选用凭据。
            continue
        b = basic(r)
        record = (r["hash"], r["locator"], b)
        if usable(b) and record not in seen:
            seen.add(record)
            index[b].append(
                dict(
                    id=r["row_id"],
                    url=r["url"],
                    source=r["source_id"],
                    locator=r["locator"],
                    layer="catalog" if r["counted"] else "recommendation",
                    region=r["region"],
                    unit=r["title"],
                    author=r["author"] or "",
                    edition=r["code"],
                    term=term,
                    target=r["target_id"],
                )
            )
    return index


def related(index, base, card=None):
    out = {}
    for r in index.get(base, []) + (index.get(base[:5], []) if len(base) > 5 else []):
        if len(base) > 5 and r["layer"] not in ("catalog", "recommendation"):
            unit = norm(r["unit"])
            if unit and "上下" not in unit and base[5].removesuffix("册") not in unit:
                continue
            if "上下" in unit and base[5] not in ("上册", "下册"):
                continue
        if card and card["editor"] and r["author"] and card["editor"] not in norm(r["author"]):
            continue
        out.setdefault((r["source"], r["locator"]), dict(r))
    return list(out.values())


def publisher_identity(v, sha, base, proof):
    """仅接纳出版社直接提供、已有独立出版身份决定且与版权页一致的完整原件。"""
    from .verify import isbn_valid

    isbn = proof.get("isbn")
    if not isbn or not isbn_valid(isbn) or not proof.get("identity") or not usable(base):
        return None
    candidates = v.all(
        """SELECT e.*,t.id target,c.id cid,c.page,s.agency,c.source_id FROM asset_link l
        JOIN target t ON t.id=l.target_id JOIN edition e ON e.id=t.edition_id
        JOIN candidate c ON l.candidate_id=c.id JOIN source s ON s.id=c.source_id
        WHERE l.hash=? AND l.match='confirmed' AND l.manual=1 AND l.original=1 AND l.role='full'
        AND c.access='direct_file' AND s.level='publisher' AND t.kind='student'
        AND t.scope='publisher_listing' AND e.isbn=? AND c.snapshot_id IS NOT NULL
        AND EXISTS(SELECT 1 FROM target_evidence te WHERE te.target_id=l.target_id AND te.layer='publisher')
        """,
        (sha, isbn),
    )
    exact = [
        x
        for x in candidates
        if house(x["publisher"]) == house(x["agency"]) == house(proof.get("publisher"))
        and basic(x) == base
        and x["page"]
    ]
    if len(exact) != 1:
        return None
    return {k: exact[0][k] for k in ("target", "cid", "source_id", "page", "isbn", "title")}


def revision_identity(v, base, proof, items, approvals):
    """平台漏列的分册须由国家修订目录、书内版权页及独立清单互证。"""
    from . import impressions, revision
    from .storage import digest, key
    from .verify import isbn_valid

    row_id = proof.get("revision_row")
    isbn = proof.get("isbn")
    if (
        not row_id
        or len(base) != 7
        or not usable(base)
        or not base[4]
        or base[5] not in ("上册", "下册", "全一册")
        or proof.get("edition") != "2022"
        or not proof.get("identity")
        or not proof.get("author")
        or not isbn_valid(isbn)
        or house(proof.get("publisher")) != base[2]
        or not impressions.stamp(proof)
        or not proof.get("comparison")
        or not proof.get("ordered")
    ):
        return None
    exact = [
        r
        for r in revision.match(approvals, base)
        if r["layer"] == "national_revision"
        and r["year"] == "2022"
        and impressions.author(r["author"]) == impressions.author(proof["author"])
    ]
    if len(exact) != 1 or exact[0]["id"] != row_id:
        return None
    ref = exact[0]
    path = v.scalar(
        """SELECT s.path FROM snapshot s JOIN priority_region r ON r.snapshot_id=s.id
            JOIN source so ON so.id=s.source_id WHERE r.id=? AND so.level='national' AND s.hash=?""",
        (row_id, ref["hash"]),
    )
    if not path or not v.file(path).is_file() or digest(v.file(path)) != ref["hash"]:
        return None
    candidates = [
        x
        for x in items
        if x.get("applicable")
        and x["d"].get("listed_isbn") == isbn
        and basic(x) == base
        and x["d"].get("indexes")
    ]
    if not candidates:
        return None
    x = candidates[0]
    return dict(
        target=key("national_revision", ref["id"], dump(base)),
        cid=x["cid"],
        source_id=ref["source"],
        page=ref["url"],
        isbn=isbn,
        title=x["title"],
        locator=ref["locator"],
        row_id=row_id,
    )


def selection_identity(v, base, proof, term, regions, items):
    """有当期逐册用书行的其他装订形式单列。学校的证据范围只到该学校。"""
    from .storage import digest, key

    row_id = proof.get("selection_row")
    if (
        not row_id
        or len(base) != 7
        or not usable(base)
        or not base[4]
        or base[5] not in ("上册", "下册", "全一册")
        or proof.get("edition") != "2022"
        or not proof.get("author")
        or house(proof.get("publisher")) != base[2]
        or not proof.get("comparison")
        or not proof.get("approval")
        or not all(proof.get(k) is True for k in ("identity", "complete", "ordered", "cover", "closing"))
    ):
        return None
    exact = [
        r
        for r in related(regions, base)
        if r["id"] == row_id
        and r["term"] == term
        and r["layer"] in ("school", "local_selection")
        and norm(r["unit"]) == base[5]
        and (not r["author"] or norm(r["author"]) in norm(proof["author"]))
    ]
    if len(exact) != 1:
        return None
    ref = exact[0]
    snap = v.one(
        """SELECT s.path,s.hash,r.detail FROM snapshot s JOIN priority_region r ON r.snapshot_id=s.id
         JOIN source so ON so.id=s.source_id WHERE r.id=? AND r.term=? AND so.term=? AND r.stage=?
         AND r.subject=? AND r.publisher=? AND r.layer IN ('school','local_selection')""",
        (row_id, term, term, *base[:3]),
    )
    if (
        not snap
        or not v.file(snap["path"]).is_file()
        or digest(v.file(snap["path"])) != snap["hash"]
        or parse(snap["detail"])["grade_numbers"] != [base[4]]
    ):
        return None
    original = next(
        (x for x in items if x.get("applicable") and basic(x) == base and x["d"].get("indexes")), None
    )
    if not original:
        return None
    return dict(
        target=key("selection", dump(base), proof["author"]),
        cid=original["cid"],
        source_id=ref["source"],
        page=ref["url"],
        title=original["title"],
        locator=ref["locator"],
        row_id=row_id,
        layer=ref["layer"],
    )


def historical_relation(v, alert, publisher, term):
    """旧学期的配对申请不能更改版权页身份。原复核留在地区档案。"""
    if not publisher or alert["reason"] != "同一入口已有人工选择，新证据暂缓":
        return False
    info = parse(alert["evidence"])
    if (
        info.get("old") != publisher["target"]
        or info.get("new") != alert["target_id"]
        or alert["candidate_id"] != publisher["cid"]
    ):
        return False
    dates = [
        r[0] for r in v.sql("SELECT term FROM target_evidence WHERE target_id=?", (alert["target_id"],))
    ]
    return bool(dates) and all(
        re.fullmatch(r"\d{4}-(spring|autumn)", d or "") and d[:4] < term[:4] for d in dates
    )
