import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from conftest import native

from deeparchive.demo import TERM
from deeparchive.storage import ROOT, Vault, settings


def clean_project(dst):
    dst.mkdir()
    for folder in ("src", "config", "migrations", "schemas", "scripts"):
        shutil.copytree(
            ROOT / folder, dst / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
        )
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy2(ROOT / name, dst / name)


@pytest.mark.skipif(os.name != "nt", reason="真实 Windows 安装")
def test_A01_clean_windows_install_without_services(tmp_path, home):
    repo = tmp_path / "全新 代码"
    clean_project(repo)
    # 使用首次锁定安装时已缓存的依赖，禁用解释器下载。
    env = {
        **os.environ,
        "UV_PYTHON_INSTALL_DIR": str(Path(sys.base_prefix).parent),
        "UV_PYTHON_PREFERENCE": "only-system",
    }
    env["PATH"] = str(Path(sys.base_prefix)) + ";" + env["PATH"]
    exe = repo / ".venv/Scripts/deeparchive.exe"
    assert not exe.exists() and not settings().exists()
    native(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            repo / "scripts/Setup.ps1",
            "-Offline",
            "-DataRoot",
            home,
        ],
        cwd=tmp_path,
        env=env,
    )
    assert exe.is_file()
    d = json.loads(native([exe, "doctor", "--json"], cwd=tmp_path))
    assert d["git_isolated"] and d["read_write"] and not d["ai_enabled"] and d["initialized"]
    assert Path(d["home"]) == home
    before = settings().read_bytes()
    demo = json.loads(
        native([exe, "demo", "--no-open", "--json", "--to", tmp_path / "演示 资料"], cwd=tmp_path)
    )
    assert "演示数据" in Path(demo["path"]).read_text(encoding="utf-8")
    assert settings().read_bytes() == before
    with Vault(home, True) as reader:
        assert reader.scalar("SELECT count(*) FROM asset") == 0 and not reader.meta("demo")
    native(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            repo / "scripts/Run.ps1",
            "-Offline",
            "-NoOpen",
        ],
        cwd=tmp_path,
        env=env,
    )
    assert (home / "reports/latest/index.html").is_file()
    assert (home / "shelf/index.html").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows 任务预览")
def test_A12_script_exit_codes_whatif_and_working_directory(tmp_path, home, cli_exe):
    native([cli_exe, "init", "--home", home], cwd=tmp_path)
    for ps in ("powershell.exe", "pwsh.exe"):
        if not shutil.which(ps) and ps == "pwsh.exe":
            continue
        p = [ps, "-NoProfile", "-NonInteractive", "-File"]
        base = ROOT / "scripts"
        for options in ([], ["-Night", "-MaxMiB", "50"]):
            msg = native([*p, base / "Install-Task.ps1", "-WhatIf", *options], cwd=tmp_path)
            assert "IgnoreNew" in msg and "StartWhenAvailable" in msg and "deeparchive.exe" in msg
            assert "--scheduled" in msg and "WakeToRun=False" in msg
            if options:
                assert "--max-mib 50" in msg
        native([*p, base / "Remove-Task.ps1", "-WhatIf"], cwd=tmp_path)
        native([*p, base / "Install-Task.ps1", "-WhatIf", "-Night"], code=3, cwd=tmp_path)
        cmd = [*p, base / "Run.ps1", "-DataRoot", home, "-NoOpen", "-Profile", "national", "-Offline"]
        native([*cmd, "-Term", "错误"], cwd=tmp_path, code=3)
        with Vault(home):
            native(cmd, cwd=tmp_path, code=4)
        native([*cmd, "-Term", TERM], cwd=tmp_path)
        with Vault(home, True) as r:
            last = r.one("SELECT * FROM run ORDER BY started DESC LIMIT 1")
            assert last["exit_code"] == 0 and last["state"] == "offline" and last["term"] == TERM
            assert not r.scalar("SELECT count(*) FROM discovery_attempt")
    for f in (ROOT / "scripts").glob("*.ps1"):
        assert f.read_bytes().startswith(b"\xef\xbb\xbf")
