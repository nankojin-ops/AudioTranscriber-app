"""ジョブ状態管理・非同期予約ガード・単一排他・daemon ワーカースレッド・シャットダウン制御。"""

from __future__ import annotations

import asyncio
import logging
import shutil
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.config import AppConfig
from app.engine import WhisperEngine
from app.models import (
    TERMINAL_JOB_STATUSES,
    ConflictError,
    EngineError,
    ErrorBody,
    HealthResponse,
    JobRecord,
    JobResponse,
    JobStage,
    JobStatus,
    NotFoundError,
    ResolvedRuntime,
    Segment,
    ServiceUnavailableError,
    TranscriptionCancelledError,
    TranscriptionError,
    TranscriptionOptions,
)

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    """UTC 現在時刻を返す。"""
    return datetime.now(timezone.utc)


def _safe_unlink(path: Path | None) -> bool:
    """一時ファイルを安全に削除し、失敗時は警告ログのみ記録する。"""
    if path is None:
        return True
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("一時ファイルの削除に失敗しました (%s)", type(exc).__name__)
        return False


@dataclass(slots=True)
class UploadReservation:
    """アップロード排他スロットのトークン付き予約ハンドル。"""

    token: str
    committed: bool = False
    temp_paths: list[Path] = field(default_factory=list)

    def register_temp_path(self, path: Path) -> None:
        """失敗時クリーンアップ対象の一時ファイルパスを登録する。"""
        self.temp_paths.append(path)


class _JobProgressCallback:
    """ワーカースレッドから JobManager へ安全に進捗を反映するコールバック。"""

    def __init__(self, manager: JobManager, record: JobRecord) -> None:
        self._manager = manager
        self._record = record

    def on_stage_change(self, stage: JobStage, runtime: ResolvedRuntime | None = None) -> None:
        """ステージとランタイム情報を更新する。"""
        self._manager._update_stage(self._record, stage, runtime)

    def on_metadata(self, language: str | None, language_probability: float | None) -> None:
        """検出言語メタデータを上書き更新する（フォールバック再試行対応）。"""
        self._manager._update_metadata(self._record, language, language_probability)

    def on_segment(self, segment: Segment) -> None:
        """新規セグメントを追記し、出力文字数上限を検証する。"""
        self._manager._append_segment(self._record, segment)


class JobManager:
    """同時 1 ジョブ制限の文字起こしジョブマネージャ。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        engine: WhisperEngine,
        upload_dir: Path,
        monotonic_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._engine = engine
        self._upload_dir = upload_dir
        self._monotonic = monotonic_fn if monotonic_fn is not None else time.monotonic
        self._now = now_fn if now_fn is not None else _utc_now

        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._upload_reservation_token: str | None = None
        self._active_job_id: str | None = None
        self._shutting_down: bool = False
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._active_threads: dict[str, threading.Thread] = {}

    @property
    def upload_dir(self) -> Path:
        """一時アップロードディレクトリパスを返す。"""
        return self._upload_dir

    def is_shutting_down(self) -> bool:
        """シャットダウン処理中かどうかを返す。"""
        with self._lock:
            return self._shutting_down

    def _purge_expired_locked(self) -> None:
        """TTL 超過および保持上限超過の終了済みジョブを古い順に削除する（ロック保持前提）。"""
        now_mono = self._monotonic()
        expired_ids = [
            job_id
            for job_id, record in self._jobs.items()
            if record.status in TERMINAL_JOB_STATUSES
            and record.finished_monotonic is not None
            and (now_mono - record.finished_monotonic) >= self._config.job_ttl_seconds
        ]
        for job_id in expired_ids:
            self._jobs.pop(job_id, None)

        terminal_records = [
            record for record in self._jobs.values() if record.status in TERMINAL_JOB_STATUSES
        ]
        overflow = len(terminal_records) - self._config.max_retained_jobs
        if overflow > 0:
            terminal_records.sort(
                key=lambda rec: (
                    rec.finished_monotonic
                    if rec.finished_monotonic is not None
                    else rec.created_monotonic
                )
            )
            for record in terminal_records[:overflow]:
                self._jobs.pop(record.job_id, None)

    def _release_reservation_if_owned(self, reservation: UploadReservation) -> None:
        """未コミット予約についてトークン一致時のみスロットを解放し一時ファイルを削除する。"""
        if reservation.committed:
            return
        with self._lock:
            if self._upload_reservation_token == reservation.token:
                self._upload_reservation_token = None
        for path in reservation.temp_paths:
            _safe_unlink(path)
        reservation.temp_paths.clear()

    @asynccontextmanager
    async def upload_slot(self) -> AsyncIterator[UploadReservation]:
        """排他アップロードスロットをトークン付きで予約する非同期コンテキストマネージャ。"""
        token = str(uuid4())
        with self._lock:
            if self._shutting_down:
                raise ServiceUnavailableError()
            if self._upload_reservation_token is not None or self._active_job_id is not None:
                raise ConflictError(
                    "現在別の文字起こし処理が実行中です。完了またはキャンセル後に再試行してください。",
                    code="JOB_ALREADY_RUNNING",
                )
            self._upload_reservation_token = token

        reservation = UploadReservation(token=token)
        try:
            yield reservation
        finally:
            self._release_reservation_if_owned(reservation)

    def create_and_start_job(
        self,
        reservation: UploadReservation,
        *,
        filename: str,
        temp_path: Path,
        options: TranscriptionOptions,
    ) -> JobResponse:
        """予約所有権を原子移譲し、ジョブを queued 登録して daemon ワーカースレッドを起動する。"""
        job_id = str(uuid4())
        now_dt = self._now()
        now_mono = self._monotonic()
        record = JobRecord(
            job_id=job_id,
            filename=filename,
            temp_path=temp_path,
            options=options,
            created_at=now_dt,
            created_monotonic=now_mono,
            status=JobStatus.QUEUED,
            stage=JobStage.QUEUED,
        )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        with self._lock:
            self._purge_expired_locked()
            if self._shutting_down:
                if self._upload_reservation_token == reservation.token:
                    self._upload_reservation_token = None
                _safe_unlink(temp_path)
                reservation.committed = True
                reservation.temp_paths.clear()
                raise ServiceUnavailableError()

            if self._upload_reservation_token != reservation.token:
                _safe_unlink(temp_path)
                reservation.committed = True
                reservation.temp_paths.clear()
                raise ConflictError(
                    "現在別の文字起こし処理が実行中です。完了またはキャンセル後に再試行してください。",
                    code="JOB_ALREADY_RUNNING",
                )

            # 予約スロットを _active_job_id へ原子移譲
            self._upload_reservation_token = None
            self._active_job_id = job_id
            reservation.committed = True
            reservation.temp_paths.clear()
            self._jobs[job_id] = record

            done_future: asyncio.Future[None] | None = None
            if loop is not None and not loop.is_closed():
                done_future = loop.create_future()

            worker = threading.Thread(
                target=self._run_worker,
                args=(record, loop, done_future),
                name=f"transcribe-{job_id[:8]}",
                daemon=True,
            )
            record.worker_thread = worker
            self._active_threads[job_id] = worker

            if done_future is not None and loop is not None and not loop.is_closed():
                task = loop.create_task(self._await_future(done_future))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

        try:
            worker.start()
        except Exception as exc:
            logger.exception("ワーカースレッドの起動に失敗しました (%s)", type(exc).__name__)
            with self._lock:
                record.status = JobStatus.FAILED
                record.stage = JobStage.FAILED
                record.error = ErrorBody(
                    code="TRANSCRIPTION_FAILED",
                    message="文字起こし処理の開始に失敗しました。",
                )
                record.finished_at = self._now()
                record.finished_monotonic = self._monotonic()
                record.segments.clear()
                record.total_text_chars = 0
                record.worker_thread = None
                self._active_threads.pop(job_id, None)
                if self._active_job_id == job_id:
                    self._active_job_id = None
                self._purge_expired_locked()
            _safe_unlink(temp_path)
            if done_future is not None and loop is not None and not loop.is_closed():
                self._resolve_future_safely(loop, done_future)
            raise

        return self._to_response(record, since_index=None)

    @staticmethod
    async def _await_future(future: asyncio.Future[None]) -> None:
        """ワーカースレッド完了 Future を強参照タスクとして待機する。"""
        try:
            await future
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _resolve_future_safely(
        loop: asyncio.AbstractEventLoop | None, future: asyncio.Future[None] | None
    ) -> None:
        """閉鎖済みイベントループを安全に回避しながら Future を完了させる。"""
        if loop is None or future is None:
            return
        if loop.is_closed():
            return

        def _set_done() -> None:
            if not future.done():
                future.set_result(None)

        try:
            loop.call_soon_threadsafe(_set_done)
        except RuntimeError:
            # 判定直後にループが閉じられた場合も例外を漏らさない
            pass

    def _delete_record_temp_file_locked(self, record: JobRecord) -> None:
        """記録の一時ファイルを一度だけ削除する（ロック外でも安全なようにフラグ管理）。"""
        if record.temp_deleted:
            return
        record.temp_deleted = True
        _safe_unlink(record.temp_path)

    def _update_stage(
        self,
        record: JobRecord,
        stage: JobStage,
        runtime: ResolvedRuntime | None,
    ) -> None:
        with self._lock:
            if record.status in TERMINAL_JOB_STATUSES:
                return
            if record.status != JobStatus.CANCELING:
                record.stage = stage
            if runtime is not None:
                record.runtime = runtime

    def _update_metadata(
        self,
        record: JobRecord,
        language: str | None,
        language_probability: float | None,
    ) -> None:
        with self._lock:
            if record.status in TERMINAL_JOB_STATUSES or record.cancel_event.is_set():
                return
            record.detected_language = language
            record.language_probability = language_probability

    def _append_segment(self, record: JobRecord, segment: Segment) -> None:
        with self._lock:
            if record.status in TERMINAL_JOB_STATUSES or record.cancel_event.is_set():
                raise TranscriptionCancelledError()
            next_chars = record.total_text_chars + len(segment.text)
            if next_chars > self._config.max_job_text_chars:
                raise TranscriptionError(
                    "文字起こし結果が最大文字数上限を超過しました。",
                    code="OUTPUT_LIMIT_EXCEEDED",
                )
            record.total_text_chars = next_chars
            record.segments.append(segment)

    def _run_worker(
        self,
        record: JobRecord,
        loop: asyncio.AbstractEventLoop | None,
        done_future: asyncio.Future[None] | None,
    ) -> None:
        """daemon ワーカースレッド本体。"""
        callback = _JobProgressCallback(self, record)
        final_status: JobStatus | None = None
        final_error: ErrorBody | None = None

        try:
            # ロック内の原子ガードで queued かつ非キャンセル・非シャットダウンのみ実行開始
            with self._lock:
                if (
                    record.status != JobStatus.QUEUED
                    or record.cancel_event.is_set()
                    or self._shutting_down
                ):
                    final_status = JobStatus.CANCELED
                    return
                record.status = JobStatus.RUNNING
                record.stage = JobStage.LOADING_MODEL
                record.started_at = self._now()
                record.started_monotonic = self._monotonic()

            result = self._engine.transcribe(
                record.temp_path,
                record.options,
                record.cancel_event,
                callback,
            )

            with self._lock:
                if record.cancel_event.is_set():
                    final_status = JobStatus.CANCELED
                else:
                    if result.runtime is not None:
                        record.runtime = result.runtime
                    record.detected_language = result.detected_language
                    record.language_probability = result.language_probability
                    # エンジンが直接 segments を返した場合（モック等）の反映と上限確認
                    if not record.segments and result.segments:
                        total_chars = sum(len(seg.text) for seg in result.segments)
                        if total_chars > self._config.max_job_text_chars:
                            final_status = JobStatus.FAILED
                            final_error = ErrorBody(
                                code="OUTPUT_LIMIT_EXCEEDED",
                                message="文字起こし結果が最大文字数上限を超過しました。",
                            )
                        else:
                            record.segments = list(result.segments)
                            record.total_text_chars = total_chars
                            final_status = JobStatus.COMPLETED
                    else:
                        final_status = JobStatus.COMPLETED

        except TranscriptionCancelledError:
            final_status = JobStatus.CANCELED
        except EngineError as exc:
            if record.cancel_event.is_set():
                final_status = JobStatus.CANCELED
            else:
                final_status = JobStatus.FAILED
                final_error = ErrorBody(code=exc.code, message=exc.message)
        except Exception as exc:
            if record.cancel_event.is_set():
                final_status = JobStatus.CANCELED
            else:
                logger.warning("ジョブ実行中に未分類エラーが発生しました (%s)", type(exc).__name__)
                final_status = JobStatus.FAILED
                final_error = ErrorBody(
                    code="TRANSCRIPTION_FAILED",
                    message="文字起こし処理中にエラーが発生しました。",
                )
        finally:
            if final_status is None:
                final_status = JobStatus.CANCELED
            temp_to_delete: Path | None = None
            with self._lock:
                if record.cancel_event.is_set():
                    final_status = JobStatus.CANCELED
                    final_error = None
                if record.status not in TERMINAL_JOB_STATUSES:
                    record.status = final_status
                    record.stage = JobStage(final_status.value)
                    record.error = final_error if final_status == JobStatus.FAILED else None
                    record.finished_at = self._now()
                    record.finished_monotonic = self._monotonic()
                    if final_status in (JobStatus.CANCELED, JobStatus.FAILED):
                        record.segments.clear()
                        record.total_text_chars = 0
                if not record.temp_deleted:
                    record.temp_deleted = True
                    temp_to_delete = record.temp_path
                record.worker_thread = None
                self._active_threads.pop(record.job_id, None)
                if self._active_job_id == record.job_id:
                    self._active_job_id = None
                self._purge_expired_locked()

            if temp_to_delete is not None:
                _safe_unlink(temp_to_delete)

            self._resolve_future_safely(loop, done_future)

    def get_health(self) -> HealthResponse:
        """ヘルス状態（busy と active_job_id）を返す。"""
        with self._lock:
            self._purge_expired_locked()
            busy = self._upload_reservation_token is not None or self._active_job_id is not None
            return HealthResponse(status="ok", busy=busy, active_job_id=self._active_job_id)

    def _to_response(self, record: JobRecord, *, since_index: int | None) -> JobResponse:
        """JobRecord を API 応答モデルへ変換する（ロック保持前提）。"""
        now_mono = self._monotonic()
        if record.started_monotonic is None:
            elapsed = 0.0
        elif record.finished_monotonic is not None:
            elapsed = max(0.0, record.finished_monotonic - record.started_monotonic)
        else:
            elapsed = max(0.0, now_mono - record.started_monotonic)

        total_segments = len(record.segments)
        if since_index is None:
            offset = 0
            segments_slice = list(record.segments)
        else:
            offset = since_index
            segments_slice = (
                list(record.segments[since_index:]) if since_index < total_segments else []
            )

        return JobResponse(
            job_id=record.job_id,
            status=record.status,
            stage=record.stage,
            filename=record.filename,
            options=record.options.to_public_dict(),
            runtime=record.runtime,
            detected_language=record.detected_language,
            language_probability=record.language_probability,
            segments=segments_slice,
            segment_offset=offset,
            total_segments=total_segments,
            elapsed_seconds=round(elapsed, 3),
            created_at=record.created_at,
            started_at=record.started_at,
            finished_at=record.finished_at,
            error=record.error,
        )

    def get_job(self, job_id: str, *, since_index: int | None = None) -> JobResponse:
        """ジョブ状態を取得する。"""
        with self._lock:
            self._purge_expired_locked()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )
            return self._to_response(record, since_index=since_index)

    def get_completed_job_for_download(self, job_id: str) -> tuple[str, list[Segment]]:
        """ダウンロード用に完了済みジョブの元ファイル名とセグメントコピーを返す。"""
        with self._lock:
            self._purge_expired_locked()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )
            if record.status in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.CANCELING):
                raise ConflictError(
                    "文字起こしがまだ完了していません。完了後にダウンロードしてください。",
                    code="JOB_NOT_READY",
                )
            if record.status in (JobStatus.FAILED, JobStatus.CANCELED):
                raise ConflictError(
                    "このジョブは完了していないため結果をダウンロードできません。",
                    code="JOB_RESULT_UNAVAILABLE",
                )
            return record.filename, list(record.segments)

    def request_cancel(self, job_id: str) -> tuple[int, JobResponse]:
        """ジョブキャンセルを要求し、(HTTPステータスコード, JobResponse) を返す。"""
        temp_to_delete: Path | None = None
        with self._lock:
            self._purge_expired_locked()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )

            if record.status == JobStatus.QUEUED:
                record.cancel_event.set()
                record.status = JobStatus.CANCELED
                record.stage = JobStage.CANCELED
                record.error = None
                record.segments.clear()
                record.total_text_chars = 0
                record.finished_at = self._now()
                record.finished_monotonic = self._monotonic()
                if not record.temp_deleted:
                    record.temp_deleted = True
                    temp_to_delete = record.temp_path
                record.worker_thread = None
                self._active_threads.pop(job_id, None)
                if self._active_job_id == job_id:
                    self._active_job_id = None
                self._purge_expired_locked()
                status_code = 200
            elif record.status == JobStatus.RUNNING:
                record.cancel_event.set()
                record.status = JobStatus.CANCELING
                record.stage = JobStage.CANCELING
                status_code = 202
            elif record.status == JobStatus.CANCELING:
                status_code = 202
            elif record.status == JobStatus.CANCELED:
                status_code = 200
            else:
                raise ConflictError(
                    "完了または失敗済みのジョブはキャンセルできません。",
                    code="JOB_NOT_CANCELABLE",
                )

            response = self._to_response(record, since_index=None)

        if temp_to_delete is not None:
            _safe_unlink(temp_to_delete)

        return status_code, response

    def _begin_shutdown(self) -> tuple[list[Path], list[threading.Thread]]:
        """シャットダウン状態へ遷移させ、queued キャンセルと running 停止要求を行う。"""
        temp_paths: list[Path] = []
        with self._lock:
            self._shutting_down = True
            for job_id, record in list(self._jobs.items()):
                if record.status == JobStatus.QUEUED:
                    record.cancel_event.set()
                    record.status = JobStatus.CANCELED
                    record.stage = JobStage.CANCELED
                    record.error = None
                    record.segments.clear()
                    record.total_text_chars = 0
                    record.finished_at = self._now()
                    record.finished_monotonic = self._monotonic()
                    if not record.temp_deleted:
                        record.temp_deleted = True
                        temp_paths.append(record.temp_path)
                    record.worker_thread = None
                    self._active_threads.pop(job_id, None)
                    if self._active_job_id == job_id:
                        self._active_job_id = None
                elif record.status in (JobStatus.RUNNING, JobStatus.CANCELING):
                    record.cancel_event.set()
                    if record.status == JobStatus.RUNNING:
                        record.status = JobStatus.CANCELING
                        record.stage = JobStage.CANCELING
            threads = list(self._active_threads.values())
        return temp_paths, threads

    def _finalize_shutdown(self, all_stopped: bool) -> None:
        """全ワーカースレッド停止確認後のみキャッシュ解放・upload_dir 一括削除を実行する。"""
        if not all_stopped:
            logger.warning(
                "シャットダウン待機時間を超えて実行中のワーカースレッドが残っているため、"
                "upload_dir の一括削除とモデルキャッシュ解放をスキップします。"
            )
            return

        try:
            self._engine.release_cache()
        except Exception as exc:
            logger.warning("モデルキャッシュ解放に失敗しました (%s)", type(exc).__name__)

        try:
            if self._upload_dir.exists():
                shutil.rmtree(self._upload_dir, ignore_errors=False)
        except OSError as exc:
            logger.warning("一時ディレクトリの削除に失敗しました (%s)", type(exc).__name__)

    def shutdown_sync(self, timeout_seconds: float | None = None) -> bool:
        """同期文脈（CLI・テスト）向けシャットダウン処理。全スレッド終了なら True を返す。"""
        timeout = self._config.shutdown_wait_seconds if timeout_seconds is None else timeout_seconds
        temp_paths, threads = self._begin_shutdown()
        for path in temp_paths:
            _safe_unlink(path)

        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread.is_alive():
                thread.join(timeout=remaining)

        all_stopped = all(not thread.is_alive() for thread in threads)
        self._finalize_shutdown(all_stopped)
        return all_stopped

    async def shutdown(self, timeout_seconds: float | None = None) -> bool:
        """非同期 lifespan 向けシャットダウン処理。イベントループをブロックせず待機する。"""
        timeout = self._config.shutdown_wait_seconds if timeout_seconds is None else timeout_seconds
        temp_paths, threads = self._begin_shutdown()
        for path in temp_paths:
            _safe_unlink(path)

        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread.is_alive():
                await asyncio.to_thread(thread.join, remaining)

        with self._lock:
            tasks = list(self._background_tasks)
        if tasks:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining > 0.0:
                await asyncio.wait(tasks, timeout=remaining)

        all_stopped = all(not thread.is_alive() for thread in threads)
        self._finalize_shutdown(all_stopped)
        return all_stopped
