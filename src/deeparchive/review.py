"""书目与文件的多对多配对，人工决定和逆操作。"""

import getpass
import re
from urllib.parse import urlsplit

from .catalog import EDITION_KEYS, canonical_target, edition_id, listed_publication, metadata
from .sources import policy_for
from .storage import ConfigurationError, dump, now, parse, uid
from .verify import conflicting_edition, isbn_valid, norm


def link(
    v,
    cid,
    sha,
    tid,
    match="candidate",
    basis="",
    *,
    version=None,
    part=1,
    total=1,
    original=1,
    role="full",
    manual=False,
):
    if match not in {"candidate", "confirmed", "rejected", "unmatched"} or part < 1 or part > total:
        raise ConfigurationError("匹配状态或分卷编号不合法")
    if match == "confirmed":
        if role not in ("full", "part", "companion"):
            raise ConfigurationError("非整册或合规分卷，不能确认")
        if not sha or not v.scalar(
            "SELECT 1 FROM asset WHERE hash=? AND technical='passed' AND blocking=0", (sha,)
        ):
            raise ConfigurationError("技术异常或无文件，不能确认")
        if not basis:
            raise ConfigurationError("需说明版本依据")
    if not version:
        version = (sha or cid) if total == 1 else "candidate:" + cid
    existing = v.one(
        "SELECT * FROM asset_link WHERE candidate_id=? AND hash IS ? AND target_id=? AND part=? AND role=?",
        (cid, sha, tid, part, role),
    )
    if (
        existing
        and not manual
        and (existing["manual"] or existing["match"] in {"confirmed", "rejected"})
    ):
        if (
            existing["manual"]
            and existing["match"] != match
            and match in ("confirmed", "rejected")
            and basis != existing["basis"]
        ):
            v.issue(
                "conflict",
                "新证据与人工决定冲突",
                target=tid,
                candidate=cid,
                sha=sha,
                old=existing["basis"],
                new=basis,
                severity=0,
            )
        return existing["id"]
    if not manual and sha and not existing:
        decision = v.one(
            "SELECT * FROM asset_link WHERE candidate_id=? AND manual=1 AND (hash IS NOT ? OR target_id!=?)",
            (cid, sha, tid),
        )
        if decision:
            v.issue(
                "conflict",
                "同一入口已有人工选择，新证据暂缓",
                candidate=cid,
                sha=sha,
                target=tid,
                old=decision["target_id"],
                new=tid,
                severity=0,
            )
            match = "candidate"
    values = dict(
        candidate_id=cid,
        hash=sha,
        target_id=tid,
        part=part,
        total=total,
        role=role,
        version=version,
        original=int(original),
        match=match,
        basis=basis,
        manual=int(manual),
    )
    if existing:
        if all(existing[k] == val for k, val in values.items()):
            return existing["id"]
        ident = existing["id"]
        v.update("asset_link", ident, **values, changed=now())
    else:
        ident = v.add("asset_link", id=uid(), **values, changed=now())
    v.event(
        "match.changed",
        tid,
        link=ident,
        sha256=sha,
        before=existing and existing["match"],
        after=match,
        basis=basis,
    )
    return ident


def _has_identity(fields, ev):
    if conflicting_edition(ev):
        return False
    text = norm("".join(ev.get("sample", {}).values()))
    core = norm(fields["title"])
    if core not in text:
        subject = norm(fields.get("subject"))
        if not subject or subject not in text:
            return False
        if len(core) > len(subject) + 7:
            return False
    for field in ("grade", "publisher", "volume"):
        if fields.get(field) and norm(fields[field]) not in text:
            return False
    if fields.get("series") and norm(fields["series"]) not in text:
        return False
    if fields.get("variant") not in ("普通", None) and norm(fields["variant"]) not in text:
        return False
    if fields.get("system") and norm(fields["system"]) not in re.sub("[·•.、]", "", text):
        return False
    if fields.get("edition") and norm(fields["edition"]) not in text:
        return False
    return True


def match_asset(v, sha):
    a = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    if a["technical"] != "passed" or a["format"] != "pdf":
        return
    ev = parse(a["evidence"])
    if not ev:
        return
    sample = ev.get("sample", {})
    text = norm("".join(sample.values()))
    for c in v.all(
        """SELECT c.*,ac.part,ac.total,ac.original,ac.version,ac.parent FROM acquisition ac
                   JOIN candidate c ON c.id=ac.candidate_id WHERE ac.hash=? AND ac.role!='excluded'""",
        (sha,),
    ):
        if (
            c["role"] not in {"full", "part", "excerpt"}
            and not (c["role"] == "companion" and c["kind"] in ("exercise", "atlas"))
        ) or not c["original"]:
            continue
        policy = policy_for(v, c["source_id"])
        title = re.sub(r"^\s*[（(]?\d+[.、）)]\s*", "", c["title"])
        data = {"title_raw": title}
        basis = []
        confirmed = False
        tid = None
        if policy.get("adapter") in {"moe", "standards"} and c["kind"] in {"plan", "standard"}:
            years = re.findall(r"(?:19|20)\d{2}", title)
            if years:
                data["standard_year"] = years[0]
            if len(years) > 1:
                data["revision_year"] = years[-1]
            prefix = re.split(r"日常修订版|[（(]", title)[0]
            cover = norm(sample.get("1", ""))
            good = (
                norm(prefix) in cover
                and years
                and all(y in cover for y in years)
                and "教育部" in text
                and a["pages"] > 4
                and not ev.get("blocking")
            )
            official = policy.get("level") == "national" and policy.get("adapter") == "moe"
            confirmed = bool(good and official)
            basis = [
                f"第1页题名、年份及制定机构，与{policy['agency']}附件核对",
                f"附件/包内文件 {c['title']}",
            ]
            if not official:
                basis.append("学校转载，尚待发文机关版本或人工复核")
            if not good:
                basis.append("页内文字依据不足")
            tid = listed_publication(
                v,
                c,
                data,
                term=policy["term"],
                scope="standard",
                basis=" | ".join(basis),
                counted=official,
            )
        elif policy.get("adapter") in ("ecnu", "sste") or (
            (policy.get("book_index") or policy.get("adapter") in ("school_library", "community"))
            and c["kind"] in ("student", "teacher", "exercise", "atlas")
        ):
            if policy.get("book_index"):
                data["title_raw"] = re.sub(r"\s*电子版教材免费下载\s*$", "", title).strip()
            data["publisher"] = policy["agency"]
            detail = parse(c["detail"])
            if policy["adapter"] in ("school_library", "press_links", "community", "grouped_books"):
                data["publisher"] = detail.get("book_publisher")
                data["stage"] = "普通高中" if detail.get("stage") == "高中" else detail.get("stage")
                if detail.get("system"):
                    data["system"] = detail["system"]
            if policy["adapter"] == "community":
                data["subject"] = detail.get("subject")
                data["series"] = detail.get("series_label")
                data["volume"] = detail.get("volume")
                if detail.get("system") in ("五四", "五四制"):
                    data["system"] = "五四"
            if policy["adapter"] == "teaching_sets":
                group = detail.get("group", "")
                data["stage"] = next((x for x in ("小学", "初中", "高中") if x in group), None)
                if data["stage"] == "高中":
                    data["stage"] = "普通高中"
                # 下载标题中的“七下”和“三下”不能当作印次或版本年份。
                if m := re.search(r"([一二三四五六七八九])([上下])(?:册|正文|$)", title):
                    data.update(grade=m[1] + "年级", volume=m[2] + "册")
                # 多社合集的英语栏目含合作版本。独立公告已核过发布者与原书标题。
                if "英语" in title and not policy.get("standalone"):
                    data["publisher"] = None
            if policy["adapter"] == "sste":
                data["series"] = detail.get("version_label")
                data["subject"] = re.sub(r"教师(?:教学)?用书", "", detail.get("section", "")) or None
                if data["subject"] in ("物理", "生物", "信息技术"):
                    data["stage"] = "普通高中"
            anchor = norm(detail.get("anchor", title))
            f = metadata(data)
            if len(ev.get("isbn", [])) == 1:
                data["isbn"] = ev["isbn"][0]
            ambiguous = conflicting_edition(ev)
            if len(ev.get("edition", [])) == 1 and not ambiguous:
                data["edition"] = ev["edition"][0]
            whole = anchor in text or (
                f["grade"] and norm(f["grade"]) in text and f["volume"] and norm(f["volume"]) in text
            )
            subject = norm(f.get("subject"))
            good = bool(
                whole
                and subject
                and (subject in text or subject.replace("与", "") in text)
                and data.get("publisher")
                and norm(data["publisher"]) in text
                and data.get("edition")
                and data.get("isbn")
                and a["pages"] >= 10
                and not ev.get("blocking")
                and not ev.get("ocr_error")
            )
            if c["kind"] == "teacher":
                good = good and bool(re.search("教师(?:教学)?用书|教学参考书", text))
            if c["kind"] in {"exercise", "atlas"}:
                good = good and bool(re.search("练习|一课一练|实验册|图册", text))
            confirmed = good
            basis = ["出版社下载栏目 " + str(detail.get("section", "")), "封面、版权页、目录及封底抽检"]
            if policy["adapter"] == "community":
                basis[0] = (
                    "社区整理 · "
                    + detail["repository"]
                    + " · "
                    + detail["commit"][:12]
                    + " · "
                    + detail["git_path"]
                )
                basis.append("第三方标记只作线索。书内声明与地方选用另核")
                good = confirmed = False
            if policy["adapter"] == "school_library":
                basis[0] = "文轩优教公开目录与普通下载按钮，仅本人所在学校教学。平台所标出版单位 " + str(
                    data["publisher"] or "待核"
                )
                # 电子文件可能与书目名称相同而课程类别、版本和分册不同，需逐册检查。
                confirmed = good = False
            if policy["adapter"] == "press_links":
                basis[0] = (
                    "教材局历史通告转载表 "
                    + detail.get("locator", "")
                    + "  · "
                    + detail.get("book_publisher", "")
                )
                confirmed = good = False
            if policy["adapter"] == "teaching_sets":
                basis.append("所属栏目 " + detail.get("group", ""))
                if "新" in detail.get("group", "") or "旧" in detail.get("group", ""):
                    good = confirmed = False
            if data.get("isbn"):
                basis.append("书内 ISBN 校验通过 " + data["isbn"])
            if data.get("edition"):
                basis.append("版权页 " + data["edition"])
            if ambiguous:
                basis.append("书内出现多项版次线索，须核对本次印刷所用版次")
            if not good:
                basis.append("书内题名或独立版本证据需核实")
            if policy["adapter"] == "sste":
                # 新旧是栏目相对标签，不能单独作为确定出版版次的依据。
                basis.append("网站标记 " + str(detail.get("version_label", "未标")))
                if policy.get("adapter") == "sste" and any(w in title for w in ("必修", "选修")):
                    confirmed = bool(confirmed and norm(title) in text)
            tid = listed_publication(
                v,
                c,
                data,
                term="unknown",
                basis=" | ".join(basis),
                scope="community_listing" if policy["adapter"] == "community" else "publisher_listing",
            )
        if tid:
            link(
                v,
                c["id"],
                sha,
                tid,
                "confirmed" if confirmed and c["role"] != "excerpt" else "candidate",
                " | ".join(basis),
                role=c["role"],
            )
            if (
                not confirmed
                and c["role"] != "excerpt"
                and not v.scalar(
                    "SELECT 1 FROM asset_link WHERE candidate_id=? AND hash=? AND target_id=? AND (manual OR match='confirmed')",
                    (c["id"], sha, tid),
                )
            ):
                current_issue = v.issue(
                    "identity",
                    "资料身份或版本依据待核",
                    candidate=c["id"],
                    target=tid,
                    sha=sha,
                    expected=title,
                    observed={
                        "isbn": ev.get("isbn"),
                        "edition": ev.get("edition"),
                        "imprint": ev.get("imprint_lines", {}),
                    },
                    pages=list(dict.fromkeys([*ev.get("imprint_lines", {}), *sample]))[:8],
                    source=c["source_id"],
                    suggestion="核对版权页与目录后确认或拒绝",
                )
                if policy.get("adapter") in ("school_library", "community"):
                    v.sql(
                        """UPDATE review SET state='superseded',updated=?
                         WHERE category='identity' AND reason='资料身份或版本依据待核'
                         AND state='open' AND target_id=? AND candidate_id=? AND hash=? AND id!=?
                         AND created<(SELECT created FROM review WHERE id=?)""",
                        (now(), tid, c["id"], sha, current_issue, current_issue),
                    )
        if c["role"] == "excerpt":
            continue
        for isbn in ev.get("isbn", []):
            matches = v.all(
                """SELECT t.id target_id,t.kind target_kind,t.scope target_scope,e.* FROM target t JOIN edition e ON e.id=t.edition_id WHERE e.isbn=?""",
                (isbn,),
            )
            for target in matches:
                if (
                    tid == target["target_id"]
                    or target["target_scope"] == "community_listing"
                    or (c["kind"] not in {"other", target["target_kind"]})
                ):
                    continue
                # 同一文件在另一平台生成的未核临时书目是来源关系，不能反过来
                # 冲击此前已由其他来源确认的版本。正式当季目录照常核对。
                if target["target_scope"] == "publisher_listing" and v.scalar(
                    """SELECT 1 FROM asset_link origin JOIN candidate src ON src.id=origin.candidate_id
                        JOIN asset_link decided ON origin.hash=decided.hash
                        WHERE origin.target_id=? AND origin.hash=? AND src.access='school_only'
                        AND origin.manual=0 AND origin.match='candidate'
                        AND decided.candidate_id=? AND decided.manual=1 AND decided.match='confirmed'
                        AND NOT EXISTS(SELECT 1 FROM target_evidence te
                           WHERE te.target_id=origin.target_id AND te.counted=1)""",
                    (target["target_id"], sha, c["id"]),
                ):
                    continue
                unique = (
                    sum(t["target_scope"] != "community_listing" for t in matches) == 1
                    and len(ev["isbn"]) == 1
                )
                good = (
                    unique
                    and policy.get("adapter") != "community"
                    and _has_identity(target, ev)
                    and not ev["blocking"]
                    and not ev.get("ocr_error")
                )
                note = (
                    "书内 ISBN 与目录相同，题名和各关键字段交叉一致"
                    if good
                    else "ISBN 命中，其他字段仍有冲突或证据不足"
                )
                link(
                    v,
                    c["id"],
                    sha,
                    target["target_id"],
                    "confirmed" if good else "candidate",
                    note,
                    part=c["part"],
                    total=c["total"],
                    version=c["version"],
                    role=c["role"],
                )
                if not good and not v.scalar(
                    "SELECT 1 FROM asset_link WHERE candidate_id=? AND hash=? AND target_id=? AND (manual OR match='confirmed')",
                    (c["id"], sha, target["target_id"]),
                ):
                    v.issue(
                        "conflict",
                        note,
                        target=target["target_id"],
                        candidate=c["id"],
                        sha=sha,
                        expected=target["title"],
                        observed=c["title"],
                        pages=[1, 2, 3],
                        severity=1,
                    )
        if not v.scalar(
            "SELECT 1 FROM asset_link WHERE candidate_id=? AND hash=?", (c["id"], sha)
        ) and c["kind"] in ("student", "teacher", "standard", "plan", "other"):
            v.issue(
                "unmatched",
                "原件已存，缺少可相互印证的书目",
                candidate=c["id"],
                sha=sha,
                actual=c["title"],
                source=c["source_id"],
            )


def show(v, rid):
    item = v.one("SELECT * FROM review WHERE id=?", (rid,))
    if not item:
        raise ConfigurationError("复核记录不存在")
    item["evidence"] = parse(item["evidence"])
    item["links"] = v.all(
        "SELECT * FROM asset_link WHERE candidate_id=? AND hash IS ?",
        (item["candidate_id"], item["hash"]),
    )
    item["source"] = v.one(
        "SELECT source_id,title,page,role FROM candidate WHERE id=?", (item["candidate_id"],)
    )
    item["pages"] = parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (item["hash"],))).get(
        "sample", {}
    )
    item["history"] = v.all(
        "SELECT id,operator,action,decided,reason,undo_of FROM decision WHERE review_id=? ORDER BY decided",
        (rid,),
    )
    return item


def _state(v, rid):
    r = v.one("SELECT * FROM review WHERE id=?", (rid,))
    return {
        "state": r["state"],
        "links": v.all(
            "SELECT * FROM asset_link WHERE candidate_id=? AND hash IS ? ORDER BY id",
            (r["candidate_id"], r["hash"]),
        ),
    }


def _edition(v, tid):
    return v.scalar("SELECT edition_id FROM target WHERE id=?", (tid,))


def decide(v, rid, action, reason, *, target=None, operator=None, source=None, correction=None):
    if not reason.strip():
        raise ConfigurationError("请填写决定理由")
    item = show(v, rid)
    if item["state"] == "superseded":
        raise ConfigurationError("该复核记录已由后续证据取代，请使用当前待办")
    if target:
        target = canonical_target(v, target)
    if action not in {"confirm", "reject", "reassign", "defer", "source"}:
        raise ConfigurationError("不支持此操作")
    previous = _state(v, rid)
    if action in {"confirm", "reject", "reassign"}:
        cid = item["candidate_id"]
        sha = item["hash"]
        tid = target or item["target_id"]
        if not cid or not sha or not tid or not v.scalar("SELECT 1 FROM target WHERE id=?", (tid,)):
            raise ConfigurationError("需指定有效的原件及书目 ID")
        ac = v.one("SELECT * FROM acquisition WHERE candidate_id=? AND hash=?", (cid, sha))
        if not ac:
            raise ConfigurationError("该候选没有此原件")
        if action != "reject" and ac["role"] not in ("full", "part", "companion"):
            raise ConfigurationError("章节或样章不可作为整册")
        if correction:
            if action == "reject" or set(correction) - set(EDITION_KEYS):
                raise ConfigurationError("仅允许校订出版信息")
            if correction.get("isbn") and not isbn_valid(correction["isbn"]):
                raise ConfigurationError("ISBN 校验失败")
            old = v.one(
                "SELECT e.*,t.kind FROM edition e JOIN target t ON e.id=t.edition_id WHERE t.id=?",
                (tid,),
            )
            fields = {k: old[k] for k in EDITION_KEYS}
            updated = edition_id(v, {**fields, **correction}, old["kind"])
            previous["edition"] = [tid, old["id"]]
            v.update("target", tid, edition_id=updated)
            v.event(
                "edition.corrected",
                tid,
                previous=old["id"],
                current=updated,
                fields=correction,
                reason=reason,
            )
        if action == "reassign":
            if not target:
                raise ConfigurationError("改配需指定新书目")
            for old in previous["links"]:
                if old["target_id"] != target:
                    v.update(
                        "asset_link", old["id"], match="rejected", basis=reason, manual=1, changed=now()
                    )
        link(
            v,
            cid,
            sha,
            tid,
            "rejected" if action == "reject" else "confirmed",
            reason,
            part=ac["part"],
            total=ac["total"],
            version=ac["version"],
            role=ac["role"],
            original=ac["original"],
            manual=True,
        )
    elif action == "source":
        if not source or urlsplit(source).scheme not in {"https", "http"}:
            raise ConfigurationError("请提供公开来源网址")
        v.enqueue(
            "lead", v.meta("term"), rid, {"url": source, "reason": reason}, priority=3, reopen=True
        )
    v.update("review", rid, state="deferred" if action == "defer" else "resolved", updated=now())
    current = _state(v, rid)
    if "edition" in previous:
        current["edition"] = [tid, _edition(v, tid)]
    ident = v.add(
        "decision",
        id=uid(),
        review_id=rid,
        operator=operator or getpass.getuser(),
        action=action,
        decided=now(),
        reason=reason,
        prev=dump(previous),
        current=dump(current),
    )
    v.event("decision.created", rid, decision=ident, action=action)
    return ident


def undo(v, did, reason, operator=None):
    if not reason.strip():
        raise ConfigurationError("撤销需记录理由")
    d = v.one("SELECT * FROM decision WHERE id=?", (did,))
    if not d or d["undo_of"] or v.scalar("SELECT 1 FROM decision WHERE undo_of=?", (did,)):
        raise ConfigurationError("决定不存在或已撤销")
    rid = d["review_id"]
    old = parse(d["prev"])
    current = _state(v, rid)
    if "edition" in old:
        current["edition"] = [old["edition"][0], _edition(v, old["edition"][0])]
    if parse(d["current"]) != current:
        raise ConfigurationError("当前状态已改变，请先撤销更新的决定")
    if "edition" in old:
        tid, eid = old["edition"]
        v.update("target", tid, edition_id=eid)
        v.event("edition.restored", tid, edition=eid)
    for row in current["links"]:
        v.sql("DELETE FROM asset_link WHERE id=?", (row["id"],))
    for row in old["links"]:
        v.add("asset_link", **row)
    if d["action"] == "source":
        v.sql("UPDATE job SET state='cancelled',next_check=NULL WHERE kind='lead' AND ref=?", (rid,))
    v.update("review", rid, state=old["state"], updated=now())
    ident = v.add(
        "decision",
        id=uid(),
        review_id=rid,
        operator=operator or getpass.getuser(),
        action="undo",
        decided=now(),
        reason=reason,
        prev=dump(current),
        current=dump(old),
        undo_of=did,
    )
    v.event("decision.undone", rid, decision=ident, reverts=did)
    return ident
