"""发布前只读检查。只报告路径、提交号与规则，不打印文件内容。"""

import io
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from .storage import MIB, ConfigurationError

BANNED = set(
    (
        "pdf djvu epub htmlz png jpg jpeg bmp webp tif tiff gif heic svg avif mp3 ogg wav flac m4a mp4 avi mov webm rar zip 7z tar gz tgz xz bz2 zst cab iso doc docm docx xls xlsm xlsx ppt pptx pptm rtf odt odp ods onnx safetensors pth pt bin gguf traineddata ckpt pickle pkl npz npy part log key pfx pem env jsonl lnk exe dll msi sqlite sqlite3 db dump bak"
    ).split()
)
DIRS = set(
    ".venv venv db data vault inbox objects quarantine manifests staging reports logs backups exports shelf state cache snapshots __pycache__ .pytest_cache .ruff_cache .idea .vscode".split()
)
SIGNATURES = (
    b"SQLite format 3\0",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"GIF8",
    b"\xd0\xcf\x11\xe0",
    b"Rar!",
    b"7z\xbc\xaf",
    b"\x1f\x8b",
    b"RIFF",
    b"ID3",
    b"GGUF",
    b"MZ",
)
KEYS = [
    re.compile(x, re.I)
    for x in (
        rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
        rb"\bgh[pousr]_[A-Za-z\d]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{24,}",
        rb"\b(?:sk-(?:proj-)?[A-Za-z\d_-]{20,}|AKIA[A-Z\d]{16})\b",
        rb"""(?:^|[\s"'])(?:api[-_]?key|secret|password|passwd|access[-_]?token|client_secret|private_key|auth_token)["']?\s*[:=]\s*["']?[a-zA-Z0-9_+./=~-]{12,}""",
        rb"(?i)authorization:\s*bearer\s+[A-Za-z\d._\-]{15,}",
        rb"https?://[^ /:\n]{1,80}:[^ @\n]{4,}@",
        rb"(?i)[?&](?:signature|access_token|x-amz-signature|x-goog-signature|auth|secret)=[^&\s]{8,}",
        rb"(?i)\b[A-Z]:[\\/]+Users[\\/]+(?:\d{3,}|[^\\/\s]{1,50}[\\/]+(?:AppData|Documents|Downloads))",
    )
]
PUBLIC = {"schema_version", "date", "term", "kinds", "regions", "denominator_complete"}


def public_ok(content):
    try:
        data = json.loads(content)
        if (
            set(data) != PUBLIC
            or data["schema_version"] != 1
            or type(data["denominator_complete"]) is not bool
        ):
            return False
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", data["date"]) or not re.fullmatch(
            r"\d{4}-(spring|autumn)", data["term"]
        ):
            return False
        from .catalog import KINDS
        from .survey import jurisdictions

        regions = {r["region"] for r in jurisdictions()} | {"地市及其他"}
        return all(
            isinstance(data[k], dict)
            and all(name in allowed and type(n) is int and n >= 0 for name, n in data[k].items())
            for k, allowed in (("regions", regions), ("kinds", KINDS))
        )
    except (ValueError, KeyError, TypeError):
        return False


def path_rule(name):
    p = PurePosixPath(name.lower())
    if any(folder in DIRS or folder.startswith(".venv") for folder in p.parts[:-1]):
        return "运行目录"
    if p.name == ".env.example":
        return None
    if p.name.startswith(".env") or re.search(
        r"secret|credential|password|(^|[._-])token([._-]|$)|\.local\.|^settings\.toml|^options\.toml|^id_(rsa|ed25519)",
        p.name,
    ):
        return "本地配置或凭证"
    if p.suffix.lstrip(".") in BANNED or re.search(r"\.(?:sqlite\d*|db|log)[.-]", p.name):
        return "禁入扩展名"
    if p.parts[0] == "public" and name != "public/coverage-summary.json":
        return "未授权公开输出"
    return None


def data_rule(name, content):
    raw = content[:1024]
    if b"%PDF-" in raw or raw.startswith(SIGNATURES) or raw[4:8] == b"ftyp":
        return "原件或二进制文件头"
    if b"\0" in raw:
        return "不可审计二进制"
    if any(rule.search(content) for rule in KEYS):
        return "可能含密钥或私有路径"
    if content.startswith(b"version https://git-lfs.github.com/spec/"):
        return "LFS 对象"
    if name == "public/coverage-summary.json" and not public_ok(content):
        return "匿名汇总字段或取值非法"
    return None


def git(cwd, *args, ok=True, stdin=None):
    p = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=stdin,
        capture_output=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if ok and p.returncode != 0:
        raise ConfigurationError("Git 检查失败，请确认仓库与提交范围")
    return p.stdout


def blobs(root, requested, limit):
    """先检查长度，再分批读取。Git 输入仅由 ls-tree 和 ls-files 返回的对象 ID 组成。"""
    if not requested:
        return

    def batch(mode, ids):
        return git(root, "cat-file", mode, stdin="".join(x + "\n" for x in ids).encode("ascii"))

    def read(group):
        if not group:
            return
        stream = io.BytesIO(batch("--batch", group))
        for oid, size in group.items():
            if stream.readline() != f"{oid} blob {size}\n".encode("ascii"):
                raise ConfigurationError("读取 Git 对象时身份或长度发生变化")
            body = stream.read(size)
            if len(body) != size or stream.read(1) != b"\n":
                raise ConfigurationError("Git 对象读取不完整")
            yield oid, body
        if stream.read(1):
            raise ConfigurationError("Git 对象批次包含意外数据")

    group = {}
    total = 0
    headers = batch("--batch-check", requested).decode("ascii").splitlines()
    if len(headers) != len(requested):
        raise ConfigurationError("Git 对象列表不完整")
    for oid, header in zip(requested, headers, strict=True):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid, "blob"] or not fields[2].isdigit():
            raise ConfigurationError("Git 对象缺失或类型异常")
        size = int(fields[2])
        if size > limit:
            yield oid, None
            continue
        if total + size > 10 * MIB or len(group) >= 256:
            yield from read(group)
            group, total = {}, 0
        group[oid] = size
        total += size
    yield from read(group)


def check(root=None, history=None, max_mib=5):
    cwd = Path(root or Path.cwd())
    root = Path(git(cwd, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    errors = []
    seen = set()
    requested = {}
    limit = int(max_mib * MIB)
    commits = []
    if history:
        if history.startswith("-") or not re.fullmatch("[A-Za-z0-9_./~^@{}:-]+", history):
            raise ConfigurationError("非法 Git 版本范围")
        commits = git(root, "rev-list", history).decode("ascii").splitlines()

    def inspect(ref, mode, oid, name, working=False):
        cache = (name, oid, mode, working)
        if cache in seen:
            return
        seen.add(cache)
        problem = path_rule(name)
        if not mode.startswith("100"):
            problem = "软链接或子模块"
        if not problem and working:
            path = root / name
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                problem = "越界链接"
            elif not path.is_file():
                return
            elif path.stat().st_size > limit:
                problem = "超出体积限制"
            else:
                problem = data_rule(name, path.read_bytes())
        elif not problem:
            requested.setdefault(oid, []).append((ref, name))
        if problem:
            errors.append({"path": name, "rule": problem, "commit": ref})

    for raw in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if not raw:
            continue
        metadata, name = raw.split(b"\t", 1)
        mode, oid, _ = metadata.decode().split()
        name = name.decode("utf-8", "replace")
        inspect("index", mode, oid, name)
        inspect("working", mode, oid, name, True)
    for ref in commits:
        for raw in git(root, "ls-tree", "-rz", "--full-tree", ref).split(b"\0"):
            if not raw:
                continue
            metadata, name = raw.split(b"\t", 1)
            mode, _, oid = metadata.decode().split()
            inspect(ref, mode, oid, name.decode("utf-8", "replace"))
    for oid, content in blobs(root, requested, limit):
        for ref, name in requested[oid]:
            problem = "超出体积限制" if content is None else data_rule(name, content)
            if problem:
                errors.append({"path": name, "rule": problem, "commit": ref})
    return {"passed": not errors, "commits": len(commits), "checks": len(seen), "errors": errors}


def revision(root):
    return git(root, "rev-parse", "--verify", "HEAD", ok=False).decode().strip()
