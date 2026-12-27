"""Windows 路径、不可变对象的事务边界与 SQLite 单写入者。"""

import contextlib
import ctypes
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
import tomllib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parents[1] if (PACKAGE.parents[1] / "pyproject.toml").exists() else PACKAGE
RES = PACKAGE if (PACKAGE / "config").is_dir() else ROOT
GIB = 1024**3
MIB = 1024**2
DEFAULT_TERM = "2026-autumn"
FOLDERS = "db objects/sha256 inbox staging quarantine snapshots cache logs reports/latest reports/runs exports backups shelf/files state manifests".split()
SHANGHAI = ZoneInfo("Asia/Shanghai")


class ConfigurationError(Exception):
    """需要修正的路径、参数或环境。"""


class Pause(Exception):
    """可按检查点恢复的暂停。"""


def uid():
    return str(uuid.uuid4())


def now(**offset):
    return (datetime.now(UTC) + timedelta(**offset)).isoformat(timespec="microseconds")


def local(ts=None):
    return datetime.fromisoformat(ts or now()).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def parse(value, default=None):
    return json.loads(value) if value else ({} if default is None else default)


def key(*values):
    return hashlib.sha256(dump(values).encode()).hexdigest()


def compact_evidence(v, proof):
    """Deduplicate the ordered list only. Preserve hits and dates for each attempt."""
    if not proof.get("rounds"):
        return dump(proof)
    rounds = []
    for step in proof["rounds"]:
        if not isinstance(step, dict) or not isinstance(step.get("sources"), list):
            rounds.append(step)
            continue
        step = step.copy()
        sources = step.pop("sources")
        sid = key(sources)
        v.sql("INSERT OR IGNORE INTO search_scope(id,sources) VALUES (?,?)", (sid, dump(sources)))
        step["source_set"] = sid
        rounds.append(step)
    return dump({**proof, "rounds": rounds})


def expand_evidence(v, raw, cache=None):
    proof = parse(raw)
    if cache is None:
        cache = {}
    for step in proof.get("rounds", []):
        if not isinstance(step, dict) or "source_set" not in step:
            continue
        sid = step.pop("source_set")
        if sid not in cache:
            refs = parse(v.scalar("SELECT sources FROM search_scope WHERE id=?", (sid,)))
            if not isinstance(refs, list) or key(refs) != sid:
                raise ConfigurationError("检索记录引用的来源集合缺失或损坏")
            cache[sid] = refs
        step["sources"] = cache[sid].copy()
    return proof


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def compress_copy(source, dest):
    """A streamed gzip file that contains no user path or local timestamps."""
    with source.open("rb") as f, dest.open("xb") as out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=1, mtime=0) as writer:
            shutil.copyfileobj(f, writer, MIB)
        out.flush()
        os.fsync(out.fileno())


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".__da_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        atomic_replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_replace(source, dest):
    """Windows 索引服务、杀毒和浏览器可能短暂占用上一个版本。"""
    for i in range(10):
        try:
            os.replace(source, dest)
            return
        except PermissionError:
            if i == 9 or os.name != "nt":
                raise
            time.sleep(min(0.5, 0.015 * (2**i)))


def append(path, item):
    with Path(path).open("a", encoding="utf-8", newline="\n") as f:
        f.write(dump(item) + "\n")
        f.flush()
        os.fsync(f.fileno())


def settings():
    return (
        Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share"))
        / "DeepArchive"
        / "settings.toml"
    )


def load_toml(path):
    return tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))


def _local_drive(p):
    s = str(p).replace("/", "\\")
    if s.startswith("\\\\") or re.search(
        r"(?i)(?:^|[\\/])(?:dgx(?:[-_ ]?spark)?|spark-bd4c)(?:[\\/]|$)", s
    ):
        raise ConfigurationError("拒绝网络或 DGX 路径")
    if os.name == "nt":
        if not p.drive or ctypes.windll.kernel32.GetDriveTypeW(str(p.anchor)) not in (2, 3, 6):
            raise ConfigurationError("指定盘不可用或为网络盘，请连接原资料盘")


def safe_root(raw, *, outside=()):
    _local_drive(Path(raw).expanduser().absolute())
    p = Path(raw).expanduser().resolve()
    _local_drive(p)
    cloud = [
        Path(os.environ[v]).resolve()
        for v in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
        if os.environ.get(v)
    ]
    if any(p.is_relative_to(c) for c in cloud) or any(
        re.fullmatch(
            r"(?i)onedrive( - .*)?|dropbox|icloud(?:drive)?|google drive|百度网盘同步空间", part
        )
        for part in p.parts
    ):
        raise ConfigurationError("请使用未同步的本地目录")
    if (
        any((folder / ".git").exists() for folder in [p, *p.parents])
        or ROOT.is_relative_to(p)
        or p.is_relative_to(ROOT)
    ):
        raise ConfigurationError("资料与 Git 仓库必须互不包含")
    for other in outside:
        other = Path(other).resolve()
        if p.is_relative_to(other) or other.is_relative_to(p):
            raise ConfigurationError("目标与原目录必须互不包含")
    return p


def inside(parent, name):
    base = Path(parent).resolve()
    if str(name).startswith(("\\", "/")) or ":" in str(name) or ".." in re.split(r"[\\/]", str(name)):
        raise ConfigurationError("拒绝越界或绝对路径")
    path = (base / name).resolve()
    if not path.is_relative_to(base):
        raise ConfigurationError("链接越出指定目录")
    return path


def token_path(home, role):
    if role not in {"reader", "admin"}:
        raise ConfigurationError("令牌用途未知")
    relative = f"state/{role}.token"
    path = Path(home) / relative
    if inside(home, relative) != path or path.is_symlink() or (path.exists() and not path.is_file()):
        raise ConfigurationError("令牌必须在本库内且不能使用链接")
    return path


def location(home=None):
    fallback = Path.home() / "DeepArchiveData" / "state" / "native-home.toml"
    record = settings() if settings().is_file() else fallback
    cfg = load_toml(record) if record.is_file() else {}
    if (
        not home
        and record == fallback
        and cfg
        and Path(cfg["home"]).resolve() != fallback.parents[1].resolve()
    ):
        raise ConfigurationError("资料库定位文件失效，请用 --home 明确指定")
    chosen = home or os.environ.get("DEEPARCHIVE_HOME") or cfg.get("home") or settings().parent / "vault"
    p = safe_root(chosen)
    if cfg.get("home") and not home and p != Path(cfg["home"]).resolve():
        raise ConfigurationError("已有资料库，切换目录请显式使用 --home")
    if cfg.get("home") and p == Path(cfg["home"]).resolve() and not (p / "db/archive.sqlite3").is_file():
        raise ConfigurationError("登记的库不可用，请接回原盘或从备份恢复")
    if cfg.get("uuid") and p == Path(cfg["home"]).resolve():
        with contextlib.closing(connect(inside(p, "db/archive.sqlite3"), True)) as db:
            registered = db.execute("SELECT value FROM meta WHERE key='uuid'").fetchone()
            if not registered or registered[0] != cfg["uuid"]:
                raise ConfigurationError("资料库编号已变化，可能是盘符被占用，请检查登记信息")
    return p


def nearest(path):
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def space(path, config):
    disk = shutil.disk_usage(nearest(path))
    s = config["storage"]
    floor = max(int(s["reserve_gib"] * GIB), int(s["reserve_fraction"] * disk.total))
    return {"free": disk.free, "floor": floor, "available": max(0, disk.free - floor)}


def preferences(home):
    cfg = load_toml(RES / "config/defaults.toml")
    path = home / "state/options.toml"
    if path.is_file():
        for section, values in load_toml(path).items():
            cfg.setdefault(section, {}).update(values)
    return cfg


def connect(path, readonly=False):
    db = sqlite3.connect(path.as_uri() + "?mode=ro" if readonly else path, uri=readonly, timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=20000")
    if not readonly:
        db.execute("PRAGMA journal_mode=WAL")
    else:
        db.execute("PRAGMA query_only=1")
    return db


def copy_db(db, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(dest)) as out:
        db.backup(out)
        if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ConfigurationError("SQLite 备份完整性失败")


def migrate(db, home):
    v = db.execute("PRAGMA user_version").fetchone()[0]
    for file in sorted((RES / "migrations").glob("[0-9]*.sql")):
        n = int(file.stem.split("_")[0])
        if n <= v:
            continue
        if v:
            required = (
                db.execute("PRAGMA page_count").fetchone()[0]
                * db.execute("PRAGMA page_size").fetchone()[0]
            )
            if required + MIB > space(home, preferences(home))["available"]:
                raise Pause("数据库升级前的一致性备份空间不足")
            copy_db(db, home / "backups" / f"schema-{v}-{uid()}.sqlite3")
        db.executescript(
            "BEGIN IMMEDIATE;\n"
            + file.read_text(encoding="utf-8")
            + f"\nPRAGMA user_version={n};\nCOMMIT;"
        )
        v = n


class Vault:
    def __init__(self, home, readonly=False):
        self.home = safe_root(home)
        self.readonly = readonly
        self.cfg = preferences(self.home)
        self.path = self.home / "db/archive.sqlite3"
        self.run_id = None
        self.db = None
        self.lock = None

    def __enter__(self):
        if not self.path.exists() and self.readonly:
            raise ConfigurationError("尚未建库，请先 init")
        for part in FOLDERS + ["db/archive.sqlite3", "state/options.toml"]:
            p = inside(self.home, part)
            if p != self.home / part:
                raise ConfigurationError(f"库内路径含重定向 {part}")
        if not self.readonly:
            for part in FOLDERS:
                (self.home / part).mkdir(parents=True, exist_ok=True)
            self.lock = FileLock(self.home / "state/writer.lock", timeout=0)
            try:
                self.lock.acquire()
            except Timeout as e:
                raise Pause("另一个写入实例正在运行") from e
        try:
            self.db = connect(self.path, self.readonly)
            if not self.readonly:
                migrate(self.db, self.home)
                if not self.meta("uuid"):
                    self.setmeta("uuid", uid())
                for role in ("reader", "admin"):
                    token = token_path(self.home, role)
                    if not token.exists():
                        atomic(token, secrets.token_urlsafe(32))
                self.db.commit()
            self.uuid = self.meta("uuid")
            return self
        except BaseException:
            self.__exit__(Exception, None, None)
            raise

    def __exit__(self, typ, value, tb):
        try:
            if self.db:
                try:
                    if typ:
                        self.db.rollback()
                    else:
                        self.db.commit()
                finally:
                    self.db.close()
        finally:
            if self.lock:
                self.lock.release()

    def remember(self):
        if settings().exists():
            old = load_toml(settings())
            if Path(old["home"]).resolve() == self.home and old["uuid"] != self.uuid:
                raise ConfigurationError("库 UUID 与登记值不一致，停止切换")
        data = f'home = {dump(str(self.home))}\nuuid = "{self.uuid}"\n'
        atomic(settings(), data)
        if self.home == Path.home() / "DeepArchiveData":
            atomic(self.home / "state/native-home.toml", data)

    def sql(self, sql, params=()):
        return self.db.execute(sql, params)

    def one(self, sql, params=()):
        row = self.sql(sql, params).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, params=()):
        return [dict(row) for row in self.sql(sql, params)]

    def scalar(self, sql, params=(), default=None):
        row = self.sql(sql, params).fetchone()
        return row[0] if row is not None else default

    def meta(self, name, default=None):
        return self.scalar("SELECT value FROM meta WHERE key=?", (name,), default)

    def setmeta(self, name, value):
        self.sql("INSERT OR REPLACE INTO meta VALUES(?,?)", (name, str(value)))

    def event(self, kind, ref, **data):
        return self.sql(
            "INSERT INTO change_event(at,kind,ref,detail) VALUES(?,?,?,?)",
            (now(), kind, ref, dump(data)),
        ).lastrowid

    def add(self, table, **fields):
        cols = ",".join(fields)
        placeholders = ",".join("?" * len(fields))
        self.sql(f"INSERT INTO {table} ({cols}) VALUES ({placeholders})", tuple(fields.values()))
        return fields.get("id")

    def update(self, table, ident, **fields):
        clause = ",".join(f"{col}=?" for col in fields)
        self.sql(f"UPDATE {table} SET {clause} WHERE id=?", (*fields.values(), ident))

    def room(self, size=0):
        free = space(self.home, self.cfg)
        if free["available"] <= 0 or free["available"] < size:
            raise Pause("可用空间低于保留线或不足以容纳文件")
        return free

    def file(self, relative):
        return inside(self.home, relative)

    def issue(self, category, reason, *, target=None, candidate=None, sha=None, severity=2, **evidence):
        k = key(category, reason, target, candidate, sha, evidence)
        existing = self.scalar("SELECT id FROM review WHERE key=?", (k,))
        if existing:
            return existing
        rid = self.add(
            "review",
            id=uid(),
            key=k,
            category=category,
            severity=severity,
            reason=reason,
            target_id=target,
            candidate_id=candidate,
            hash=sha,
            evidence=dump(evidence),
            state="open",
            created=now(),
            updated=now(),
        )
        self.event("review.created", rid, category=category)
        return rid

    def enqueue(
        self, kind, term, ref, payload=None, *, source=None, priority=5, parent=None, reopen=False
    ):
        k = key(kind, term, ref, source)
        existing = self.one("SELECT * FROM job WHERE key=?", (k,))
        if existing:
            if reopen and existing["state"] != "running":
                self.update(
                    "job",
                    existing["id"],
                    state="queued",
                    updated=now(),
                    next_check=None,
                    payload=dump(payload or {}),
                    error=None,
                )
            return existing["id"]
        return self.add(
            "job",
            id=uid(),
            key=k,
            kind=kind,
            priority=priority,
            source_id=source,
            term=term,
            ref=ref,
            payload=dump(payload or {}),
            state="queued",
            created=now(),
            updated=now(),
            parent=parent,
        )
