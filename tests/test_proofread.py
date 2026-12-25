"""ローカル LLM 文章校正機能（ランタイム・エンジン・API・排他制御）のテスト。"""

from __future__ import annotations

import hashlib
import io
import logging
import stat
import tarfile
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import LLAMA_CPP_RELEASE_TAG, LLM_MODEL_SPECS, AppConfig
from app.llm_engine import (
    LlamaCppProofreadEngine,
    ProofreadProgressCallback,
    build_proofread_messages,
    split_text_into_chunks,
    strip_thinking_tags,
)
from app.llm_runtime import (
    LlamaRuntimeAsset,
    _normalize_platform,
    ensure_gguf_model,
    ensure_llama_server,
    resolve_runtime_asset,
    safe_extract_tar,
    safe_extract_zip,
)
from app.main import create_app
from app.models import (
    LlmModelDownloadError,
    LlmRuntimeError,
    ProofreadCancelledError,
    ProofreadError,
    ProofreadOptions,
    ProofreadResult,
    ProofreadStage,
    Segment,
)
from tests.conftest import FakeWhisperEngine, wait_for_terminal_job


class _RecordingProofreadProgress:
    """校正進捗コールバック呼び出し記録。"""

    def __init__(self) -> None:
        self.stages: list[ProofreadStage] = []
        self.chunks: list[tuple[int, int, str]] = []

    def on_stage_change(self, stage: ProofreadStage) -> None:
        self.stages.append(stage)

    def on_chunk_progress(self, completed: int, total: int, partial_text: str) -> None:
        self.chunks.append((completed, total, partial_text))


class _FakeProcess:
    """llama-server プロセスのフェイク。"""

    def __init__(self) -> None:
        self.terminated = False
        self.killed = False
        self.waited = False
        self._returncode: int | None = None

    def poll(self) -> int | None:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True
        self._returncode = 0

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        if self._returncode is None:
            self._returncode = 0
        return self._returncode


@dataclass
class FakeProofreadEngine:
    """テスト用の決定論的フェイク文章校正エンジン。"""

    result_text: str = "校正済みの読みやすい文章です。"
    total_chunks: int = 1
    calls: list[tuple[str, ProofreadOptions]] = field(default_factory=list)
    release_calls: int = 0
    error_to_raise: Exception | None = None
    handler: (
        Callable[
            [str, ProofreadOptions, threading.Event, ProofreadProgressCallback],
            ProofreadResult,
        ]
        | None
    ) = None

    def proofread(
        self,
        text: str,
        options: ProofreadOptions,
        cancel_event: threading.Event,
        progress: ProofreadProgressCallback,
    ) -> ProofreadResult:
        self.calls.append((text, options))
        if self.handler is not None:
            return self.handler(text, options, cancel_event, progress)
        if cancel_event.is_set():
            raise ProofreadCancelledError()
        progress.on_stage_change(ProofreadStage.PREPARING_RUNTIME)
        progress.on_stage_change(ProofreadStage.DOWNLOADING_MODEL)
        progress.on_stage_change(ProofreadStage.LOADING_MODEL)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        progress.on_stage_change(ProofreadStage.PROOFREADING)
        progress.on_chunk_progress(0, self.total_chunks, "")
        if cancel_event.is_set():
            raise ProofreadCancelledError()
        progress.on_chunk_progress(self.total_chunks, self.total_chunks, self.result_text)
        return ProofreadResult(
            text=self.result_text,
            llm_model=options.llm_model,
            mode=options.mode,
            total_chunks=self.total_chunks,
        )

    def release_cache(self) -> None:
        self.release_calls += 1


def _wait_for_terminal_proofread(
    client: TestClient, job_id: str, *, timeout: float = 5.0
) -> dict[str, Any]:
    """校正ジョブが終了状態（completed / failed / canceled）になるまで待機する。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}/proofread")
        assert res.status_code == 200
        data = res.json()
        if data["status"] in ("completed", "failed", "canceled"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"校正ジョブ {job_id} が {timeout} 秒以内に終了しませんでした。")


def _upload_and_complete_job(
    client: TestClient, filename: str = "sample.mp3"
) -> str:
    """音声をアップロードし、文字起こし完了済みの job_id を返す。"""
    res = client.post(
        "/api/transcribe",
        files={"file": (filename, b"dummy-audio", "audio/mpeg")},
        data={
            "model_size": "tiny",
            "device": "cpu",
            "compute_type": "int8",
            "language": "ja",
            "beam_size": "5",
        },
    )
    assert res.status_code == 202
    job_id = res.json()["job_id"]
    completed = wait_for_terminal_job(client, job_id)
    assert completed["status"] == "completed"
    return job_id


def _make_client(
    tmp_path: Path,
    *,
    whisper_engine: FakeWhisperEngine | None = None,
    proofread_engine: FakeProofreadEngine | None = None,
) -> tuple[TestClient, FakeWhisperEngine, FakeProofreadEngine]:
    """DI 済み TestClient とフェイクエンジン一式を生成する。"""
    w_engine = whisper_engine if whisper_engine is not None else FakeWhisperEngine()
    p_engine = proofread_engine if proofread_engine is not None else FakeProofreadEngine()
    config = AppConfig(app_root=tmp_path)
    app = create_app(config=config, engine=w_engine, proofread_engine=p_engine)
    client = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)
    return client, w_engine, p_engine


# --- テキスト分割・思考タグ除去・プロンプト構築 ---


def test_split_text_into_chunks_cases() -> None:
    """空文字・短文・境界優先分割・強制分割・不正上限を検証する。"""
    assert split_text_into_chunks("", max_chars=10) == []
    assert split_text_into_chunks("   \n\t  ", max_chars=10) == []
    assert split_text_into_chunks("短い文です。", max_chars=50) == ["短い文です。"]

    # 句点境界での分割
    text = "最初の文です。二番目の文です。三番目の文です。"
    chunks = split_text_into_chunks(text, max_chars=16)
    assert len(chunks) >= 2
    assert all(len(c) <= 16 for c in chunks)
    assert "".join(chunks) == text

    # 境界トークンが無い場合は max_chars で強制分割
    continuous = "あ" * 25
    forced = split_text_into_chunks(continuous, max_chars=10)
    assert forced == ["あ" * 10, "あ" * 10, "あ" * 5]

    with pytest.raises(ValueError):
        split_text_into_chunks("abc", max_chars=0)


def test_strip_thinking_tags() -> None:
    """<think> および Gemma 4 思考チャンネルの除去を検証する。"""
    assert strip_thinking_tags("<think>推論内容\n続き</think>\n校正結果です。") == "校正結果です。"
    assert strip_thinking_tags("<THINK>abc</THINK>本文") == "本文"
    assert strip_thinking_tags("前文<think>未閉じ推論") == "前文"
    assert strip_thinking_tags("<|channel>thought\n推論\n<channel|>本文") == "本文"
    assert strip_thinking_tags("<|channel>thought\n<channel|>本文") == "本文"
    assert strip_thinking_tags("前文<|channel>thought未閉じ") == "前文"
    assert strip_thinking_tags("  通常テキスト  ") == "通常テキスト"


def test_build_proofread_messages() -> None:
    """全対応モードのメッセージ生成と未対応モード例外を検証する。"""
    for mode in ("readable", "light", "summary"):
        messages = build_proofread_messages("テスト文字起こし", mode)
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        assert "テスト文字起こし" in messages[1]["content"]

    with pytest.raises(ProofreadError) as exc_info:
        build_proofread_messages("テスト", "unknown-mode")
    assert exc_info.value.code == "INVALID_PROOFREAD_MODE"


# --- llm_runtime ---


def test_normalize_platform_and_resolve_asset() -> None:
    """OS/アーキテクチャ正規化と配布アセット解決を検証する。"""
    assert _normalize_platform("win32", "AMD64") == ("win32", "amd64")
    assert _normalize_platform("linux", "x86_64") == ("linux", "amd64")
    assert _normalize_platform("darwin", "arm64") == ("darwin", "arm64")
    assert _normalize_platform("linux", "aarch64") == ("linux", "arm64")

    win_asset = resolve_runtime_asset("win32", "x86_64")
    assert win_asset.binary_name == "llama-server.exe"
    assert win_asset.archive_type == "zip"

    linux_asset = resolve_runtime_asset("linux", "x86_64")
    assert linux_asset.binary_name == "llama-server"
    assert linux_asset.archive_type == "tar.gz"

    mac_asset = resolve_runtime_asset("darwin", "arm64")
    assert mac_asset.binary_name == "llama-server"
    assert mac_asset.archive_type == "tar.gz"

    with pytest.raises(LlmRuntimeError):
        resolve_runtime_asset("freebsd", "riscv64")


def test_safe_extract_zip_valid_and_malicious(tmp_path: Path) -> None:
    """zip 正常展開と Zip Slip・絶対パス・シンボリックリンク拒否を検証する。"""
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("sub/llama-server.exe", b"binary")
    dest = tmp_path / "out_good"
    safe_extract_zip(good_zip, dest)
    assert (dest / "sub" / "llama-server.exe").read_bytes() == b"binary"

    # パストラバーサル
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
    with pytest.raises(LlmRuntimeError):
        safe_extract_zip(evil_zip, tmp_path / "out_evil")

    # 絶対パス
    abs_zip = tmp_path / "abs.zip"
    with zipfile.ZipFile(abs_zip, "w") as zf:
        zf.writestr("/etc/passwd", b"bad")
    with pytest.raises(LlmRuntimeError):
        safe_extract_zip(abs_zip, tmp_path / "out_abs")

    # シンボリックリンク
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "target")
    with pytest.raises(LlmRuntimeError):
        safe_extract_zip(sym_zip, tmp_path / "out_sym")


def _add_tar_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o755) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = mode
    tf.addfile(info, io.BytesIO(data))


def test_safe_extract_tar_valid_and_malicious(tmp_path: Path) -> None:
    """tar.gz 正常展開（相対リンク含む）と危険エントリ拒否を検証する。"""
    good_tar = tmp_path / "good.tar.gz"
    with tarfile.open(good_tar, "w:gz") as tf:
        _add_tar_bytes(tf, "pkg/llama-server", b"bin", mode=0o755)
        _add_tar_bytes(tf, "pkg/libllama.so.1", b"so", mode=0o644)
        sym = tarfile.TarInfo(name="pkg/libllama.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "libllama.so.1"
        tf.addfile(sym)

    dest = tmp_path / "tar_good"
    safe_extract_tar(good_tar, dest)
    assert (dest / "pkg" / "llama-server").read_bytes() == b"bin"
    assert (dest / "pkg" / "libllama.so").is_symlink()

    # パストラバーサル
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        _add_tar_bytes(tf, "../escape.txt", b"bad")
    with pytest.raises(LlmRuntimeError):
        safe_extract_tar(evil_tar, tmp_path / "tar_evil")

    # ディレクトリ外へのシンボリックリンク
    esc_sym_tar = tmp_path / "esc_sym.tar.gz"
    with tarfile.open(esc_sym_tar, "w:gz") as tf:
        sym = tarfile.TarInfo(name="pkg/bad_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../../outside"
        tf.addfile(sym)
    with pytest.raises(LlmRuntimeError):
        safe_extract_tar(esc_sym_tar, tmp_path / "tar_esc_sym")

    # ハードリンク
    lnk_tar = tmp_path / "lnk.tar.gz"
    with tarfile.open(lnk_tar, "w:gz") as tf:
        _add_tar_bytes(tf, "pkg/a", b"data")
        lnk = tarfile.TarInfo(name="pkg/b")
        lnk.type = tarfile.LNKTYPE
        lnk.linkname = "pkg/a"
        tf.addfile(lnk)
    with pytest.raises(LlmRuntimeError):
        safe_extract_tar(lnk_tar, tmp_path / "tar_lnk")


def test_ensure_llama_server_env_override_and_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """環境変数優先・既存再利用・SHA-256 検証・キャンセルを検証する。"""
    custom_bin = tmp_path / "custom-llama-server"
    custom_bin.write_bytes(b"ok")
    monkeypatch.setenv("AUDIOTRANSCRIBER_LLAMA_SERVER_BIN", str(custom_bin))
    assert ensure_llama_server(tmp_path) == custom_bin

    monkeypatch.setenv("AUDIOTRANSCRIBER_LLAMA_SERVER_BIN", str(tmp_path / "missing"))
    with pytest.raises(LlmRuntimeError):
        ensure_llama_server(tmp_path)
    monkeypatch.delenv("AUDIOTRANSCRIBER_LLAMA_SERVER_BIN", raising=False)

    # 正常 zip ダウンロードと SHA-256 一致
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("llama-bin/llama-server", b"fake-server-bin")
    zip_bytes = buf.getvalue()
    valid_sha = hashlib.sha256(zip_bytes).hexdigest()
    asset = LlamaRuntimeAsset(
        url="https://example.invalid/llama.zip",
        sha256=valid_sha,
        archive_type="zip",
        binary_name="llama-server",
    )

    dl_calls = 0

    def fake_downloader(url: str, dest_path: Path, cancel_event: threading.Event | None) -> str:
        nonlocal dl_calls
        dl_calls += 1
        dest_path.write_bytes(zip_bytes)
        return valid_sha

    app_root = tmp_path / "app"
    bin_path = ensure_llama_server(app_root, downloader=fake_downloader, asset=asset)
    assert bin_path.is_file()
    assert app_root / ".runtime" / "llama.cpp" / LLAMA_CPP_RELEASE_TAG in bin_path.parents
    assert dl_calls == 1

    # 既存バイナリは再ダウンロードしない
    bin_path_2 = ensure_llama_server(app_root, downloader=fake_downloader, asset=asset)
    assert bin_path_2 == bin_path
    assert dl_calls == 1

    # SHA-256 不一致は拒否し、一時ファイルも残さない
    bad_root = tmp_path / "bad_app"

    def bad_downloader(url: str, dest_path: Path, cancel_event: threading.Event | None) -> str:
        dest_path.write_bytes(zip_bytes)
        return "0" * 64

    with pytest.raises(LlmRuntimeError):
        ensure_llama_server(bad_root, downloader=bad_downloader, asset=asset)
    runtime_dir = bad_root / ".runtime" / "llama.cpp"
    assert not list(runtime_dir.glob(".download_*.tmp"))

    # 事前キャンセル
    cancel_event = threading.Event()
    cancel_event.set()
    with pytest.raises(ProofreadCancelledError):
        ensure_llama_server(tmp_path / "cancel_app", cancel_event=cancel_event, asset=asset)


def test_ensure_gguf_model_single_and_split(tmp_path: Path) -> None:
    """単一 GGUF・2 分割 GGUF・キャッシュ再利用・未対応モデル拒否を検証する。"""
    calls: list[tuple[str, str, str]] = []

    def fake_hf(repo_id: str, filename: str, local_dir: str) -> str:
        calls.append((repo_id, filename, local_dir))
        target = Path(local_dir) / filename
        target.write_bytes(b"gguf-data")
        return str(target)

    # 単一ファイルモデル
    p1 = ensure_gguf_model(tmp_path, "qwen2.5-1.5b", hf_downloader=fake_hf)
    assert p1.is_file()
    assert p1.parent == tmp_path / ".cache" / "llm" / "qwen2.5-1.5b"
    assert len(calls) == 1

    # 既存時はスキップ
    p1_again = ensure_gguf_model(tmp_path, "qwen2.5-1.5b", hf_downloader=fake_hf)
    assert p1_again == p1
    assert len(calls) == 1

    # 2 分割モデル（qwen2.5-7b）
    spec7 = LLM_MODEL_SPECS["qwen2.5-7b"]
    p7 = ensure_gguf_model(tmp_path, "qwen2.5-7b", hf_downloader=fake_hf)
    assert p7.name == spec7.primary_file
    downloaded_files = [item[1] for item in calls[1:]]
    assert downloaded_files == list(spec7.files)

    # Gemma 4 モデル（Apache 2.0）
    before_gemma = len(calls)
    for mid in ("gemma-4-e2b", "gemma-4-e4b"):
        spec = LLM_MODEL_SPECS[mid]
        pg = ensure_gguf_model(tmp_path, mid, hf_downloader=fake_hf)
        assert pg.name == spec.primary_file
        assert pg.parent == tmp_path / ".cache" / "llm" / mid
    gemma_calls = calls[before_gemma:]
    assert gemma_calls[0][0] == "unsloth/gemma-4-E2B-it-GGUF"
    assert gemma_calls[0][1] == "gemma-4-E2B-it-Q4_K_M.gguf"
    assert gemma_calls[1][0] == "unsloth/gemma-4-E4B-it-GGUF"
    assert gemma_calls[1][1] == "gemma-4-E4B-it-Q4_K_M.gguf"

    # 未対応・除外済みモデル（非商用・独自規約モデルは除外）
    for excluded_id in ("unknown-llm", "qwen2.5-3b", "gemma-3-1b", "gemma-3-4b"):
        with pytest.raises(LlmModelDownloadError):
            ensure_gguf_model(tmp_path, excluded_id, hf_downloader=fake_hf)


# --- llm_engine ---


def test_llama_cpp_engine_chunking_qwen3_thinking_and_cleanup(tmp_path: Path) -> None:
    """複数チャンク校正・Qwen3 の思考抑止・<think> 除去・プロセス停止を検証する。"""
    proc = _FakeProcess()
    payloads: list[dict[str, Any]] = []

    def fake_chat(port: int, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        payloads.append(payload)
        idx = len(payloads)
        return {
            "choices": [
                {"message": {"content": f"<think>思考{idx}</think>整形済みテキスト{idx}"}}
            ]
        }

    config = AppConfig(app_root=tmp_path, proofread_chunk_chars=12)
    engine = LlamaCppProofreadEngine(
        config=config,
        runtime_resolver=lambda root, cancel: tmp_path / "llama-server",
        model_resolver=lambda root, mid, cancel: tmp_path / "model.gguf",
        server_starter=lambda b, m, p, c: proc,
        health_waiter=lambda port, pr, cancel: None,
        chat_requester=fake_chat,
    )
    progress = _RecordingProofreadProgress()
    res = engine.proofread(
        "最初の文章です。二番目の文章です。三番目の文章です。",
        ProofreadOptions(llm_model="qwen3-4b", mode="readable"),
        threading.Event(),
        progress,
    )

    assert res.total_chunks == len(payloads)
    assert res.total_chunks >= 2
    assert "<think>" not in res.text
    assert "整形済みテキスト1" in res.text
    assert all(p.get("chat_template_kwargs") == {"enable_thinking": False} for p in payloads)
    assert progress.stages == [
        ProofreadStage.PREPARING_RUNTIME,
        ProofreadStage.DOWNLOADING_MODEL,
        ProofreadStage.LOADING_MODEL,
        ProofreadStage.PROOFREADING,
    ]
    assert progress.chunks[0] == (0, res.total_chunks, "")
    assert progress.chunks[-1][0] == res.total_chunks
    assert proc.terminated and proc.waited


def test_llama_cpp_engine_terminates_on_error_and_empty_text(tmp_path: Path) -> None:
    """例外時の確実なプロセス停止と空テキスト早期リターンを検証する。"""
    proc = _FakeProcess()
    engine = LlamaCppProofreadEngine(
        config=AppConfig(app_root=tmp_path),
        runtime_resolver=lambda root, cancel: tmp_path / "llama-server",
        model_resolver=lambda root, mid, cancel: tmp_path / "model.gguf",
        server_starter=lambda b, m, p, c: proc,
        health_waiter=lambda port, pr, cancel: None,
        chat_requester=lambda port, payload, timeout: (_ for _ in ()).throw(
            ProofreadError("応答失敗")
        ),
    )
    progress = _RecordingProofreadProgress()

    # 空テキストはサーバ起動せず完了
    empty_res = engine.proofread(
        "   ",
        ProofreadOptions(llm_model="qwen2.5-1.5b", mode="readable"),
        threading.Event(),
        progress,
    )
    assert empty_res.text == ""
    assert empty_res.total_chunks == 0
    assert not proc.terminated

    # 推論エラー時も finally でプロセス停止
    with pytest.raises(ProofreadError):
        engine.proofread(
            "本文テスト",
            ProofreadOptions(llm_model="qwen2.5-1.5b", mode="readable"),
            threading.Event(),
            progress,
        )
    assert proc.terminated and proc.waited


def test_llama_cpp_engine_gemma4_thinking_and_strip(tmp_path: Path) -> None:
    """Gemma 4 指定時に enable_thinking=False 送信と思考チャンネル除去が行われることを検証する。"""
    proc = _FakeProcess()
    payloads: list[dict[str, Any]] = []

    def fake_chat(port: int, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        payloads.append(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": "<|channel>thought\n内部推論<channel|>Gemma4校正済みテキスト"
                    }
                }
            ]
        }

    engine = LlamaCppProofreadEngine(
        config=AppConfig(app_root=tmp_path),
        runtime_resolver=lambda root, cancel: tmp_path / "llama-server",
        model_resolver=lambda root, mid, cancel: tmp_path / "gemma4.gguf",
        server_starter=lambda b, m, p, c: proc,
        health_waiter=lambda port, pr, cancel: None,
        chat_requester=fake_chat,
    )
    progress = _RecordingProofreadProgress()
    res = engine.proofread(
        "テスト本文です。",
        ProofreadOptions(llm_model="gemma-4-e2b", mode="readable"),
        threading.Event(),
        progress,
    )

    assert len(payloads) == 1
    assert payloads[0].get("chat_template_kwargs") == {"enable_thinking": False}
    assert res.text == "Gemma4校正済みテキスト"
    assert "channel" not in res.text
    assert proc.terminated and proc.waited


# --- API / JobManager 統合テスト ---


def test_api_options_includes_proofread_section(tmp_path: Path) -> None:
    """GET /api/options に proofread セクションが含まれることを検証する。"""
    client, _, _ = _make_client(tmp_path)
    with client:
        res = client.get("/api/options")
        assert res.status_code == 200
        body = res.json()
        assert "proofread" in body
        pf = body["proofread"]
        model_ids = {m["value"] for m in pf["models"]}
        assert model_ids == {
            "qwen2.5-1.5b",
            "qwen3-4b",
            "qwen2.5-7b",
            "gemma-4-e2b",
            "gemma-4-e4b",
        }
        assert any(m["value"] == "readable" for m in pf["modes"])
        assert pf["defaults"]["llm_model"] == "qwen2.5-1.5b"
        assert pf["defaults"]["mode"] == "readable"


def test_proofread_end_to_end_download_and_memory_release(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """校正開始→完了→TXTダウンロード・メモリ排他解放・ログ秘匿を検証する。"""
    secret_text = "秘密の校正済みテキストXYZ123"
    p_engine = FakeProofreadEngine(result_text=secret_text)
    client, w_engine, _ = _make_client(tmp_path, proofread_engine=p_engine)
    caplog.set_level(logging.DEBUG)

    with client:
        job_id = _upload_and_complete_job(client, filename="meeting.mp3")
        # 文字起こし開始前に LLM 解放が呼ばれていること
        assert p_engine.release_calls >= 1

        res = client.post(
            f"/api/jobs/{job_id}/proofread",
            json={"llm_model": "qwen2.5-1.5b", "mode": "readable"},
        )
        assert res.status_code == 202
        done = _wait_for_terminal_proofread(client, job_id)
        assert done["status"] == "completed"
        assert done["text"] == secret_text
        # 校正開始前に Whisper 解放が呼ばれていること
        assert w_engine.release_calls >= 1

        dl = client.get(f"/api/jobs/{job_id}/download?format=txt&source=proofread")
        assert dl.status_code == 200
        assert dl.text == secret_text
        assert "meeting_proofread.txt" in dl.headers.get("content-disposition", "")

        # 校正済みテキストは SRT 非対応
        bad_fmt = client.get(f"/api/jobs/{job_id}/download?format=srt&source=proofread")
        assert bad_fmt.status_code == 400
        bad_src = client.get(f"/api/jobs/{job_id}/download?format=txt&source=invalid")
        assert bad_src.status_code == 400

    assert secret_text not in caplog.text


def test_proofread_conflicts_cancel_and_validation(tmp_path: Path) -> None:
    """排他制御・health.busy・キャンセル・入力検証・404・Origin 拒否を検証する。"""
    started = threading.Event()
    allow_finish = threading.Event()

    def blocking_handler(
        text: str,
        options: ProofreadOptions,
        cancel_event: threading.Event,
        progress: ProofreadProgressCallback,
    ) -> ProofreadResult:
        progress.on_stage_change(ProofreadStage.PROOFREADING)
        started.set()
        while not allow_finish.is_set():
            if cancel_event.is_set():
                raise ProofreadCancelledError()
            time.sleep(0.01)
        return ProofreadResult(
            text="完了", llm_model=options.llm_model, mode=options.mode, total_chunks=1
        )

    p_engine = FakeProofreadEngine(handler=blocking_handler)
    client, _, _ = _make_client(tmp_path, proofread_engine=p_engine)

    with client:
        job_id = _upload_and_complete_job(client)

        # 未実行ジョブの GET /proofread は 404
        assert client.get(f"/api/jobs/{job_id}/proofread").status_code == 404

        # 不正な llm_model / mode は 400
        r_bad_model = client.post(
            f"/api/jobs/{job_id}/proofread", json={"llm_model": "bad", "mode": "readable"}
        )
        assert r_bad_model.status_code == 400
        r_bad_mode = client.post(
            f"/api/jobs/{job_id}/proofread", json={"llm_model": "qwen2.5-1.5b", "mode": "bad"}
        )
        assert r_bad_mode.status_code == 400

        # 不正 Origin は 403
        r_bad_origin = client.post(
            f"/api/jobs/{job_id}/proofread",
            json={"llm_model": "qwen2.5-1.5b", "mode": "readable"},
            headers={"Origin": "https://evil.example"},
        )
        assert r_bad_origin.status_code == 403

        # 実行中は health.busy=True・二重校正 409・新規文字起こし 409
        r_start = client.post(
            f"/api/jobs/{job_id}/proofread",
            json={"llm_model": "qwen2.5-1.5b", "mode": "readable"},
        )
        assert r_start.status_code == 202
        assert started.wait(timeout=3.0)

        assert client.get("/api/health").json()["busy"] is True
        r_dup = client.post(
            f"/api/jobs/{job_id}/proofread",
            json={"llm_model": "qwen2.5-1.5b", "mode": "readable"},
        )
        assert r_dup.status_code == 409
        r_new_job = client.post(
            "/api/transcribe",
            files={"file": ("next.mp3", b"dummy", "audio/mpeg")},
            data={"model_size": "tiny", "device": "cpu", "compute_type": "int8"},
        )
        assert r_new_job.status_code == 409
        assert r_new_job.json()["error"]["code"] == "PROOFREAD_ALREADY_RUNNING"

        # キャンセル
        r_cancel = client.post(f"/api/jobs/{job_id}/proofread/cancel")
        assert r_cancel.status_code == 202
        done = _wait_for_terminal_proofread(client, job_id)
        assert done["status"] == "canceled"
        assert client.get("/api/health").json()["busy"] is False


def test_proofread_empty_transcript_and_incomplete_job(tmp_path: Path) -> None:
    """空テキストジョブの 400 と未完了ジョブへの校正 409 を検証する。"""
    whisper_empty = FakeWhisperEngine(segments=[Segment(start=0.0, end=1.0, text="   ")])
    client_empty, _, _ = _make_client(tmp_path / "empty", whisper_engine=whisper_empty)
    with client_empty:
        job_id = _upload_and_complete_job(client_empty)
        res = client_empty.post(
            f"/api/jobs/{job_id}/proofread",
            json={"llm_model": "qwen2.5-1.5b", "mode": "readable"},
        )
        assert res.status_code == 400
        assert res.json()["error"]["code"] == "EMPTY_TRANSCRIPT"

    # 未完了ジョブへの校正は 409
    w_started = threading.Event()
    w_finish = threading.Event()

    def slow_whisper(
        audio_path: Path, options: Any, cancel_event: threading.Event, progress: Any
    ) -> Any:
        w_started.set()
        while not w_finish.is_set() and not cancel_event.is_set():
            time.sleep(0.01)
        from app.models import TranscriptionResult

        return TranscriptionResult(segments=[])

    whisper_slow = FakeWhisperEngine(handler=slow_whisper)
    client_slow, _, _ = _make_client(tmp_path / "slow", whisper_engine=whisper_slow)
    with client_slow:
        r = client_slow.post(
            "/api/transcribe",
            files={"file": ("a.mp3", b"dummy", "audio/mpeg")},
            data={"model_size": "tiny", "device": "cpu", "compute_type": "int8"},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert w_started.wait(timeout=3.0)
        r_pf = client_slow.post(
            f"/api/jobs/{job_id}/proofread",
            json={"llm_model": "qwen2.5-1.5b", "mode": "readable"},
        )
        assert r_pf.status_code == 409
        w_finish.set()
        wait_for_terminal_job(client_slow, job_id)
