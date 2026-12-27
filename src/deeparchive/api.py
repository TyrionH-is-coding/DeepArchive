"""仅回环。读者令牌与本机会话隔离，资料预览只按对象 ID 提供。"""

import copy
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from . import engine, review, shelf
from .query import CursorExpired, Library, _asset, status
from .storage import ConfigurationError, Pause, Vault, atomic, dump, now, parse, space, token_path


def _safe_text(text):
    if not isinstance(text, str):
        return text
    if re.search(r"(?:https?://|[a-zA-Z]:[\\/]|\\\\|(?<!\w)/(?:Users|home|mnt|tmp)/)", text):
        return "本地记录，详情请在管理页查看"
    return text[:600]


def _fields(data, names):
    return {k: _safe_text(data.get(k)) for k in names.split()}


def reader_item(item, full=False):
    data = _fields(
        item,
        "id title kind scope stage system grade subject volume module series publisher author isbn edition printing printed_term standard_year revision_year variant course language medium total access check match companion pending has_pdf arrived original_pdf verified verified_pdf missing_parts sections set_complete",
    )
    data["evidence"] = [
        _fields(e, "source_id row_id snapshot_id term region layer counted code approval page locator")
        for e in item["evidence"]
    ]
    if full:
        data["files"] = [
            _fields(
                f,
                "id source_id name hash format pages bytes role part total original technical match acquired blocking integrity style",
            )
            for f in item["files"]
        ]
        data["issues"] = [_fields(x, "id category severity state reason") for x in item["reviews"]]
        data["attempts"] = [_fields(x, "term state error next_check updated") for x in item["attempts"]]
        data["versions"] = [
            {"missing": x["missing"], "missing_pdf": x["missing_pdf"], "verified_pdf": x["verified_pdf"]}
            for x in item["versions"]
        ]
    return data


def _uuid(value):
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise ConfigurationError("ID 格式错误")


def _same(a, b):
    return (
        isinstance(a, str)
        and isinstance(b, str)
        and bool(a and b)
        and hmac.compare_digest(a.encode(), b.encode())
    )


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, home, port=8765, *, offline=False):
        self.offline = offline
        self.home = home
        self.reader = token_path(home, "reader").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", self.reader):
            raise ConfigurationError("本库只读令牌格式异常，已停止启动接口")
        admin_file = token_path(home, "admin")
        self._read_guard = threading.Lock()
        self._watch = None
        self._cached = None
        self._generation = None
        self.admin = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        self.guard = threading.Lock()
        self.worker = None
        self.stopping = threading.Event()
        self.scheduled = threading.Event()
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = "http://127.0.0.1:" + str(self.server_address[1])
        self.entry = self.origin + "/#admin=" + self.admin
        try:
            atomic(admin_file, self.admin)
        except Exception:
            self.server_close()
            raise

    def library(self, v):
        """只缓存一份书目投影。每次核对 SQLite 提交代次和磁盘上的原件状态。"""
        with self._read_guard:
            if self._watch is None:
                # data_version 只可在同一连接前后比较。这个只读连接不持有长事务。
                self._watch = sqlite3.connect(
                    v.path.as_uri() + "?mode=ro", uri=True, check_same_thread=False
                )

            def version():
                return self._watch.execute("PRAGMA data_version").fetchone()[0]

            initial = version()
            seq = v.scalar("SELECT coalesce(max(seq),0) FROM change_event")
            stamp = (v.uuid, initial, seq)
            objects = _asset(v)
            if (
                self._cached is not None
                and stamp == self._generation
                and self._cached.objects == objects
                and version() == initial
            ):
                lib = copy.copy(self._cached)
                lib.v, lib.at = v, now()
                return lib
            lib = Library(v, objects=objects)
            if version() == initial:
                self._cached = copy.copy(lib)
                self._cached.v = None
                self._generation = stamp
            return lib

    def request_action(self, data):
        if data.get("action") not in ("pause", "resume", "retry", "ingest", "decide", "undo"):
            raise ConfigurationError("不支持的操作")
        ident = engine.submit(self.home, data)
        with self.guard:
            self.scheduled.set()
            if not self.worker or not self.worker.is_alive():
                self.worker = threading.Thread(
                    target=self.execute_queue, name="deep-archive-writer", daemon=True
                )
                self.worker.start()
        return ident

    def execute_queue(self):
        while not self.stopping.is_set():
            try:
                self.scheduled.clear()
                with Vault(self.home) as v:
                    results = engine.consume(v)
                    actions = {r["action"] for r in results if r.get("ok")}
                    if actions.intersection({"resume", "retry"}) and v.meta("paused") != "1":
                        engine.pipeline(v, v.meta("term"), resume=False, offline=self.offline)
                    elif "ingest" in actions and any(
                        not r.get("result", {}).get("dry_run", True) for r in results
                    ):
                        engine.pipeline(v, v.meta("term"), offline=True, resume=False)
                    elif actions.intersection({"decide", "undo"}):
                        from .reports import report

                        report(v)
            except Pause:
                if any((self.home / "state/commands").glob("*.json")):
                    self.stopping.wait(0.25)
                    continue
            except Exception as exc:
                logging.getLogger("archive").error("管理请求失败 %s", type(exc).__name__)
            with self.guard:
                if not self.scheduled.is_set() and not any(
                    (self.home / "state/commands").glob("*.json")
                ):
                    self.worker = None
                    return

    def server_close(self):
        self.stopping.set()
        if self.worker and self.worker.is_alive():
            engine.submit(self.home, {"action": "pause"})
            self.worker.join(30)
        super().server_close()
        with self._read_guard:
            if self._watch is not None:
                self._watch.close()
                self._watch = None
            self._cached = None


class Handler(BaseHTTPRequestHandler):
    server_version = "DeepArchive"
    sys_version = ""
    timeout = 12

    def log_message(self, *args):
        pass

    def _headers(self, code, kind, length, *, cookie=False, more=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        if cookie:
            self.send_header(
                "Set-Cookie", "da=" + self.server.session + "; HttpOnly; Path=/admin/; SameSite=Strict"
            )
        for k, val in (more or {}).items():
            self.send_header(k, val)
        self.end_headers()

    def _json(self, data, code=200, **opts):
        body = dump(data).encode()
        self._headers(code, "application/json; charset=utf-8", len(body), **opts)
        self.wfile.write(body)

    def fail(self, code, error):
        return self._json({"error": error}, code)

    def do_OPTIONS(self):
        self.fail(405, "不允许跨域操作")

    def do_POST(self):
        # Windows 上带未读取请求体关闭连接可能发送 RST，客户端收不到明确的鉴权结果。
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            return self.fail(400, "需要唯一的请求体长度")
        try:
            n = int(self.headers["Content-Length"])
            if not 0 <= n <= 16384:
                return self.fail(413, "请求大小无效")
            self.body = self.rfile.read(n)
            if len(self.body) != n:
                return self.fail(400, "请求体不完整")
        except (ValueError, TimeoutError, ConnectionError):
            return self.fail(400, "请求体读取失败")
        self.dispatch(True)

    def do_GET(self):
        self.dispatch(False)

    def dispatch(self, post):
        try:
            addr = self.server.origin
            if self.headers.get_all("Host") != [addr[7:]]:
                return self.fail(403, "主机不匹配")
            if self.headers.get("Origin", addr) != addr or self.headers.get(
                "Sec-Fetch-Site", "none"
            ) not in ("same-origin", "none"):
                return self.fail(403, "来源不匹配")
            if post and self.headers.get("Origin") != addr:
                return self.fail(403, "缺少同源标记")
            path = urlsplit(self.path)
            if path.netloc or path.scheme or "%" in path.path or ".." in path.path or "\\" in path.path:
                return self.fail(400, "路径非法")
            q = parse_qs(path.query, keep_blank_values=True, strict_parsing=True, max_num_fields=24)
            if any(len(x) != 1 for x in q.values()):
                return self.fail(400, "参数重复")
            args = {k: x[0] for k, x in q.items()}
            route = path.path
            if route == "/" and not post:
                page = shelf.template({}, "live", "").encode()
                self._headers(200, "text/html; charset=utf-8", len(page))
                self.wfile.write(page)
                return
            if route.startswith("/v1/"):
                if post:
                    return self.fail(405, "接口只读")
                if not _same(self.headers.get("Authorization"), "Bearer " + self.server.reader):
                    return self.fail(401, "缺少或无效的只读令牌")
                with Vault(self.server.home, True) as v:
                    v.sql("BEGIN")
                    return self.reader(v, route, args)
            if not route.startswith("/admin/"):
                return self.fail(404, "不存在此端点")
            if args:
                return self.fail(400, "不接受查询参数")
            if route.startswith("/admin/pdf/") and not post:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
                if "da" not in cookies or not _same(cookies["da"].value, self.server.session):
                    return self.fail(403, "需要有效本机会话")
                with Vault(self.server.home, True) as v:
                    return self.preview(v, _uuid(route.removeprefix("/admin/pdf/")))
            if not _same(self.headers.get("X-Archive-Token"), self.server.admin):
                return self.fail(403, "管理令牌无效")
            if post:
                if route != "/admin/actions":
                    return self.fail(404, "未知写操作")
                return self.mutate()
            with Vault(self.server.home, True) as v:
                v.sql("BEGIN")
                return self.management(v, route)
        except CursorExpired:
            return self.fail(410, "游标已失效，请从第一页开始")
        except (ValueError, ConfigurationError, UnicodeError, IndexError, KeyError) as exc:
            return self.fail(
                400, str(exc)[:100] if isinstance(exc, ConfigurationError) else "参数格式不合法"
            )
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            return self.fail(500, "请求失败 " + type(e).__name__)

    def reader(self, v, route, args):
        if route == "/v1/changes":
            after = int(args.pop("after", "0"))
            limit = int(args.pop("limit", "100"))
            if args or after < 0 or not 1 <= limit <= 500:
                return self.fail(400, "非法增量筛选")
            if after > v.scalar("SELECT coalesce(max(seq),0) FROM change_event"):
                return self.fail(410, "游标超出当前快照")
            rows = v.all(
                "SELECT seq,at,kind,ref FROM change_event WHERE seq>? ORDER BY seq LIMIT ?",
                (after, limit),
            )
            return self._json(
                {
                    "changes": [_fields(r, "seq at kind ref") for r in rows],
                    "cursor": rows[-1]["seq"] if rows else after,
                }
            )
        if route == "/v1/search":
            cursor = args.pop("cursor", None)
            limit = int(args.pop("limit", "30"))
            data = self.server.library(v).search(args, cursor, limit)
            data["items"] = [reader_item(r) for r in data["items"]]
            return self._json(data)
        if route == "/v1/coverage":
            result = self.server.library(v).coverage(**args)
            result["filters"] = {k: _safe_text(x) for k, x in result["filters"].items()}
            result["unresolved"] = [
                {k: _safe_text(x) for k, x in r.items()} for r in result["unresolved"]
            ]
            return self._json(result)
        if route.startswith("/v1/items/"):
            if args:
                return self.fail(400, "不接受附加筛选")
            pieces = route.split("/")
            if len(pieces) > 5 or len(pieces) == 5 and pieces[4] != "relations":
                return self.fail(404, "资料不存在")
            ident = _uuid(pieces[3])
            row = self.server.library(v).items.get(ident)
            if not row:
                return self.fail(404, "资料不存在")
            if len(pieces) == 5:
                return self._json(
                    {
                        "id": row["id"],
                        "relations": [
                            _fields(x, "id src dst kind state evidence title other verified")
                            for x in row["relations"]
                        ],
                        "parts": [_fields(f, "id hash part total role match") for f in row["files"]],
                    }
                )
            return self._json(reader_item(row, True))
        return self.fail(404, "接口不存在")

    def management(self, v, route):
        if route == "/admin/progress":
            p = v.file("state/progress.json")
            run = v.one("SELECT id,state,started,ended FROM run ORDER BY started DESC LIMIT 1") or {}
            progress = parse(p.read_text(encoding="utf-8")) if p.exists() else {}
            if progress.get("run_id") != run.get("id"):
                progress = {}
            return self._json(
                {
                    "run": run,
                    "progress": progress,
                    "disk": space(v.home, v.cfg),
                    "paused": v.meta("paused") == "1",
                    "due": v.scalar(
                        "SELECT count(*) FROM job WHERE term=? AND state IN ('running','queued','paused')",
                        (v.meta("term"),),
                    ),
                }
            )
        if route == "/admin/data":
            lib = self.server.library(v)
            return self._json(shelf.display(v, lib, status(v, lib)), cookie=True)
        if route.startswith("/admin/review/"):
            return self._json(review.show(v, _uuid(route.removeprefix("/admin/review/"))))
        if route.startswith("/admin/results/"):
            ident = _uuid(route.removeprefix("/admin/results/"))
            p = v.file("state/results/" + ident + ".json")
            return self._json(parse(p.read_text(encoding="utf-8")) if p.exists() else {"pending": True})
        return self.fail(404, "管理入口不存在")

    def mutate(self):
        if self.headers.get_content_type() != "application/json" or self.headers.get(
            "Transfer-Encoding"
        ):
            return self.fail(415, "仅支持普通 JSON 请求")
        n = int(self.headers.get("Content-Length", 0))
        if n < 1 or n > 16384:
            return self.fail(413, "请求大小无效")
        data = json.loads(self.body)
        if not isinstance(data, dict) or any(not isinstance(x, (str, bool)) for x in data.values()):
            return self.fail(400, "非法操作参数")
        action = data.get("action")
        if action == "locate":
            if os.name != "nt":
                return self.fail(400, "仅 Windows 可用")
            with Vault(self.server.home, True) as v:
                p = shelf.pdf_path(v, _uuid(data["id"]))
            subprocess.Popen(["explorer.exe", "/select,", str(p)])
            return self._json({"opened": True})
        if action in ("decide", "undo"):
            _uuid(data["id"])
        if action == "ingest" and (
            not os.path.isabs(data.get("path", "")) or type(data.get("dry_run", False)) is not bool
        ):
            return self.fail(400, "请指定绝对本地目录")
        if data.get("id"):
            _uuid(data["id"])
        if "target" in data and data["target"]:
            _uuid(data["target"])
        job = self.server.request_action(data)
        return self._json({"queued": job}, 202)

    def preview(self, v, uid):
        try:
            p = shelf.pdf_path(v, uid)
        except ConfigurationError:
            return self.fail(404, "未找到可预览文件")
        size = p.stat().st_size
        start = 0
        end = size - 1
        code = 200
        headers = {"Accept-Ranges": "bytes", "Content-Disposition": 'inline; filename="' + uid + '.pdf"'}
        if raw := self.headers.get("Range"):
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", raw)
            if not match:
                return self.fail(416, "无效字节范围")
            start = int(match[1])
            end = min(end, int(match[2] or end))
            if start > end:
                return self.fail(416, "范围越界")
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            code = 206
        remaining = end - start + 1
        with p.open("rb") as f:
            f.seek(start)
            self._headers(code, "application/pdf", remaining, more=headers)
            while remaining:
                block = f.read(min(remaining, 1024 * 128))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)


def serve(home, port=8765, open_ui=True, *, offline=False):
    with LocalServer(home, port, offline=offline) as server:
        print(f"本机管理页 {server.origin}  读者令牌在 state/reader.token。按 Ctrl+C 关闭。", flush=True)
        if open_ui:
            webbrowser.open(server.entry)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
