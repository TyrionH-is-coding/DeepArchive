"""同课标教材的正文异文核对。只保留页码定位和统计，不把第三方年份当作印次。"""

import re
import unicodedata
from collections import Counter

import pymupdf as fitz

from . import community_index as ci
from .adoption import MAIN, subject
from .priority_jobs import key_high

HOUSES = {
    "人教版": "人民教育出版社",
    "统编版": "人民教育出版社",
    "人教A版": "人民教育出版社",
    "人教B版": "人民教育出版社",
    "鲁教版": "山东教育出版社",
    "苏教版": "江苏凤凰教育出版社",
    "译林版": "译林出版社",
}


def comparison_catalog(raw):
    """仅接受预定的文字对照结构。不读取清单中的路径或资源链接。"""
    result = {}
    if len(raw) > 24 * 1024**2:
        raise ci.CatalogError("版本对照超出大小上限")
    data = ci.checked_json(raw)
    try:
        for s in data["subjects"]:
            name, series = s["subject"].split("·")
            course = subject(name)
            if series not in HOUSES or course not in MAIN:
                continue
            for b in s["books"]:
                if "读本" in b["name"] or "必修" not in b["name"]:
                    continue
                identity = key_high(
                    dict(subject=course, publisher=HOUSES[series], series=series, title=b["name"])
                )
                if not identity[2] or identity in result:
                    raise ci.CatalogError("改动清单册次重复或无法定位")
                if not isinstance(b["items"], list) or len(b["items"]) != b["groups"]:
                    raise ci.CatalogError("改动分组无效")
                groups = []
                seen = set()
                for g in b["items"]:
                    number = g["group"]
                    if type(number) is not int or number < 1 or number in seen:
                        raise ci.CatalogError("改动组编号异常")
                    seen.add(number)
                    if g.get("whole"):
                        continue
                    for c in g["changes"]:
                        if c["type"] not in ("修改", "新增", "删除") or any(
                            not isinstance(c[k], str) for k in ("old", "new", "context")
                        ):
                            raise ci.CatalogError("异文记录无效")
                        if any(
                            not isinstance(c[k], list)
                            or any(type(i) is not int or not 1 <= i <= 5000 for i in c[k])
                            for k in ("old_pages", "new_pages")
                        ):
                            raise ci.CatalogError("页码无效")
                        groups.append((number, c))
                if groups:
                    result[identity] = {"label": s["subject"] + " " + b["name"], "groups": groups}
    except (KeyError, AttributeError, TypeError, ValueError) as exc:
        raise ci.CatalogError("对照目录结构有变") from exc
    if not result:
        raise ci.CatalogError("缺少可核对的教材异文")
    return result


def plain(s):
    return re.sub(r"[\s\u00ad\u200b-\u200f\ufeff]+", "", unicodedata.normalize("NFKC", s)).casefold()


def positions(pages, change):
    """两端用相同上下文定位，只有一侧唯一出现才计一票。兼容页偏移，不用空串投票。"""
    context = change["context"]
    if context.count("⟦⟧") != 1:
        return None
    left, right = map(plain, context.split("⟦⟧"))
    old, new = map(plain, (change["old"], change["new"]))
    if old == new or max(len(old), len(new)) > 1800:
        return None
    for span in (10, 6, 4):
        a, b = left[-span:], right[:span]
        if min(len(a), len(b)) < 3 or len(a + b) < 8 or sum(x.isalnum() for x in a + b) < 6:
            continue
        either = []
        for bit in (old, new):
            sample = a + bit + b
            either.append([index + 1 for index, page in enumerate(pages) if sample in page])
        if sum(map(len, either)) == 1:
            side = 0 if either[0] else 1
            return ("old", "new")[side], either[side][0]
        if any(either):
            return None
    return None


def compare(pages, entry):
    pages = list(map(plain, pages))
    results = []
    totals = Counter()
    for group, c in entry["groups"]:
        vote = positions(pages, c)
        if not vote:
            continue
        side, page = vote
        results.append(
            dict(group=group, page=page, side=side, old_pages=c["old_pages"], new_pages=c["new_pages"])
        )
        totals[side] += 1
    old = sorted({x["page"] for x in results if x["side"] == "old"})
    new = sorted({x["page"] for x in results if x["side"] == "new"})
    # 区别命中一处和多处、混合或无证据。对照项目不替代书内版权页。
    state = "mixed" if new and old else "earlier" if old else "later" if new else "unknown"
    return dict(
        state=state,
        label=entry["label"],
        earlier=totals["old"],
        later=totals["new"],
        total=len(entry["groups"]),
        old_pages=old,
        new_pages=new,
        observations=results,
    )


def transition(old_path, new_path, entry):
    """对同一处改动分别在两份原件定位。只留页码与条号，正文不写入台账。"""
    return paired(old_path, new_path, entry)["locations"]


def matching_pages(left, right):
    """逐页选取分散在各段的正文，只有两个独立片段均能唯一定位才算对应。"""
    from .storage import key

    def pieces(text):
        if len(text) < 100:
            return set()
        return {
            text[i : i + 24]
            for i in range(0, len(text) - 23, max(24, len(text) // 9))
            if sum(c.isalnum() for c in text[i : i + 24]) >= 14
        }

    refs = {}
    for j, text in enumerate(right, 1):
        if len(text) < 100:
            continue
        for i in range(len(text) - 23):
            sample = text[i : i + 24]
            if sample not in refs:
                refs[sample] = j
            elif refs[sample] != j:
                refs[sample] = 0
    pages = []
    prev = 0
    for i, text in enumerate(left, 1):
        counts = Counter(refs[s] for s in pieces(text) if refs.get(s))
        possible = [j for j, n in counts.items() if n >= 2]
        if len(possible) == 1 and possible[0] > prev:
            prev = possible[0]
            pages.append([i, prev])
    return dict(pages=len(pages), before=len(left), after=len(right), digest=key(pages))


def paired(old_path, new_path, entry):
    """只保存正文位置与对应页摘要，不将书内全文或片段写入报告。"""

    def text(path):
        with fitz.open(path, filetype="pdf") as f:
            return [plain(p.get_text()) for p in f]

    left, right = text(old_path), text(new_path)
    changed = []
    for i, (group, change) in enumerate(entry["groups"], 1):
        a, b = positions(left, change), positions(right, change)
        if not a or not b or a[0] == b[0]:
            continue
        if a[0] != "old" or b[0] != "new":
            return dict(locations=[], alignment={}, reverse=True)
        changed.append(dict(group=group, change=i, before=a[1], after=b[1]))
    return dict(locations=changed, alignment=matching_pages(left, right), reverse=False)


def read(path, entry):
    with fitz.open(path, filetype="pdf") as f:
        if f.needs_pass or f.page_count < 1:
            raise ValueError("原件无法核读")
        return compare([p.get_text() for p in f], entry)


def record(v, sha, snapshot_id, details):
    """对照库需来自已封存的社区资料。相同核对结果只记一次。"""
    from .storage import dump, key, now, parse

    if not v.scalar("SELECT 1 FROM snapshot WHERE id=? AND source_id='GH-COLLATE'", (snapshot_id,)):
        raise ValueError("版本对照来源未封存")
    if not v.scalar("SELECT 1 FROM asset WHERE hash=? AND technical='passed' AND format='pdf'", (sha,)):
        raise ValueError("没有可核读的 PDF")
    observed = details["observations"]
    counts = Counter(x["side"] for x in observed)
    state = (
        "mixed"
        if counts["new"] and counts["old"]
        else "earlier"
        if counts["old"]
        else "later"
        if counts["new"]
        else "unknown"
    )
    if (
        set(counts) - {"old", "new"}
        or (counts["old"], counts["new"]) != (details["earlier"], details["later"])
        or state != details["state"]
        or len(observed) > details["total"]
    ):
        raise ValueError("对照结果不一致")
    ident = key(sha, snapshot_id, dump(details))
    if not v.scalar("SELECT 1 FROM priority_collation WHERE id=?", (ident,)):
        previous = parse(
            v.scalar(
                "SELECT detail FROM priority_collation WHERE hash=? ORDER BY checked DESC LIMIT 1",
                (sha,),
            )
        )
        if previous and (previous["state"], state) in (("later", "earlier"), ("earlier", "later")):
            v.issue(
                "conflict",
                "同一原件的正文对照出现相反结果",
                sha=sha,
                prior=previous["state"],
                observed=state,
            )
        v.add(
            "priority_collation",
            id=ident,
            hash=sha,
            snapshot_id=snapshot_id,
            checked=now(),
            state=state,
            detail=dump(details),
        )
    return ident


def latest(v):
    from .storage import parse

    results = {}
    for r in v.sql(
        """SELECT c.hash,c.detail,s.url,s.info,s.id FROM priority_collation c JOIN snapshot s ON c.snapshot_id=s.id
             ORDER BY (s.id=?),c.checked,c.id""",
        (v.meta("priority.collation") or "",),
    ):
        d = parse(r["detail"])
        d.pop("observations", None)
        info = parse(r["info"])
        results[r["hash"]] = dict(d, url=r["url"], snapshot=r["id"], commit=info.get("commit"))
    return results


def page_review(v, sha, match, proof):
    """混合信号的逐页复核。保留机器命中，不能借此证明被替换文件可以删除。"""
    from urllib.parse import quote

    from .storage import parse

    review = proof.get("page_review")
    if (
        not isinstance(review, dict)
        or match.get("state") != "mixed"
        or not match.get("earlier")
        or match.get("later", 0) < 2
        or len(set(match.get("new_pages", []))) < 2
        or review.get("snapshot") != match.get("snapshot")
        or review.get("book_hash") != sha
        or match["snapshot"] != v.meta("priority.collation")
        or not re.fullmatch(r"[a-f0-9]{64}", review.get("reference_hash") or "")
        or not re.fullmatch(r"[a-f0-9]{40}", match.get("commit") or "")
    ):
        return []
    press = match["label"].split(" ")[0]
    ref = (
        "https://github.com/hellowinter2025/textbook-revision-2024-2026/blob/"
        + match["commit"]
        + "/pdf/"
        + quote("修改页对照_" + press + ".pdf")
    )
    rows = review.get("checks")
    if (
        not isinstance(rows, list)
        or len(rows) != match["earlier"]
        or review.get("reference") != ref
        or not proof.get("identity")
        or not proof.get("complete")
        or proof.get("conflict")
    ):
        return []
    observed = parse(
        v.scalar(
            """SELECT detail FROM priority_collation WHERE hash=? AND snapshot_id=?
                         ORDER BY checked DESC,id DESC LIMIT 1""",
            (sha, match["snapshot"]),
        )
    )
    if observed.get("label") != match["label"] or observed.get("state") != "mixed":
        return []
    expected = Counter((r["group"], r["page"]) for r in observed["observations"] if r["side"] == "old")
    for r in rows:
        if (
            not isinstance(r, dict)
            or not r.get("basis")
            or any(
                type(r.get(k)) is not int or r[k] < 1
                for k in ("group", "page", "actual", "reference_page")
            )
            or r["actual"] > proof.get("pages", 0)
            or r["reference_page"] > review.get("reference_pages", 0)
        ):
            return []
    if not expected or expected != Counter((r["group"], r["page"]) for r in rows):
        return []
    return rows


def full_review(v, sha, match, proof, entry, term):
    """全部文字锚点失配时逐项查阅实物。目录变更或不完整的复查均不沿用。"""
    from . import impressions
    from .storage import parse

    review = proof.get("visible_review")
    stamp = impressions.stamp(proof)
    if (
        not isinstance(review, dict)
        or not entry
        or not stamp
        or str(stamp[0] // 100) != term[:4]
        or match.get("state") != "unknown"
        or match.get("pending")
        or match.get("earlier") != 0
        or match.get("later") != 0
        or match.get("label") != entry["label"]
        or len(entry["groups"]) != match.get("total")
        or review.get("book_hash") != sha
        or not match.get("snapshot")
        or review.get("snapshot") != match["snapshot"]
        or match["snapshot"] != v.meta("priority.collation")
        or review.get("reference") != match.get("commit")
        or not re.fullmatch("[a-f0-9]{40}", match.get("commit") or "")
        or any(proof.get(k) is not True for k in ("ordered", "identity", "complete", "cover", "closing"))
        or proof.get("missing")
        or proof.get("conflict")
        or not proof.get("comparison")
    ):
        return []
    observed = parse(
        v.scalar(
            """SELECT detail FROM priority_collation WHERE hash=? AND snapshot_id=?
                         ORDER BY checked DESC,id DESC LIMIT 1""",
            (sha, match["snapshot"]),
        )
    )
    if (
        not observed
        or observed.get("observations")
        or any(observed.get(k) != match[k] for k in ("state", "label", "earlier", "later", "total"))
    ):
        return []
    rows = review.get("rows")
    if not isinstance(rows, list) or len(rows) != len(entry["groups"]):
        return []
    for i, ((group, change), r) in enumerate(zip(entry["groups"], rows, strict=True), 1):
        if (
            not isinstance(r, dict)
            or r.get("side") not in ("later", "same")
            or not isinstance(r.get("basis"), str)
            or not r["basis"].strip()
            or any(type(r.get(k)) is not int for k in ("group", "change", "page"))
            or r["group"] != group
            or r["change"] != i
            or not 1 <= r["page"] <= proof["pages"]
            or r["page"] not in change["new_pages"]
            or not r.get("compared")
            or not isinstance(r["compared"], list)
            or any(
                not isinstance(val, str) or not re.fullmatch("[a-f0-9]{64}", val) or val == sha
                for val in r["compared"]
            )
        ):
            return []
    return rows if any(r["side"] == "later" for r in rows) else []


def catalog(v):
    """对照文件按登记的完整提交、固定路径和 SHA-256 重读。"""
    from .storage import ConfigurationError, digest, parse

    sid = v.meta("priority.collation")
    if not sid:
        return {}
    row = v.one("SELECT * FROM snapshot WHERE id=? AND source_id='GH-COLLATE'", (sid,))
    if not row:
        raise ConfigurationError("未找到已封存的异文目录")
    commit = ci.revision(parse(row["info"]).get("commit"))
    address = (
        "https://raw.githubusercontent.com/hellowinter2025/textbook-revision-2024-2026/"
        + commit
        + "/json/all.json"
    )
    if (
        row["url"] != address
        or row["final_url"] != address
        or not re.fullmatch("[a-f0-9]{64}", row["hash"] or "")
        or row["path"] != "snapshots/community/" + row["hash"] + ".data"
    ):
        raise ConfigurationError("异文目录来源异常")
    path = v.file(row["path"])
    if not path.is_file() or path.stat().st_size > 24 * 1024**2 or digest(path) != row["hash"]:
        raise ConfigurationError("异文目录文件缺失或摘要改变")
    return comparison_catalog(path.read_bytes())


def sync(v, selected, *, hook=None):
    """给新入库和目录更新后的高中教材补查，失败不计入已对照。"""
    from .archive import object_path
    from .priority import experimental
    from .storage import digest, parse

    entries = catalog(v)
    stats = dict(checked=0, reused=0, failed={})
    if not entries:
        return stats
    sid = v.meta("priority.collation")
    done = {r[0] for r in v.sql("SELECT hash FROM priority_collation WHERE snapshot_id=?", (sid,))}
    for item in selected:
        if item["stage"] != "高中" or not item["applicable"] or item["technical"] != "passed":
            continue
        entry = entries.get(key_high(item))
        if not entry:
            continue
        sha = item["sha"]
        if sha in done:
            stats["reused"] += 1
            continue
        if hook:
            hook()
        ev = parse(v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)))
        if experimental(item["title"], ev.get("sample", {})):
            continue
        path = v.file(item["path"])
        try:
            if item["path"] != object_path(sha, "pdf") or digest(path) != sha:
                raise ValueError("异文核对时原件摘要异常")
            result = read(path, entry)
            record(v, sha, sid, result)
            v.db.commit()
            stats["checked"] += 1
            done.add(sha)
        except (ValueError, OSError, RuntimeError) as exc:
            stats["failed"][sha] = str(exc)[:180]
    return stats


def pictured_pages(old_path, new_path):
    """扫描件和文字版以整页图像的灰度结构比对，空白和映射不唯一的页面不计。"""
    from .storage import key

    def sketches(path):
        with fitz.open(path, filetype="pdf") as doc:
            for pos, page in enumerate(doc, 1):
                if pos <= 4 or pos >= len(doc) - 1:
                    yield None
                    continue
                r = page.rect
                m = fitz.Matrix(32 / r.width, 40 / r.height)
                pix = page.get_pixmap(matrix=m, colorspace=fitz.csGRAY, alpha=False)
                # 只取装订线以内，不使用水印、页脚和出版社标记作为匹配依据。
                data = pix.samples
                s = [min(95, 255 - data[j * pix.stride + i]) for j in range(3, 37) for i in range(3, 29)]
                mean = sum(s) / len(s)
                diffs = [x - mean for x in s]
                length = sum(x * x for x in diffs) ** 0.5
                if mean < 3 or length < 110:
                    yield None
                    continue
                yield tuple(x / length for x in diffs)

    left, right = list(sketches(old_path)), list(sketches(new_path))
    prev = 0
    matches = []
    for i, x in enumerate(left, 1):
        if not x:
            continue
        ranked = sorted(
            ((sum(a * b for a, b in zip(x, y, strict=True)), j) for j, y in enumerate(right, 1) if y),
            reverse=True,
        )
        if (
            len(ranked) > 1
            and ranked[0][0] >= 0.80
            and ranked[0][0] - ranked[1][0] >= 0.10
            and ranked[0][1] > prev
        ):
            prev = ranked[0][1]
            matches.append([i, prev])
    return dict(
        pages=len(matches),
        before=len(left),
        after=len(right),
        digest=key(matches),
        method="grayscale-32x40",
    )
