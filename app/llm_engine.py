"""ローカル LLM（llama.cpp サーバ）による日本語文章校正エンジン。"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from app.config import (
    DEFAULT_LLM_MAX_TOKENS,
    DEFAULT_PROOFREAD_CHUNK_CHARS,
    LLM_MODEL_SPECS,
    AppConfig,
)
from app.llm_runtime import ensure_gguf_model, ensure_llama_server
from app.models import (
    LlmRuntimeError,
    ProofreadCancelledError,
    ProofreadError,
    ProofreadOptions,
    ProofreadResult,
    ProofreadStage,
)

logger = logging.getLogger(__name__)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", flags=re.IGNORECASE | re.DOTALL)
_GEMMA_THOUGHT_BLOCK_RE = re.compile(
    r"<\|channel>thought.*?<channel\|>", flags=re.IGNORECASE | re.DOTALL
)
_UNCLOSED_GEMMA_THOUGHT_RE = re.compile(
    r"<\|channel>thought.*$", flags=re.IGNORECASE | re.DOTALL
)
_BOUNDARY_TOKENS: tuple[str, ...] = ("。\n", "\n\n", "\n", "。", "！", "？", ". ", "! ", "? ")

_MODE_INSTRUCTIONS: dict[str, str] = {
    "readable": (
        "以下の音声文字起こしテキストを、読みやすい自然な日本語の文章に校正・整形してください。\n"
        "- 誤字・脱字・誤変換を文脈から修正する。\n"
        "- 句読点（、。）と適切な段落分け（改行）を補う。\n"
        "- 「えーと」「あのー」「まあ」などのフィラーや不要な言い直しを削る。\n"
        "- 元の発言の意味・事実・固有表現を勝手に創作したり改変したりしない。\n"
        "- 前置き・挨拶・解説・注釈・見出し装飾は一切書かず、校正後の本文のみを出力する。"
    ),
    "light": (
        "以下の音声文字起こしテキストを、元の発言や口調をなるべく維持したまま軽く校正してください。\n"
        "- 明らかな誤字・脱字・誤変換のみ修正する。\n"
        "- 句読点（、。）と読みやすい改行のみ整える。\n"
        "- 要約や大幅な言い換え、事実の追加・削除は行わない。\n"
        "- 前置き・挨拶・解説は一切書かず、校正後の本文のみを出力する。"
    ),
    "summary": (
        "以下の音声文字起こしテキストの要点を、分かりやすい日本語の箇条書きで整理してください。\n"
        "- 重要な事実・決定事項・話題を簡潔な箇条書き（「- 」形式）でまとめる。\n"
        "- 元の発言にない内容を推測で付け足さない。\n"
        "- 前置き・挨拶・締めのコメントは一切書かず、箇条書き本文のみを出力する。"
    ),
}


class ProofreadProgressCallback(Protocol):
    """文章校正進捗を受け取るコールバック契約。"""

    def on_stage_change(self, stage: ProofreadStage) -> None: ...

    def on_chunk_progress(self, completed: int, total: int, partial_text: str) -> None: ...


class ProofreadEngine(Protocol):
    """文章校正エンジン共通インターフェース。"""

    def proofread(
        self,
        text: str,
        options: ProofreadOptions,
        cancel_event: threading.Event,
        progress: ProofreadProgressCallback,
    ) -> ProofreadResult: ...

    def release_cache(self) -> None: ...


def split_text_into_chunks(
    text: str,
    max_chars: int = DEFAULT_PROOFREAD_CHUNK_CHARS,
) -> list[str]:
    """長文を改行・句点優先で max_chars 以内のチャンクに分割する。"""
    if max_chars <= 0:
        raise ValueError("max_chars は 1 以上で指定してください。")
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    min_split_pos = max(1, max_chars // 2)

    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining.strip())
            break

        window = remaining[:max_chars]
        split_at = -1
        for token in _BOUNDARY_TOKENS:
            idx = window.rfind(token)
            if idx != -1:
                candidate = idx + len(token)
                if candidate >= min_split_pos:
                    split_at = candidate
                    break

        if split_at == -1:
            split_at = max_chars

        piece = remaining[:split_at].strip()
        if piece:
            chunks.append(piece)
        remaining = remaining[split_at:].lstrip()

    return chunks


def strip_thinking_tags(text: str) -> str:
    """思考モードモデルが出力し得る <think> や Gemma 4 思考チャンネルを除去する。"""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    cleaned = _GEMMA_THOUGHT_BLOCK_RE.sub("", cleaned)
    cleaned = _UNCLOSED_GEMMA_THOUGHT_RE.sub("", cleaned)
    return cleaned.strip()


def build_proofread_messages(chunk: str, mode: str) -> list[dict[str, str]]:
    """校正モードに応じたシステム／ユーザープロンプトを構築する。"""
    instruction = _MODE_INSTRUCTIONS.get(mode)
    if instruction is None:
        raise ProofreadError("未対応の校正モードです。", code="INVALID_PROOFREAD_MODE")
    return [
        {
            "role": "system",
            "content": (
                "あなたは日本語の音声文字起こし校正アシスタントです。"
                "指示に従い、余計な前置きや解説を含めず結果の本文のみを出力してください。"
            ),
        },
        {
            "role": "user",
            "content": f"{instruction}\n\n---\n{chunk}\n---",
        },
    ]


def _pick_free_loopback_port() -> int:
    """127.0.0.1 の一時空きポート番号を返す。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _default_server_starter(binary_path: Path, model_path: Path, port: int, ctx_size: int) -> Any:
    """llama-server をローカル専用（127.0.0.1）でバックグラウンド起動する。"""
    threads = max(1, min(os.cpu_count() or 2, 8))
    cmd = [
        str(binary_path),
        "--model",
        str(model_path),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--ctx-size",
        str(ctx_size),
        "--threads",
        str(threads),
        "--parallel",
        "1",
    ]
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window
    try:
        return subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        raise LlmRuntimeError("ローカル LLM サーバの起動に失敗しました。") from exc


def _wait_for_server_health(
    port: int,
    proc: Any,
    cancel_event: threading.Event,
    *,
    timeout_seconds: float = 120.0,
    poll_interval: float = 0.4,
) -> None:
    """llama-server の /health が 200 を返すまで待機する（プロキシ経由しない）。"""
    url = f"http://127.0.0.1:{port}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_seconds

    while time.monotonic() < deadline:
        if cancel_event.is_set():
            raise ProofreadCancelledError()
        if proc.poll() is not None:
            raise LlmRuntimeError(
                "ローカル LLM サーバが起動中に終了しました。"
                "メモリ不足の可能性があるため、より軽量なモデル（Qwen2.5 1.5B）をお試しください。"
            )
        try:
            with opener.open(url, timeout=1.0) as resp:
                if int(getattr(resp, "status", 0)) == 200:
                    return
        except Exception:
            pass
        if cancel_event.wait(poll_interval):
            raise ProofreadCancelledError()

    raise LlmRuntimeError("ローカル LLM サーバの起動がタイムアウトしました。")


def _default_chat_requester(
    port: int,
    payload: dict[str, Any],
    timeout_seconds: float,
) -> dict[str, Any]:
    """llama-server の OpenAI 互換チャット補完 API をプロキシなしで呼び出す。"""
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            raw = resp.read().decode("utf-8")
            return dict(json.loads(raw))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise ProofreadError("ローカル LLM からの応答取得に失敗しました。") from exc


def _terminate_process(proc: Any) -> None:
    """起動した llama-server プロセスを確実に停止する。"""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except Exception:
            proc.kill()
            proc.wait(timeout=2.0)
    except Exception:
        pass


class LlamaCppProofreadEngine:
    """llama.cpp ポータブルサーバを用いた文章校正エンジン（DI 対応）。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        runtime_resolver: Callable[[Path, threading.Event], Path] | None = None,
        model_resolver: Callable[[Path, str, threading.Event], Path] | None = None,
        server_starter: Callable[[Path, Path, int, int], Any] | None = None,
        health_waiter: Callable[[int, Any, threading.Event], None] | None = None,
        chat_requester: Callable[[int, dict[str, Any], float], dict[str, Any]] | None = None,
    ) -> None:
        self._config = config
        self._runtime_resolver = (
            runtime_resolver if runtime_resolver is not None else ensure_llama_server
        )
        self._model_resolver = model_resolver if model_resolver is not None else ensure_gguf_model
        self._server_starter = (
            server_starter if server_starter is not None else _default_server_starter
        )
        self._health_waiter = (
            health_waiter if health_waiter is not None else _wait_for_server_health
        )
        self._chat_requester = (
            chat_requester if chat_requester is not None else _default_chat_requester
        )
        self._proc_lock = threading.Lock()
        self._active_proc: Any | None = None

    def release_cache(self) -> None:
        """稼働中の llama-server プロセスがあれば停止してメモリを解放する。"""
        with self._proc_lock:
            proc = self._active_proc
            self._active_proc = None
        _terminate_process(proc)

    def proofread(
        self,
        text: str,
        options: ProofreadOptions,
        cancel_event: threading.Event,
        progress: ProofreadProgressCallback,
    ) -> ProofreadResult:
        """文字起こしテキストをチャンク分割し、ローカル LLM で順次校正して返す。"""
        if cancel_event.is_set():
            raise ProofreadCancelledError()

        spec = LLM_MODEL_SPECS.get(options.llm_model)
        if spec is None:
            raise ProofreadError("指定されたローカル LLM モデルは未対応です。")

        chunks = split_text_into_chunks(text, self._config.proofread_chunk_chars)
        if not chunks:
            return ProofreadResult(
                text="",
                llm_model=options.llm_model,
                mode=options.mode,
                total_chunks=0,
            )

        progress.on_stage_change(ProofreadStage.PREPARING_RUNTIME)
        binary_path = self._runtime_resolver(self._config.app_root, cancel_event)
        if cancel_event.is_set():
            raise ProofreadCancelledError()

        progress.on_stage_change(ProofreadStage.DOWNLOADING_MODEL)
        model_path = self._model_resolver(self._config.app_root, options.llm_model, cancel_event)
        if cancel_event.is_set():
            raise ProofreadCancelledError()

        progress.on_stage_change(ProofreadStage.LOADING_MODEL)
        port = _pick_free_loopback_port()
        proc = self._server_starter(binary_path, model_path, port, self._config.llm_ctx_size)
        with self._proc_lock:
            self._active_proc = proc

        try:
            self._health_waiter(port, proc, cancel_event)
            if cancel_event.is_set():
                raise ProofreadCancelledError()

            total = len(chunks)
            progress.on_stage_change(ProofreadStage.PROOFREADING)
            progress.on_chunk_progress(0, total, "")

            outputs: list[str] = []
            for idx, chunk in enumerate(chunks, start=1):
                if cancel_event.is_set():
                    raise ProofreadCancelledError()

                payload: dict[str, Any] = {
                    "messages": build_proofread_messages(chunk, options.mode),
                    "temperature": 0.2,
                    "max_tokens": DEFAULT_LLM_MAX_TOKENS,
                }
                if spec.disable_thinking:
                    payload["chat_template_kwargs"] = {"enable_thinking": False}

                logger.info("文章校正チャンク処理開始 (%d/%d, mode=%s)", idx, total, options.mode)
                response = self._chat_requester(port, payload, self._config.llm_timeout_seconds)
                if cancel_event.is_set():
                    raise ProofreadCancelledError()

                choices = response.get("choices")
                if not isinstance(choices, list) or not choices:
                    raise ProofreadError("ローカル LLM から有効な応答が返されませんでした。")
                message = choices[0].get("message") if isinstance(choices[0], dict) else None
                raw_content = message.get("content") if isinstance(message, dict) else None
                if not isinstance(raw_content, str):
                    raise ProofreadError("ローカル LLM の応答形式が不正です。")

                cleaned = strip_thinking_tags(raw_content)
                if cleaned:
                    outputs.append(cleaned)
                progress.on_chunk_progress(idx, total, "\n\n".join(outputs))

            final_text = "\n\n".join(outputs)
            return ProofreadResult(
                text=final_text,
                llm_model=options.llm_model,
                mode=options.mode,
                total_chunks=total,
            )
        finally:
            with self._proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None
            _terminate_process(proc)
