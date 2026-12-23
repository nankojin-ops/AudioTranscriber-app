"""全 HTTP API エンドポイントの統合テスト。"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from app.config import ALLOWED_EXTENSIONS, AppConfig
from app.models import (
    JobStage,
    ResolvedRuntime,
    Segment,
    TranscriptionCancelledError,
    TranscriptionError,
    TranscriptionOptions,
    TranscriptionResult,
)
from tests.conftest import FakeWhisperEngine, wait_for_terminal_job

_JAPANESE_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def _assert_japanese_error(payload: dict[str, Any]) -> None:
    assert "error" in payload
    assert isinstance(payload["error"]["message"], str)
    assert _JAPANESE_RE.search(payload["error"]["message"]), payload


def _raw_asgi_stream(
    app: Any,
    scope: dict[str, Any],
    chunks: list[bytes],
) -> tuple[int, dict[str, str], bytes]:
    """Content-Length なし（chunked 模擬）の生 ASGI リクエストを実行する。"""
    messages: list[dict[str, Any]] = []
    idx = 0

    async def _run() -> None:
        async def receive() -> dict[str, Any]:
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)

        async with app.router.lifespan_context(app):
            scope.setdefault("query_string", b"")
            await app(scope, receive, send)

    asyncio.run(_run())
    start_msg = next(m for m in messages if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start_msg["headers"]}
    payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return int(start_msg["status"]), headers, payload


def test_static_ui_and_options_and_health(client_factory: Callable[..., Any]) -> None:
    """TST-020: /, /static/app.js, /api/health, /api/options の基本応答を確認する。"""
    client = client_factory()

    idx = client.get("/")
    assert idx.status_code == 200
    assert "text/html" in idx.headers["content-type"]

    js = client.get("/static/app.js")
    assert js.status_code == 200

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "busy": False, "active_job_id": None}

    opts = client.get("/api/options")
    assert opts.status_code == 200
    body = opts.json()
    assert len(body["models"]) == 6
    assert len(body["devices"]) == 3
    assert len(body["compute_types"]) == 4
    assert body["allowed_extensions"] == list(ALLOWED_EXTENSIONS)
    assert body["beam_size"] == {"min": 1, "max": 10, "default": 5}
    assert body["defaults"]["model_size"] == "small"


@pytest.mark.parametrize("ext", [*ALLOWED_EXTENSIONS, ".WAV", ".Mp3", ".WEBM", ".FLAC"])
def test_transcribe_accepts_all_allowed_extensions(
    client_factory: Callable[..., Any],
    ext: str,
) -> None:
    """TST-005 / TST-006: 許可 10 拡張子と大文字混在拡張子がすべて 202 で受付される。"""
    engine = FakeWhisperEngine()
    client = client_factory(engine=engine)
    res = client.post(
        "/api/transcribe",
        files={"file": (f"sample{ext}", b"RIFF0001", "application/octet-stream")},
    )
    assert res.status_code == 202
    data = res.json()
    assert data["job_id"]
    final = wait_for_terminal_job(client, data["job_id"])
    assert final["status"] == "completed"
    assert list(client.app.state.job_manager.upload_dir.iterdir()) == []


def test_transcribe_rejects_invalid_uploads_and_cleans_up(
    client_factory: Callable[..., Any],
) -> None:
    """TST-008〜011/014/016〜018: 非対応・0B・超過・複数 file・4096B/4097B 境界を検証する。"""
    cfg = AppConfig(max_upload_bytes=16, multipart_overhead_bytes=512)
    client = client_factory(config=cfg)
    upload_dir = client.app.state.job_manager.upload_dir

    # TST-008〜010: 非対応拡張子・拡張子なし・空ステム（日本語エラー確認＋非許可拡張子非露出）
    for name in ("bad.txt", "bad.exe", "bad.zip", "bad.mkv", "a.wav.txt", "sampleaudio", ".mp3"):
        r = client.post("/api/transcribe", files={"file": (name, b"abc", "audio/wav")})
        assert 400 <= r.status_code < 500
        _assert_japanese_error(r.json())
        assert ".exe" not in r.json()["error"]["message"]
        assert list(upload_dir.iterdir()) == []

    # TST-011: 0 バイト
    r_empty = client.post("/api/transcribe", files={"file": ("empty.wav", b"", "audio/wav")})
    assert r_empty.status_code == 400
    assert r_empty.json()["error"]["code"] == "EMPTY_FILE"
    _assert_japanese_error(r_empty.json())
    assert list(upload_dir.iterdir()) == []

    # TST-012 / TST-013: 1 バイト & ちょうど上限（16 バイト）
    r_one = client.post("/api/transcribe", files={"file": ("tiny.wav", b"1", "audio/wav")})
    assert r_one.status_code == 202
    wait_for_terminal_job(client, r_one.json()["job_id"])

    r_exact = client.post("/api/transcribe", files={"file": ("exact.wav", b"x" * 16, "audio/wav")})
    assert r_exact.status_code == 202
    wait_for_terminal_job(client, r_exact.json()["job_id"])

    # TST-014: 上限 + 1 バイト（ファイル本体）および Content-Length 全体上限超過
    r_over = client.post("/api/transcribe", files={"file": ("over.wav", b"x" * 17, "audio/wav")})
    assert r_over.status_code == 413
    _assert_japanese_error(r_over.json())
    assert list(upload_dir.iterdir()) == []

    r_cl_over = client.post(
        "/api/transcribe",
        headers={
            "Content-Type": "multipart/form-data; boundary=abc",
            "Content-Length": str(cfg.max_upload_bytes + cfg.multipart_overhead_bytes + 1),
        },
        content=b"",
    )
    assert r_cl_over.status_code == 413
    _assert_japanese_error(r_cl_over.json())
    assert list(upload_dir.iterdir()) == []

    # TST-017: file 欠落 / 非 multipart
    r_missing = client.post("/api/transcribe", data={"model_size": "tiny"})
    assert r_missing.status_code == 400
    r_json = client.post("/api/transcribe", json={"foo": "bar"})
    assert r_json.status_code == 400

    # TST-016: file 2 個同時送信
    r_dup = client.post(
        "/api/transcribe",
        files=[
            ("file", ("a.wav", b"123", "audio/wav")),
            ("file", ("b.wav", b"456", "audio/wav")),
        ],
    )
    assert 400 <= r_dup.status_code < 500
    _assert_japanese_error(r_dup.json())
    assert list(upload_dir.iterdir()) == []

    # TST-018: 非ファイル項目 4096B（サイズ制限通過→値検証 400）と 4097B（サイズ上限超過 413）
    part_client = client_factory()
    part_upload_dir = part_client.app.state.job_manager.upload_dir
    r_4096 = part_client.post(
        "/api/transcribe",
        files={"file": ("a.wav", b"123", "audio/wav")},
        data={"model_size": "a" * 4096},
    )
    assert r_4096.status_code == 400
    assert r_4096.json()["error"]["code"] == "VALIDATION_ERROR"
    assert r_4096.json()["error"]["detail"] == {"field": "model_size"}
    assert list(part_upload_dir.iterdir()) == []

    r_4097 = part_client.post(
        "/api/transcribe",
        files={"file": ("a.wav", b"123", "audio/wav")},
        data={"model_size": "a" * 4097},
    )
    assert r_4097.status_code == 413
    assert r_4097.json()["error"]["code"] == "FILE_TOO_LARGE"
    assert list(part_upload_dir.iterdir()) == []


def test_transcribe_chunked_stream_overflow_413() -> None:
    """TST-015: Content-Length なしの chunked 送信で上限超過時に 413・一時ファイル非残存。"""
    from app.main import create_app

    cfg = AppConfig(max_upload_bytes=16, multipart_overhead_bytes=512)
    app = create_app(config=cfg, engine=FakeWhisperEngine())
    boundary = "----ChunkedBoundary"
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="big.wav"\r\n\r\n'
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()

    # 1) ファイル本体 max_upload_bytes + 1 超過
    status1, _, body1 = _raw_asgi_stream(
        app,
        {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "scheme": "http",
            "headers": [
                (b"host", b"127.0.0.1:8000"),
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
            ],
        },
        [head, b"x" * 10, b"y" * 7, tail],
    )
    assert status1 == 413
    assert "FILE_TOO_LARGE" in body1.decode("utf-8")
    assert _JAPANESE_RE.search(body1.decode("utf-8"))

    # 2) ストリーム全体 max_stream_bytes 超過
    app2 = create_app(config=cfg, engine=FakeWhisperEngine())
    status2, _, body2 = _raw_asgi_stream(
        app2,
        {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "scheme": "http",
            "headers": [
                (b"host", b"127.0.0.1:8000"),
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
            ],
        },
        [head, b"z" * 600, tail],
    )
    assert status2 == 413
    assert "FILE_TOO_LARGE" in body2.decode("utf-8")


def test_transcribe_option_propagation_and_cpu_float16_rejection(
    client_factory: Callable[..., Any],
) -> None:
    """TST-021〜023 / TST-030: オプション伝播・cpu+float16 拒否時の一時非残存を確認する。"""
    engine = FakeWhisperEngine()
    client = client_factory(engine=engine)
    upload_dir = client.app.state.job_manager.upload_dir

    res = client.post(
        "/api/transcribe",
        files={"file": ("talk.mp3", b"abc", "audio/mpeg")},
        data={
            "model_size": "large-v3-turbo",
            "device": "cpu",
            "compute_type": "int8",
            "language": "auto",
            "beam_size": "8",
        },
    )
    assert res.status_code == 202
    wait_for_terminal_job(client, res.json()["job_id"])
    recorded = engine.calls[-1].options
    assert recorded.model_size == "large-v3-turbo"
    assert recorded.device == "cpu"
    assert recorded.compute_type == "int8"
    assert recorded.language is None
    assert recorded.beam_size == 8

    res_bad = client.post(
        "/api/transcribe",
        files={"file": ("talk.mp3", b"abc", "audio/mpeg")},
        data={"device": "cpu", "compute_type": "float16"},
    )
    assert res_bad.status_code == 400
    _assert_japanese_error(res_bad.json())
    assert list(upload_dir.iterdir()) == []


def test_job_metadata_during_and_after_execution(client_factory: Callable[..., Any]) -> None:
    """TST-033: 実行中・完了後の状態・検出言語・確率・経過時間・runtime・segments を確認。"""
    running_ev = threading.Event()
    proceed_ev = threading.Event()
    expected_runtime = ResolvedRuntime(
        requested_device="auto",
        resolved_device="cpu",
        requested_compute_type="auto",
        resolved_compute_type="int8",
        fallback_used=True,
        fallback_reason="テスト用フォールバック",
    )

    def _handler(
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: Any,
    ) -> TranscriptionResult:
        progress.on_stage_change(JobStage.TRANSCRIBING, expected_runtime)
        progress.on_metadata("ja", 0.965)
        progress.on_segment(Segment(start=0.0, end=1.0, text="第1文"))
        running_ev.set()
        proceed_ev.wait(timeout=3.0)
        progress.on_segment(Segment(start=1.0, end=2.5, text="第2文"))
        return TranscriptionResult(
            detected_language="ja",
            language_probability=0.965,
            segments=[],
            runtime=expected_runtime,
        )

    client = client_factory(engine=FakeWhisperEngine(handler=_handler))
    job_id = client.post(
        "/api/transcribe",
        files={"file": ("meta.wav", b"RIFF", "audio/wav")},
    ).json()["job_id"]
    assert running_ev.wait(timeout=2.0)

    mid = client.get(f"/api/jobs/{job_id}").json()
    assert mid["status"] == "running"
    assert mid["detected_language"] == "ja"
    assert mid["language_probability"] == pytest.approx(0.965)
    assert mid["elapsed_seconds"] >= 0.0
    assert mid["runtime"]["resolved_device"] == "cpu"
    assert mid["runtime"]["fallback_used"] is True
    assert [s["text"] for s in mid["segments"]] == ["第1文"]

    proceed_ev.set()
    done = wait_for_terminal_job(client, job_id)
    assert done["status"] == "completed"
    assert done["detected_language"] == "ja"
    assert done["language_probability"] == pytest.approx(0.965)
    assert done["elapsed_seconds"] >= 0.0
    assert done["runtime"]["resolved_compute_type"] == "int8"
    assert [s["text"] for s in done["segments"]] == ["第1文", "第2文"]


def test_upload_reservation_busy_and_concurrent_requests(
    client_factory: Callable[..., Any],
) -> None:
    """TST-038 / TST-039: 予約中の busy=true・409、および同時送信時の単一受理を確認する。"""
    client = client_factory()
    manager = client.app.state.job_manager

    # TST-038: 予約保持中は busy=True, active_job_id=None, 新規 POST は 409
    async def _check_reservation_busy() -> None:
        async with manager.upload_slot():
            health = client.get("/api/health").json()
            assert health == {"status": "ok", "busy": True, "active_job_id": None}
            conflict = client.post(
                "/api/transcribe",
                files={"file": ("r.wav", b"1", "audio/wav")},
            )
            assert conflict.status_code == 409
            assert conflict.json()["error"]["code"] == "JOB_ALREADY_RUNNING"

    asyncio.run(_check_reservation_busy())
    assert client.get("/api/health").json()["busy"] is False

    # TST-039: アイドル状態から 2 件同時送信 → 1 件のみ 202、もう 1 件は 409
    gate = threading.Event()
    started = threading.Event()

    def _slow_handler(
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: Any,
    ) -> TranscriptionResult:
        started.set()
        gate.wait(timeout=3.0)
        return TranscriptionResult(detected_language="ja", segments=[])

    conc_client = client_factory(engine=FakeWhisperEngine(handler=_slow_handler))
    upload_dir = conc_client.app.state.job_manager.upload_dir

    def _post_one(idx: int) -> Any:
        return conc_client.post(
            "/api/transcribe",
            files={"file": (f"c{idx}.wav", b"RIFF", "audio/wav")},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_post_one, 1)
        f2 = pool.submit(_post_one, 2)
        responses = [f1.result(timeout=3.0), f2.result(timeout=3.0)]

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [202, 409]
    accepted = next(r for r in responses if r.status_code == 202)
    gate.set()
    wait_for_terminal_job(conc_client, accepted.json()["job_id"])
    assert list(upload_dir.iterdir()) == []


def test_since_index_and_404_and_invalid_query(client_factory: Callable[..., Any]) -> None:
    """TST-034〜TST-036: 増分取得スライス・segment_offset・不正クエリ・404 を確認する。"""
    engine = FakeWhisperEngine(
        segments=[
            Segment(start=0.0, end=1.0, text="1番目"),
            Segment(start=1.0, end=2.0, text="2番目"),
            Segment(start=2.0, end=3.0, text="3番目"),
        ]
    )
    client = client_factory(engine=engine)
    job_id = client.post(
        "/api/transcribe",
        files={"file": ("a.wav", b"1", "audio/wav")},
    ).json()["job_id"]
    wait_for_terminal_job(client, job_id)

    full = client.get(f"/api/jobs/{job_id}").json()
    assert full["segment_offset"] == 0
    assert full["total_segments"] == 3
    assert len(full["segments"]) == 3

    s1 = client.get(f"/api/jobs/{job_id}?since_index=1").json()
    assert s1["segment_offset"] == 1
    assert [s["text"] for s in s1["segments"]] == ["2番目", "3番目"]

    s10 = client.get(f"/api/jobs/{job_id}?since_index=10").json()
    assert s10["segment_offset"] == 10
    assert s10["segments"] == []

    for bad in ("-1", "abc", "1.5"):
        assert client.get(f"/api/jobs/{job_id}?since_index={bad}").status_code == 400

    unknown_id = "550e8400-e29b-41d4-a716-446655440099"
    assert client.get(f"/api/jobs/{unknown_id}").status_code == 404
    assert client.post(f"/api/jobs/{unknown_id}/cancel").status_code == 404


def test_running_conflict_nonblocking_and_cancel_lifecycle(
    client_factory: Callable[..., Any],
) -> None:
    """TST-032/037/042/044/068/069: 停止ゲート付きで canceling 状態・冪等性・非ブロック確認。"""
    entered = threading.Event()
    allow_finish = threading.Event()
    saw_daemon: list[bool] = []

    def _handler(
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: Any,
    ) -> TranscriptionResult:
        saw_daemon.append(threading.current_thread().daemon)
        progress.on_segment(Segment(start=0.0, end=1.0, text="途中"))
        entered.set()
        while not cancel_event.is_set():
            time.sleep(0.01)
        # cancel 検知後も allow_finish まで停止完了を遅らせる
        allow_finish.wait(timeout=3.0)
        raise TranscriptionCancelledError()

    engine = FakeWhisperEngine(handler=_handler)
    client = client_factory(engine=engine)
    upload_dir = client.app.state.job_manager.upload_dir

    res = client.post("/api/transcribe", files={"file": ("long.wav", b"RIFF", "audio/wav")})
    assert res.status_code == 202
    job_id = res.json()["job_id"]
    assert entered.wait(timeout=2.0)
    assert saw_daemon == [True]

    # 実行中は health busy=true、別ジョブ 409、download 409 JOB_NOT_READY
    assert client.get("/api/health").json()["busy"] is True
    dup = client.post("/api/transcribe", files={"file": ("second.wav", b"1", "audio/wav")})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "JOB_ALREADY_RUNNING"
    dl_running = client.get(f"/api/jobs/{job_id}/download?format=txt")
    assert dl_running.status_code == 409
    assert dl_running.json()["error"]["code"] == "JOB_NOT_READY"

    # キャンセル要求（202）→ 停止前確認（canceling / busy=true / 重複 cancel 202 / DL 409）
    c1 = client.post(f"/api/jobs/{job_id}/cancel")
    assert c1.status_code == 202
    assert c1.json()["status"] == "canceling"
    mid_status = client.get(f"/api/jobs/{job_id}").json()
    assert mid_status["status"] == "canceling"
    assert client.get("/api/health").json()["busy"] is True
    c_dup = client.post(f"/api/jobs/{job_id}/cancel")
    assert c_dup.status_code == 202
    assert c_dup.json()["status"] == "canceling"
    dl_canceling = client.get(f"/api/jobs/{job_id}/download?format=txt")
    assert dl_canceling.status_code == 409
    assert dl_canceling.json()["error"]["code"] == "JOB_NOT_READY"

    # 停止ゲート解放 → canceled / segments=[] / 一時ファイル削除 / busy=false
    allow_finish.set()
    final = wait_for_terminal_job(client, job_id)
    assert final["status"] == "canceled"
    assert final["segments"] == []
    assert list(upload_dir.iterdir()) == []
    assert client.get("/api/health").json()["busy"] is False

    # キャンセル済み再要求は 200 冪等、download は 409 JOB_RESULT_UNAVAILABLE
    c2 = client.post(f"/api/jobs/{job_id}/cancel")
    assert c2.status_code == 200
    dl_unavail = client.get(f"/api/jobs/{job_id}/download?format=txt")
    assert dl_unavail.status_code == 409
    assert dl_unavail.json()["error"]["code"] == "JOB_RESULT_UNAVAILABLE"


def test_failed_job_download_returns_409_unavailable(client_factory: Callable[..., Any]) -> None:
    """TST-069: failed ジョブのダウンロードが 409 JOB_RESULT_UNAVAILABLE を返すことを確認。"""
    client = client_factory(engine=FakeWhisperEngine(error_to_raise=TranscriptionError()))
    job_id = client.post(
        "/api/transcribe",
        files={"file": ("fail.wav", b"1", "audio/wav")},
    ).json()["job_id"]
    final = wait_for_terminal_job(client, job_id)
    assert final["status"] == "failed"
    dl = client.get(f"/api/jobs/{job_id}/download?format=txt")
    assert dl.status_code == 409
    assert dl.json()["error"]["code"] == "JOB_RESULT_UNAVAILABLE"


def test_download_txt_srt_and_headers(client_factory: Callable[..., Any]) -> None:
    """TST-059〜TST-061 / TST-067 / TST-070〜TST-072: TXT/SRT ダウンロードとヘッダを確認する。"""
    engine = FakeWhisperEngine(
        segments=[
            Segment(start=0.0, end=1.2, text="おはよう"),
            Segment(start=2.0, end=4.0, text="世界"),
        ]
    )
    client = client_factory(engine=engine)
    job_id = client.post(
        "/api/transcribe",
        files={"file": ("会議録音.mp3", b"1", "audio/mpeg")},
    ).json()["job_id"]
    wait_for_terminal_job(client, job_id)

    txt_ts = client.get(f"/api/jobs/{job_id}/download?format=txt&timestamps=true")
    assert txt_ts.status_code == 200
    assert "text/plain; charset=utf-8" in txt_ts.headers["content-type"]
    assert txt_ts.headers["x-content-type-options"] == "nosniff"
    assert txt_ts.headers["cache-control"] == "no-store"
    assert 'filename="transcript.txt"' in txt_ts.headers["content-disposition"]
    assert "[00:00:00,000 --> 00:00:01,200] おはよう" in txt_ts.text

    txt_plain = client.get(f"/api/jobs/{job_id}/download?format=txt&timestamps=false")
    assert txt_plain.status_code == 200
    assert txt_plain.text == "おはよう\n世界\n"

    srt = client.get(f"/api/jobs/{job_id}/download?format=srt&timestamps=false")
    assert srt.status_code == 200
    assert "application/x-subrip; charset=utf-8" in srt.headers["content-type"]
    assert srt.text.startswith("1\n00:00:00,000 --> 00:00:01,200\nおはよう\n\n2\n")

    for bad_qs in ("format=vtt", "format=TXT", "format=", "timestamps=yes"):
        assert client.get(f"/api/jobs/{job_id}/download?{bad_qs}").status_code == 400

    empty_engine = FakeWhisperEngine(segments=[])
    empty_client = client_factory(engine=empty_engine)
    empty_id = empty_client.post(
        "/api/transcribe",
        files={"file": ("silence.wav", b"1", "audio/wav")},
    ).json()["job_id"]
    wait_for_terminal_job(empty_client, empty_id)
    empty_res = empty_client.get(f"/api/jobs/{empty_id}/download?format=srt")
    assert empty_res.status_code == 200
    assert empty_res.text == ""
