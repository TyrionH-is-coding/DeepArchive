"""低命中率 PDF 的页序复核。文字层的整行页脚及扫描本两侧页码，按 PDF 页分别记录。"""

import re
import sys
import tempfile
from pathlib import Path

import pymupdf as fitz
from PIL import Image

from . import pagecheck as pc
from .storage import PACKAGE, atomic, digest, dump, now, parse
from .verify import norm, ocr_info, restricted_run

VERSION = 1
WIDTH = 716
HEIGHT = 296
COLS = 4
ROWS = 8
CAP = COLS * ROWS


def needed(result):
    seq = result.get("sequence", {})
    return not result.get("issues") and seq.get("hits", 0) < 0.73 * result["pages"]


def ends(page):
    h, w = page.rect.height, page.rect.width
    nums = set()
    for x, y, _, _, word, *_ in page.get_text("words"):
        # 排除印刷裁切线外的排版文件名及 InDesign 页序。
        if 0.865 * h <= y <= 0.975 * h and (x <= 0.22 * w or x > 0.75 * w):
            if m := pc.FOLIO.fullmatch(norm(word)):
                nums.add(int(m["num"]))
    return nums


def tile(page):
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    w, h = page.rect.width, page.rect.height
    scale = min((WIDTH / 2 - 18) / (w * 0.18), (HEIGHT - 22) / (h * 0.106))
    for i, a in enumerate((0.014, 0.806)):
        clip = fitz.Rect(a * w, h * 0.872, (a + 0.18) * w, h * 0.978)
        pix = page.get_pixmap(
            clip=clip, colorspace=fitz.csGRAY, matrix=fitz.Matrix(scale, scale), alpha=False
        )
        image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        canvas.paste(image, (i * WIDTH // 2 + 9, 10))
    return canvas


def head(page):
    """页眉外侧的浅字色块。保留原灰度和反色两条，交叉读取两侧页码。"""
    canvas = Image.new("L", (WIDTH, HEIGHT), 255)
    w, h = page.rect.width, page.rect.height
    for i, a in enumerate((0.021, 0.89)):
        clip = fitz.Rect(a * w, h * 0.021, (a + 0.089) * w, h * 0.072)
        scale = min(240 / clip.width, 94 / clip.height)
        pix = page.get_pixmap(
            clip=clip, colorspace=fitz.csGRAY, matrix=fitz.Matrix(scale, scale), alpha=False
        )
        image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        canvas.paste(
            image.point([max(0, min(255, 4 * (244 - n))) for n in range(256)]), (i * WIDTH // 2 + 40, 25)
        )
        canvas.paste(image, (i * WIDTH // 2 + 40, 166))
    return canvas


def parse_boxes(data, start, numbers):
    for line in data.splitlines():
        if not (m := re.fullmatch(r"(\d+) (\d+) (.*)", line)):
            continue
        col = int(m[1]) // WIDTH
        row = int(m[2]) // HEIGHT
        page = start + row * COLS + col
        if row >= ROWS or col >= COLS or page >= len(numbers):
            continue
        if num := pc.FOLIO.fullmatch(norm(m[3])):
            numbers[page].add(int(num["num"]))


def ocr_numbers(doc, folder, numbers, *, render=tile):
    """只对独立的短数字投票。临时拼版和 OCR 结果不进原件库。"""
    for start in range(0, len(doc), CAP):
        sheet = Image.new("L", (WIDTH * COLS, HEIGHT * ROWS), 255)
        for n in range(start, min(len(doc), start + CAP)):
            r, c = divmod(n - start, COLS)
            sheet.paste(render(doc[n]), (WIDTH * c, HEIGHT * r))
        sheet.save(folder / f"{start}.png", compress_level=1)
    restricted_run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(PACKAGE / "ocr.ps1"),
            str(folder),
        ],
        folder,
        max(90, len(doc) * 2),
        768,
    )
    for start in range(0, len(doc), CAP):
        parse_boxes((folder / f"{start}.boxes").read_text("utf8"), start, numbers)


def improve(path, source, out, ocr, *, header=False):
    base = parse(source.read_text("utf8"))
    if not pc.cached(path, source, base["sha256"], base["pages"]) or digest(path) != base["sha256"]:
        raise ValueError("复核对象变化")
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    nums = [set(row) for row in base["numbers"]]
    with fitz.open(path) as doc:
        if len(doc) != len(nums):
            raise ValueError("页数变化")
        for i, page in enumerate(doc):
            nums[i].update(ends(page))
        text_seq = pc.sequence(nums)
        used = bool(ocr and text_seq.get("hits", 0) < len(doc) * 0.73)
        if used:
            with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
                ocr_numbers(doc, Path(tmp), nums)
            if header:
                with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
                    ocr_numbers(doc, Path(tmp), nums, render=head)
    if path.stat().st_mtime_ns != base["mtime"]:
        raise ValueError("复核过程中原件发生变更")
    sequence = pc.sequence(nums)
    data = dict(
        version=VERSION,
        at=now(),
        sha256=base["sha256"],
        mtime=base["mtime"],
        pages=base["pages"],
        via=("页眉页脚与本机 OCR" if header else "文字页脚与本机 OCR") if used else "文字页脚",
        ocr=used,
        header=header and used,
        numbers=list(map(sorted, nums)),
        sequence=sequence,
    )
    atomic(out, dump(data))


def cache_path(v, sha):
    pc.cache_path(v, sha)
    return v.file(f"cache/pagination/v{VERSION}/{sha[:2]}/{sha}.json")


def extra(v, base):
    try:
        result = parse(cache_path(v, base["sha256"]).read_text("utf8"))
        if (
            all(result[k] == base[k] for k in ("mtime", "sha256", "pages"))
            and result["version"] == VERSION
        ):
            return result
    except (ValueError, KeyError, OSError, TypeError):
        pass
    return {}


def bounded(numbers):
    # 学生整册独立起页。印刷裁切标记和页边装饰偶尔被 OCR 连读为百位数。
    return pc.sequence([[x for x in row if 0 < x <= i + 1] for i, row in enumerate(numbers)])


def combined(v, base):
    if not base or not needed(base):
        return base
    more = extra(v, base)
    if more:
        more["sequence"] = bounded(more["numbers"])
    if more and more["sequence"].get("hits", 0) > base["sequence"].get("hits", 0):
        return dict(base, sequence=more["sequence"], numbers=more["numbers"], via=more["via"])
    return base


def supplement(v, path, base, *, ocr=True, header=False):
    if not needed(base):
        return base
    old = extra(v, base)
    can_read = ocr and ocr_info().get("engine") == "Windows.Media.Ocr"
    if old and ((old["ocr"] and (not header or old.get("header"))) or not can_read or not needed(old)):
        return combined(v, base)
    sha = base["sha256"]
    out = cache_path(v, sha)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as work:
        restricted_run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "deeparchive.pagination",
                str(path),
                str(pc.cache_path(v, sha)),
                str(out),
                ("header" if header else "ocr") if can_read else "text",
            ],
            Path(work),
            max(150, 3 * base["pages"]),
            1500,
        )
    if not extra(v, base):
        raise ValueError("页码补读未通过复核")
    return combined(v, base)


if __name__ == "__main__":
    _, pdf, src, dest, mode = sys.argv
    if (
        re.fullmatch(r"[0-9a-f]{64}\.pdf", Path(pdf).name)
        and Path(src).name == Path(dest).name == Path(pdf).stem + ".json"
        and Path(dest) != Path(src)
    ):
        improve(Path(pdf), Path(src), Path(dest), mode in ("ocr", "header"), header=mode == "header")
