"""在登记范围内补源，不将相近版本当作所求资料。"""

import csv
import re
from collections import defaultdict
from urllib.parse import quote, urlencode, urljoin

from .catalog import listed_publication
from .review import link
from .sources import EXT, allowed, ext, offer, policy_for, soup_of
from .storage import ConfigurationError, key, now, parse
from .verify import isbn_valid, norm

NEAR_BASIS = "出版者、年级或模块、学科、册次一致。地方目录未列 ISBN 或版次，暂不认定选用版次。"
MODULE = re.compile(r"(选择性必修|必修|选修)第?(\d+(?:-\d+)?|[一二三四五六七八九十]+|[上中下全]一?)?册?")


def _module(value):
    found = MODULE.search(norm(value))
    if not found:
        return None
    unit = found[2] or ""
    if len(unit) == 1 and unit in "一二三四五六七八九十":
        unit = str("一二三四五六七八九十".index(unit) + 1)
    return found[1], unit.replace("全一", "全")


def edition_mismatch(t, r):
    """同号必修、选择性必修和旧选修不能靠子串生成配对。"""
    actual = _module(r["title"])
    expected = _module(t["volume"]) or _module(t["module"]) or _module(t["title"])
    if (
        actual
        and expected
        and (actual[0] != expected[0] or (actual[1] and expected[1] and actual[1] != expected[1]))
    ):
        return "课程类别或模块编号不符"
    group = parse(r.get("detail")).get("group") or ""
    experimental = "课程标准实验" in norm(t["title"])
    if "课程标准实验" in norm(r["title"]) and not experimental:
        return "实验本与所查课程体系未对齐"
    if "旧版" in group and not experimental and "旧版" not in norm(t["title"]):
        return "出版社列为旧版，未见目标采用该旧版的独立依据"
    if "新版" in group and experimental:
        return "出版社新版与旧课标实验本不符"
    return None


def reconcile_near(v):
    """只复查旧规则生成的非人工弱关联。保留被排除的连接和审计证据。"""
    for row in v.all(
        """SELECT l.id,l.target_id,l.candidate_id,l.hash,c.title offered,c.detail,
                      e.title,e.volume,e.module FROM asset_link l
                      JOIN candidate c ON c.id=l.candidate_id JOIN target t ON t.id=l.target_id
                      JOIN edition e ON e.id=t.edition_id
                      WHERE l.manual=0 AND l.match='candidate' AND l.basis=?""",
        (NEAR_BASIS,),
    ):
        reason = edition_mismatch(row, {"title": row["offered"], "detail": row["detail"]})
        if not reason:
            continue
        why = f"{reason}。目录《{row['title']}》与候选《{row['offered']}》暂不配对。"
        v.update("asset_link", row["id"], match="rejected", basis=why, changed=now())
        v.sql(
            """UPDATE review SET state='superseded',updated=? WHERE state='open' AND category='identity'
                 AND target_id=? AND candidate_id=? AND hash=? AND reason=?""",
            (
                now(),
                row["target_id"],
                row["candidate_id"],
                row["hash"],
                "地方选用的版次尚需独立编号或版权依据",
            ),
        )
        v.event(
            "match.changed",
            row["target_id"],
            link=row["id"],
            sha256=row["hash"],
            before="candidate",
            after="rejected",
            previous=NEAR_BASIS,
            basis=why,
        )
        v.sql(
            """UPDATE job SET state='queued',next_check=NULL WHERE kind='resolve'
                 AND ref=? AND state IN ('blocked','failed')""",
            (row["target_id"],),
        )


def _get_search(p, base, path):
    if p.get("search_url") and "{query}" in p["search_url"]:
        return p["search_url"]
    if not path or not path.exists():
        return
    for form in soup_of(path.read_bytes()).find_all("form"):
        if form.get("method", "get").lower() != "get":
            continue
        endpoint = form.get("action", "")
        if not endpoint or endpoint.startswith(("#", "javascript:")):
            continue
        url = urljoin(base, endpoint)
        if not allowed(url, p):
            continue
        data = {}
        for element in form.select("input[name]"):
            k = element["name"]
            if k.lower() in (
                "qt",
                "q",
                "query",
                "keyword",
                "keywords",
                "searchword",
                "searchtext",
            ) and element.get("type", "text") in ("text", "search"):
                data[k] = "{query}"
            elif (
                element.get("type") == "hidden"
                and k.lower()
                in (
                    "sitecode",
                    "channelid",
                    "searchscope",
                    "sitename",
                    "siteid",
                    "pageno",
                    "tab",
                    "page",
                    "pagesize",
                    "ordertype",
                    "stringencoding",
                )
                and element.get("value")
            ):
                data[k] = element["value"]
        if "{query}" in data.values():
            return url + ("&" if "?" in url else "?") + urlencode(data, safe="{}")


def plan_search(v, term):
    for s in v.all(
        """SELECT * FROM source WHERE adapter IN ('portal','publisher','notice','pep') AND access!='viewer_only'"""
    ):
        p = parse(s["policy"])
        path = v.scalar(
            "SELECT path FROM snapshot WHERE source_id=? AND url=? ORDER BY accessed DESC LIMIT 1",
            (s["id"], s["url"]),
        )
        template = _get_search(p, s["url"], v.file(path) if path else None)
        if not template:
            continue
        if s["level"] == "publisher":
            queries = ["电子教材", "教师教学用书"]
        else:
            queries = [term[:4] + "年中小学教学用书目录", term[:4] + "年教科书选用公示"]
            if s["level"] == "national":
                queries += [
                    term[:4] + "年义务教育国家课程教学用书目录",
                    term[:4] + "年普通高中国家课程教学用书目录",
                    "课程标准 2025年修订",
                ]
        for query in queries:
            url = template.replace("{query}", quote(query, safe=""))
            if allowed(url, p):
                v.enqueue(
                    "page",
                    term,
                    key(url),
                    {"url": url, "query": query, "depth": 0, "search": True},
                    source=s["id"],
                    priority=4,
                )


def admit_url(v, term, url, title, *, sid=None, parent=None):
    for s in v.sql(
        "SELECT * FROM source WHERE access!='local_import' AND (? IS NULL OR id=?)", (sid, sid)
    ):
        policy = parse(s["policy"])
        if not allowed(url, policy):
            continue
        if ext(url) in EXT:
            return offer(v, policy, url, title, term, parent=parent)
        return v.enqueue(
            "page",
            term,
            key(url),
            {"url": url, "label": title, "depth": 0},
            source=s["id"],
            priority=3,
            parent=parent,
        )
    raise ConfigurationError("线索超出登记范围，请先 sources add 登记公开入口")


def local_results(v, term):
    f = v.file("inbox/search-results.csv")
    if not f.exists():
        return
    with f.open(encoding="utf-8-sig", newline="") as stream:
        for i, r in enumerate(csv.DictReader(stream), 2):
            if r.get("term") and r["term"] != term:
                continue
            try:
                admit_url(v, term, r["url"], r["title"], sid=r.get("source_id") or None)
            except (ConfigurationError, KeyError, ValueError) as exc:
                v.issue("source", "本地检索线索未纳入", line=i, why=str(exc))


def product_pages(v):
    for c in v.all("""SELECT c.* FROM candidate c JOIN source s ON c.source_id=s.id
       WHERE s.level='publisher' AND c.role='entry' AND c.kind IN ('student','teacher')"""):
        p = policy_for(v, c["source_id"])
        detail = parse(c["detail"])
        isbn = detail.get("isbn")
        if p.get("adapter") == "pep":
            name = detail.get("book_title") or c["title"]
            if not re.search("教科书|教材|教师教学用书|年级|必修", name) or re.search(
                "丛书|钢笔字|习字|练习|配合|教辅|音频|音像|学法|考点|指导丛书", name
            ):
                continue
        if not isbn_valid(isbn):
            continue
        tid = listed_publication(
            v,
            c,
            {"title_raw": c["title"], "publisher": p["agency"], "isbn": isbn},
            term="unknown",
            basis="出版社产品页，仅说明出版信息",
        )
        link(v, c["id"], None, tid, basis="出版社产品信息，未取得原件", role="entry")


class Resolver:
    """按版本查两轮来源索引，保留所查范围和实际命中。"""

    def __init__(self, v):
        self.v = v
        self.scopes = defaultdict(set)
        self.entries = []
        self.by_isbn = defaultdict(list)
        self.by_subject = defaultdict(list)
        for s in v.all("SELECT id,agency,level,checked FROM source"):
            if s["checked"] or s["level"] == "local":
                self.scopes[s["level"]].add(s["id"])
        for r in v.all("""SELECT c.*,s.level,s.agency,a.hash,ac.original,ac.part,ac.total,ac.version,
                       json_extract(a.evidence,'$.isbn') observed
                      FROM candidate c JOIN source s ON s.id=c.source_id LEFT JOIN acquisition ac ON ac.candidate_id=c.id
                      LEFT JOIN asset a ON ac.hash=a.hash WHERE c.role NOT IN ('catalog','excluded','reader','price_catalog')
                      AND c.kind NOT IN ('portal','notice','catalog','exam')"""):
            self._add(r)
        for s in v.sql(
            """SELECT sn.id,sn.info,sn.source_id,so.level,so.agency FROM snapshot sn JOIN source so ON so.id=sn.source_id WHERE sn.path LIKE 'snapshots/%.html'"""
        ):
            info = parse(s["info"])
            for title, url in info.get("nav", []) + info.get("external", []):
                self._add(
                    dict(
                        title=title,
                        page=url,
                        source_id=s["source_id"],
                        agency=s["agency"],
                        level=s["level"],
                        snapshot=s["id"],
                        detail=None,
                    )
                )

    def _add(self, r):
        from .catalog import SUBJECTS

        r["norm"] = norm(r["title"])
        self.entries.append(r)
        keys = set(parse(r.get("observed"), []))
        number = parse(r.get("detail")).get("isbn")
        if number:
            keys.add(number)
        for isbn in keys:
            self.by_isbn[isbn].append(r)
        for subject in SUBJECTS:
            if subject in r["norm"]:
                self.by_subject[subject].append(r)

    def resolve(self, j):
        v = self.v
        tid = j["ref"]
        t = v.one(
            "SELECT t.kind,t.scope,e.* FROM target t JOIN edition e ON t.edition_id=e.id WHERE t.id=?",
            (tid,),
        )
        if not t:
            return "blocked", "目标已失效", {}
        if j["kind"] == "companion":
            t["kind"] = "teacher"
            t["isbn"] = None
        exact = self.by_isbn.get(t["isbn"], [])
        subject = norm(t.get("subject"))
        title = norm(t["title"]).strip("*")
        near = []
        for r in self.by_subject.get(subject, []) if subject else self.entries:
            name = r["norm"]
            if not name:
                continue
            if r.get("kind") not in (t["kind"], None, "other"):
                continue
            if t["kind"] == "teacher" and not re.search(r"教参|教师|教学参考", name):
                continue
            if title not in name and (not subject or subject not in name):
                continue
            if t["grade"] and norm(t["grade"]) not in name:
                continue
            if t["volume"] and norm(t["volume"]) not in name:
                module = _module(t["volume"])
                if (
                    not module
                    or not module[1]
                    or _module(name) != module
                    or not MODULE.fullmatch(norm(t["volume"]))
                ):
                    continue
            if not (t["grade"] or t["volume"] or title in name):
                continue
            near.append(r)
        used = set()
        hits = []
        for r in [*exact, *near]:
            marker = r.get("id") or r.get("page")
            if marker in used:
                continue
            used.add(marker)
            same = r in exact
            if (
                r.get("level") == "publisher"
                and t["publisher"]
                and norm(r["agency"]) != norm(t["publisher"])
                and not same
            ):
                continue
            conflict = edition_mismatch(t, r)
            hits.append(
                {
                    "source": r["source_id"],
                    "title": r["title"],
                    "candidate": r.get("id"),
                    "snapshot": r.get("snapshot"),
                    "by": "isbn" if same else conflict or "题名或册次近似，版别待核",
                }
            )
            possible = bool(
                not conflict
                and not t["isbn"]
                and t["kind"] == r.get("kind") == "student"
                and r.get("level") == "publisher"
                and t["publisher"]
                and norm(r["agency"]) == norm(t["publisher"])
                and subject
                and subject in r["norm"]
                and (t["grade"] or t["stage"] == "普通高中" and "高中" in r["norm"])
                and t["volume"]
                and not t["edition"]
                and t["variant"] == "普通"
                and not t["series"]
                and not re.search("大字版|盲文版|低视力版|特殊教育", r["norm"])
                and not t["system"]
                and r.get("role") == "full"
                and r.get("hash")
            )
            if (
                (same or possible)
                and r.get("id")
                and j["kind"] != "companion"
                and r.get("kind") in ("other", t["kind"])
                and r.get("role") in ("full", "part", "entry")
            ):
                link(
                    v,
                    r["id"],
                    r.get("hash"),
                    tid,
                    basis="ISBN 线索，等待书内独立证据" if same else NEAR_BASIS,
                    part=r.get("part") or 1,
                    total=r.get("total") or 1,
                    role=r["role"],
                    version=r.get("version"),
                )
                if possible:
                    v.issue(
                        "identity",
                        "地方选用的版次尚需独立编号或版权依据",
                        target=tid,
                        candidate=r["id"],
                        sha=r["hash"],
                        expected=t["title"],
                        observed=r["title"],
                        source=r["source_id"],
                        pages=[1, 3],
                        suggestion="核对该地区征订号所对应的 ISBN",
                    )
        proofs = []
        for i, levels in enumerate(
            [("national", "province", "city", "school"), ("publisher", "platform", "local")], 1
        ):
            checked = sorted({s for level in levels for s in self.scopes[level]})
            proofs.append(
                {
                    "round": i,
                    "levels": levels,
                    "sources": checked,
                    "hits": [x for x in hits if x["source"] in checked],
                }
            )
        result = {
            "rounds": proofs,
            "index_size": len(self.entries),
            "hit_count": len(hits),
            "checked": now(),
            "method": "按 ISBN、出版者、题名、学科和册次检索本轮已访问入口、附件索引与本地清单",
        }
        if j["kind"] == "companion":
            if v.scalar(
                "SELECT 1 FROM relation WHERE src=? AND kind='companion' AND state='confirmed'", (tid,)
            ):
                return "done", None, result
            return "blocked", "有配套线索，尚缺具体版本对应证据", result
        done = v.scalar(
            """SELECT 1 FROM asset_link l JOIN asset a ON l.hash=a.hash JOIN target t ON t.id=l.target_id
             WHERE l.target_id=? AND l.match='confirmed' AND l.original AND a.format='pdf'
             AND a.technical='passed' AND NOT a.blocking AND l.role IN ('full','part','companion')
             GROUP BY l.version HAVING count(DISTINCT l.part)>=max(max(l.total),max(t.total))""",
            (tid,),
        )
        return (
            ("done", None, result)
            if done
            else (
                "blocked",
                "命中近似线索，版本或分卷未核清" if hits else "登记范围内未找到相符原件",
                result,
            )
        )
