"""テスト共通フィクスチャと FakeWhisperEngine 定義。"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig
from app.engine import TranscriptionProgressCallback
from app.main import create_app
from app.models import (
    JobStage,
    ResolvedRuntime,
    Segment,
    TranscriptionCancelledError,
    TranscriptionOptions,
    TranscriptionResult,
)


@dataclass
class RecordedCall:
    """FakeWhisperEngine が記録する 1 回分の呼び出し情報。"""

    audio_path: Path
    options: TranscriptionOptions


@dataclass
class FakeWhisperEngine:
    """テスト用の決定論的フェイク文字起こしエンジン。"""

    detected_language: str | None = "ja"
    language_probability: float | None = 0.98
    segments: list[Segment] = field(
        default_factory=lambda: [
            Segment(start=0.0, end=1.5, text="こんにちは。"),
            Segment(start=1.5, end=3.25, text="テスト音声です。"),
        ]
    )
    runtime: ResolvedRuntime | None = None
    calls: list[RecordedCall] = field(default_factory=list)
    release_calls: int = 0
    on_start: (
        Callable[[Path, TranscriptionOptions, threading.Event, TranscriptionProgressCallback], None]
        | None
    ) = None
    handler: (
        Callable[
            [Path, TranscriptionOptions, threading.Event, TranscriptionProgressCallback],
            TranscriptionResult,
        ]
        | None
    ) = None
    error_to_raise: Exception | None = None
    emit_segments_via_progress: bool = True

    def transcribe(
        self,
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: TranscriptionProgressCallback,
    ) -> TranscriptionResult:
        self.calls.append(RecordedCall(audio_path=audio_path, options=options))
        if self.on_start is not None:
            self.on_start(audio_path, options, cancel_event, progress)
        if self.handler is not None:
            return self.handler(audio_path, options, cancel_event, progress)
        if cancel_event.is_set():
            raise TranscriptionCancelledError()

        resolved_runtime = self.runtime or ResolvedRuntime(
            requested_device=options.device,
            resolved_device="cpu",
            requested_compute_type=options.compute_type,
            resolved_compute_type="int8"
            if options.compute_type in ("auto", "float16")
            else options.compute_type,
            fallback_used=(options.device == "auto"),
            fallback_reason="テスト用 CPU 実行" if options.device == "auto" else None,
        )
        progress.on_stage_change(JobStage.LOADING_MODEL, resolved_runtime)
        if self.error_to_raise is not None:
            raise self.error_to_raise
        progress.on_stage_change(JobStage.TRANSCRIBING, resolved_runtime)
        progress.on_metadata(self.detected_language, self.language_probability)

        if self.emit_segments_via_progress:
            for seg in self.segments:
                if cancel_event.is_set():
                    raise TranscriptionCancelledError()
                progress.on_segment(seg)

        return TranscriptionResult(
            detected_language=self.detected_language,
            language_probability=self.language_probability,
            segments=list(self.segments),
            runtime=resolved_runtime,
        )

    def release_cache(self) -> None:
        self.release_calls += 1


@pytest.fixture
def make_config() -> Callable[..., AppConfig]:
    """テスト用 AppConfig ビルダーを返す。"""

    def _build(**overrides: Any) -> AppConfig:
        return AppConfig(**overrides)

    return _build


@pytest.fixture
def fake_engine() -> FakeWhisperEngine:
    """標準 FakeWhisperEngine を返す。"""
    return FakeWhisperEngine()


@pytest.fixture
def client_factory() -> Iterator[Callable[..., TestClient]]:
    """TestClient(base_url="http://127.0.0.1") を安全に管理するファクトリ。"""
    opened: list[TestClient] = []

    def _create(
        *,
        config: AppConfig | None = None,
        engine: Any | None = None,
        raise_server_exceptions: bool = False,
    ) -> TestClient:
        app = create_app(
            config=config or AppConfig(),
            engine=engine if engine is not None else FakeWhisperEngine(),
        )
        client = TestClient(
            app,
            base_url="http://127.0.0.1",
            raise_server_exceptions=raise_server_exceptions,
        )
        client.__enter__()
        opened.append(client)
        return client

    try:
        yield _create
    finally:
        for client in reversed(opened):
            client.__exit__(None, None, None)


def wait_for_terminal_job(
    client: TestClient, job_id: str, *, timeout: float = 5.0
) -> dict[str, Any]:
    """ジョブが終了状態（completed / failed / canceled）になるまで待機する。"""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        data = res.json()
        if data["status"] in ("completed", "failed", "canceled"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"ジョブ {job_id} が {timeout} 秒以内に終了しませんでした。")
