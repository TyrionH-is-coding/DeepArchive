"""核价、公报和分学科选用证据。任何入口都不在此写入应收项。"""

import csv
import re
from bisect import bisect_right
from collections import defaultdict

import pymupdf as fitz
from PIL import Image

from .catalog import metadata, pubname
from .scan import grid
from .storage import RES, ConfigurationError, dump, key, now, parse
from .tables import Row, clean_cell, header_field, read_rows
from .verify import isbn_valid, norm


def priced_field(value):
    h = norm(value).strip("|")
    if h in ("序号", "编号", "顺序号", "序"):
        return "serial"
    if re.fullmatch(
        r"(?:最高|核定|教材|建议|含税|核准|每册|申报|申请|审核|拟定|拟报)*(?:零售(?:指导)?价格?|书价|定价|价格|单价|售价|申报价|自算价|自定价|核价|中标价|备查价|公示价)(?:审核结果)?(?:\([^()]*\))?",
        h,
    ):
        return "price"
    if h in ("册次", "册别", "册数或册次", "分册", "册"):
        return "volume"
    if h in ("使用年级", "适用年级及学期"):
        return "grade"
    if h in ("书名(全称)", "图书名称", "书籍名称", "图书品名", "教材书目", "教材教辅名称"):
        return "title_raw"
    if h in ("报送单位", "出版单位名称", "出版单位(简称)"):
        return "publisher"
    return header_field(h)


def grid_text(path):
    """使用页面实际印刷网格拆分错序的文本层，不把推断出的序号当作原文。"""
    section = ""
    prior = None
    with fitz.open(path) as doc:
        for page in doc:
            words = page.get_text("words")
            text = norm(page.get_text())
            if m := re.search(r"附件\s*([0-9一二三四五六七八九十]+)", page.get_text()[:90]):
                section = "附件" + m[1]
                prior = None
            if not re.search("序号|书名|零售价格", text[:150]):
                continue
            scale = min(2, 2300 / max(page.rect.width, page.rect.height))
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False)
            im = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            x, y = grid(im)
            if len(y) < 3:
                continue
            if (
                len(x) < 5
                and prior
                and len(x) == 2
                and abs(x[0] - prior[0]) < scale * 4
                and abs(x[-1] - prior[-1]) < scale * 4
            ):
                # 尾页的跨列说明可遮断中间的竖线，只在外框吻合且表头复验成功时沿用列边界。
                x = prior
            if len(x) < 5:
                continue
            prior = x
            table = defaultdict(list)
            for a, b, c, d, t, *_ in words:
                i = bisect_right(y, (b + d) * scale / 2) - 1
                j = bisect_right(x, (a + c) * scale / 2) - 1
                if 0 <= i < len(y) - 1 and 0 <= j < len(x) - 1:
                    table[i, j].append((b, a, t))
            for i in range(len(y) - 1):
                cells = []
                for j in range(len(x) - 1):
                    lines = []
                    baseline = None
                    for top, left, t in sorted(table[i, j]):
                        if baseline is None or top - baseline > 5:
                            lines.append([])
                            baseline = top
                        lines[-1].append((left, t))
                    cells.append("".join(t for line in lines for _, t in sorted(line)))
                yield Row(cells, page.number + 1, "print-grid", i + 1, section)


def price_rows(rows, *, single_publisher=None):
    layout = {}
    groups = {}
    pending = None
    last = None
    for r in rows:
        cells = [clean_cell(t) for t in r.cells]
        keys = [priced_field(c) for c in cells]
        identity = (r.sheet, len(keys), r.section)
        if "title_raw" in keys and "price" in keys:
            previous, old_labels = layout.get(identity, (None, None))
            if (
                previous
                and "publisher" not in keys
                and "publisher" in previous
                and all(not a or a == b for a, b in zip(keys, previous, strict=True))
            ):
                keys = previous
                cells = old_labels
            layout[identity] = (keys, cells)
            continue
        header, labels = layout.get(identity, (None, None))
        if not header or not any(cells):
            continue
        # 原表可能把主书、分层练、答案册的纸张和印张分行列出，同一书名及价格格贯穿多行。
        # 只有两个字段实际跨行、同页紧邻，且下行没有新的书目字段时才并入。保留各行原文。
        title_col = header.index("title_raw")
        prices_at = [i for i, k in enumerate(header) if k == "price"]
        explicit = any(
            c and k in {"serial", "title_raw", "grade", "volume", "publisher", "isbn", "code", "price"}
            for k, c in zip(header, cells, strict=True)
        )
        if (
            pending
            and last == (identity, r.page, r.number - 1)
            and not explicit
            and clean_cell(r.merged.get(title_col)) == pending["title"]
            and pending["title"]
            and pending["price"]
            and any(norm(r.merged.get(i)) == pending["price"] for i in prices_at)
        ):
            context = parse(pending["context"])
            context.setdefault("component_rows", []).append(dict(locator=r.locator, cells=cells))
            pending["context"] = dump(context)
            last = (identity, r.page, r.number)
            continue
        if len([c for c in cells if c]) == 1:
            name = norm("".join(cells))
            if re.fullmatch(
                r"[^:：]{2,45}(?:出版社|出版集团|出版公司|杂志社|印书馆|书店|书局|公司)(?:有限责任公司|有限公司)?",
                name,
            ):
                groups[identity] = (name, r.locator)
            elif "publisher" not in header:
                # 发行中心不等同于出版单位，只留分组及所在行。
                groups[identity] = ("", f"{r.locator} {name}（非明确出版单位）")
            continue
        vals = {
            k: c or clean_cell(r.merged.get(i))
            for i, (k, c) in enumerate(zip(header, cells, strict=True))
            if k
        }
        if priced_field(vals.get("title_raw")) == "title_raw":
            continue
        if not vals.get("title_raw") and not re.search(r"\d", vals.get("price", "")):
            continue
        if re.match("^(?:说明|备注|注[:：]|合计|附件|单位[:：])", "".join(cells)):
            continue
        number = norm(vals.get("serial"))
        if (
            "serial" in header
            and number
            and not re.fullmatch(r"[0-9一二三四五六七八九十]+(?:[.-]\d+)?", number)
        ):
            if not re.search(r"\d", vals.get("price", "")):
                continue
        raw = vals.get("isbn") or vals.get("code") or ""
        isbn = re.sub(r"[-\s]", "", raw) if isbn_valid(raw) else None
        prices = [(norm(labels[i]), norm(cells[i] or r.merged.get(i))) for i in prices_at]
        chosen = next((pair for pair in reversed(prices) if pair[1]), prices[0])
        value = chosen[1]
        author = norm(vals.get("publisher", ""))
        origin = "本行或实际合并格" if author else ""
        if not author and "publisher" not in header and identity in groups:
            author, origin = groups[identity]
        if single_publisher and (not author or norm(single_publisher).startswith(author)):
            author, origin = (
                single_publisher,
                "单一出版社公示" + ("，表内简称 " + author if author else ""),
            )
        flags = []
        if author and re.fullmatch(r".{1,3}公司|.{1,3}出版社有限责|.*有限责任", author):
            flags.append("出版单位跨页")
        if "serial" in header and not number.isdigit():
            flags.append("序号")
        if not re.fullmatch(r"\d+(?:\.\d+)?", value):
            flags.append("价格")
        if re.search(r"~|[=]|必修[lI]", vals.get("title_raw", "") + vals.get("volume", "")):
            flags.append("断栏或错字")
        if not author:
            flags.append("版别")
        if not vals.get("title_raw"):
            flags.append("书名")
        if len({p[1] for p in prices if p[1]}) > 1:
            flags.append("多价格列")
        if pending:
            yield pending
        last = (identity, r.page, r.number)
        pending = dict(
            sheet=r.section or r.sheet,
            page=r.page,
            locator=r.locator,
            serial=number,
            title=vals.get("title_raw"),
            volume=vals.get("volume"),
            grade=vals.get("grade"),
            publisher=pubname(author),
            price=value,
            isbn=isbn,
            cells=dump(cells),
            context=dump(
                dict(
                    price_field=chosen[0],
                    price_columns=prices,
                    publisher_basis=origin,
                    headers=labels,
                    method=r.sheet,
                )
            ),
            state="待核" + "、".join(flags) if flags else "书目线索",
        )
    if pending:
        yield pending


def extract(path, analysis=None, *, printed=False, single_publisher=None):
    analysis = analysis or {}
    pdf = path.suffix.lower() == ".pdf"
    if pdf and printed:
        items = list(price_rows(grid_text(path), single_publisher=single_publisher))
        if items:
            return items
    items = list(
        price_rows(
            read_rows(path, ocr=analysis.get("sample"), grids=analysis.get("grids")),
            single_publisher=single_publisher,
        )
    )
    if pdf and not items and not printed:
        return list(price_rows(grid_text(path), single_publisher=single_publisher))
    return items


def regions():
    with (RES / "config/jurisdictions.csv").open(encoding="utf-8-sig") as f:
        return sorted(
            (r["region"] for r in csv.DictReader(f) if r["code"] != "CN"), key=len, reverse=True
        )


def region_of(doc):
    policy = parse(doc["policy"])
    if policy.get("by_region"):
        return next((r for r in regions() if norm(doc["title"]).startswith(r)), "待核")
    if (
        (parent := policy.get("price_region"))
        and parent in regions()
        and doc["region"].startswith(parent)
    ):
        return parent
    return doc["region"]


def catalog_prices(v):
    """把公报和分组表中已经逐行入库的定价行接入核价表。限定同快照和同一定位，不生成选用记录。"""
    from .bulletins import bulletin_rows, grouped_prices
    from .storage import digest

    counts = defaultdict(int)
    docs = v.all("""SELECT DISTINCT s.id,s.source_id,s.hash,s.path,so.policy,so.region,so.term,s.title
        FROM snapshot s JOIN source so ON so.id=s.source_id JOIN catalog c ON c.snapshot_id=s.id
        WHERE json_extract(so.policy,'$.price_table')=1 AND so.adapter IN ('adoption','bulletin')
          AND c.state!='superseded' AND c.term=so.term AND c.term!='unknown'
          AND (json_extract(so.policy,'$.html_table')=1 OR json_extract(so.policy,'$.grouped_prices')=1)""")
    for doc in docs:
        sid = doc["id"]
        policy = parse(doc["policy"])
        saved = {
            r["locator"]: r
            for r in v.all(
                """SELECT r.*,c.scope FROM catalog_row r
             JOIN catalog c ON r.catalog_id=c.id WHERE c.snapshot_id=? AND c.term=? AND c.state!='superseded'
             AND r.state='parsed' AND json_extract(r.normal,'$.scope')='price_listing'""",
                (sid, doc["term"]),
            )
        }
        if not saved:
            continue
        path = v.file(doc["path"])
        if not path.is_file() or digest(path) != doc["hash"]:
            v.issue("integrity", "公报核价行缺少同摘要原件", snapshot=sid)
            counts["unavailable"] += 1
            continue
        region = region_of(doc)
        parser = grouped_prices if policy.get("grouped_prices") else bulletin_rows
        existing = {r["locator"]: r for r in v.all("SELECT * FROM tariff WHERE snapshot_id=?", (sid,))}
        for row in parser(path, policy):
            old = saved.get(row.locator)
            if not old:
                continue
            info = parse(old["normal"])
            data = row.data or {}
            if (
                row.issue
                or row.exclusion
                or dump(row.cells) != old["cells"]
                or any(
                    norm(data.get(k)) != norm(info.get(k))
                    for k in ("publisher", "price", "scope", "title_raw")
                )
            ):
                v.issue("conflict", "公报原表与旧目录行不一致", snapshot=sid, locator=row.locator)
                counts["conflict"] += 1
                continue
            if not data.get("price") or not data.get("price_field"):
                counts["no_price"] += 1
                continue
            number = norm(data.get("serial")).removesuffix(".0")
            price = norm(data["price"]).removesuffix("元")
            isbn = info.get("isbn")
            context = dict(
                method="catalog_row",
                catalog_row_id=old["id"],
                category={"atlas": "配套图册", "exercise": "教辅", "teacher": "教师用书"}.get(
                    data.get("kind"), "教科书"
                ),
                price_field=data["price_field"],
                price_columns=[[data["price_field"], price]],
                publisher_basis=data.get("group_label", "本行或实际合并格"),
                source_region=doc["region"],
                form_title=old["scope"],
                **{
                    k: data.get(k)
                    for k in (
                        "group_locator",
                        "system",
                        "stage",
                        "sheets",
                        "specification",
                        "paper",
                        "column_check",
                        "source_ref",
                    )
                },
            )
            item = dict(
                region=region,
                term=doc["term"],
                snapshot_id=sid,
                sheet=old["sheet"] or "",
                page=old["page"],
                locator=row.locator,
                serial=number,
                title=info["title_raw"],
                volume=info.get("volume"),
                grade=info.get("grade"),
                publisher=pubname(info["publisher"]),
                price=price,
                isbn=isbn if isbn_valid(isbn) else None,
                cells=old["cells"],
                context=dump(context),
                state="书目线索"
                if number.isdigit() and re.fullmatch(r"\d+(?:\.\d+)?", price)
                else "待核序号或价格",
            )
            prior = existing.get(row.locator)
            if not prior:
                ident = key(sid, row.locator)
                v.add("tariff", id=ident, **item)
                existing[row.locator] = item
                counts["new"] += 1
            elif any(prior.get(k) != val for k, val in item.items()):
                v.issue(
                    "conflict",
                    "核价记录与已有同定位行不符，保留原记录",
                    snapshot=sid,
                    locator=row.locator,
                )
                counts["conflict"] += 1
            else:
                counts["existing"] += 1
    return dict(counts)


def register_tariff(v, snap):
    doc = v.one(
        """SELECT s.path,s.hash,s.source_id,s.title,so.region,so.term,so.policy,so.agency,a.evidence
        FROM snapshot s JOIN source so ON s.source_id=so.id LEFT JOIN asset a ON s.hash=a.hash
        WHERE s.id=?""",
        (snap,),
    )
    if not doc or not parse(doc["policy"]).get("price_table"):
        raise ConfigurationError("来源未登记为核价表")
    region = region_of(doc)
    policy = parse(doc["policy"])
    saved = v.all("SELECT * FROM tariff WHERE snapshot_id=? AND active=1", (snap,))
    if any(parse(row["context"]).get("method") == "manual" for row in saved):
        return saved
    data = extract(
        v.file(doc["path"]),
        parse(doc["evidence"]),
        printed=policy.get("printed_grid"),
        single_publisher=doc["agency"] if policy.get("single_publisher") else None,
    )
    if not data:
        if saved:
            return saved
        v.issue("catalog_row", "价格文件缺少可核对的书名和价格表头", snapshot=snap)
        return []
    protected = {
        r["tariff_id"]
        for r in v.sql(
            """SELECT l.tariff_id FROM tariff_link l JOIN tariff t
                  ON l.tariff_id=t.id WHERE t.snapshot_id=? AND l.reviewed IS NOT NULL""",
            (snap,),
        )
    }
    protected.update(
        r["tariff_id"]
        for r in v.sql(
            """SELECT m.tariff_id FROM tariff_readback m JOIN tariff t ON t.id=m.tariff_id
        WHERE t.snapshot_id=?""",
            (snap,),
        )
    )
    current = set()
    for item in data:
        ident = key(snap, item["locator"])
        current.add(ident)
        before = v.one("SELECT * FROM tariff WHERE id=?", (ident,))
        if not before:
            v.add("tariff", id=ident, snapshot_id=snap, region=region, term=doc["term"], **item)
        elif ident in protected:
            if any(before[n] != item[n] for n in ("serial", "page", "title", "publisher", "price")):
                v.issue("conflict", "核价解析与已复核定位冲突", snapshot=snap, locator=item["locator"])
            else:
                v.update("tariff", ident, context=item["context"])
        elif not before["active"] or any(before[n] != item[n] for n in item):
            v.update("tariff", ident, active=1, region=region, **item)
    obsolete = {r["id"] for r in saved} - current - protected
    if obsolete:
        v.db.executemany("UPDATE tariff SET active=0 WHERE id=?", [(x,) for x in obsolete])
        v.event("tariff.reparsed", snap, superseded=len(obsolete), active=len(data))
    return data


def transcribe(v, snap, sha, rows, operator, *, nested=False):
    """按扫描原表转录。只有同一原件、实在的页次及明确的价格栏目才能登记。"""
    from contextlib import nullcontext

    from .storage import digest

    doc = v.one(
        """SELECT s.path,s.hash,so.region,so.term,so.policy,a.pages FROM snapshot s
        JOIN source so ON s.source_id=so.id JOIN asset a ON a.hash=s.hash WHERE s.id=?""",
        (snap,),
    )
    if (
        not operator
        or not rows
        or not doc
        or not parse(doc["policy"]).get("price_table")
        or sha != doc["hash"]
        or digest(v.file(doc["path"])) != sha
    ):
        raise ConfigurationError("转录需绑定核对过的价格原表及复核人")
    additions = []
    policy = parse(doc["policy"])
    regional = policy.get("regional_pages")
    known = set(regions())
    for r in rows:
        if not isinstance(r, dict) or not all(
            r.get(k) for k in ("page", "serial", "title", "publisher", "price_field", "price")
        ):
            raise ConfigurationError("转录字段不完整")
        if regional:
            if r.get("region") not in known | {"待核"} or not r.get("region_basis"):
                raise ConfigurationError("多地区原图需要逐行注明地区证据")
        elif "region" in r and r["region"] != doc["region"]:
            raise ConfigurationError("转录地区和原表来源不一致")
        if (
            type(r["page"]) is not int
            or not 1 <= r["page"] <= doc["pages"]
            or not r["serial"]
            or not r["title"]
            or not r["publisher"]
            or not r["price_field"]
            or not isinstance(r["price"], str)
            or not re.fullmatch(r"\d+(?:\.\d+)?", r["price"])
        ):
            raise ConfigurationError("缺少转录行的明确页码、序号、书名、出版单位或价格栏目")
        if (r.get("isbn") and not isbn_valid(r["isbn"])) or r.get("category") not in (
            None,
            "教科书",
            "教辅",
            "混合目录",
            "配套图册",
            "待核",
        ):
            raise ConfigurationError("转录行的书号或价格类别无效")
        locator = f"manual/p{r['page']}/r{r['serial']}"
        if locator in additions:
            raise ConfigurationError("同页同号重复")
        additions.append(locator)
    with nullcontext() if nested else v.db:
        for locator, r in zip(additions, rows, strict=True):
            ident = key(snap, locator)
            old = v.one("SELECT * FROM tariff WHERE id=?", (ident,))
            if old:
                if old["cells"] != dump(r):
                    raise ConfigurationError("已有转录与本次不一致，需复查")
                continue
            v.add(
                "tariff",
                id=ident,
                snapshot_id=snap,
                region=r["region"] if regional else doc["region"],
                term=doc["term"],
                sheet="原图转录",
                locator=locator,
                page=r["page"],
                serial=str(r["serial"]),
                title=r["title"],
                grade=r.get("grade"),
                volume=r.get("volume"),
                isbn=r.get("isbn"),
                publisher=pubname(r["publisher"]),
                price=r["price"],
                state="待核地区" if r.get("region") == "待核" else "原图复核",
                cells=dump(r),
                context=dump(
                    dict(
                        method="manual",
                        operator=operator,
                        checked=now(),
                        price_field=r["price_field"],
                        region_basis=r.get("region_basis"),
                        publisher_basis=r.get("publisher_basis"),
                        form_title=r.get("form_title"),
                        category=r.get("category"),
                        term_label=r.get("term_label"),
                        note=r.get("note"),
                    )
                ),
            )
        v.event("tariff.transcribed", snap, rows=len(rows), operator=operator)
    return len(rows)


def subject_proof(v, snap, stage="普通高中"):
    from .sources import plain, soup_of

    doc = v.one(
        """SELECT s.path,so.region,so.term,so.policy FROM snapshot s JOIN source so ON so.id=s.source_id
                WHERE s.id=?""",
        (snap,),
    )
    if not doc or not parse(doc["policy"]).get("subject_proof"):
        raise ConfigurationError("未登记的选用公告")
    text = norm(plain(soup_of(v.file(doc["path"]).read_bytes())))
    segment = re.search(r"(\d{4})年(春|秋)季学期使用版本教材[:：]([^。]{1,400})。", text)
    if not segment:
        return 0
    term = segment[1] + ("-autumn" if segment[2] == "秋" else "-spring")
    if doc["term"] != term:
        return 0
    rows = re.findall(r"([\u4e00-\u9fff]+)\(([^()]{1,18}版)\)", segment[3])
    for sub, label in rows:
        ident = key(snap, stage, sub, label)
        if not v.scalar("select 1 from usage_proof where id=?", (ident,)):
            v.add(
                "usage_proof",
                id=ident,
                region=doc["region"],
                term=term,
                stage=stage,
                subject=sub,
                publisher=pubname(label),
                layer="city_subject",
                snapshot_id=snap,
                locator="使用版本教材",
                basis=f"{doc['region']} {stage} {sub}（{label}），只证明市级学科版本",
            )
    return len(rows)


PRICE_KEYS = ("serial", "title", "grade", "volume", "publisher", "price")


def readback(v, term, item, reviewer, verified_hashes):
    """原表逐行核读，保留解析结果、实物定位和修订依据。无编号的原行不得猜填。"""
    from .storage import digest

    source = v.one(
        """SELECT t.*,s.hash,s.path,s.source_id,so.policy FROM tariff t
        JOIN snapshot s ON s.id=t.snapshot_id JOIN source so ON so.id=s.source_id
        JOIN asset a ON a.hash=s.hash WHERE t.id=? AND t.term=? AND t.active=1""",
        (item.get("tariff_id"), term),
    )
    data = item.get("details")
    if (
        not source
        or not reviewer
        or not item.get("basis")
        or not parse(source["policy"]).get("price_table")
        or item.get("hash") != source["hash"]
        or item.get("locator") != source["locator"]
        or item.get("page") != source["page"]
        or not isinstance(data, dict)
        or set(data) != set(PRICE_KEYS)
        or not all(isinstance(x, str) for x in data.values())
        or not all(data[k].strip() for k in ("title", "publisher", "price"))
        or not re.fullmatch(r"\d+(?:\.\d+)?", data["price"])
    ):
        raise ConfigurationError("原表核读需同季来源、准确页行、六个原文字段与依据")
    sha = source["hash"]
    if sha not in verified_hashes:
        if digest(v.file(source["path"])) != sha:
            raise ConfigurationError("核读原件校验不符")
        verified_hashes.add(sha)
    ident = source["id"]
    prior = v.one("SELECT * FROM tariff_readback WHERE tariff_id=?", (ident,))
    if prior:
        if parse(prior["fields"]) != data:
            v.issue(
                "conflict", "原表核读结论有分歧", sha=sha, tariff=ident, proposed=data, operator=reviewer
            )
            return False
        return True
    for r in v.sql(
        "SELECT corrected FROM tariff_link WHERE tariff_id=? AND reviewed IS NOT NULL", (ident,)
    ):
        previous = parse(r["corrected"])
        if (
            pubname(data["publisher"]) != pubname(previous["publisher"])
            or data["price"] != previous["price"]
        ):
            v.issue(
                "conflict",
                "原表核读与既有书目复核冲突",
                sha=sha,
                tariff=ident,
                proposed=data,
                operator=reviewer,
            )
            return False
    v.add(
        "tariff_readback",
        tariff_id=ident,
        object_hash=sha,
        checked=now(),
        operator=reviewer,
        basis=item["basis"],
        fields=dump(data),
        original=dump({k: source[k] for k in (*PRICE_KEYS, "state", "cells")}),
    )
    v.event("tariff.readback", ident, sha256=sha, operator=reviewer)
    return True


def applied_row(row):
    if not row.get("readback"):
        return row
    item = parse(row["readback"])
    return (
        row
        | item
        | dict(publisher=pubname(item["publisher"]), state="原图复核" if item["serial"] else "待核序号")
    )


def review_price(v, card_id, ref, checked, reason):
    """只有回看当地原表后才可把断栏的书目列为复核通过。"""
    from .readers import compatible

    item = v.one(
        "SELECT t.*,s.title document FROM tariff t JOIN snapshot s ON s.id=t.snapshot_id WHERE t.id=?",
        (ref,),
    )
    card = v.one("SELECT * FROM reader_card WHERE id=?", (card_id,))
    if (
        not item
        or not item["active"]
        or not card
        or not reason
        or item["term"] != card["term"]
        or not checked.get("checked_by")
        or not checked.get("title")
        or not checked.get("price")
    ):
        raise ConfigurationError("缺少同季价格证据、复核人或原表信息")
    if not price_scope(item)["comparable"]:
        raise ConfigurationError("教辅、配套或跨季申报表不得直接作为同季教科书依据")
    if pubname(checked.get("publisher")) != card["publisher"] or not compatible(
        parse(card["fields"]), checked, required_publisher=True
    ):
        raise ConfigurationError("版别或对应册次冲突")
    prev = v.one(
        "SELECT corrected,reviewed FROM tariff_link WHERE card_id=? AND tariff_id=?", (card_id, ref)
    )
    if prev and prev["reviewed"] and parse(prev["corrected"]) != checked:
        v.issue("conflict", "已复核的核价行与新转录冲突", card=card_id, tariff=ref, proposed=checked)
        return False
    v.sql(
        """INSERT INTO tariff_link(card_id,tariff_id,reviewed,verdict,basis,corrected)
        VALUES(?,?,?,'verified_row',?,?) ON CONFLICT(card_id,tariff_id) DO UPDATE SET
        reviewed=excluded.reviewed,verdict=excluded.verdict,basis=excluded.basis,corrected=excluded.corrected
        WHERE tariff_link.reviewed IS NULL""",
        (card_id, ref, now(), reason, dump(checked)),
    )
    return True


NOT_TEXTBOOK = re.compile(
    "课外|复习|练习|作业|课时|指导|课程标准实验|教辅|报告册|同步|复习|辅导|探究|手册|教师|指导|光盘|磁带|辅材|配套|图册|填充|词典|音频|听力|课件|字帖|习题|测试|教学|大字|学案|学用|活动册|测评|试卷|训练|评价|实验册|读本|练册|读物|参考书|题集|练笔|巩固|解读|宝典|一遍过|考点|题库|·练"
)


def price_scope(row):
    """用表名、分表和原图复核限定证据范围。申报表与政府公告各自保留。"""
    context = parse(row.get("context"))
    heading = context.get("form_title") or row.get("document") or ""
    sheet = row.get("sheet") or ""
    category = context.get("category")
    if not category:
        for source in (sheet, heading):
            teaching = bool(re.search("教材|教科书", source))
            supplement = "教辅" in source
            if teaching and supplement:
                category = "混合目录"
            elif supplement:
                category = "教辅"
            elif "教学地图" in source:
                category = "配套图册"
            elif teaching:
                category = "教科书"
            if category:
                break
    if category in (None, "混合目录") and "教科书" in norm(row.get("title")):
        category = "教科书"
    period = context.get("term_label") or ""
    body = period + heading + sheet
    both = "春季" in body and "秋季" in body
    if not period:
        period = "跨季，须另核当季使用" if both else row.get("term")
    return dict(
        price_category=category or "待核",
        form_title=heading,
        period_scope=period,
        comparable=not both and category not in ("教辅", "配套图册"),
    )


def tariff_fields(row):
    """仅使用核价行明列的册别。断栏、辅助材料和自相矛盾的年级保留原样待核。"""
    title = norm(row.get("title"))
    if (
        not price_scope(row)["comparable"]
        or not row.get("publisher")
        or not title
        or NOT_TEXTBOOK.search(title)
        or row.get("state") not in ("书目线索", "原图复核")
    ):
        return None
    detail = parse(row.get("context"))
    system = detail.get("system")
    if detail.get("method") == "catalog_row" and detail.get("group_locator"):
        short = re.fullmatch(
            r"(?:\(?([五六])[·•.]?([四三])制?\)?)?《([^《》]+)》([一二三四五六七八九])([上下全])(?:一?册)?",
            title,
        )
        if short:
            prefix = (short[1] or "") + (short[2] or "")
            if prefix and (prefix not in ("五四", "六三") or system and prefix != system):
                return None
            system = system or prefix
            title = short[3] + short[4] + "年级" + ("全一册" if short[5] == "全" else short[5] + "册")
    if "含学习卡" in title:
        return None
    info = metadata(dict(title=title, publisher=row["publisher"], isbn=row.get("isbn"), system=system))
    if not info["subject"] or info["medium"]:
        return None
    # 只有明确的课程书名或单一学科可用。仅含学科名的作文、训练等不能混入。
    if "教科书" not in title and not re.fullmatch(
        r"(?:义务教育|普通高中|小学|初中|高中)?"
        + re.escape(info["subject"])
        + r"(?:[一二三四五六七八九]年级)?(?:[上下]册|全一册|(?:选择性必修|必修)(?:第?[一二三四五六七八九1-9]册?))?",
        title,
    ):
        return None
    raw = norm(row.get("volume"))
    grade = norm(row.get("grade")).removesuffix("年级")
    if info["module"]:
        from .resolve import _module

        part = _module(info["module"])
        if not part or not part[1]:
            return None
        if raw:
            pos = re.fullmatch(r"第?([一二三四五六七八九1-9])册?", raw)
            if not pos or _module("必修" + pos[1])[1] != part[1]:
                return None
    elif m := re.fullmatch(r"([一二三四五六七八九])(?:年级)?([上下全])册?", raw):
        if (grade and grade != m[1]) or (info["grade"] and info["grade"] != m[1] + "年级"):
            return None
        val = m[2] + "册" if m[2] != "全" else "全一册"
        if info["volume"] and info["volume"] != val:
            return None
        info = metadata(
            dict(
                title=title,
                publisher=row["publisher"],
                grade=m[1] + "年级",
                volume=val,
                isbn=row.get("isbn"),
                system=system,
            )
        )
    elif not info["volume"] or not info["grade"] or (raw and raw != info["volume"]):
        return None
    elif grade and grade + "年级" != info["grade"]:
        return None
    return info


def propose(v, term):
    """无须已知编号即可交叉查找。待核配对只供发现，不改变复核或应收。"""
    from .readers import compatible

    cards = defaultdict(list)
    for c in v.sql("SELECT id,fields FROM reader_card WHERE term=?", (term,)):
        x = parse(c["fields"])
        if NOT_TEXTBOOK.search(norm(x.get("title"))):
            continue
        cards[x["publisher"], x["subject"]].append((c["id"], x))
    raw = set()
    after_review = set()
    for row in v.all(
        """SELECT t.*,s.title document,m.fields readback FROM tariff t JOIN snapshot s ON s.id=t.snapshot_id
            LEFT JOIN tariff_readback m
            ON m.tariff_id=t.id WHERE t.term=? AND t.active=1""",
        (term,),
    ):
        if not (info := tariff_fields(applied_row(row))):
            continue
        for cid, fields in cards[info["publisher"], info["subject"]]:
            if "五四" in (fields.get("system"), info.get("system")) and fields.get("system") != info.get(
                "system"
            ):
                continue
            if compatible(fields, info):
                mark = (cid, row["id"])
                if row.get("readback") and not ((old := tariff_fields(row)) and compatible(fields, old)):
                    after_review.add(mark)
                else:
                    raw.add(mark)
    reviewed = set()
    prior = set()
    for r in v.sql(
        """SELECT l.* FROM tariff_link l JOIN reader_card c ON c.id=l.card_id WHERE c.term=?""", (term,)
    ):
        (reviewed if r["reviewed"] else prior).add((r["card_id"], r["tariff_id"]))
    suggested = raw | after_review
    expired = prior - suggested
    new = suggested - reviewed - prior
    v.db.executemany(
        "DELETE FROM tariff_link WHERE card_id=? AND tariff_id=? AND reviewed IS NULL", sorted(expired)
    )
    v.db.executemany(
        """INSERT INTO tariff_link(card_id,tariff_id,verdict,basis)
        VALUES(?,?,'possible_row',?)""",
        [
            (
                c,
                r,
                "根据原表校读字段找到同社同册线索，尚未复核配对"
                if (c, r) in after_review
                else "核价原文的出版者、学科与册别相符，待看原表",
            )
            for c, r in sorted(new)
        ],
    )
    return dict(
        raw=len(raw),
        reviewed=len(reviewed),
        also_raw=len(raw & reviewed),
        after_readback=len(after_review),
        suggested=len(suggested - reviewed),
        new=len(new),
        expired=len(expired),
    )


def school_proofs(v, snap):
    """年级和选用版本不足以反推应收册次，保留原级别及表内行。"""
    from .catalog import metadata
    from .sources import plain, soup_of

    doc = v.one(
        """SELECT s.path,s.title,so.agency,so.region,so.term,so.adapter FROM snapshot s
        JOIN source so ON so.id=s.source_id WHERE s.id=? AND so.level='school'""",
        (snap,),
    )
    if not doc or doc["adapter"] != "school_subject":
        raise ConfigurationError("未登记相应学校和证据类型")
    path = v.file(doc["path"])
    year, season = doc["term"].split("-")
    tag = year + "年" + ("秋季" if season == "autumn" else "春季")
    text = norm(plain(soup_of(path.read_bytes())))
    if tag not in text and not (year in norm(doc["title"]) and tag[-2:] in doc["title"]):
        return 0
    columns = {}
    taken = 0
    for r in read_rows(path):
        values = [norm(c or r.merged.get(i)) for i, c in enumerate(r.cells)]
        if "年级" in values and ("出版社" in values or "版别" in values):
            columns[r.sheet] = values
            continue
        if r.sheet not in columns or len(columns[r.sheet]) != len(values):
            continue
        obj = dict(zip(columns[r.sheet], values, strict=True))
        name = obj.get("学科") or obj.get("书名")
        pub = obj.get("出版社") or obj.get("版别")
        grade = obj.get("年级")
        if not name or not pub or not grade:
            continue
        if any(
            x in name
            for x in ("教辅", "复习", "寒假", "暑假", "手册", "练习册", "试题", "配套练习", "考试")
        ):
            continue
        data = metadata(dict(title=name, publisher=pub))
        if not data["subject"]:
            continue
        stage = obj.get("学段") or data["stage"] or "待核"
        ident = key(snap, r.locator, grade, pub)
        if not v.scalar("SELECT 1 FROM usage_proof WHERE id=?", (ident,)):
            v.add(
                "usage_proof",
                id=ident,
                region=doc["region"],
                term=doc["term"],
                stage=stage,
                subject=data["subject"],
                publisher=pubname(pub),
                layer="school_subject",
                locator=r.locator,
                snapshot_id=snap,
                basis=f"{doc['agency']} · {grade} · {name} · {pub}，限校级原表",
            )
        taken += 1
    return taken
