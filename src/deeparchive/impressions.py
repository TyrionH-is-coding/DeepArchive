"""按书内版次、印次选择整本。使用年份和 PDF 修改时间不参与比较。"""

import re

from .verify import isbn_valid, norm

DATE = r"(20[0-9]{2})年(0?[1-9]|1[0-2])月"
LINE = re.compile(
    DATE + r"第([1-9][0-9]?)版[,、]?" + DATE + r"(?:[\u4e00-\u9fff]{1,6})?第([1-9][0-9]{0,2})次(?:印刷)?"
)


def stamp(proof):
    """只接受书内明确列出的两个年月，拒绝以版次日期代替印刷日期。"""
    if proof.get("print_confirmed") is not True:
        return None
    m = LINE.fullmatch(norm(proof.get("printing")))
    if not m:
        return None
    y, m1, edition, y2, m2, number = map(int, m.groups())
    released = y * 100 + m1
    printed = y2 * 100 + m2
    if released > printed:
        return None
    return printed, released, edition, number


def author(value):
    return re.sub(r"[,、·•]", "", norm(value))


def supersedes(a, b, old_hash=""):
    """只在同一书目内判断前后印本。实体删除另需核对适用范围、公告及原件。"""
    old, new = a.get("proof", {}), b.get("proof", {})
    base = a.get("base")
    if (
        not base
        or base != b.get("base")
        or not a.get("card")
        or a["card"] != b.get("card")
        or a.get("origin") != b.get("origin")
        or a.get("alert")
        or b.get("alert")
        or b.get("reasons")
        or not new.get("ordered")
        or len(base) not in (4, 7)
        or not a.get("publisher")
        or a["publisher"] != b.get("publisher")
    ):
        return False
    edition = "2017" if len(base) == 4 else "2022"
    if any(
        p.get("edition") != edition
        or p.get("publisher") != a["publisher"]
        or not all(p.get(k) is True for k in ("identity", "cover", "closing", "complete"))
        or p.get("conflict")
        or p.get("missing")
        for p in (old, new)
    ):
        return False
    if (
        not author(old.get("author"))
        or author(old["author"]) != author(new.get("author"))
        or not isbn_valid(new.get("isbn"))
    ):
        return False
    draft = bool(
        old_hash
        and new.get("draft_predecessor") == old_hash
        and not old.get("isbn")
        and not a.get("isbn")
        and old.get("blank_imprint") is True
        and old.get("comparison")
        and new.get("comparison")
        and new.get("draft_basis")
    )
    if not draft and old.get("isbn") != new["isbn"]:
        return False
    left, right = stamp(old), stamp(new)
    if not left or not right:
        return False
    # 重排本沿用 ISBN 且版次起算日期变化时，要求出版年月也不得回退。
    return (
        left[0] < right[0]
        and left[1] <= right[1]
        and left[2] <= right[2]
        and (left[1:3] != right[1:3] or left[3] < right[3])
    )


def region(a, b, old_hash=""):
    """核对明示的适用范围，出版社所在地或装印地均不能作为地区证据。"""
    p, q = a.get("proof", {}), b.get("proof", {})
    if not supersedes(a, b, old_hash):
        return ""
    if not p.get("scope_basis") or not q.get("scope_basis"):
        return ""
    label = p.get("print_region", "")
    return label if label and label == q.get("print_region") else ""


def revised_text(old, new):
    """两份原件的逐处改文证据，兼容此前的统编逐册记录。"""
    if old["detail"].get("proof", {}).get("revision_check"):
        return witnessed_change(old, new)
    a, b = old["detail"], new["detail"]
    base = a.get("base")
    if (
        not base
        or len(base) != 4
        or base != b.get("base")
        or base[0] not in ("语文", "思想政治", "历史")
        or not a.get("card")
        or a["card"] != b.get("card")
        or new["tier"] != "P0"
        or b.get("reasons")
        or a.get("alert")
        or b.get("alert")
        or a.get("publisher") != b.get("publisher")
        or a.get("regions") != b.get("regions")
        or not any(
            x["layer"] == "local_selection" and not x.get("difference") for x in b.get("regions", [])
        )
    ):
        return False
    x, y = a.get("proof", {}), b.get("proof", {})
    if (
        not old.get("hash")
        or y.get("text_predecessor") != old["hash"]
        or old["hash"] == new["hash"]
        or not isbn_valid(x.get("isbn"))
        or x.get("isbn") != y.get("isbn")
        or not author(y.get("author"))
        or author(x.get("author")) != author(y.get("author"))
        or not y.get("text_basis")
        or any(
            p.get("edition") != "2017"
            or p.get("conflict")
            or p.get("missing")
            or not all(p.get(k) is True for k in ("identity", "complete", "cover", "closing", "unified"))
            for p in (x, y)
        )
    ):
        return False
    early, late = a.get("collation") or {}, b.get("collation") or {}
    return bool(
        early.get("snapshot")
        and early["snapshot"] == late.get("snapshot")
        and early.get("label") == late.get("label")
        and early.get("earlier")
        and late.get("state") == "later"
        and late.get("later")
        and late.get("earlier") == 0
    )


def witnessed_change(old, new):
    """将单一旧件逐项绑定至选定新版。共用一册新书的多个原件各自保留对照证据。"""
    a, b = old["detail"], new["detail"]
    x, y = a.get("proof", {}), b.get("proof", {})
    check = x.get("revision_check")
    if not isinstance(check, dict):
        return False
    before, after = a.get("collation") or {}, b.get("collation") or {}
    rows = check.get("locations")
    align = check.get("alignment")
    base = a.get("base")
    if (
        not isinstance(rows, list)
        or not rows
        or not isinstance(align, dict)
        or not check.get("basis")
        or not old.get("hash")
        or old["hash"] != check.get("before")
        or new["hash"] != check.get("after")
        or new["hash"] == old["hash"]
        or not base
        or len(base) != 4
        or base != b.get("base")
        or not base[2]
        or not a.get("card")
        or a["card"] != b.get("card")
        or a.get("alert")
        or b.get("alert")
        or new["tier"] != "P0"
        or b.get("reasons")
        or a.get("publisher") != b.get("publisher")
        or not before.get("snapshot")
        or before["snapshot"] != after.get("snapshot")
        or check.get("snapshot") != before["snapshot"]
        or before.get("label") != after.get("label")
        or not before.get("earlier")
        or not after.get("later")
        or not y.get("ordered")
        or not check.get("reference")
        or check["reference"] != after.get("commit")
        or not y.get("comparison")
        or a.get("regions") != b.get("regions")
        or any(
            not isinstance(z, dict)
            or any(
                type(z.get(k)) is not int or z[k] <= 0 for k in ("before", "after", "group", "change")
            )
            for z in rows
        )
    ):
        return False
    if after.get("earlier") and not (
        after.get("state") == "mixed" and len(b.get("checked_differences", [])) == after["earlier"]
    ):
        return False
    if len({z["before"] for z in rows}) < 2 and not check.get("single_page_basis"):
        return False
    if (
        any(
            p.get("edition") != "2017"
            or p.get("publisher") != a["publisher"]
            or p.get("conflict")
            or p.get("missing")
            or not all(p.get(k) is True for k in ("cover", "closing", "complete", "identity"))
            for p in (x, y)
        )
        or not author(y.get("author"))
        or author(x.get("author")) != author(y["author"])
        or not isbn_valid(y.get("isbn"))
        or x.get("isbn")
        and x["isbn"] != y["isbn"]
    ):
        return False
    if base[0] in ("语文", "历史", "思想政治") and not (x.get("unified") and y.get("unified")):
        return False
    # 无可读书号时不补号，要求同主编、单一书系、更多独立页面的有序内容对应。
    if (
        set(a.get("isbn", []) + b.get("isbn", [])) != {y["isbn"]}
        or align.get("before") != x["pages"]
        or align.get("after") != y["pages"]
        or not re.fullmatch("[a-f0-9]{64}", align.get("digest", ""))
        or type(align.get("pages")) is not int
        or align["pages"] < 20
        or align["pages"] < max(x["pages"], y["pages"]) * (0.5 if x.get("isbn") else 0.7)
    ):
        return False
    references = b.get("national", [])
    areas = {
        r["id"]
        for r in b.get("regions", [])
        if r["layer"] == "local_selection" and not r.get("difference")
    }
    if (
        not references
        or a.get("national") != references
        or {author(r["author"]) for r in references} != {author(y["author"])}
        or check.get("catalog_ids") != sorted(r["id"] for r in references)
    ):
        return False
    if areas:
        return check.get("region_ids") == sorted(areas)
    # 无当地选用表时只允许多份正式全国课程目录共同确定的相同普通书系，不声明地区选用。
    return (
        check.get("region_ids") == []
        and check.get("national_series") is True
        and len({r["hash"] for r in references if r["layer"] == "high_catalog"}) >= 2
    )


def verified_pair(old, new):
    """有明确对应记录的同书号再印本。印刷地不作选用地，异地版本不能互代。"""
    a, b = old["detail"], new["detail"]
    x, y = a.get("proof", {}), b.get("proof", {})
    check = x.get("print_pair")
    prior = old.get("hash")
    refs = b.get("national") or []
    if (
        not prior
        or not new.get("hash")
        or prior == new["hash"]
        or new.get("tier") != "P0"
        or not isinstance(check, dict)
        or check.get("before") != prior
        or check.get("after") != new["hash"]
        or not isinstance(y.get("print_predecessors"), list)
        or prior not in y["print_predecessors"]
        or not region(a, b, prior)
        or not x.get("comparison")
        or not y.get("comparison")
        or not x.get("ordered")
        or not check.get("basis")
        or len(b["base"]) != 4
        or not b["base"][2]
        or not x.get("isbn")
        or x["isbn"] != y["isbn"]
        or set(a.get("isbn", [])) != {x["isbn"]}
        or set(b.get("isbn", [])) != {y["isbn"]}
        or any(p.get("pages") != d.get("pages") for p, d in ((x, a), (y, b)))
        or a.get("regions") != b.get("regions")
        or a.get("national") != refs
        or len({r["hash"] for r in refs if r["layer"] == "high_catalog"}) < 2
        or {author(r["author"]) for r in refs} != {author(y["author"])}
        or sorted(r["id"] for r in refs) != check.get("catalog_ids")
    ):
        return False
    align = check.get("alignment")
    if (
        not isinstance(align, dict)
        or align.get("before") != x["pages"]
        or align.get("after") != y["pages"]
        or align.get("method") not in (None, "grayscale-32x40")
        or not re.fullmatch("[a-f0-9]{64}", align.get("digest", ""))
        or type(align.get("pages")) is not int
        or not max(20, max(x["pages"], y["pages"]) * 0.70)
        <= align["pages"]
        <= min(x["pages"], y["pages"])
    ):
        return False
    return True
