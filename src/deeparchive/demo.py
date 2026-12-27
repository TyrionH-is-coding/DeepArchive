"""完全离线的算例。动态创建文档，不包含任何真实资料。"""

import tempfile
from pathlib import Path

import pymupdf as fitz

from . import catalog, jobs, review, sources, verify
from .archive import stage_copy
from .fetch import Response
from .query import Library
from .storage import ConfigurationError, Vault, atomic, digest, dump, safe_root
from .tables import Row

TERM = "2030-autumn"


def fake_isbn(index):
    first = "9780000" + str(index).zfill(5)
    return first + str((-sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(first))) % 10)


def pdf(path, title, *, isbn=None, pages=6, edition="2030年第1版", password=None):
    path = Path(path)
    with fitz.open() as doc:
        for i in range(pages):
            p = doc.new_page()
            p.insert_text((55, 75), "演示数据  " + title, fontname="china-s", fontsize=15)
            p.insert_text((55, 110), f"星野模拟出版社  {edition}  第{i + 1}页", fontname="china-s")
            p.insert_text((55, 144), f"ISBN {isbn or 'none'}")
            p.insert_text((55, 205), f"Demo only. Page {i + 1} of {pages}. Local synthetic publication.")
        if password:
            doc.save(path, encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw=password, user_pw=password)
        else:
            doc.save(path, deflate=True, garbage=4)
    return path


def fake_source(v, sid):
    if not v.scalar("SELECT 1 FROM source WHERE id=?", (sid,)):
        sources.register(
            v,
            dict(
                id=sid,
                agency="星野模拟出版社",
                level="local",
                region="示例区",
                term="unknown",
                access="local_import",
                adapter="local",
                allow=[],
                url="",
                days=0,
            ),
        )


def fake_catalog(v, rows, term=TERM, name="示例目录", region="示例区"):
    sid = "DEMO"
    fake_source(v, sid)
    text = dump([r.data for r in rows])
    from .storage import key

    path = v.file("snapshots/" + key(text) + ".json")
    atomic(path, text)
    url = "demo://catalog/" + name
    snap, _ = sources.snapshot(
        v,
        sources.policy_for(v, sid),
        url,
        Response("saved", url, path, digest(path), path.stat().st_size),
        name,
    )
    catalog.parse_catalog(v, snap, term, template=True, rows=rows, certified=True)
    return {
        r["code"]: r["target_id"]
        for r in v.all(
            """SELECT t.* FROM target_evidence t JOIN catalog_row r ON t.row_id=r.id
         JOIN catalog c ON r.catalog_id=c.id WHERE c.snapshot_id=? AND c.term=?""",
            (snap, term),
        )
    }


def add_doc(
    v, path, sid, title, kind, *, role="full", tag=None, total=1, part=1, version=None, term=TERM
):
    fake_source(v, sid)
    cid = sources.candidate(
        v, sid, "demo://source/" + (tag or path.name), title, kind, role, term, access="local_import"
    )
    outcome, sha = stage_copy(v, path, cid, total=total, part=part, version=version)
    j = v.one("SELECT * FROM job WHERE kind='analyze' AND ref=? AND source_id=?", (sha, sid))
    if j and j["state"] == "queued":
        jobs.claim(v, j)
        if not v.scalar("SELECT evidence FROM asset WHERE hash=?", (sha,)):
            verify.analyze(v, sha, term)
        jobs.record(v, j, "done", days=0)
    return cid, sha, outcome


def expected(c, after=False):
    measured = (
        c["denominator"],
        c["located"],
        c["arrived"],
        c["original_pdf"],
        c["verified"],
        c["verified_pdf"],
        c["companion"]["known"],
        c["companion"]["verified"],
        c["companion"]["unknown"],
    )
    want = (6, 5, 4, 4, 3, 3, 2, 1, 1) if after else (6, 5, 3, 3, 2, 2, 2, 0, 1)
    if measured != want:
        raise AssertionError(f"离线小样对账失败 {measured}，应为 {want}")
    return measured


def fixture(v, after=False):
    v.cfg["verify"]["ocr"] = False
    v.setmeta("demo", 1)
    v.setmeta("term", TERM)
    sources.seed(v)
    jobs.start_run(v, TERM, {"profile": "demo", "offline": True, "after": after})
    entries = [
        ("S1", "学生数学甲", "student"),
        ("S2", "学生数学乙", "student"),
        ("S3", "学生数学丙", "student"),
        ("T1", "数学甲教师用书", "teacher"),
        ("T2", "数学乙教师用书", "teacher"),
        ("C1", "示例课程标准", "standard"),
        ("X", "待审目录资料", "student"),
    ]
    rows = []
    for i, (code, title, kind) in enumerate(entries):
        data = {
            "code": code,
            "title_raw": title,
            "publisher": "星野模拟出版社",
            "edition": "2030年第1版",
            "total": 2 if code == "S2" else 1,
            "approval": "待审" if code == "X" else "已准用",
            "counted": 1,
            "kind": kind,
            "source_ref": "演示目录",
            "isbn": fake_isbn(i + 1),
        }
        rows.append(Row(list(data.values()), 1, "合成书目", i + 1, data=data))
    ids = fake_catalog(v, rows)
    for a, b in (("S1", "T1"), ("S2", "T2")):
        catalog.relate(v, ids[a], ids[b], "companion", "示例目录明确标注配套")
    for i, (code, title, kind) in enumerate(entries, 1):
        if code in ("X", "T2"):
            continue
        if code == "T1":
            cid = sources.candidate(
                v,
                "DEMO",
                "demo://read/T1",
                title,
                kind,
                "entry",
                TERM,
                access="viewer_only",
                state="restricted",
            )
            review.link(v, cid, None, ids[code], "candidate", "演示在线阅读入口", role="entry")
            if not after:
                continue
        f = v.file("inbox/" + code + ".pdf")
        if not f.exists():
            pdf(f, title, isbn=fake_isbn(i), edition="2028年第1版" if code == "S3" else "2030年第1版")
        for origin in ("DEMO", "DEMO2") if code == "S1" else ("DEMO",):
            cid, sha, _ = add_doc(
                v,
                f,
                origin,
                title,
                kind,
                total=2 if code == "S2" else 1,
                version="S2-A" if code == "S2" else None,
                role="part" if code == "S2" else "full",
            )
            if code == "T1":
                rid = v.issue(
                    "identity",
                    "演示本地教参核实",
                    target=ids[code],
                    candidate=cid,
                    sha=sha,
                    pages=[1, 2],
                )
                if v.scalar("SELECT state FROM review WHERE id=?", (rid,)) == "open":
                    review.decide(
                        v, rid, "confirm", "演示教参与登记 ISBN、题名、版次一致", operator="demo"
                    )
            else:
                review.match_asset(v, sha)
    c = Library(v).coverage(term=TERM)
    assertions = expected(c, after)
    code = jobs.close_run(v, TERM, {"demo_counts": assertions}, offline=True)
    if code:
        raise AssertionError("离线小样未正常结束")
    return ids, c


def demo(dest=None, open_ui=True):
    from .reports import report
    from .shelf import launch

    path = safe_root(dest) if dest else safe_root(Path(tempfile.mkdtemp(prefix="DeepArchive 演示 ")))
    if path.exists() and any(path.iterdir()):
        raise ConfigurationError("演示需独立空目录")
    counts = []
    with Vault(path) as v:
        for n in range(2):
            _, c = fixture(v)
            counts.append(expected(c))
            stats = [
                v.scalar("SELECT count(*) FROM " + t)
                for t in (
                    "asset",
                    "acquisition",
                    "review",
                    "relation",
                    "target",
                    "asset_link",
                    "job",
                    "target_evidence",
                )
            ]
            if n == 0:
                before = stats
            elif before != stats:
                raise AssertionError("重复执行产生额外记录")
            report(v, history=True)
        _, c = fixture(v, True)
        counts.append(expected(c, True))
        result = report(v, history=True)
        info = {
            "demo": True,
            "path": str(result),
            "counts": counts,
            "initial_records": before,
            "status": "passed",
        }
    if open_ui:
        launch(result)
    return info
