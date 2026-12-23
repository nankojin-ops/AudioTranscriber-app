"""app/job_manager.py の単体・統合テスト（予約ガード・状態遷移・排他・シャットダウン・TTL）。"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.config import AppConfig
from app.job_manager import JobManager
from app.models import (
    ConflictError,
    JobStatus,
    NotFoundError,
    Segment,
    ServiceUnavailableError,
    TranscriptionOptions,
)
from tests.conftest import FakeWhisperEngine


def test_upload_slot_releases_on_cancelled_and_runtime_error(tmp_path: Path) -> None:
    """TST-040: CancelledError および RuntimeError 送出時でも予約スロットが確実に解放される。"""
    manager = JobManager(config=AppConfig(), engine=FakeWhisperEngine(), upload_dir=tmp_path)

    async def _run() -> None:
        temp_file = tmp_path / "orphan.wav"
        temp_file.write_bytes(b"data")

        with pytest.raises(asyncio.CancelledError):
            async with manager.upload_slot() as reservation:
                reservation.register_temp_path(temp_file)
                assert manager.get_health().busy is True
                raise asyncio.CancelledError()

        assert manager.get_health().busy is False
        assert not temp_file.exists()

        with pytest.raises(RuntimeError):
            async with manager.upload_slot():
                assert manager.get_health().busy is True
                raise RuntimeError("boom")

        assert manager.get_health().busy is False
        async with manager.upload_slot():
            assert manager.get_health().busy is True
        assert manager.get_health().busy is False

    asyncio.run(_run())


def test_thread_start_failure_cleans_up_slot_and_temp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """申し送り2: Thread.start() 失敗時にスロット解放・一時削除・参照除去を確認する。"""
    manager = JobManager(config=AppConfig(), engine=FakeWhisperEngine(), upload_dir=tmp_path)
    temp_file = tmp_path / "fail_start.wav"
    temp_file.write_bytes(b"RIFF")

    def _boom(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _boom)

    async def _run() -> None:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            async with manager.upload_slot() as reservation:
                reservation.register_temp_path(temp_file)
                manager.create_and_start_job(
                    reservation,
                    filename="fail_start.wav",
                    temp_path=temp_file,
                    options=TranscriptionOptions(
                        model_size="tiny", device="cpu", compute_type="int8"
                    ),
                )

    asyncio.run(_run())
    assert manager.get_health().busy is False
    assert manager.get_health().active_job_id is None
    assert not temp_file.exists()
    assert len(manager._active_threads) == 0


def test_worker_handles_closed_event_loop_safely() -> None:
    """申し送り2: イベントループが閉鎖された後でも _resolve_future_safely が例外を送出しない。"""
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    loop.close()
    JobManager._resolve_future_safely(loop, future)


def test_queued_cancel_via_create_and_start_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TST-041/068: 実経路 create_and_start_job 経由の queued キャンセルで推論未開始を確認。"""
    engine = FakeWhisperEngine()
    manager = JobManager(config=AppConfig(), engine=engine, upload_dir=tmp_path)
    temp_file = tmp_path / "queued_real.wav"
    temp_file.write_bytes(b"RIFF")

    deferred: list[threading.Thread] = []
    real_start = threading.Thread.start

    def _defer_start(self: threading.Thread) -> None:
        deferred.append(self)

    monkeypatch.setattr(threading.Thread, "start", _defer_start)

    async def _submit() -> str:
        async with manager.upload_slot() as reservation:
            res = manager.create_and_start_job(
                reservation,
                filename="queued_real.wav",
                temp_path=temp_file,
                options=TranscriptionOptions(model_size="tiny", device="cpu", compute_type="int8"),
            )
            return res.job_id

    job_id = asyncio.run(_submit())
    assert manager.get_job(job_id).status == JobStatus.QUEUED

    # queued 中のダウンロードは 409 JOB_NOT_READY
    with pytest.raises(ConflictError) as dl_exc:
        manager.get_completed_job_for_download(job_id)
    assert dl_exc.value.code == "JOB_NOT_READY"

    code, canceled = manager.request_cancel(job_id)
    assert code == 200
    assert canceled.status == JobStatus.CANCELED
    assert not temp_file.exists()
    assert manager.get_health().busy is False

    # 遅延させていたワーカースレッドを起動しても原子ガードにより推論は呼ばれない
    monkeypatch.setattr(threading.Thread, "start", real_start)
    for t in deferred:
        t.start()
        t.join(timeout=2.0)

    assert engine.calls == []
    assert manager.get_job(job_id).status == JobStatus.CANCELED

    # 完了済みジョブの cancel は 409 JOB_NOT_CANCELABLE
    manager._jobs[job_id].status = JobStatus.COMPLETED
    with pytest.raises(ConflictError) as exc_info:
        manager.request_cancel(job_id)
    assert exc_info.value.code == "JOB_NOT_CANCELABLE"


def test_shutdown_cancels_queued_and_rejects_new_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TST-053: queued ジョブ存在時の shutdown で canceled 遷移・一時削除・新規 503 を確認。"""
    upload_dir = tmp_path / "queued_shutdown"
    upload_dir.mkdir()
    engine = FakeWhisperEngine()
    manager = JobManager(config=AppConfig(), engine=engine, upload_dir=upload_dir)
    temp_file = upload_dir / "q_sd.wav"
    temp_file.write_bytes(b"RIFF")

    real_start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    async def _submit() -> str:
        async with manager.upload_slot() as reservation:
            return manager.create_and_start_job(
                reservation,
                filename="q_sd.wav",
                temp_path=temp_file,
                options=TranscriptionOptions(model_size="tiny", device="cpu", compute_type="int8"),
            ).job_id

    job_id = asyncio.run(_submit())
    monkeypatch.setattr(threading.Thread, "start", real_start)
    assert manager.get_job(job_id).status == JobStatus.QUEUED

    assert manager.shutdown_sync(timeout_seconds=1.0) is True
    assert manager.get_job(job_id).status == JobStatus.CANCELED
    assert not temp_file.exists()
    assert not upload_dir.exists()
    assert engine.calls == []

    async def _expect_503() -> None:
        with pytest.raises(ServiceUnavailableError):
            async with manager.upload_slot():
                pass

    asyncio.run(_expect_503())


def test_ttl_purge_and_max_retained_jobs(tmp_path: Path) -> None:
    """TST-056 / TST-057: 終了済み保持上限 20 件・TTL 3600 秒の遅延パージを確認する。"""
    current_mono = [100.0]
    cfg = AppConfig(max_retained_jobs=20, job_ttl_seconds=3600.0)
    manager = JobManager(
        config=cfg,
        engine=FakeWhisperEngine(segments=[Segment(start=0.0, end=1.0, text="ok")]),
        upload_dir=tmp_path,
        monotonic_fn=lambda: current_mono[0],
        now_fn=lambda: datetime.now(timezone.utc),
    )

    async def _run_job(name: str) -> str:
        path = tmp_path / f"{name}.wav"
        path.write_bytes(b"RIFF")
        async with manager.upload_slot() as reservation:
            res = manager.create_and_start_job(
                reservation,
                filename=f"{name}.wav",
                temp_path=path,
                options=TranscriptionOptions(model_size="tiny", device="cpu", compute_type="int8"),
            )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if manager.get_job(res.job_id).status == JobStatus.COMPLETED:
                return res.job_id
            time.sleep(0.005)
        raise AssertionError("job did not finish")

    job_ids: list[str] = []
    for i in range(22):
        current_mono[0] = 100.0 + i
        job_ids.append(asyncio.run(_run_job(f"j{i}")))

    assert len(manager._jobs) == 20
    with pytest.raises(NotFoundError):
        manager.get_job(job_ids[0])
    with pytest.raises(NotFoundError):
        manager.get_job(job_ids[1])
    assert manager.get_job(job_ids[-1]).status == JobStatus.COMPLETED

    finished_at = manager._jobs[job_ids[-1]].finished_monotonic or 0.0
    current_mono[0] = finished_at + 3599.0
    assert manager.get_job(job_ids[-1]).status == JobStatus.COMPLETED
    current_mono[0] = finished_at + 3601.0
    with pytest.raises(NotFoundError):
        manager.get_job(job_ids[-1])


def test_output_limit_exceeded_marks_failed(tmp_path: Path) -> None:
    """TST-058: 累計テキスト上限 5,000,000 文字は完了、5,000,001 文字は OUTPUT_LIMIT_EXCEEDED。"""
    cfg = AppConfig(max_job_text_chars=5_000_000)

    def _run_with_length(length: int) -> Any:
        engine = FakeWhisperEngine(segments=[Segment(start=0.0, end=1.0, text="a" * length)])
        manager = JobManager(config=cfg, engine=engine, upload_dir=tmp_path)
        path = tmp_path / f"len_{length}.wav"
        path.write_bytes(b"RIFF")

        async def _submit() -> str:
            async with manager.upload_slot() as reservation:
                return manager.create_and_start_job(
                    reservation,
                    filename="len.wav",
                    temp_path=path,
                    options=TranscriptionOptions(
                        model_size="tiny", device="cpu", compute_type="int8"
                    ),
                ).job_id

        job_id = asyncio.run(_submit())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            res = manager.get_job(job_id)
            if res.status in (JobStatus.COMPLETED, JobStatus.FAILED):
                return res
            time.sleep(0.01)
        raise AssertionError("timeout")

    ok_res = _run_with_length(5_000_000)
    assert ok_res.status == JobStatus.COMPLETED
    ng_res = _run_with_length(5_000_001)
    assert ng_res.status == JobStatus.FAILED
    assert ng_res.error is not None and ng_res.error.code == "OUTPUT_LIMIT_EXCEEDED"


def test_shutdown_sync_and_async_behavior(tmp_path: Path) -> None:
    """TST-054/055: 正常停止削除と未終了スレッド残留時の一括削除・キャッシュ解放スキップ。"""
    ok_dir = tmp_path / "ok_upload"
    ok_dir.mkdir()
    engine_ok = FakeWhisperEngine()
    manager_ok = JobManager(config=AppConfig(), engine=engine_ok, upload_dir=ok_dir)
    assert manager_ok.shutdown_sync(timeout_seconds=1.0) is True
    assert engine_ok.release_calls == 1
    assert not ok_dir.exists()

    stuck_dir = tmp_path / "stuck_upload"
    stuck_dir.mkdir()
    release_gate = threading.Event()
    started = threading.Event()

    def _blocking_handler(
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: Any,
    ) -> Any:
        started.set()
        release_gate.wait(timeout=5.0)
        from app.models import TranscriptionCancelledError

        raise TranscriptionCancelledError()

    engine_stuck = FakeWhisperEngine(handler=_blocking_handler)
    manager_stuck = JobManager(config=AppConfig(), engine=engine_stuck, upload_dir=stuck_dir)
    temp_file = stuck_dir / "busy.wav"
    temp_file.write_bytes(b"RIFF")

    async def _start() -> str:
        async with manager_stuck.upload_slot() as reservation:
            return manager_stuck.create_and_start_job(
                reservation,
                filename="busy.wav",
                temp_path=temp_file,
                options=TranscriptionOptions(model_size="tiny", device="cpu", compute_type="int8"),
            ).job_id

    asyncio.run(_start())
    assert started.wait(timeout=2.0)

    stopped = asyncio.run(manager_stuck.shutdown(timeout_seconds=0.1))
    assert stopped is False
    assert engine_stuck.release_calls == 0
    assert stuck_dir.exists()

    release_gate.set()
    time.sleep(0.05)
