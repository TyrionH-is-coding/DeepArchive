"""逐页技术核读。只读取本地 PDF，在内容库之外保存可重建的检查缓存。"""

import hashlib
import re
from collections import Counter, defaultdict
from pathlib import Path

import pymupdf as fitz

from .storage import atomic, digest, dump, now, parse
from .verify import norm

VERSION = 3
STANDARD = re.compile(r"(?:课程?标准|课标|教学大纲)[(（:·﹙〔【]?(20(?:01|03|11|17|20|22|25))年?版")
FOLIO = re.compile(r"[-—·•./|]?(?P<num>[1-9][0-9]{0,2})[-—·•./|]?")


def printed_numbers(page):
    """只接受页眉和页脚附近的独立数字，按连续位置投票以排除正文中的数字。"""
    nums = set()
    rect = page.rect
    raw = page.get_text("rawdict", flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            x0, y0, x1, y1 = line["bbox"]
            if y1 < rect.height * 0.87 and y0 > rect.height * 0.12:
                continue
            for span in line["spans"]:
                chars = span["chars"]
                if not chars:
                    continue
                # 部分教材先画个位，再向左画十位。按印刷坐标读取，同一行不猜反序。
                text = norm("".join(c["c"] for c in sorted(chars, key=lambda c: c["origin"][0])))
                if (m := FOLIO.fullmatch(text)) and span["bbox"][2] - span["bbox"][
                    0
                ] < rect.width * 0.14:
                    nums.add(int(m["num"]))
    return sorted(nums)


def sequence(pages):
    votes = defaultdict(list)
    for i, item in enumerate(pages, 1):
        for n in set(item):
            votes[i - n].append(i)
    if not votes:
        return {}

    def score(x):
        nums = votes[x]
        return sum(a + 1 == b for a, b in zip(nums, nums[1:], strict=False)), len(nums), -abs(x)

    offset = max(votes, key=score)
    first, *_, last = votes[offset] if len(votes[offset]) >= 2 else votes[offset] * 2
    matches = votes[offset]
    if len(matches) < 6 or score(offset)[0] < 4:
        return {}
    seen = set(matches)
    missing = [i for i in range(first, last + 1) if i not in seen]
    # 两段连续页码位移不同，可能是分卷续编、插页或缺页，交给复核。
    others = []
    for delta, hits in votes.items():
        if delta == offset or len(hits) < 4:
            continue
        run = []
        for h in hits:
            if h in seen:
                continue
            if run and run[-1] + 1 != h:
                if len(run) >= 4:
                    others.append([run[0], run[-1], delta])
                run = []
            run.append(h)
        if len(run) >= 4:
            others.append([run[0], run[-1], delta])
    return dict(
        offset=offset,
        first=first,
        last=last,
        start=first - offset,
        end=last - offset,
        hits=len(matches),
        unknown=missing,
        other_runs=others,
    )


def warnings():
    return fitz.TOOLS.mupdf_warnings(reset=True) or ""


def scan(path, sha, expected_pages):
    """独立复算哈希，实际渲染每一页。格式噪声与渲染失败分开记账。"""
    path = Path(path)
    stat = path.stat()
    if digest(path) != sha:
        raise ValueError("对象摘要不符")
    seen = {}
    blanks = []
    repeated = []
    problems = []
    warn = defaultdict(list)
    nums = []
    facts = []
    edge = {}
    titles = {}
    old_errors = fitz.TOOLS.mupdf_display_errors()
    old_warnings = fitz.TOOLS.mupdf_display_warnings()
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    warnings()

    def record(n):
        labels = set()
        for line in warnings().splitlines():
            if line.startswith("... repeated"):
                continue
            label = re.sub(r"\d+", "#", line)[:100]
            if label:
                labels.add(label)
        for label in sorted(labels)[:8]:
            warn[label].append(n)

    try:
        with fitz.open(path) as f:
            if f.needs_pass or not f.is_pdf or not len(f) or len(f) != expected_pages:
                raise ValueError("格式、页数或访问状态不符")
            record(0)
            for n in range(1, len(f) + 1):
                nums.append([])
                try:
                    page = f[n - 1]
                    w, h = page.rect.width, page.rect.height
                    if not 10 <= min(w, h) <= max(w, h) <= 12000:
                        raise ValueError("页面尺寸异常")
                    scale = 196 / max(w, h)
                    pix = page.get_pixmap(
                        matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False
                    )
                    data = pix.samples
                    if not data:
                        raise ValueError("未生成页面")
                    freq = Counter(data)
                    dark = sum(v for k, v in freq.items() if k < 228)
                    sig = hashlib.sha256(data).hexdigest()
                    if n <= 3 or n >= len(f) - 3:
                        edge[str(n)] = {"dark": dark, "total": len(data), "sha256": sig}
                    if dark < 8:
                        blanks.append(n)
                    elif dark >= len(data) * 0.008:
                        if sig in seen:
                            repeated.append([seen[sig], n])
                        else:
                            seen[sig] = n
                    nums[-1] = printed_numbers(page)
                    if not nums[-1]:
                        titles[str(n)] = norm(page.get_text("text")[:140])[:75]
                    if n <= 6 or n > len(f) - 8:
                        text = norm(page.get_text("text"))
                        for m in STANDARD.finditer(text):
                            facts.append(
                                dict(
                                    page=n, year=m[1], snippet=text[max(0, m.start() - 25) : m.end() + 9]
                                )
                            )
                except (ValueError, RuntimeError, OSError, IndexError) as exc:
                    problems.append([n, str(exc)[:100]])
                record(n)
            repaired = f.is_repaired
    finally:
        fitz.TOOLS.mupdf_display_errors(old_errors)
        fitz.TOOLS.mupdf_display_warnings(old_warnings)
    if path.stat().st_mtime_ns != stat.st_mtime_ns or path.stat().st_size != stat.st_size:
        raise ValueError("检查期间文件发生变化")
    return dict(
        version=VERSION,
        sha256=sha,
        checked=now(),
        bytes=stat.st_size,
        mtime=stat.st_mtime_ns,
        pages=len(nums),
        rendered=len(nums) - len(problems),
        issues=problems,
        blank=blanks,
        duplicates=repeated,
        repaired=repaired,
        warning_pages=dict(warn),
        sequence=sequence(nums),
        numbers=nums,
        edges=edge,
        standards=facts,
        unnumbered=titles,
    )


def cache_path(v, sha):
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("非法文件摘要")
    return v.file(f"cache/pagecheck/v{VERSION}/{sha[:2]}/{sha}.json")


def cached(path, cache, sha, pages):
    try:
        stat = path.stat()
        r = parse(cache.read_text("utf-8"))
        if (
            r["sha256"] == sha
            and r["version"] == VERSION
            and stat.st_size == r["bytes"]
            and stat.st_mtime_ns == r["mtime"]
            and r["pages"] == pages
        ):
            return r
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def inspect(path, cache, sha, pages):
    if not (r := cached(path, cache, sha, pages)):
        r = scan(path, sha, pages)
        atomic(cache, dump(r))
    return r


def batch(v, rows, *, workers=None, hook=None, progress=None):
    """只有主进程读取索引。工作进程仅打开已核接的本地只读原件，分散写入按 SHA-256 隔离的缓存。"""
    import contextlib
    import os
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    import psutil

    from .archive import object_path

    sources = {}
    for item in rows:
        sha = item["sha"]
        if item["path"] != object_path(sha, "pdf"):
            raise ValueError("对象位置不符合索引")
        sources.setdefault(sha, (v.file(item["path"]), cache_path(v, sha), sha, item["pages"]))
    workers = max(
        1,
        min(
            workers or v.cfg["verify"].get("analysis_workers", 3),
            4,
            (os.cpu_count() or 2) // 2,
            int(psutil.virtual_memory().available / 1024**2 - 1536) // 768,
        ),
    )
    counts = Counter()
    failed = {}

    def finish(sha, get):
        try:
            result = get()
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            failed[sha] = str(exc)[:160]
            counts["errors"] += 1
        else:
            counts["checked"] += 1
            counts["pages"] += result["rendered"]
            counts["exceptions"] += bool(result["issues"])
        if progress:
            progress(len(sources), counts, failed)

    with contextlib.ExitStack() as stack:
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers))
        pending = {}

        def drain():
            done, _ = wait(pending, timeout=2, return_when=FIRST_COMPLETED)
            for job in done:
                finish(pending.pop(job), job.result)
            if hook:
                hook()

        for sha, args in sources.items():
            if hook:
                hook()
            if cached(*args):
                counts["cached"] += 1
                continue
            while len(pending) >= 2 * workers:
                drain()
            pending[pool.submit(isolated, *args)] = sha
        while pending:
            drain()
    return dict(total=len(sources), **counts, failed=failed)


def isolated(path, cache, sha, pages):
    """每本书独立进程。单一异常文件不得中断同批次的其他书。"""
    import sys
    import tempfile

    from .verify import restricted_run

    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache.parent) as temp:
        try:
            restricted_run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-m",
                    "deeparchive.pagecheck",
                    str(path),
                    str(cache),
                    sha,
                    str(pages),
                ],
                Path(temp),
                max(120, pages * 2),
                1500,
            )
        except (RuntimeError, TimeoutError) as exc:
            raise RuntimeError("独立渲染进程退出或超限，待逐册复查") from exc
    found = cached(path, cache, sha, pages)
    if not found:
        raise ValueError("逐页结果与原件信息不符")
    return found


if __name__ == "__main__":
    import sys

    _, pdf, output, checksum, total = sys.argv
    if (
        re.fullmatch(r"[0-9a-f]{64}", checksum)
        and Path(output).name == checksum + ".json"
        and Path(pdf).name == checksum + ".pdf"
    ):
        inspect(Path(pdf), Path(output), checksum, int(total))
    else:
        raise ValueError("核查输入不符")
