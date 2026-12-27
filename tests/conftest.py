"""所有测试使用隔离的临时目录。只有回环接口允许真实套接字连接。"""

import ipaddress
import os
import shutil
import socket
import subprocess

import pytest

from deeparchive import sources
from deeparchive.demo import TERM, fake_isbn
from deeparchive.storage import ROOT, Vault
from deeparchive.tables import Row


def native(cmd, cwd=None, env=None, code=0, timeout=150):
    proc = subprocess.run(
        [str(x) for x in cmd],
        cwd=cwd or ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == code, (proc.returncode, proc.stdout[-2500:], proc.stderr[-2000:])
    return proc.stdout


@pytest.fixture(scope="session", autouse=True)
def original_cache():
    cache = os.environ.get("UV_CACHE_DIR")
    if not cache and shutil.which("uv"):
        cache = native(["uv", "cache", "dir"]).strip()
    return cache


@pytest.fixture(autouse=True)
def sandbox(monkeypatch, tmp_path, original_cache):
    profile = tmp_path / "隔离用户"
    profile.mkdir()
    for name in ("LOCALAPPDATA", "HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(profile))
    for name in (
        "DEEPARCHIVE_HOME",
        "OPENAI_API_KEY",
        "HF_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "ALL_PROXY",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "VIRTUAL_ENV",
    ):
        monkeypatch.delenv(name, raising=False)
    if original_cache:
        monkeypatch.setenv("UV_CACHE_DIR", original_cache)
    for name, val in {
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "PYTHONUTF8": "1",
        "NO_PROXY": "*",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "CUDA_VISIBLE_DEVICES": "",
    }.items():
        monkeypatch.setenv(name, val)
    old = socket.socket.connect

    def loopback(s, addr):
        if isinstance(addr, tuple):
            assert addr[0] == "localhost" or ipaddress.ip_address(addr[0]).is_loopback, (
                "离线测试拒绝外部连接"
            )
        return old(s, addr)

    monkeypatch.setattr(socket.socket, "connect", loopback)


@pytest.fixture
def home(tmp_path):
    return tmp_path / "原始资料 临时库"


@pytest.fixture
def v(home):
    with Vault(home) as vault:
        vault.cfg["verify"]["ocr"] = False
        vault.cfg["network"].update(interval=0, retries=0)
        vault.setmeta("term", TERM)
        sources.seed(vault)
        yield vault


@pytest.fixture
def cli_exe():
    return ROOT / (".venv/Scripts/deeparchive.exe" if os.name == "nt" else ".venv/bin/deeparchive")


def title_row(n=1, title=None, **kw):
    fields = dict(
        code="S" + str(n),
        title_raw=title or "学生数学甲",
        publisher="星野模拟出版社",
        edition="2030年第1版",
        approval="已准用",
        total=1,
        counted=1,
        kind="student",
        source_ref="合成目录",
        isbn=fake_isbn(n),
    )
    fields.update(kw)
    return Row(list(fields.values()), 1, "示例", n, data=fields)


def site(v, sid="TEST", host="books.example", **kw):
    p = dict(
        id=sid,
        title="教材目录",
        agency="星野模拟出版社",
        region="示例区",
        level="publisher",
        term="unknown",
        access="direct_file",
        adapter="index",
        allow=[host],
        days=7,
        url=f"https://{host}/books/index.html",
    )
    p.update(kw)
    sources.register(v, p)
    return p
