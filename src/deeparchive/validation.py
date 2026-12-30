"""用本机的锁定环境验证交付。验证凭据保存在受测资料库或隔离临时目录。"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pymupdf as fitz
from defusedxml.ElementTree import parse as read_xml

from . import acceptance, backup, demo, gitcheck, query, reports, shelf
from .storage import (
    ROOT,
    ConfigurationError,
    Pause,
    Vault,
    atomic,
    digest,
    dump,
    location,
    now,
    safe_root,
)

REQUIRED = {f"A{n:02d}" for n in range(1, 25)}


def drill(work):
    with Vault(work / "独立演练 主库") as original:
        ids, expected = demo.fixture(original, True)
        manifest = original.all("SELECT id,hash,path FROM asset ORDER BY id")
        decisions = original.all("SELECT * FROM decision ORDER BY id")
        snap = backup.backup(original, work / "独立演练 备份", True)
    dest = work / "全新 恢复目录"
    backup.restore(snap["location"], dest, snap["id"])
    with Vault(dest, True) as restored:
        if restored.scalar("PRAGMA integrity_check") != "ok" or restored.one("PRAGMA foreign_key_check"):
            raise ConfigurationError("还原数据库校验失败")
        if manifest != restored.all(
            "SELECT id,hash,path FROM asset ORDER BY id"
        ) or decisions != restored.all("SELECT * FROM decision ORDER BY id"):
            raise ConfigurationError("还原索引或复核记录不符")
        lib = query.Library(restored)
        if (
            demo.expected(lib.coverage(), True) != demo.expected(expected, True)
            or not lib.items[ids["T1"]]["verified_pdf"]
        ):
            raise ConfigurationError("还原统计不符")
        rendered = 0
        for doc in manifest:
            with fitz.open(shelf.pdf_path(restored, doc["id"])) as book:
                if book[1].get_pixmap(matrix=fitz.Matrix(0.25, 0.25)).width > 1:
                    rendered += 1
        if not rendered or rendered != len(manifest) or not restored.file("shelf/index.html").is_file():
            raise ConfigurationError("还原书架或原件不完整")
        return {
            "at": now(),
            "scope": "独立合成临时库，包含原件，全新目录恢复",
            "objects": rendered,
            "rendered": rendered,
            "decisions": len(decisions),
            "database": "ok",
            "verified_pdf": lib.coverage()["verified_pdf"],
        }


def offline_proof(v):
    """在无外部网络的浏览器上下文检索书架，校验相对链接和本机 PDF 正文。"""
    from playwright.sync_api import sync_playwright

    lib = query.Library(v)
    docs = acceptance.representatives(v, lib)
    receipt = {
        "uuid": v.uuid,
        "at": now(),
        "success": False,
        "scope": "本地文件模式，浏览器上下文离线，未更改 Windows 网络设置",
        "items": [],
    }
    if v.meta("demo") or {x["kind"] for x in docs} != {"student", "teacher", "standard"}:
        receipt["reason"] = "缺少可实测的正式三类样本"
        return receipt
    view = shelf.rebuild(v, lib, query.status(v, lib))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge",
            headless=True,
            args=[
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--no-first-run",
            ],
        )
        page = browser.new_page(offline=True)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "request",
            lambda r: errors.append("外部请求") if r.url.startswith(("http:", "https:")) else None,
        )
        page.set_default_timeout(20000)
        page.goto(view.as_uri(), timeout=40000)
        if page.evaluate("navigator.onLine"):
            raise ConfigurationError("离线浏览器环境未生效")
        if v.meta("priority.enabled") == "1" and v.meta("priority.build"):
            main = v.one(
                "SELECT p.hash,a.pages FROM priority_books p JOIN asset a ON p.hash=a.hash ORDER BY p.hash LIMIT 1"
            )
            if not main:
                raise ConfigurationError("尚无可实测的主科整册")
            page.locator("#search").fill(main["hash"])
            href = page.locator('#grid a[href$=".pdf"]').first.get_attribute("href")
            path = (view.parent / href).resolve()
            if (
                path != v.file(v.scalar("SELECT path FROM asset WHERE hash=?", (main["hash"],)))
                or digest(path) != main["hash"]
            ):
                raise ConfigurationError("主科书架链接或摘要不符")
            with fitz.open(path) as book:
                page_num = book.page_count // 2
                img = book[page_num].get_pixmap(matrix=fitz.Matrix(0.5, 0.5), colorspace=fitz.csGRAY)
                if len(book) != main["pages"] or min(img.samples, default=255) > 247:
                    raise ConfigurationError("主科正文核读失败")
            receipt["priority"] = dict(
                build=v.meta("priority.build"), sha256=main["hash"], pages=main["pages"], link=href
            )
            page.locator('a[href$="shelf/archive.html"]').click()
            page.wait_for_url(v.file("shelf/archive.html").as_uri())
        page.check("#hasPdf")
        for item in docs:
            words = item["isbn"] or item["title"]
            if "七年级上册" in item["title"] and "数学" in item["title"]:
                words = "七年级 数学 上册"
            found = lib.search({"q": words, "has_pdf": True}, limit=200)
            if item["id"] not in {r["id"] for r in found["items"]}:
                raise ConfigurationError("检索未返回原件对应的书目")
            page.locator("#q").fill(words)
            page.locator("#results .booktitle").filter(has_text=item["title"]).first.click()
            href = page.locator('#drawerBody a[href$="' + item["filename"] + '"]').first.get_attribute(
                "href"
            )
            page.keyboard.press("Escape")
            p = shelf.pdf_path(v, item["object_id"])
            if (view.parent / href).resolve() != p:
                raise ConfigurationError("书架链接与本地记录不一致")
            with fitz.open(p) as book:
                n = item["rendered_page"]
                pix = book[n - 1].get_pixmap(matrix=fitz.Matrix(0.6, 0.6), colorspace=fitz.csGRAY)
                if min(pix.samples, default=255) > 247 or len(book) != item["pages"]:
                    raise ConfigurationError("正文渲染未通过")
            receipt["items"].append(
                {
                    "query": words,
                    "title": item["title"],
                    "id": item["id"],
                    "object": item["object_id"],
                    "sha256": digest(p),
                    "rendered_page": n,
                    "pages": item["pages"],
                    "link": href,
                }
            )
        browser.close()
    receipt["success"] = not errors and len(receipt["items"]) == len(docs)
    if errors:
        receipt["reason"] = errors[:3]
    return receipt


def collect(work):
    evidence = {
        "at": now(),
        "code_version": acceptance.code_version(),
        "windows": os.name == "nt",
        "cases": [],
        "passed": False,
        "failed": True,
        "commands": [],
        "git_check": False,
    }

    def run(*parts):
        result = subprocess.run(
            parts,
            cwd=ROOT,
            env={**os.environ, "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never", "PYTHONUTF8": "1"},
        )
        line = " ".join(str(x) if not isinstance(x, Path) else x.name for x in parts[1:]).replace(
            str(work), "<临时目录>"
        )
        evidence["commands"].append(
            {"command": Path(parts[0]).name + " " + line, "exit_code": result.returncode}
        )
        return result.returncode

    python = sys.executable
    xml = work / "junit.xml"
    try:
        results = [
            run(python, "-m", "ruff", "check", "."),
            run(python, "-m", "ruff", "format", "--check", "."),
            run(python, "-m", "pytest", "-q", "--tb=short", "--junitxml=" + str(xml)),
        ]
        failed = []
        cases = set()
        names = set()
        if xml.is_file():
            for case in read_xml(xml).iter("testcase"):
                name = case.get("name", "")
                if any(case.find(n) is not None for n in ("skipped", "error", "failure")):
                    failed.append(name)
                    continue
                m = re.match(r"test_(A\d\d)_", name)
                if m:
                    cases.add(m[1])
                names.add(name)
        evidence.update(
            cases=sorted(cases),
            failed_tests=failed,
            test_count=len(names),
            clean_install="A01" in cases,
            offline_report=any(name.startswith("test_A20_offline_") for name in names),
            scripts="A12" in cases,
            api=any(name.startswith("test_A20_reader_") for name in names),
        )
        results.append(run(python, "-m", "deeparchive.cli", "demo", "--no-open", "--to", work / "演示"))
        revision = gitcheck.revision(ROOT) if (ROOT / ".git").exists() else ""
        check = gitcheck.check(ROOT, history="HEAD" if revision else None)
        evidence["git_check"] = bool(check["passed"] and check["checks"] > 0)
        evidence["commands"].append(
            {
                "command": "deeparchive git-check" + (" --history HEAD" if revision else ""),
                "exit_code": 0 if check["passed"] else 3,
            }
        )
        if check["errors"]:
            print(dump(check["errors"]))
        evidence["restore_test"] = drill(work)
        if (
            any(results)
            or failed
            or not REQUIRED.issubset(cases)
            or not all(
                evidence[x]
                for x in ("windows", "clean_install", "scripts", "offline_report", "api", "git_check")
            )
        ):
            evidence["reason"] = "检查未全部通过。请核对测试结果、Windows 环境和仓库检查。"
        elif evidence["code_version"] != acceptance.code_version():
            evidence["reason"] = "执行过程中代码发生变化，请重新验证。"
        else:
            evidence.update(passed=True, failed=False)
    except Exception as exc:
        evidence["reason"] = type(exc).__name__ + " " + str(exc)[:350]
    evidence["ended"] = now()
    return evidence


def validate(home=None, real=False):
    with tempfile.TemporaryDirectory(prefix="DeepArchive 验收 ", ignore_cleanup_errors=True) as tmp:
        evidence = collect(safe_root(tmp))
    if not real:
        folder = safe_root(tempfile.mkdtemp(prefix="DeepArchive 验证结果 "))
        with Vault(folder) as isolated:
            isolated.setmeta("term", demo.TERM)
            atomic(isolated.file("state/validation.json"), dump(evidence))
            record = acceptance.acceptance(isolated)
            acceptance.write_acceptance(folder, record)
        print("离线软件验证文件", folder / "acceptance.json")
    else:
        with Vault(location(home)) as v:
            if not v.meta("term") or v.meta("demo"):
                raise ConfigurationError("须选择已初始化的正式资料库")
            atomic(v.file("state/validation.json"), dump(evidence))
            if evidence["passed"]:
                try:
                    proof = offline_proof(v)
                except Exception as exc:
                    proof = {
                        "at": now(),
                        "success": False,
                        "uuid": v.uuid,
                        "reason": type(exc).__name__ + " " + str(exc)[:500],
                    }
                atomic(v.file("state/offline-check.json"), dump(proof))
                if not proof["success"]:
                    print("本机断网验收待完成", proof.get("reason"))
            reports.report(v)
            path = v.file("reports/latest/acceptance.json")
            record = json.loads(path.read_text("utf-8"))
            print("正式验收文件", path)
    print("软件验证", len(evidence["cases"]), "组", evidence.get("reason", "通过"))
    for k, item in record["results"].items():
        if real or k == "software":
            print(item["title"], acceptance.STATES[item["status"]])
    if not evidence["passed"]:
        return 1
    return 2 if real and any(d["status"] != "passed" for d in record["results"].values()) else 0


def main():
    p = argparse.ArgumentParser(description="离线核验本项目")
    p.add_argument("--real", action="store_true")
    p.add_argument("--home")
    args = p.parse_args()
    try:
        if args.real and not (location(args.home) / "db/archive.sqlite3").is_file():
            raise ConfigurationError("未找到已初始化的资料库")
        return validate(args.home, args.real)
    except (Pause, ConfigurationError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 4 if isinstance(exc, Pause) else 3


if __name__ == "__main__":
    sys.exit(main())
