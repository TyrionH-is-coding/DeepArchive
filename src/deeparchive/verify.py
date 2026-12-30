"""PDF 文本和页面证据、受限 CPU OCR、可选本机建议与完整性巡检。"""

import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

import jsonschema
import psutil
import pymupdf as fitz
import zxingcpp
from PIL import Image

from .storage import MIB, PACKAGE, RES, atomic, digest, dump, now, uid


def norm(text):
    return (
        re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")))
        .replace("－", "-")
        .replace("—", "-")
        .lower()
    )


def isbn_valid(raw):
    s = re.sub(r"[-\s]", "", str(raw or "")).upper()
    if len(s) == 13 and s.isdigit() and s[:3] in ("978", "979"):
        return sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(s)) % 10 == 0
    if len(s) == 10 and re.fullmatch(r"\d{9}[\dX]", s):
        return sum((10 if c == "X" else int(c)) * (10 - i) for i, c in enumerate(s)) % 11 == 0
    return False


def isbns(text):
    found = re.findall(r"97[89](?:[-\s‐‑–—－一_]*\d){10}", unicodedata.normalize("NFKC", text))
    return list(dict.fromkeys(clean for hit in found if isbn_valid(clean := re.sub(r"\D", "", hit))))


@functools.lru_cache
def ocr_info():
    if os.name == "nt" and shutil.which("powershell.exe"):
        cmd = "[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]::AvailableRecognizerLanguages.LanguageTag"
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
                capture_output=True,
                timeout=12,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if b"zh-Hans" in proc.stdout:
                return {"engine": "Windows.Media.Ocr", "language": "zh-Hans", "available": True}
        except (OSError, subprocess.TimeoutExpired):
            pass
    if exe := shutil.which("tesseract"):
        try:
            if (
                b"chi_sim"
                in subprocess.run([exe, "--list-langs"], capture_output=True, timeout=10).stdout
            ):
                return {"engine": "tesseract", "language": "chi_sim", "available": True}
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {
        "engine": None,
        "available": False,
        "message": "缺简体中文 OCR，请安装 Windows 简体中文光学字符识别或 Tesseract chi_sim 后 retry --ocr",
    }


def restricted_run(args, folder, seconds, memory):
    flags = (
        subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    )
    with (folder / "error.log").open("wb") as err:
        with subprocess.Popen(
            args,
            cwd=folder,
            stdout=subprocess.DEVNULL,
            stderr=err,
            creationflags=flags,
            stdin=subprocess.DEVNULL,
        ) as p:
            start = time.monotonic()
            proc = psutil.Process(p.pid)
            try:
                if os.name != "nt":
                    proc.nice(10)
                while p.poll() is None:
                    if time.monotonic() - start > seconds or proc.memory_info().rss > memory * MIB:
                        raise TimeoutError("OCR 超时或超过内存限制")
                    time.sleep(0.08)
            except psutil.NoSuchProcess:
                pass
            finally:
                if p.poll() is None:
                    p.kill()
            if p.wait() != 0:
                raise RuntimeError("OCR 进程异常")


def ocr_pages(doc, pages, folder, options, grids=None):
    if not options.get("ocr", True):
        return {}
    info = ocr_info()
    if not info["available"]:
        return {}
    result = {}
    for start in range(0, len(pages), 8):
        with tempfile.TemporaryDirectory(dir=folder, prefix="ocr-") as tmp:
            work = Path(tmp)
            batch = pages[start : start + 8]
            for n in batch:
                page = doc[n]
                factor = min(3.0, 2850 / max(page.rect.width, page.rect.height, 1))
                angle = float(options.get("rotate", 0))
                page.get_pixmap(matrix=fitz.Matrix(factor, factor).prerotate(angle), alpha=False).save(
                    work / f"{n}.png"
                )
            seconds = options.get("ocr_seconds", 90)
            mem = options.get("ocr_mib", 768)
            if info["engine"] == "Windows.Media.Ocr":
                restricted_run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-File",
                        str(PACKAGE / "ocr.ps1"),
                        str(work),
                    ],
                    work,
                    seconds,
                    mem,
                )
            else:
                for n in batch:
                    restricted_run(
                        [
                            shutil.which("tesseract"),
                            str(work / f"{n}.png"),
                            str(work / n.__str__()),
                            "-l",
                            "chi_sim",
                        ],
                        work,
                        seconds,
                        mem,
                    )
            for n in batch:
                result[n] = (work / f"{n}.txt").read_text(encoding="utf-8-sig")
                boxes = work / f"{n}.boxes"
                if grids is not None and boxes.exists():
                    from .scan import scan_table

                    with Image.open(work / f"{n}.png") as im:
                        table = scan_table(im.convert("L"), boxes.read_text(encoding="utf-8-sig"))
                        if table:
                            grids[str(n + 1)] = table
    return result


def advise(pages, config):
    """仅显式配置的本机可执行程序，传入提取片段，建议不参与放行。"""
    args = config.get("command", [])
    if not config.get("enabled") or not args:
        return None
    try:
        exe = Path(args[0])
        if not exe.is_absolute() or str(exe).startswith(("\\\\", "//")) or not exe.is_file():
            return None
        if any("://" in a for a in args):
            return None
        env = {
            "PATH": os.defpath,
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "CUDA_VISIBLE_DEVICES": "",
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        }
        proc = subprocess.run(
            args, input=dump(pages).encode(), capture_output=True, timeout=30, env=env, check=True
        )
        result = json.loads(proc.stdout)
        jsonschema.validate(result, json.loads((RES / "schemas/ai.json").read_text(encoding="utf-8")))
        if result["quote"] not in pages.get(str(result["page"]), ""):
            return None
        return result
    except (ValueError, OSError, subprocess.SubprocessError, jsonschema.ValidationError):
        return None


def barcode_isbn(page):
    factor = min(2.5, 3000 / max(page.rect.width, page.rect.height, 1))
    pix = page.get_pixmap(matrix=fitz.Matrix(factor, factor), colorspace=fitz.csGRAY)
    im = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    found = [
        x.text
        for x in zxingcpp.read_barcodes(im, formats=zxingcpp.BarcodeFormat.EAN13)
        if isbn_valid(x.text)
    ]
    if found:
        return list(dict.fromkeys(found))
    if page.rect.width <= page.rect.height:
        # 细小矢量条码在整页缩略图下会混在一起。重绘原页下部两个角，
        # 仍要求原始条码可直接解码，不能按出版社前缀补数字。
        w, h = page.rect.width, page.rect.height
        zoom = min(4.5, 3400 / max(w, h * 0.5, 1))
        if zoom <= factor:
            return []
        for start, end in ((0.57, 1), (0, 0.43)):
            pix = page.get_pixmap(
                matrix=fitz.Matrix(zoom, zoom),
                colorspace=fitz.csGRAY,
                clip=fitz.Rect(w * start, h * 0.70, w * end, h),
            )
            if not pix.width or not pix.height:
                continue
            im = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            found.extend(
                x.text
                for x in zxingcpp.read_barcodes(
                    im,
                    formats=zxingcpp.BarcodeFormat.EAN13,
                    try_rotate=False,
                    try_invert=False,
                    try_downscale=False,
                )
                if isbn_valid(x.text)
            )
        return list(dict.fromkeys(found))
    return cover_barcode(page)


def cover_barcode(page):
    """整幅扫描封套。按原始采样密度取封底下部，横向放大以分开相邻的细条。"""
    from PIL import ImageFilter

    w, h = page.rect.width, page.rect.height
    for info in page.get_image_info():
        rect = fitz.Rect(info["bbox"])
        if rect.is_empty or (rect & page.rect).get_area() < 0.75 * w * h:
            continue
        scale = info["width"] / rect.width
        if not 750 <= scale * w <= 3600 or scale * h > 3200:
            continue
        zone = fitz.Rect(w * 0.095, h * 0.71, w * 0.50, h * 0.98)
        pix = page.get_pixmap(
            clip=zone, matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False
        )
        raw = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        box = raw.crop(
            (int(raw.width * 0.35), int(raw.height * 0.1), int(raw.width * 0.97), int(raw.height * 0.92))
        )
        codes = set()
        size = (box.width * 3, box.height)
        smooth = box.resize(size, Image.Resampling.LANCZOS)
        for img in (
            box.resize(size, Image.Resampling.NEAREST),
            smooth,
            smooth.filter(ImageFilter.UnsharpMask(1.95, 135, 5)),
        ):
            for cut in (128, 150):
                binary = img.point([0] * cut + [255] * (256 - cut))
                for item in zxingcpp.read_barcodes(
                    binary,
                    formats=zxingcpp.BarcodeFormat.EAN13,
                    binarizer=zxingcpp.Binarizer.FixedThreshold,
                    try_rotate=False,
                    try_invert=False,
                    try_downscale=False,
                ):
                    if isbn_valid(item.text):
                        codes.add(item.text)
        # 不取不同二值化结果间有分歧的读数。
        return list(codes) if len(codes) == 1 else []
    return []


EDITION = re.compile(r"(?:19|20)\d{2}年(?:(?:0?[1-9]|1[0-2])月)?第[\d一二三四五六七八九十]+版")
EDITION_MARK = re.compile(r"第([\d一二三四五六七八九十]+)版")


def imprint_lines(page):
    """Some publishers draw the changing digits last. Preserve the original text separately."""
    chars = []
    for block in page.get_text("rawdict", flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)[
        "blocks"
    ]:
        for line in block.get("lines", []):
            if line["dir"][0] < 0.99:
                continue
            for span in line["spans"]:
                chars.extend(
                    (c["origin"][1], c["origin"][0], c["c"]) for c in span["chars"] if c["c"].strip()
                )
    rows = []
    baseline = 0.0
    for y, x, char in sorted(chars):
        if not rows or y - baseline > 1.4:
            rows.append([])
            baseline = y
        rows[-1].append((x, char))
    ranked = [norm("".join(c for _, c in sorted(row))) for row in rows]
    return [s[:250] for s in ranked if EDITION.search(s) or re.search(r"第\d+次印刷", s)]


def conflicting_edition(ev):
    """第 1 版的日期可能是初版记录。同页存在另一版次时暂缓自动认定。"""
    dates = ev.get("edition") or []
    if len(set(dates)) > 1:
        return True
    text = norm("\n".join(ev.get("sample", {}).values()))
    if dates and (d := re.match(r"(\d{4})年(\d{1,2})月", dates[0])):
        printed = re.findall(r"((?:19|20)\d{2})年(\d{1,2})月第\d+次印刷", text)
        if any((int(y), int(m)) < (int(d[1]), int(d[2])) for y, m in printed):
            return True
    markers = set(EDITION_MARK.findall(text))
    return len(markers) > 1 or bool(
        dates and markers and not markers.intersection(EDITION_MARK.findall(dates[0]))
    )


def illegible_text(text):
    """A missing font mapping may produce long runs of controls instead of glyphs."""
    compact = re.sub(r"\s+", "", text)
    controls = len(re.findall(r"[\x00-\x1f\x7f-\x9f\ufffd]", compact))
    if controls >= max(5, len(compact) * 0.025):
        return True
    # 有些扫描本映射成连续的 ASCII 标点。仅在缺少汉字、反复出现这种乱码时触发 OCR。
    return bool(
        len(compact) >= 28
        and not re.search(r"[\u3400-\u9fff]", compact)
        and len(re.findall(r"""[!"#$%&'()*+,./:;<=>?@]{3,}""", compact)) >= 3
        and len(re.findall(r"""[!"#$%&'()=]""", compact)) >= len(compact) * 0.35
    )


def inspect_pdf(path, cache, cfg, catalog=False):
    with fitz.open(path) as doc:
        if doc.needs_pass or not doc.page_count:
            raise ValueError("PDF 无法读取")
        count = doc.page_count
        sample = set(range(min(8, count))) | set(range(max(0, count - 4), count))
        pages = {}
        blank = []
        sizes = []
        duplicate = []
        seen = {}
        missing = []
        illegible = set()
        thin = defaultdict(list)
        imprint = {}
        text_count = 0
        for n in range(count):
            page = doc[n]
            width, height = round(page.rect.width), round(page.rect.height)
            if min(width, height) < 10 or max(width, height) > 12000:
                sizes.append(n + 1)
            text = page.get_text("text", sort=True)
            if n < 11 and (
                re.search(r"目\s*录", text[:180]) or len(re.findall(r"\.{3,}|…{2,}", text)) >= 3
            ):
                # Sorting a two-column TOC by y can concatenate a page number
                # with an unrelated lesson number from the other column.
                stream_order = page.get_text("text", sort=False)
                if len(re.findall(r"\.{3,}|…{2,}", stream_order)) >= 3:
                    text = stream_order
            compact = norm(text)
            if illegible_text(text):
                illegible.add(n)
                if n in sample or catalog:
                    missing.append(n)
                # Preserve original bytes, but never treat a corrupt text layer as
                # bibliographic evidence, even when OCR is disabled or shorter.
                text, compact = "", ""
            if not catalog and "版" in text and "印刷" in text and "第" in text:
                if lines := imprint_lines(page):
                    imprint[str(n + 1)] = lines
            if len(compact) < 8:
                if (catalog or n in sample) and n not in illegible:
                    missing.append(n)
                pix = page.get_pixmap(
                    matrix=fitz.Matrix(0.12, 0.12), colorspace=fitz.csGRAY, alpha=False
                )
                if min(pix.samples, default=255) > 247:
                    blank.append(n + 1)
            else:
                text_count += 1
                if len(compact) <= 32:
                    thin[re.sub(r"\d+", "", compact)].append(n)
                if len(compact) > 100:
                    sig = hashlib.sha256(compact.encode()).hexdigest()
                    if sig in seen:
                        duplicate.append([seen[sig], n + 1])
                    seen[sig] = n + 1
            if (
                n in sample
                or catalog
                or "ISBN" in text
                or re.search(r"第\s*[一二三四五六七八九十\d]+\s*版", text)
            ):
                pages[str(n + 1)] = text[:16000]
        # Only a repeated watermark and page number may be selectable over a scan.
        repeats = [
            n for indices in thin.values() if len(indices) >= max(3, count * 0.5) for n in indices
        ]
        if repeats:
            text_count -= len(repeats)
            # A price, a short title or a page number can accompany the watermark.
            weak = {n for n in sample if len(norm(pages.get(str(n + 1)))) < 90}
            missing = sorted(set(missing) | weak | (set(repeats) if catalog else set()))
        ocr = {}
        grids = {}
        fault = None
        if missing and (
            catalog
            or illegible
            or text_count < count * 0.8
            or not any(len(norm(t)) >= 25 for t in list(pages.values())[:3])
        ):
            try:
                ocr = ocr_pages(doc, missing, cache, cfg["verify"], grids if catalog else None)
            except (TimeoutError, OSError, RuntimeError) as e:
                fault = str(e)
            if not ocr:
                fault = fault or ("文字层乱码且 OCR 不可用" if illegible else "无文字层且 OCR 不可用")
            elif any(n in illegible and not norm(ocr.get(n)) for n in missing):
                fault = "文字层乱码且部分抽查页 OCR 未识别"
            for n, value in ocr.items():
                if len(norm(value)) > len(norm(pages.get(str(n + 1), ""))):
                    pages[str(n + 1)] = value
        texts = "\n".join(pages.values())
        if (
            not catalog
            and count >= 10
            and not isbns(texts)
            and "华东师大" in texts
            and cfg["verify"]["ocr"]
        ):
            extra = sorted({0, 1, 2, 3, count - 1, count - 2} - set(ocr))
            if extra and ocr_info()["available"]:
                try:
                    additional = ocr_pages(doc, extra, cache, cfg["verify"])
                    for index, value in additional.items():
                        if value:
                            pages[str(index + 1)] = pages.get(str(index + 1), "") + "\n" + value
                    ocr.update(additional)
                    texts = "\n".join(pages.values())
                except (TimeoutError, RuntimeError, OSError) as ex:
                    fault = str(ex)
        problem = bool(
            sizes or len(duplicate) >= max(2, count // 12) or len(blank) >= max(3, count // 8)
        )
        edition = [date for line in pages.values() for date in EDITION.findall(norm(line))]
        edition.extend(
            date for rows in imprint.values() for row in rows for date in EDITION.findall(row)
        )
        barcode = barcode_isbn(doc[-1]) if not catalog and count >= 8 else []
        if not catalog and count >= 8 and doc[0].rect.width > doc[0].rect.height:
            # 整幅封套有时在第一页，左侧为封底。
            barcode = list(dict.fromkeys(barcode_isbn(doc[0]) + barcode))
        return {
            "pages": count,
            "landscape_pages": sum(1 for page in doc if page.rect.width > 1.18 * page.rect.height),
            "text_pages": text_count,
            "type": "scan" if text_count + len(illegible) < count * 0.2 else "text",
            "illegible_text_pages": [n + 1 for n in sorted(illegible)],
            "blank": blank,
            "duplicates": duplicate,
            "sizes": sizes,
            "blocking": problem,
            "ocr_error": fault,
            "ocr_pages": [i + 1 for i in ocr],
            "isbn": list(dict.fromkeys(isbns(texts) + barcode)),
            "barcode_isbn": barcode,
            "edition": list(dict.fromkeys(edition)),
            "imprint_lines": imprint,
            "watermark_only_pages": len(repeats),
            "completeness": "疑似异常" if problem else "未发现阻断异常，完整性未独立证实",
            "sample": pages,
            "grids": grids,
            "advice": advise(pages, cfg.get("ai", {})),
        }


def ocr_references(raw, count):
    """OCR 常把目录页码列单独分行。须同时看到条目、多个带引导符的页码及递增顺序。"""
    lines = [norm(s) for s in raw.splitlines()]
    headings = sum(
        bool(re.search(r"第[一二三四五六七八九十\d]+[章节]|^\d+单元|^附录|^本章自我评价|^活动记录", s))
        for s in lines
    )
    if headings < 2 or not 8 <= count <= 300:
        return []
    beyond = []
    leaders = 0
    for s in lines:
        if not (m := re.fullmatch(r"([…·.。乛一]{0,10})(\d{2,3})[一]?", s)):
            continue
        number = int(m[2])
        if count + 2 < number <= min(799, count * 4) and (not beyond or number > beyond[-1]):
            beyond.append(number)
            leaders += bool(m[1])
    return beyond if len(beyond) >= 3 and leaders >= 2 else []


def example_values(raw, numbers):
    """一图一文重复列举的数据，不能只因紧接目录就算作书末页码。"""
    if len(numbers) < 4 or re.search(r"目\s*录|(?:\.{3,}|…{2,}|!{3,})[^\S\n]*\d+[^\S\n]*$", raw, re.M):
        return False
    values = {int(line.strip()) for line in raw.splitlines() if re.fullmatch(r"\s*\d{1,3}\s*", line)}
    if not set(numbers) <= values:
        return False
    # 图中的独立数字还须在本页正文以连续、逗号分隔的数值再次出现。
    compact = re.sub(r"\s+", "", raw)
    return any(
        set(numbers) <= set(map(int, re.split("[,、]", m[0])))
        for m in re.finditer(r"(?<!\d)\d{1,3}(?:[,、]\d{1,3}){3,}(?!\d)", compact)
    )


def toc_warnings(ev):
    """目录页明确指向超出本文件的印刷页时提示，不自动认定缺失哪一页。"""
    count = ev["pages"]
    # 对开版每张 PDF 页面可能对应两个印刷页，不能由印刷页码直接推断缺页。
    if ev.get("landscape_pages", 0) > count * 0.8:
        count *= 2
    result = []
    after_toc = 0
    for n in range(1, min(count + 1, 12)):
        raw = unicodedata.normalize("NFKC", ev.get("sample", {}).get(str(n), ""))
        if n in ev.get("ocr_pages", []) and (numbers := ocr_references(raw, count)):
            result.append({"page": n, "printed": numbers, "basis": "OCR 目录独立页码列"})
            continue
        if re.search(r"目\s*录", raw[:150]):
            after_toc = n + 3
        if n > after_toc and not (len(re.findall(r"\.{3,}|…{2,}|!{3,}", raw)) >= 3):
            continue
        # Check the end of each line once. Broken PDF font mappings sometimes
        # generate thousands of spaces and leaders between two short words.
        refs = []
        for line in raw.splitlines():
            line = line.rstrip()
            if not (p := re.search(r"(?<!\d)\d{1,3}$", line)):
                continue
            prefix = line[: p.start()]
            if (
                not prefix.strip()
                or prefix.rstrip().endswith("...")
                or re.search(r"[ …!·]{2}$", prefix)
                or prefix.rstrip().endswith(("!!", "··"))
            ):
                refs.append(int(p[0]))
        beyond = sorted(set(x for x in refs if count + 2 < x < 800))
        if len(beyond) >= 2:
            if n not in ev.get("ocr_pages", []) and example_values(raw, beyond):
                continue
            if n in ev.get("ocr_pages", []) and any(
                proof.get("page") == n
                and proof.get("detected") == beyond
                and proof.get("operator")
                and proof.get("printed")
                and max(proof["printed"]) <= count
                for proof in ev.get("toc_readback", [])
            ):
                continue
            result.append({"page": n, "printed": beyond})
    return result


def printed_conflict(ev):
    """Compare a named final section with the *printed* folio sequence.

    Front matter can make a missing or misnumbered end section fit within the
    PDF page count. Require three consecutive folios and an explicit contents
    label. A discrepancy alone does not prove that the document is an excerpt.
    """
    count = ev["pages"]
    if count < 8 or ev.get("landscape_pages", 0) > count * 0.8:
        return None
    sample = ev.get("sample", {})
    folios = []
    for n in range(count - 2, count + 1):
        lines = sample.get(str(n), "").rstrip().splitlines()
        footer = norm(lines[-1]) if lines else ""
        match = re.fullmatch(
            r"([^\n]{0,48}?)(?<!\d)([1-9]\d{0,2})(?:[\u4e00-\u9fff]{1,24}出版社)?", footer
        )
        if not match:
            return None
        folios.append(int(match[2]))
    last = folios[-1]
    if folios != [last - 2, last - 1, last] or not 0 <= count - last <= 32:
        return None
    label = match[1]
    if label not in ("附录", "索引", "后记", "参考文献", "术语表", "词汇表", "参考答案"):
        return None
    through = 0
    for n in range(1, min(12, count - 2)):
        raw = unicodedata.normalize("NFKC", sample.get(str(n), ""))
        if re.search(r"目\s*录", raw[:150]):
            through = n + 3
        if n > through:
            continue
        for line in raw.splitlines():
            if not norm(line).startswith(label):
                continue
            ref = re.search(
                r"[ .…·]{2}([1-9]\d{0,2})\s*(?:[\u4e00-\u9fff]{1,24}出版社)?$", line.rstrip()
            )
            if ref and int(ref[1]) > last:
                return dict(section=label, page=n, expected=int(ref[1]), observed=last, last_page=count)
    return None


def apply_analysis(v, sha, ev, term):
    asset = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    structural_issue = ev["blocking"] and not (ev.get("printed_conflict") or ev.get("toc_warnings"))
    if v.scalar(
        """SELECT 1 FROM acquisition a JOIN candidate c ON c.id=a.candidate_id WHERE a.hash=? AND
           ((c.kind IN ('teacher','student') AND c.role IN ('full','excerpt')) OR
            (c.kind IN ('exercise','atlas') AND c.role IN ('companion','full','excerpt')))""",
        (sha,),
    ):
        warnings = ev.get("visual_toc") or toc_warnings(ev)
        if warnings:
            ev["toc_warnings"] = warnings
            ev["blocking"] = True
            ev["completeness"] = "目录页码超出文件页数，疑似节选或缺页"
            v.issue(
                "excerpt",
                ev["completeness"],
                sha=sha,
                severity=1,
                expected=warnings,
                observed=ev["pages"],
            )
            v.sql(
                "UPDATE review SET state='superseded',updated=? WHERE category='identity' AND hash=? AND state='open'",
                (now(), sha),
            )
            v.sql(
                """UPDATE acquisition SET role='excerpt' WHERE hash=? AND (role='full' OR
                   (role='companion' AND candidate_id IN (SELECT id FROM candidate WHERE kind IN ('exercise','atlas'))))""",
                (sha,),
            )
            v.sql(
                """UPDATE candidate SET role='excerpt' WHERE id IN (SELECT candidate_id FROM acquisition WHERE hash=?)
                   AND (role='full' OR (role='companion' AND kind IN ('exercise','atlas')))
                   AND NOT EXISTS(SELECT 1 FROM acquisition a WHERE a.candidate_id=candidate.id AND a.role IN ('full','companion'))""",
                (sha,),
            )
            v.sql(
                """UPDATE asset_link SET role='excerpt' WHERE hash=? AND manual=0 AND (role='full'
                   OR (role='companion' AND candidate_id IN (SELECT id FROM candidate WHERE kind IN ('exercise','atlas'))))""",
                (sha,),
            )
        elif gap := printed_conflict(ev):
            ev["printed_conflict"] = gap
            ev["blocking"] = True
            ev["completeness"] = "目录与末页印刷页码不符，待核排版或缺页"
            v.issue(
                "pages",
                ev["completeness"],
                sha=sha,
                severity=1,
                expected={gap["section"]: gap["expected"]},
                observed=gap["observed"],
                pages=[gap["page"], gap["last_page"]],
                suggestion="对照同版目录和末页，确认是否有后续分卷、排版错误或缺页",
            )
    v.sql(
        "UPDATE asset SET evidence=?,blocking=?,checked=? WHERE hash=?",
        (dump(ev), int(ev["blocking"]), now(), sha),
    )
    v.add(
        "assessment",
        id=uid(),
        hash=sha,
        checked=now(),
        rule="pdf.content",
        state="review" if ev["blocking"] else "passed",
        evidence=dump({k: val for k, val in ev.items() if k not in ("sample", "grids")}),
        run_id=v.run_id,
    )
    if structural_issue:
        v.issue(
            "pages",
            "页面尺寸、重复或空白异常，核实缺页",
            sha=sha,
            severity=1,
            pages=ev["blank"],
            repeated=ev["duplicates"],
            sizes=ev["sizes"],
        )
    if ev["ocr_error"]:
        v.enqueue("ocr", term, sha, priority=8)
    v.event("asset.analyzed", asset["id"], blocking=ev["blocking"], ocr_pending=bool(ev["ocr_error"]))


def analyze(v, sha, term, *, prepared=None):
    asset = v.one("SELECT * FROM asset WHERE hash=?", (sha,))
    catalog = bool(v.scalar("SELECT 1 FROM acquisition WHERE hash=? AND role='catalog'", (sha,)))
    ev = (
        prepared.result()
        if prepared is not None
        else inspect_pdf(v.file(asset["path"]), v.home / "cache", v.cfg, catalog)
    )
    if asset.get("evidence"):
        from .storage import parse

        previous = parse(asset["evidence"])
        for field in ("visual_toc", "toc_readback", "example_readback"):
            if previous.get(field):
                ev[field] = previous[field]
    apply_analysis(v, sha, ev, term)
    return ev


def read_chapter(path, sha, cache, options):
    """工作进程只读原件。数据库、复核结论和报告全部由主进程写入。"""
    if digest(path) != sha:
        raise ValueError("预读原件校验不符")
    return inspect_pdf(path, cache, {"verify": options, "ai": {"enabled": False}}, False)


def spawn_ready():
    """Windows 控制台入口可能是带 __main__.py 的 zip 启动器，子进程按模块导入。"""
    import __main__

    script = Path(getattr(__main__, "__file__", "") or "")
    spec = getattr(__main__, "__spec__", None)
    return script.is_file() or (
        getattr(spec, "name", "") == "__main__"
        and script.name == "__main__.py"
        and script.parent.suffix.lower() == ".exe"
        and script.parent.is_file()
    )


def analysis_jobs(v, queue):
    """对分章包和社区材料的大批量初检预读。每批至多保留两组工作进程的结果。"""
    from concurrent.futures import ProcessPoolExecutor
    from itertools import batched
    from multiprocessing import get_context

    options = v.cfg["verify"]
    workers = min(
        4,
        int(options.get("analysis_workers", 3)),
        max(1, (os.cpu_count() or 1) // 2),
        (psutil.virtual_memory().available // MIB - 2048) // (512 + max(1, options.get("ocr_mib", 768))),
    )
    if (
        workers < 2
        or v.cfg.get("ai", {}).get("enabled")
        or sum(j["kind"] == "analyze" for j in queue) < 6
        or not spawn_ready()
    ):
        for job in queue:
            yield job, None
        return
    paths = {}
    for j in queue:
        if j["kind"] != "analyze":
            continue
        path = v.scalar(
            """SELECT path FROM asset WHERE hash=? AND technical='passed'
            AND format='pdf' AND EXISTS(SELECT 1 FROM acquisition WHERE hash=asset.hash)
            AND NOT EXISTS(SELECT 1 FROM acquisition ac JOIN candidate c ON c.id=ac.candidate_id
                           WHERE ac.hash=asset.hash AND ac.role!='chapter' AND c.access!='community')""",
            (j["ref"],),
        )
        if path:
            paths[j["id"]] = v.file(path)
    if len(paths) < 6:
        for job in queue:
            yield job, None
        return
    with ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn")) as pool:
        for group in batched(queue, workers * 2):
            v.room()
            pending = {
                j["id"]: pool.submit(read_chapter, paths[j["id"]], j["ref"], v.home / "cache", options)
                for j in group
                if j["id"] in paths
            }
            for job in group:
                yield job, pending.get(job["id"])


def verify_all(v, repair=True):
    from .archive import object_path, seal_object

    report = {"at": now(), "checked": 0, "corrupt": 0, "repaired": 0, "errors": []}
    for a in v.sql("SELECT * FROM asset WHERE technical IS NOT 'retired' ORDER BY hash"):
        path = v.file(a["path"])
        good = (
            a["path"] == object_path(a["hash"], a["format"])
            and path.is_file()
            and path.stat().st_size == a["bytes"]
            and digest(path) == a["hash"]
        )
        report["checked"] += 1
        restored = None
        if not good:
            report["corrupt"] += 1
            if repair:
                from .backup import repair_object

                restored = repair_object(v, dict(a))
            if restored:
                report["repaired"] += 1
            else:
                report["errors"].append(a["id"])
                v.issue(
                    "integrity",
                    "对象缺失或与哈希不一致，需要完好副本",
                    sha=a["hash"],
                    severity=0,
                    scan=report["at"],
                )
                v.sql(
                    """UPDATE job SET state='queued',error=NULL,next_check=NULL WHERE ref IN
                    (SELECT candidate_id FROM acquisition WHERE hash=?) AND kind IN ('download','media')""",
                    (a["hash"],),
                )
            v.event("asset.repaired" if restored else "asset.damaged", a["id"], sha256=a["hash"])
        state = "passed" if (good or restored) else "failed"
        if state == "passed":
            seal_object(v, a["hash"], a["format"])
        v.sql("UPDATE asset SET technical=?, checked=? WHERE hash=?", (state, now(), a["hash"]))
        v.add(
            "integrity_scan",
            id=uid(),
            at=report["at"],
            hash=a["hash"],
            result=state,
            repair=restored,
            evidence="sha256+bytes",
        )
        if report["checked"] % 100 == 0:
            v.db.commit()
    v.setmeta("last_scan", report["at"])
    atomic(v.home / "manifests/integrity.json", dump(report))
    v.db.commit()
    return report
