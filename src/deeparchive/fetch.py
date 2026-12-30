"""受来源策略约束的 HTTP 传输。工作线程只写自己的分片，不持有数据库。"""

import hashlib
import ipaddress
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx

from .storage import Pause, atomic, digest, dump, parse, space

CHUNK = 128 * 1024


def clean(url):
    try:
        q = urlsplit(url)
        return urlunsplit((q.scheme, q.hostname or "", q.path, "", ""))
    except ValueError:
        return "[invalid]"


def allowed(url, policy):
    try:
        q = urlsplit(url)
        if (
            q.scheme not in {"http", "https"}
            or (policy.get("https_only") and q.scheme != "https")
            or not q.hostname
            or q.username is not None
            or q.password is not None
            or q.port not in (None, 443 if q.scheme == "https" else 80)
        ):
            return False
        path = unquote(q.path or "/")
        if (
            q.hostname.lower().rstrip(".").endswith((".local", ".internal", ".localhost", ".lan"))
            or "." not in q.hostname
        ):
            return False
        try:
            if not ipaddress.ip_address(q.hostname).is_global:
                return False
        except ValueError:
            if not re.fullmatch(r"[a-z0-9.-]*[a-z]{2,}", q.hostname):
                return False
        if (
            "\\" in path
            or any(c in path for c in "\r\n\0")
            or ".." in path.split("/")
            or re.search("%(?:2e|2f|5c)", path, re.I)
        ):
            return False
        if "exact_urls" in policy and url not in policy["exact_urls"]:
            return False
        if policy.get("exact_routes"):
            return (
                not q.query
                and not q.fragment
                and q.path == path
                and q.netloc == q.hostname
                and q.hostname + path in policy.get("allow", [])
            )
        return any(
            q.hostname == host.lower()
            and (path == "/" + route or path.startswith(("/" + route).rstrip("/") + "/"))
            for host, _, route in (e.partition("/") for e in policy.get("allow", []))
        )
    except (ValueError, UnicodeError):
        return False


def retry_after(value):
    if not value:
        return 0
    if value.isdigit():
        return int(value)
    try:
        return max(0, int((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()) + 1)
    except (ValueError, TypeError, OverflowError):
        return 0


@dataclass
class Response:
    status: str
    url: str
    path: Path | None = None
    sha: str = ""
    size: int = 0
    status_code: int = 0
    headers: dict = field(default_factory=dict)
    error: str = ""
    retry: int = 0
    attempts: int = 1
    transferred: int = 0
    host_limited: bool = False


def refused(response, url):
    """拒绝响应只记分类和等待时间，不保存正文、挑战标识或会话信息。"""
    code = response.status_code
    h = response.headers
    host = (
        code != 403
        or any(k in h for k in ("retry-after", "www-authenticate", "proxy-authenticate", "cf-mitigated"))
        or h.get("x-ratelimit-remaining") == "0"
    )
    if not host:
        try:
            head = next(response.iter_bytes(chunk_size=8192), b"").decode("utf8", "ignore").casefold()
            host = any(
                s in head
                for s in (
                    "captcha",
                    "rate limit",
                    "too many requests",
                    "temporarily blocked",
                    "login required",
                    "sign in to continue",
                    "验证码",
                    "登录后",
                    "频率限制",
                    "访问过于频繁",
                    "请求过于频繁",
                )
            )
        except (httpx.HTTPError, TimeoutError, OSError):
            host = True
    return Response(
        "restricted",
        url,
        status_code=code,
        error=f"HTTP {code}",
        retry=retry_after(h.get("retry-after")),
        host_limited=host,
    )


class Traffic:
    """所有工作线程共享盘空间预留、传输预算与域名锁。"""

    def __init__(self, home, cfg, max_bytes=None):
        self.home, self.cfg = home, cfg
        self.max_bytes = max_bytes
        self.total = 0
        self.reserved = {}
        self.lock = threading.RLock()
        self.domains = {}
        self.times = {}
        self.cancel = threading.Event()
        self.active = {}
        self.requests = {}

    def permit_request(self, url):
        # 同一轮的两个来源、不同编码写法或重定向可能指向同一个附件。
        address = str(httpx.URL(url).copy_with(fragment=None))
        with self.lock:
            count = self.requests.get(address, 0)
            if count >= 3:
                return False
            self.requests[address] = count + 1
            return True

    def gate(self, host):
        with self.lock:
            return self.domains.setdefault(host, threading.Lock())

    def wait(self, host, interval):
        if self.cancel.wait(max(0, self.times.get(host, 0) - time.monotonic())):
            raise Pause("用户暂停")
        self.times[host] = time.monotonic() + interval

    def reserve(self, k, n):
        with self.lock:
            free = space(self.home, self.cfg)["available"]
            other = sum(v for name, v in self.reserved.items() if name != k)
            if free <= 0 or free < other + n:
                raise Pause("磁盘预留不足")
            self.reserved[k] = n

    def claim(self, k, chunk):
        with self.lock:
            if self.cancel.is_set():
                raise Pause("用户暂停")
            self.reserve(k, max(len(chunk), self.reserved.get(k, 0)))
            permitted = (
                len(chunk)
                if self.max_bytes is None
                else max(0, min(len(chunk), self.max_bytes - self.total))
            )
            self.total += permitted
            self.reserved[k] -= permitted
            current = self.active.setdefault(k, [0, None])
            current[0] += permitted
            return permitted

    def release(self, k):
        with self.lock:
            self.reserved.pop(k, None)
            self.active.pop(k, None)


def _validator(headers):
    tag = headers.get("etag")
    return tag if tag and not tag.startswith("W/") else headers.get("last-modified")


def _transfer(client, url, policy, part, traffic, stored=None, force=False):
    start = policy.get("public_locator", url)
    meta = part.with_suffix(".resume")
    info = parse(meta.read_text(encoding="utf-8")) if meta.exists() else {}
    prev = info.get("headers", {})
    offset = part.stat().st_size if part.exists() else 0
    common = {"accept-encoding": "identity"}
    had_copy = False
    if (
        stored
        and not force
        and stored.get("path")
        and Path(stored["path"]).is_file()
        and digest(stored["path"]) == stored["hash"]
    ):
        if stored.get("reuse_until") and allowed(url, policy) and allowed(stored["final_url"], policy):
            existing = Path(stored["path"])
            return Response(
                "reused",
                stored["final_url"],
                existing,
                stored["hash"],
                existing.stat().st_size,
                headers={
                    k: v
                    for k, v in (("etag", stored.get("etag")), ("last-modified", stored.get("modified")))
                    if v
                },
                attempts=0,
            )
        if stored.get("etag"):
            common["if-none-match"] = stored["etag"]
        if stored.get("modified"):
            common["if-modified-since"] = stored["modified"]
        had_copy = True
    resume = (
        not force
        and offset
        and info.get("url") == start
        and _validator(prev)
        and prev.get("accept-ranges", "").lower() == "bytes"
        and info.get("size") == offset
        and digest(part) == info.get("hash")
    )
    if resume:
        common.update({"range": f"bytes={offset}-", "if-range": _validator(prev)})
        common.pop("if-none-match", None)
        common.pop("if-modified-since", None)
    token = part.stem
    for _ in range(7):
        if not allowed(url, policy):
            return Response("restricted", url, error="主机或路径不在来源白名单")
        host = urlsplit(url).hostname
        with traffic.gate(host):
            if not traffic.permit_request(url):
                return Response("failed", url, error="同一地址本轮已请求三次，等待下次复查", attempts=0)
            traffic.wait(host, max(traffic.cfg["network"]["interval"], policy.get("interval", 0)))
            with client.stream("GET", url, headers=common) as r:
                code = r.status_code
                headers = {
                    k: r.headers[k]
                    for k in (
                        "etag",
                        "last-modified",
                        "accept-ranges",
                        "content-type",
                        "content-disposition",
                        "content-length",
                    )
                    if k in r.headers
                }
                if code in (301, 302, 303, 307, 308):
                    if not r.headers.get("location"):
                        return Response("failed", url, error="跳转无位置")
                    url = urljoin(url, r.headers["location"])
                    continue
                if code == 304:
                    if had_copy and not resume:
                        return Response(
                            "reused",
                            url,
                            Path(stored["path"]),
                            stored["hash"],
                            Path(stored["path"]).stat().st_size,
                            code,
                            headers,
                        )
                    return Response("restart", url, error="304 无完好副本")
                if code in (401, 403, 407, 451):
                    return refused(r, url)
                if code in (404, 410):
                    return Response("gone", url, status_code=code, error=f"HTTP {code}")
                if code in (408, 429) or code >= 500:
                    delay = retry_after(r.headers.get("retry-after"))
                    if delay:
                        traffic.times[host] = max(traffic.times.get(host, 0), time.monotonic() + delay)
                    return Response("retry", url, status_code=code, error=f"HTTP {code}", retry=delay)
                if code == 416:
                    return Response("restart", url, error="续传范围失效")
                if code not in (200, 206):
                    return Response("failed", url, status_code=code, error=f"HTTP {code}")
                remaining = (
                    int(headers["content-length"])
                    if headers.get("content-length", "").isdigit()
                    and not r.headers.get("content-encoding")
                    else None
                )
                expected = remaining
                sha = hashlib.sha256()
                if code == 206:
                    cr = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("content-range", ""))
                    if (
                        not resume
                        or not cr
                        or int(cr[1]) != offset
                        or int(cr[2]) + 1 != int(cr[3])
                        or (remaining is not None and int(cr[3]) != remaining + offset)
                        or _validator(prev) != _validator(headers)
                        or r.headers.get("content-encoding")
                        or (info.get("expected") is not None and info["expected"] != int(cr[3]))
                    ):
                        return Response("restart", url, error="续传验证器或 Content-Range 不匹配")
                    expected = int(cr[3])
                    with part.open("rb") as old:
                        while chunk := old.read(CHUNK):
                            sha.update(chunk)
                    if sha.hexdigest() != info["hash"]:
                        return Response("restart", url, error="历史分片损坏")
                else:
                    offset = 0
                traffic.reserve(token, remaining or 0)
                with traffic.lock:
                    traffic.active[token] = [0, remaining]
                size = offset
                try:
                    with part.open("ab" if offset else "wb") as out:
                        for chunk in r.iter_bytes(CHUNK):
                            n = traffic.claim(token, chunk)
                            if n:
                                out.write(chunk[:n])
                                sha.update(chunk[:n])
                                size += n
                            if n != len(chunk):
                                raise Pause("达到本次传输预算")
                finally:
                    atomic(
                        meta,
                        dump(
                            dict(
                                url=start,
                                headers=headers,
                                size=size,
                                hash=sha.hexdigest(),
                                expected=expected,
                            )
                        ),
                    )
                if not size or (expected is not None and size != expected):
                    return Response("retry", url, error="传输长度不符")
                return Response(
                    "saved", url, part, sha.hexdigest(), size, code, headers, transferred=size - offset
                )
    return Response("restricted", url, error="跳转层数超限")


def transfer(client, url, policy, part, traffic, stored=None):
    force = False
    tries = min(3, max(1, traffic.cfg["network"]["retries"]))
    try:
        for i in range(tries):
            try:
                result = _transfer(client, url, policy, part, traffic, stored, force)
            except (httpx.HTTPError, TimeoutError) as e:
                result = Response("retry", url, error=type(e).__name__)
            except Pause as e:
                result = Response("paused", url, error=str(e))
            except OSError as e:
                result = Response(
                    "paused" if e.errno == 28 else "failed", url, error=f"磁盘 I/O {e.errno}"
                )
            if result.attempts:
                result.attempts = i + 1
            elif i:
                result.attempts = i
            if result.status not in {"retry", "restart"} or i + 1 == tries or result.retry > 30:
                break
            force = result.status == "restart"
            if not force and traffic.cancel.wait(max(2**i, result.retry)):
                break
        if result.status in {"retry", "restart"}:
            result.status = "failed"
        if policy.get("public_locator"):
            result.url = policy["public_locator"]
        return result
    finally:
        traffic.release(part.stem)


def make_client(config):
    return httpx.Client(
        timeout=config["network"]["timeout"],
        follow_redirects=False,
        headers={
            "user-agent": "DeepArchive/1.0 (personal educational archive; Windows; contact via GitHub DeepArchive)"
        },
    )
