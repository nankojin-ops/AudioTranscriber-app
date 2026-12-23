"""起動スクリプト・構成・CI ワークフロー・README の検証テスト。"""

from __future__ import annotations

import errno
import os
import shutil
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import yaml

import run as run_module

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_repository_layout_and_preserved_dirs() -> None:
    """TST-001 / TST-002: 旧 .NET 資産削除・必須ファイル存在・ハーネス維持を確認する。"""
    assert not (REPO_ROOT / "AudioTranscriber.sln").exists()
    assert not (REPO_ROOT / "src").exists()

    for rel in (
        "app",
        "app/static/index.html",
        "app/static/styles.css",
        "app/static/app.js",
        "run.py",
        "start.bat",
        "start.sh",
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        ".gitattributes",
        "tests",
        "README.md",
        ".github/workflows/build.yml",
        ".agents",
        "TEMPLATES",
    ):
        assert (REPO_ROOT / rel).exists(), f"必須パスが見つかりません: {rel}"


def test_import_without_faster_whisper() -> None:
    """TST-004: faster-whisper 未導入環境で app / run.py が import 可能であることを確認する。"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['faster_whisper'] = None; "
            "import app.main, app.engine, run; print('IMPORT_OK')",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "IMPORT_OK" in proc.stdout


def test_gitattributes_eol_rules() -> None:
    """TST-073: git check-attr eol が設計通りに機能することを確認する。"""
    for rel, expected in (
        ("start.bat", "crlf"),
        ("sample.cmd", "crlf"),
        ("start.sh", "lf"),
        ("run.py", "lf"),
    ):
        proc = subprocess.run(
            ["git", "check-attr", "eol", rel],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip().endswith(f": {expected}")


def test_start_bat_encoding_crlf_and_safety() -> None:
    """TST-074/075: start.bat の UTF-8 BOM なし・7-bit ASCII・CRLF・goto 構造を確認する。"""
    raw = (REPO_ROOT / "start.bat").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert all(b < 128 for b in raw), (
        "start.bat は cmd.exe のコードページ誤解釈を防ぐため 7-bit ASCII のみにすること"
    )

    text = raw.decode("utf-8")
    lines = text.splitlines()
    assert lines[0] == "@echo off"
    assert lines[1] == "setlocal DisableDelayedExpansion"
    assert lines[2] == "chcp 65001 >nul 2>&1"
    for keyword in (
        "PYTHONUTF8=1",
        "HF_HOME",
        "HF_HUB_CACHE",
        "PIP_CACHE_DIR",
        "XDG_CACHE_HOME",
        "call :TRY_PY",
        "py -3.12",
        "py -3.11",
        "py -3.10",
        "py -3.14",
        "hashlib.sha256",
        "if not defined NO_PAUSE pause",
        "exit /b 1",
        "goto ",
    ):
        assert keyword in text


def test_start_bat_windows_cmd_lifecycle_and_shim(tmp_path: Path) -> None:
    """Windows cmd.exe 実機で .bat シム・特殊パス・venv 作成/スキップ/再作成/pip失敗を検証する。"""
    if os.name != "nt":
        pytest.skip("Windows cmd.exe 専用テスト")

    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    cmd_exe = os.path.join(system32, "cmd.exe")

    work_dir = tmp_path / "テスト フォルダ (1)"
    work_dir.mkdir()
    shutil.copy2(REPO_ROOT / "start.bat", work_dir / "start.bat")
    req_file = work_dir / "requirements.txt"
    req_file.write_text("# test empty\n", encoding="utf-8")
    (work_dir / "run.py").write_text(
        "import os\n"
        'print("RUN_PY_OK")\n'
        'for k in ("HF_HOME", "HF_HUB_CACHE", "PIP_CACHE_DIR", "XDG_CACHE_HOME", "TEMP", "TMP"):\n'
        '    print(f"{k}={os.environ.get(k, \'\')}")\n',
        encoding="utf-8",
    )

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    shim_py = fake_bin / "shim.py"
    shim_py.write_text(
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        'expected = f"-{sys.version_info.major}.{sys.version_info.minor}"\n'
        "if args and args[0] == expected:\n"
        "    raise SystemExit(subprocess.call([sys.executable, *args[1:]]))\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    py_bat = fake_bin / "py.bat"
    py_bat_content = f'@echo off\n"{sys.executable}" "{shim_py}" %*\nexit /b %ERRORLEVEL%\n'
    py_bat.write_bytes(py_bat_content.replace("\n", "\r\n").encode("utf-8"))

    env = dict(os.environ)
    for key in ("HF_HOME", "HF_HUB_CACHE", "PIP_CACHE_DIR", "XDG_CACHE_HOME"):
        env.pop(key, None)
    env["PATH"] = f"{fake_bin}{os.pathsep}{system32}"
    env["NO_PAUSE"] = "1"
    env["PIP_NO_INDEX"] = "1"

    def run_start() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [cmd_exe, "/d", "/c", "start.bat"],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    venv_py = work_dir / ".venv" / "Scripts" / "python.exe"
    hash_file = work_dir / ".venv" / ".deps_hash"

    # 1 回目: 初回作成・依存インストール・起動・ポータブルキャッシュ環境変数確認
    r1 = run_start()
    assert r1.returncode == 0, f"stdout:\n{r1.stdout}\nstderr:\n{r1.stderr}"
    assert "RUN_PY_OK" in r1.stdout
    assert f"HF_HOME={work_dir / '.cache' / 'huggingface'}" in r1.stdout
    assert f"HF_HUB_CACHE={work_dir / '.cache' / 'huggingface' / 'hub'}" in r1.stdout
    assert f"PIP_CACHE_DIR={work_dir / '.cache' / 'pip'}" in r1.stdout
    assert f"XDG_CACHE_HOME={work_dir / '.cache'}" in r1.stdout
    assert f"TEMP={work_dir / '.cache' / 'tmp'}" in r1.stdout
    assert f"TMP={work_dir / '.cache' / 'tmp'}" in r1.stdout
    assert venv_py.exists()
    assert hash_file.exists()
    first_hash = hash_file.read_text(encoding="ascii").strip()
    if sys.version_info >= (3, 13):
        assert "[WARN] Recommended Python version is 3.10 - 3.12." in r1.stdout

    # 2 回目: ハッシュ一致のため pip install をスキップ
    r2 = run_start()
    assert r2.returncode == 0, f"stdout:\n{r2.stdout}\nstderr:\n{r2.stderr}"
    assert "RUN_PY_OK" in r2.stdout
    assert "Installing dependencies" not in r2.stdout

    # 3 回目: requirements.txt 更新で pip install 再実行・ハッシュ更新
    req_file.write_text("# test empty\n# updated\n", encoding="utf-8")
    r3 = run_start()
    assert r3.returncode == 0, f"stdout:\n{r3.stdout}\nstderr:\n{r3.stderr}"
    assert "Installing dependencies" in r3.stdout
    assert "RUN_PY_OK" in r3.stdout
    second_hash = hash_file.read_text(encoding="ascii").strip()
    assert second_hash != first_hash

    # 4 回目: .deps_hash 欠落（未完了 .venv）を自動再作成
    hash_file.unlink()
    r4 = run_start()
    assert r4.returncode == 0, f"stdout:\n{r4.stdout}\nstderr:\n{r4.stderr}"
    assert "Recreating..." in r4.stdout
    assert "RUN_PY_OK" in r4.stdout
    assert hash_file.exists()
    assert hash_file.read_text(encoding="ascii").strip() == second_hash

    # 5 回目: pip install 失敗時は非 0 終了・案内表示・.deps_hash 非更新
    req_file.write_text("nonexistent-package-xyz-99999==0.0.1\n", encoding="utf-8")
    r5 = run_start()
    assert r5.returncode != 0, f"stdout:\n{r5.stdout}\nstderr:\n{r5.stderr}"
    assert "Failed to install required Python packages" in r5.stdout
    assert "py install 3.12" in r5.stdout
    assert hash_file.read_text(encoding="ascii").strip() == second_hash


def test_start_bat_windows_missing_requirements_error(tmp_path: Path) -> None:
    """Windows cmd.exe 実機で requirements.txt 欠落時に .venv を作らず案内終了する。"""
    if os.name != "nt":
        pytest.skip("Windows cmd.exe 専用テスト")

    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    cmd_exe = os.path.join(system32, "cmd.exe")

    shutil.copy2(REPO_ROOT / "start.bat", tmp_path / "start.bat")
    env = dict(os.environ)
    env["NO_PAUSE"] = "1"

    proc = subprocess.run(
        [cmd_exe, "/d", "/c", "start.bat"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode != 0
    assert "requirements.txt was not found" in proc.stdout
    assert "extract all files first" in proc.stdout
    assert not (tmp_path / ".venv").exists()
    assert not (tmp_path / ".cache").exists()


def test_start_bat_windows_no_python_error(tmp_path: Path) -> None:
    """Windows cmd.exe 実機で Python 未検出時に案内を出して非 0 終了する。"""
    if os.name != "nt":
        pytest.skip("Windows cmd.exe 専用テスト")

    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    cmd_exe = os.path.join(system32, "cmd.exe")

    shutil.copy2(REPO_ROOT / "start.bat", tmp_path / "start.bat")
    (tmp_path / "requirements.txt").write_text("# test empty\n", encoding="utf-8")

    # C:\Windows（py.exe 配置先）を除外し System32 のみにして Python 未検出を再現
    env = dict(os.environ)
    env["PATH"] = system32
    env["NO_PAUSE"] = "1"

    proc = subprocess.run(
        [cmd_exe, "/d", "/c", "start.bat"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode != 0
    assert "Python 3.10 or later was not found" in proc.stdout
    assert "py install 3.12" in proc.stdout


def test_start_sh_encoding_lf_and_bash_syntax() -> None:
    """TST-077: start.sh が UTF-8 BOM なし・LF・bash -n 成功であることを確認する。"""
    raw = (REPO_ROOT / "start.sh").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw

    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    for keyword in (
        "set -euo pipefail",
        "import sys, venv, ensurepip",
        "hashlib.sha256",
        "HF_HOME",
        "PIP_CACHE_DIR",
        "exec ",
    ):
        assert keyword in text

    if os.name != "nt" and shutil.which("bash"):
        proc = subprocess.run(
            ["bash", "-n", "start.sh"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr


def test_start_sh_ensurepip_missing_fails_fast(tmp_path: Path) -> None:
    """TST-078: ensurepip 不足時に本物の python3.12 を拾わず即座に非 0 終了・stderr 案内する。"""
    if not shutil.which("bash") or os.name == "nt":
        pytest.skip("POSIX bash 専用テスト")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    mock_script = (
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *"ensurepip"* ]]; then exit 1; fi\n'
        'if [[ "$*" == *"version_info"* ]]; then exit 0; fi\n'
        "exit 0\n"
    )
    for name in ("python3.12", "python3.11", "python3.10", "python3"):
        p = fake_bin / name
        p.write_text(mock_script, encoding="utf-8")
        p.chmod(0o755)
    shutil.copy2(REPO_ROOT / "start.sh", tmp_path / "start.sh")

    env = {"PATH": str(fake_bin) + os.pathsep + "/usr/bin:/bin"}
    proc = subprocess.run(
        ["bash", "start.sh"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode != 0
    assert "venv" in proc.stderr
    assert "ensurepip" in proc.stderr


def test_start_sh_deps_hash_lifecycle(tmp_path: Path) -> None:
    """TST-078: 初回作成→2回目スキップ→更新再実行→pip失敗時マーカー非更新を高速検証する。"""
    if not shutil.which("bash") or os.name == "nt":
        pytest.skip("POSIX bash 専用テスト")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pip_log = tmp_path / "pip_calls.log"
    real_python = sys.executable

    # 実 python は sha256 計算にのみ使い、venv / pip / run.py 実行はモック化する
    mock_script = f"""#!/usr/bin/env bash
if [[ "$*" == *"version_info"* ]]; then exit 0; fi
if [[ "$*" == *"ensurepip"* ]]; then exit 0; fi
if [[ "$1" == "-m" && "$2" == "venv" ]]; then
  mkdir -p "$3/bin"
  cat <<'EOF' > "$3/bin/python"
#!/usr/bin/env bash
if [[ "$1" == "-c" && "$2" == "import sys" ]]; then exit 0; fi
if [[ "$1" == "-c" && "$2" == *"hashlib.sha256"* ]]; then
  exec "{real_python}" -c "$2" "$3"
fi
if [[ "$1" == "-m" && "$2" == "pip" && "$3" == "install" ]]; then
  echo "pip_install" >> "{pip_log}"
  if [[ "${{FAIL_PIP:-0}}" == "1" ]]; then
    echo "mock pip failure" >&2
    exit 1
  fi
  exit 0
fi
if [[ "$1" == *"/run.py" ]]; then
  echo "run_called"
  echo "HF_HOME=${{HF_HOME:-}}"
  echo "PIP_CACHE_DIR=${{PIP_CACHE_DIR:-}}"
  echo "TMPDIR=${{TMPDIR:-}}"
  exit 0
fi
exit 0
EOF
  chmod +x "$3/bin/python"
  exit 0
fi
exit 0
"""
    for name in ("python3.12", "python3.11", "python3.10", "python3"):
        p = fake_bin / name
        p.write_text(mock_script, encoding="utf-8")
        p.chmod(0o755)

    shutil.copy2(REPO_ROOT / "start.sh", tmp_path / "start.sh")
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("fastapi>=0.115.0\n", encoding="utf-8")
    hash_file = tmp_path / ".venv" / ".deps_hash"
    env = {"PATH": str(fake_bin) + os.pathsep + "/usr/bin:/bin"}

    # 1 回目: .venv 作成・pip install 実行・.deps_hash 作成・ポータブルキャッシュ確認
    r1 = subprocess.run(
        ["bash", "start.sh"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert r1.returncode == 0, r1.stderr
    assert "run_called" in r1.stdout
    assert f"HF_HOME={tmp_path / '.cache' / 'huggingface'}" in r1.stdout
    assert f"PIP_CACHE_DIR={tmp_path / '.cache' / 'pip'}" in r1.stdout
    assert f"TMPDIR={tmp_path / '.cache' / 'tmp'}" in r1.stdout
    assert hash_file.exists()
    first_hash = hash_file.read_text(encoding="utf-8")
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 1

    # 2 回目: ハッシュ一致のため pip install スキップ
    r2 = subprocess.run(
        ["bash", "start.sh"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert r2.returncode == 0, r2.stderr
    assert "run_called" in r2.stdout
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 1

    # 3 回目: requirements.txt 更新で pip install 再実行・.deps_hash 更新
    req_file.write_text("fastapi>=0.116.0\n", encoding="utf-8")
    r3 = subprocess.run(
        ["bash", "start.sh"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert r3.returncode == 0, r3.stderr
    second_hash = hash_file.read_text(encoding="utf-8")
    assert second_hash != first_hash
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 2

    # 4 回目: pip install 失敗時は非 0 終了し、.deps_hash を更新しない
    req_file.write_text("fastapi>=0.117.0\n", encoding="utf-8")
    fail_env = dict(env, FAIL_PIP="1")
    r4 = subprocess.run(
        ["bash", "start.sh"],
        cwd=tmp_path,
        env=fail_env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert r4.returncode != 0
    assert hash_file.read_text(encoding="utf-8") == second_hash
    assert len(pip_log.read_text(encoding="utf-8").splitlines()) == 3


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.168.1.10", "example.com"])
def test_run_py_rejects_non_loopback(bad_host: str) -> None:
    """TST-079: 非ループバックホスト指定で listen せず非 0 終了する。"""
    assert run_module.main(["--host", bad_host, "--no-browser"]) != 0


def test_run_py_passes_bound_socket_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    """TST-080: main() が bind() 済ソケットを uvicorn.Server.run(sockets=[sock]) へ渡す。"""
    captured: dict[str, Any] = {}

    class _FakeServer:
        def __init__(self, config: Any) -> None:
            captured["config"] = config

        def run(self, sockets: list[socket.socket] | None = None) -> None:
            captured["sockets"] = sockets
            assert sockets is not None and len(sockets) == 1
            assert sockets[0].getsockname()[0] == "127.0.0.1"

    monkeypatch.setattr(uvicorn, "Server", _FakeServer)
    bound_sock = run_module.bind_available_socket("127.0.0.1", 8765, allow_fallback=True)
    monkeypatch.setattr(
        run_module,
        "bind_available_socket",
        lambda host, preferred_port, allow_fallback: bound_sock,
    )
    rc = run_module.main(["--host", "127.0.0.1", "--no-browser"])
    assert rc == 0
    assert captured["sockets"] == [bound_sock]


def test_run_py_socket_bind_windows_no_reuseaddr(monkeypatch: pytest.MonkeyPatch) -> None:
    """TST-081: sys.platform='win32' 時に SO_REUSEADDR を設定しないことを確認する。"""
    setsockopt_calls: list[tuple[int, int, int]] = []

    class _FakeSocket:
        def setsockopt(self, level: int, optname: int, value: int) -> None:
            setsockopt_calls.append((level, optname, value))

        def bind(self, addr: tuple[str, int]) -> None:
            pass

        def listen(self, backlog: int) -> None:
            pass

        def setblocking(self, flag: bool) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: _FakeSocket())
    sock = run_module.bind_available_socket("127.0.0.1", 8000, allow_fallback=False)
    sock.close()
    assert not any(opt == socket.SO_REUSEADDR for _, opt, _ in setsockopt_calls)


def test_run_py_port_fallback_and_explicit_error() -> None:
    """TST-082 / TST-083: ポート占有時のフォールバックおよび明示指定時の非退避エラーを確認する。"""
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    used_port = int(blocker.getsockname()[1])
    try:
        with pytest.raises(OSError) as exc_info:
            run_module.bind_available_socket("127.0.0.1", used_port, allow_fallback=False)
        assert exc_info.value.errno in (errno.EADDRINUSE, 10048)

        assert run_module.main(["--port", str(used_port), "--no-browser"]) == 1
        assert run_module.main(["--port", "0", "--no-browser"]) == 1
        assert run_module.main(["--port", "65536", "--no-browser"]) == 1

        sock = run_module.bind_available_socket("127.0.0.1", used_port, allow_fallback=True)
        try:
            assert int(sock.getsockname()[1]) != used_port
        finally:
            sock.close()
    finally:
        blocker.close()


def test_wait_for_health_bypasses_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """TST-084: ヘルス確認が ProxyHandler({}) を使用してブラウザを開くことを確認する。"""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    opened_urls: list[str] = []
    proxy_handlers: list[dict[str, Any]] = []

    real_proxy_handler = urllib.request.ProxyHandler

    class _SpyProxyHandler(real_proxy_handler):
        def __init__(self, proxies: dict[str, Any] | None = None) -> None:
            proxy_handlers.append({} if proxies is None else dict(proxies))
            super().__init__(proxies)

    class _FakeResp:
        status = 200

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    class _FakeOpener:
        def open(self, url: str, timeout: float = 1.0) -> _FakeResp:
            assert url == "http://127.0.0.1:8123/api/health"
            return _FakeResp()

    monkeypatch.setattr(urllib.request, "ProxyHandler", _SpyProxyHandler)
    monkeypatch.setattr(urllib.request, "build_opener", lambda handler: _FakeOpener())

    ok = run_module.wait_for_health_and_open_browser(
        "127.0.0.1",
        8123,
        timeout_seconds=1.0,
        poll_interval=0.01,
        stop_event=threading.Event(),
        browser_opener=lambda url: opened_urls.append(url),
    )
    assert ok is True
    assert proxy_handlers == [{}]
    assert opened_urls == ["http://127.0.0.1:8123"]


def test_readme_contains_required_beginner_sections() -> None:
    """TST-085: README.md に初心者向け必須記述とライセンス通知が含まれることを確認する。"""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for token in (
        "Python 3.10",
        "start.bat",
        "start.sh",
        "ドラッグ＆ドロップ",
        "CUDA",
        ".wma",
        "トラブルシューティング",
        "MIT License",
        "OpenAI Whisper",
        "pytest",
    ):
        assert token in readme


def test_ci_workflow_and_dev_requirements() -> None:
    """TST-110〜TST-112: build.yml の YAML 構造と requirements-dev.txt の軽量構成を確認する。"""
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    data = yaml.safe_load(workflow_text)
    assert data["permissions"] == {"contents": "read"}

    on_cfg = data.get("on") or data.get(True)
    assert "main" in on_cfg["push"]["branches"]
    assert "agent/**" in on_cfg["push"]["branches"]
    assert "main" in on_cfg["pull_request"]["branches"]

    job = data["jobs"]["test"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["strategy"]["matrix"]["python-version"] == ["3.10", "3.12"]

    step_runs = "\n".join(str(step.get("run", "")) for step in job["steps"])
    for expected in (
        "requirements-dev.txt",
        "compileall",
        "ruff check",
        "bash -n start.sh",
        "pytest",
    ):
        assert expected in step_runs

    win_job = data["jobs"]["test-windows"]
    assert win_job["runs-on"] == "windows-latest"
    assert "3.12" in win_job["strategy"]["matrix"]["python-version"]
    assert "3.14" in win_job["strategy"]["matrix"]["python-version"]

    dev_lines = [
        line.strip().lower()
        for line in (REPO_ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(line.startswith("faster-whisper") for line in dev_lines)

    prod_lines = [
        line.strip().lower()
        for line in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "av>=11.0.0,<19.0.0" in prod_lines
