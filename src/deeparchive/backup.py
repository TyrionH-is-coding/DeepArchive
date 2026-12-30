"""本地保全。每个快照对应一致的索引，原始字节按内容增量复制。"""

import contextlib
import gzip
import os
import shutil
import subprocess
import tempfile
import uuid
import zlib
from pathlib import Path

from .archive import object_path
from .storage import (
    MIB,
    ConfigurationError,
    Pause,
    Vault,
    atomic,
    compress_copy,
    connect,
    copy_db,
    digest,
    dump,
    inside,
    now,
    parse,
    safe_root,
    space,
    uid,
)


def independent(a, b):
    if os.name != "nt" or a.drive.lower() == b.drive.lower():
        return False
    if not all(len(p.drive) == 2 and p.drive[0].isalpha() for p in (a, b)):
        return False
    cmd = """$ErrorActionPreference='Stop'
    $a=Get-Partition -DriveLetter $env:DA_DRIVE_A | Get-Disk
    $b=Get-Partition -DriveLetter $env:DA_DRIVE_B | Get-Disk
    if ($a.UniqueId -and $b.UniqueId -and $a.UniqueId -ne $b.UniqueId -and
       $a.Number -ne $b.Number -and $a.BusType -in @('NVMe','SATA','USB','SAS') -and
       $b.BusType -in @('NVMe','SATA','USB','SAS')) {Write-Output 'distinct'}"""
    try:
        r = subprocess.run(
            ["powershell.exe", "-NonInteractive", "-NoProfile", "-Command", cmd],
            env={**os.environ, "DA_DRIVE_A": a.drive[0], "DA_DRIVE_B": b.drive[0]},
            timeout=15,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return r.returncode == 0 and r.stdout.strip() == b"distinct"
    except (OSError, subprocess.SubprocessError):
        return False


def _copy(source, out, sha):
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(".copy-" + uid())
    try:
        with source.open("rb") as f, tmp.open("xb") as g:
            shutil.copyfileobj(f, g, MIB)
            g.flush()
            os.fsync(g.fileno())
        if digest(tmp) != sha:
            raise ConfigurationError("副本校验失败，未替换原件")
        if out.exists():
            raise ConfigurationError("目标文件已存在，拒绝覆盖")
        os.rename(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)


def _validate_path(row):
    if row["path"] != object_path(row["hash"], row["format"]):
        raise ConfigurationError("备份对象路径无效")


def _valid(root, row):
    path = inside(root, row["path"])
    return path.is_file() and path.stat().st_size == row["bytes"] and digest(path) == row["hash"]


def _save_database(v, folder, compact):
    """Only the app's new automatic snapshots use gzip. Never rewrite existing sets."""
    if not compact:
        raw = folder / "archive.sqlite3"
        copy_db(v.db, raw)
        return {"schema_version": 1, "database": digest(raw)}
    folder.mkdir(parents=True, exist_ok=False)
    packed = folder / "archive.sqlite3.gz"
    with tempfile.TemporaryDirectory(dir=folder, prefix="sqlite-") as tmp:
        raw = Path(tmp) / "archive.sqlite3"
        copy_db(v.db, raw)
        compress_copy(raw, packed)
        return {
            "schema_version": 2,
            "database": digest(raw),
            "database_bytes": raw.stat().st_size,
            "database_gzip": digest(packed),
        }


def _database_size(data, folder):
    if data.get("schema_version") == 1:
        return inside(folder, "archive.sqlite3").stat().st_size
    if data.get("schema_version") == 2 and data["kind"] == "index":
        n = data.get("database_bytes")
        if type(n) is int and n > 0 and n % 512 == 0:
            return n
    raise ConfigurationError("备份格式版本或数据库长度无效")


def _unpack_database(data, folder, out):
    size = _database_size(data, folder)
    packed = inside(folder, "archive.sqlite3.gz")
    if not packed.is_file() or digest(packed) != data.get("database_gzip"):
        raise ConfigurationError("压缩索引校验失败")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(".index-" + uid())
    try:
        with gzip.open(packed, "rb") as source, tmp.open("xb") as target:
            remaining = size
            while remaining:
                block = source.read(min(remaining, MIB))
                if not block:
                    raise ConfigurationError("压缩索引不完整")
                target.write(block)
                remaining -= len(block)
            if source.read(1):
                raise ConfigurationError("压缩索引超出清单长度")
            target.flush()
            os.fsync(target.fileno())
        if digest(tmp) != data["database"] or out.exists():
            raise ConfigurationError("索引复算失败或目标已存在")
        os.rename(tmp, out)
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ConfigurationError("压缩索引无法解码") from exc
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def _database(data, folder, work=None):
    from .storage import preferences

    size = _database_size(data, folder)
    if data["schema_version"] == 1:
        db = inside(folder, "archive.sqlite3")
        if digest(db) != data["database"]:
            raise ConfigurationError("备份索引校验失败")
        yield db
        return
    temp = safe_root(work or tempfile.gettempdir())
    if size + MIB > space(temp, preferences(temp))["available"]:
        raise Pause("没有足够的临时空间验证压缩索引")
    with tempfile.TemporaryDirectory(dir=temp, prefix="deeparchive-check-") as tmp:
        db = Path(tmp) / "archive.sqlite3"
        _unpack_database(data, folder, db)
        yield db


def backup(v, to=None, full=False):
    v.db.commit()
    if full and not to:
        raise ConfigurationError("完整备份必须显式指定本地 --to 目录")
    base = safe_root(to, outside=(v.home,)) if to else v.file("backups/index")
    marker = inside(base, "vault.id")
    if (
        base.exists()
        and any(base.iterdir())
        and (not marker.is_file() or marker.read_text(encoding="ascii").strip() != v.uuid)
    ):
        raise ConfigurationError("目标非空或属于另一资料库")
    entries = v.all(
        "SELECT id,hash,path,format,bytes,pages,acquired FROM asset WHERE technical IS NOT 'retired' ORDER BY hash"
    )
    snapshots = v.all(
        """SELECT DISTINCT hash,path FROM snapshot WHERE path LIKE 'snapshots/%' AND hash IS NOT NULL"""
    )
    for snap in snapshots:
        p = v.file(snap["path"])
        snap["bytes"] = p.stat().st_size if p.exists() else 0
    pending = []
    for entry in entries:
        _validate_path(entry)
    if full:
        for item in entries + snapshots:
            dest = inside(base, item["path"])
            if dest.exists():
                if not _valid(base, item) or (
                    v.file(item["path"]).exists() and dest.samefile(v.file(item["path"]))
                ):
                    raise ConfigurationError("已有备份文件损坏或与主库硬链接，换空目录保全")
            else:
                pending.append(item)
    db_bytes = v.scalar("PRAGMA page_count") * v.scalar("PRAGMA page_size")
    size = sum(row["bytes"] for row in pending) + 3 * max(v.path.stat().st_size, db_bytes) + MIB
    if size > space(base, v.cfg)["available"]:
        raise Pause("备份目标可用空间不足")
    if not marker.is_file():
        atomic(marker, v.uuid)
    bid = uid()
    folder = inside(base, f"sets/{bid}")
    index = _save_database(v, folder, compact=not to and not full)
    for row in pending:
        _copy(v.file(row["path"]), inside(base, row["path"]), row["hash"])
    audit = folder / "records.jsonl"
    with audit.open("x", encoding="utf-8") as f:
        for table in (
            "source",
            "acquisition",
            "asset_link",
            "target",
            "edition",
            "target_evidence",
            "relation",
            "decision",
            "search_scope",
            "discovery_batch",
            "reader_card",
            "reader_evidence",
            "reader_target",
            "reader_search",
            "search_record",
            "tariff",
            "tariff_readback",
            "tariff_link",
            "usage_proof",
            "tariff_survey",
            "asset_audit",
            "edition_note",
            "change_event",
        ):
            for record in v.sql("SELECT * FROM " + table):
                f.write(dump({"table": table, "row": dict(record)}) + "\n")
    kind = "full" if full else "index"
    manifest = folder / "manifest.json"
    data = dict(
        **index,
        at=now(),
        id=bid,
        vault=v.uuid,
        kind=kind,
        objects=entries,
        snapshots=snapshots if full else [],
        records=digest(audit),
    )
    atomic(manifest, dump(data))
    atomic(folder / "manifest.sha256", digest(manifest))
    verified = verify_backup(base, bid, work=v.file("cache"))
    atomic(inside(base, "LATEST-" + kind), bid)
    atomic(inside(base, "LATEST"), bid)
    separate = bool(full and independent(v.home, base))
    v.add(
        "backup_set",
        id=bid,
        at=data["at"],
        kind=kind,
        location=str(base),
        count=len(entries) if full else 0,
        manifest=str(manifest),
        verified=verified["verified"],
        independent=int(separate),
    )
    v.event(
        "backup.complete", bid, scope=kind, objects=len(entries) if full else 0, independent=separate
    )
    v.db.commit()
    return {
        **verified,
        "location": str(base),
        "independent": separate,
        "copied": len(pending),
        "objects_copied": sum(x["path"].startswith("objects/") for x in pending),
        "snapshots_copied": sum(x["path"].startswith("snapshots/") for x in pending),
    }


def _read(base, bid=None):
    if not bid:
        bid = inside(base, "LATEST").read_text(encoding="ascii").strip()
    try:
        bid = str(uuid.UUID(bid))
    except ValueError as exc:
        raise ConfigurationError("备份编号无效") from exc
    folder = inside(base, "sets/" + bid)
    path = inside(folder, "manifest.json")
    if digest(path) != inside(folder, "manifest.sha256").read_text(encoding="ascii"):
        raise ConfigurationError("备份清单校验失败")
    data = parse(path.read_text(encoding="utf-8"))
    if (
        data["id"] != bid
        or data["kind"] not in {"index", "full"}
        or data["vault"] != inside(base, "vault.id").read_text(encoding="ascii")
    ):
        raise ConfigurationError("备份标记不一致")
    return data, folder


def verify_backup(source, bid=None, *, work=None):
    base = safe_root(source)
    data, folder = _read(base, bid)
    if digest(inside(folder, "records.jsonl")) != data["records"]:
        raise ConfigurationError("备份索引或审计校验失败")
    with _database(data, folder, work) as db, contextlib.closing(connect(db, True)) as conn:
        if (
            conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or conn.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ConfigurationError("备份数据库不完整")
        if conn.execute("SELECT value FROM meta WHERE key='uuid'").fetchone()[0] != data["vault"]:
            raise ConfigurationError("备份库编号不符")
        if [
            dict(x)
            for x in conn.execute(
                "SELECT id,hash,path,format,bytes,pages,acquired FROM asset WHERE technical IS NOT 'retired' ORDER BY hash"
            )
        ] != data["objects"]:
            raise ConfigurationError("数据库与清单不符")
    for row in data["objects"]:
        _validate_path(row)
    if data["kind"] == "full":
        for row in data["objects"] + data["snapshots"]:
            if not row["path"].startswith(("objects/sha256/", "snapshots/")) or not _valid(base, row):
                raise ConfigurationError("备份字节损坏 " + row["hash"])
    return {
        "id": data["id"],
        "kind": data["kind"],
        "verified": now(),
        "objects": len(data["objects"]) if data["kind"] == "full" else 0,
        "index_entries": len(data["objects"]),
        "message": "索引已验证，不含可恢复正文"
        if data["kind"] == "index"
        else "数据库、清单与全部原件校验通过",
    }


def restore(source, to, bid=None, *, index_only=False):
    base = safe_root(source)
    dest = safe_root(to, outside=(base,))
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ConfigurationError("只允许恢复到全新空目录")
    verified = verify_backup(base, bid)
    data, folder = _read(base, verified["id"])
    if data["kind"] == "index" and not index_only:
        raise ConfigurationError("只有索引快照，无法恢复正文。仅恢复元数据请指定 --index-only")
    from .storage import preferences

    rows = data["objects"] + data["snapshots"] if not index_only else []
    if (
        sum(row["bytes"] for row in rows) + _database_size(data, folder)
        > space(dest, preferences(dest))["available"]
    ):
        raise Pause("恢复盘可用空间不足")
    for row in rows:
        _copy(inside(base, row["path"]), inside(dest, row["path"]), row["hash"])
    if data["schema_version"] == 2:
        _unpack_database(data, folder, dest / "db/archive.sqlite3")
    else:
        _copy(folder / "archive.sqlite3", dest / "db/archive.sqlite3", data["database"])
    from .reports import report
    from .verify import verify_all

    with Vault(dest) as vault:
        vault.sql("DELETE FROM backup_set")
        if index_only:
            vault.sql("UPDATE asset SET technical='failed' WHERE technical IS NOT 'retired'")
            vault.setmeta("index_only", 1)
        else:
            scan = verify_all(vault, repair=False)
            if scan["errors"]:
                raise ConfigurationError("恢复后对象校验失败，未切换资料库")
            vault.add(
                "backup_set",
                id=data["id"],
                at=data["at"],
                kind="full",
                location=str(base),
                count=len(data["objects"]),
                manifest=str(folder / "manifest.json"),
                verified=verified["verified"],
                independent=int(independent(base, dest)),
            )
        vault.setmeta("restored_at", now())
        vault.event("vault.restored", data["id"], index_only=index_only)
        vault.db.commit()
        report(vault)
    return {**verified, "to": str(dest), "activated": False, "index_only": index_only}


def repair_object(v, a):
    _validate_path(a)
    for b in v.all(
        "SELECT * FROM backup_set WHERE kind='full' AND verified IS NOT NULL ORDER BY at DESC"
    ):
        try:
            base = safe_root(b["location"], outside=(v.home,))
            data, _ = _read(base, b["id"])
            if (
                data["vault"] != v.uuid
                or not any(x["hash"] == a["hash"] for x in data["objects"])
                or not _valid(base, a)
            ):
                continue
            target = v.file(a["path"])
            v.room(a["bytes"])
            if target.exists():
                raw = f"quarantine/{uid()}.damaged"
                os.rename(target, v.file(raw))
                v.add(
                    "quarantine",
                    id=uid(),
                    at=now(),
                    path=raw,
                    reason="巡检发现受损原件，已保留",
                    hash=a["hash"],
                )
            _copy(inside(base, a["path"]), target, a["hash"])
            return b["id"]
        except (OSError, ConfigurationError, ValueError, KeyError):
            continue
    return None


def reindex(source, to, term):
    """清单救援只读原物，不依赖故障库的数据库、配置或命令队列。"""
    from datetime import datetime

    from . import archive, sources
    from .catalog import KINDS
    from .reports import report
    from .storage import append, preferences

    base = safe_root(source)
    dest = safe_root(to, outside=(base,))
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ConfigurationError("只允许重建到全新空目录")
    records = {}
    identities = {}
    errors = []
    for manifest in sorted(inside(base, "manifests").glob("*.jsonl")):
        if manifest.is_symlink() or not manifest.resolve().is_relative_to(base):
            raise ConfigurationError("清单含外部链接")
        with manifest.open("rb") as file:
            for line, raw in enumerate(file, 1):
                if not raw.strip():
                    continue
                try:
                    row = parse(raw.decode("utf-8-sig"))
                    _validate_path(row)
                    sha = row["hash"]
                    ident = str(uuid.UUID(row["id"]))
                    if row["id"] != ident or identities.get(ident, sha) != sha:
                        raise ValueError("重复对象编号")
                    if (
                        row["kind"] not in KINDS
                        or not isinstance(row["title"], str)
                        or not isinstance(row["source_id"], str)
                    ):
                        raise ValueError("原件描述无效")
                    part, total = int(row["part"]), int(row["total"])
                    if (
                        not 0 < part <= total <= 10000
                        or not isinstance(row["role"], str)
                        or row["original"] not in (0, 1)
                    ):
                        raise ValueError("角色或卷号不符")
                    if not datetime.fromisoformat(row["acquired"]).tzinfo:
                        raise ValueError("时间缺少时区")
                    if sha in records:
                        if records[sha]["id"] != ident:
                            raise ValueError("相同原件存在多个编号")
                        continue
                    if not _valid(base, row):
                        raise ValueError("原件缺失或哈希不符")
                    if archive.inspect_file(inside(base, row["path"]), row["format"]) != (
                        row["format"],
                        row["pages"],
                    ):
                        raise ValueError("格式或页数不符")
                    identities[ident] = sha
                    records[sha] = row
                except (
                    ValueError,
                    KeyError,
                    OSError,
                    TypeError,
                    AttributeError,
                    ConfigurationError,
                ) as e:
                    errors.append(
                        dict(file=manifest.name, line=line, reason=type(e).__name__ + " " + str(e)[:120])
                    )
    if not records:
        raise ConfigurationError("无可恢复的已校验对象。请核对原件库和 manifests 目录")
    if sum(r["bytes"] for r in records.values()) + MIB > space(dest, preferences(dest))["available"]:
        raise Pause("重建目标盘空间不足")
    warning = (
        "仅恢复基础文件索引和首次来源。原目录、后续来源、人工决定、匹配与配套关系须从索引备份恢复。"
    )
    with Vault(dest) as v:
        v.setmeta("term", term)
        v.setmeta("recovered_files_only", 1)
        sources.seed(v)
        for sha, row in records.items():
            v.room(row["bytes"])
            _copy(inside(base, row["path"]), v.file(row["path"]), sha)
            archive.seal_object(v, sha, row["format"])
            v.add(
                "asset",
                **{k: row[k] for k in ("id", "hash", "format", "bytes", "pages", "path", "acquired")},
                technical="passed",
                checked=now(),
            )
        for sha, row in records.items():
            parent = row.get("parent")
            if parent and parent not in records:
                errors.append({"hash": sha, "reason": "缺少父容器"})
                parent = None
            cid = sources.candidate(
                v,
                "LOCAL",
                "local://recovered/" + row["id"],
                row["title"],
                row["kind"],
                row["role"],
                row.get("term") or term,
                access="local_import",
                state="local",
                detail={
                    "initial_source": row["source_id"],
                    "initial_url": row.get("url"),
                    "manifest": True,
                },
            )
            v.add(
                "acquisition",
                id=uid(),
                candidate_id=cid,
                hash=sha,
                acquired=row["acquired"],
                original=int(row["original"]),
                role=row["role"],
                parent=parent,
                member=row.get("member"),
                part=int(row["part"]),
                total=int(row["total"]),
                version=row.get("version"),
            )
            v.event("asset.reindexed", row["id"], sha256=sha, original_source=row["source_id"])
            append(v.file("manifests/rebuilt.jsonl"), row)
        v.issue("recovery", warning, severity=0)
        v.db.commit()
        if v.scalar("PRAGMA integrity_check") != "ok" or v.one("PRAGMA foreign_key_check"):
            raise ConfigurationError("基础文件索引完整性检查失败，未切换资料库")
        info = dict(objects=len(records), errors=errors, warning=warning, to=str(dest), activated=False)
        atomic(v.file("state/reindexed.json"), dump(info))
        report(v)
    return info
