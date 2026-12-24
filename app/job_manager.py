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
from app.llm_engine import ProofreadEngine
from app.models import (
    TERMINAL_JOB_STATUSES,
    TERMINAL_PROOFREAD_STATUSES,
    ConflictError,
    EngineError,
    ErrorBody,
    HealthResponse,
    JobRecord,
    JobResponse,
    JobStage,
    JobStatus,
    NotFoundError,
    ProofreadCancelledError,
    ProofreadOptions,
    ProofreadRecord,
    ProofreadResponse,
    ProofreadStage,
    ProofreadStatus,
    ResolvedRuntime,
    Segment,
    ServiceUnavailableError,
    TranscriptionCancelledError,
    TranscriptionError,
    TranscriptionOptions,
    ValidationError,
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


class _ProofreadProgressCallback:
    """校正ワーカースレッドから JobManager へ安全に進捗を反映するコールバック。"""

    def __init__(self, manager: JobManager, record: JobRecord, proofread: ProofreadRecord) -> None:
        self._manager = manager
        self._record = record
        self._proofread = proofread

    def on_stage_change(self, stage: ProofreadStage) -> None:
        """校正ステージを更新する。"""
        self._manager._update_proofread_stage(self._proofread, stage)

    def on_chunk_progress(self, completed: int, total: int, partial_text: str) -> None:
        """校正チャンク進捗と途中テキストを更新する。"""
        self._manager._update_proofread_progress(self._proofread, completed, total, partial_text)


class JobManager:
    """同時 1 ジョブ制限の文字起こし・文章校正ジョブマネージャ。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        engine: WhisperEngine,
        upload_dir: Path,
        proofread_engine: ProofreadEngine | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._engine = engine
        self._proofread_engine = proofread_engine
        self._upload_dir = upload_dir
        self._monotonic = monotonic_fn if monotonic_fn is not None else time.monotonic
        self._now = now_fn if now_fn is not None else _utc_now

        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._upload_reservation_token: str | None = None
        self._active_job_id: str | None = None
        self._active_proofread_job_id: str | None = None
        self._shutting_down: bool = False
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._active_threads: dict[str, threading.Thread] = {}
        self._active_proofread_threads: dict[str, threading.Thread] = {}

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
            if job_id != self._active_proofread_job_id
            and record.status in TERMINAL_JOB_STATUSES
            and record.finished_monotonic is not None
            and (now_mono - record.finished_monotonic) >= self._config.job_ttl_seconds
            and (
                record.proofread is None
                or record.proofread.status in TERMINAL_PROOFREAD_STATUSES
            )
        ]
        for job_id in expired_ids:
            self._jobs.pop(job_id, None)

        terminal_records = [
            record
            for record in self._jobs.values()
            if record.job_id != self._active_proofread_job_id
            and record.status in TERMINAL_JOB_STATUSES
            and (
                record.proofread is None
                or record.proofread.status in TERMINAL_PROOFREAD_STATUSES
            )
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
            if self._active_proofread_job_id is not None:
                raise ConflictError(
                    "現在ローカル LLM による文章校正が実行中です。"
                    "完了またはキャンセル後に再試行してください。",
                    code="PROOFREAD_ALREADY_RUNNING",
                )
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

            if self._active_proofread_job_id is not None:
                if self._upload_reservation_token == reservation.token:
                    self._upload_reservation_token = None
                _safe_unlink(temp_path)
                reservation.committed = True
                reservation.temp_paths.clear()
                raise ConflictError(
                    "現在ローカル LLM による文章校正が実行中です。"
                    "完了またはキャンセル後に再試行してください。",
                    code="PROOFREAD_ALREADY_RUNNING",
                )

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

            if self._proofread_engine is not None:
                try:
                    self._proofread_engine.release_cache()
                except Exception as exc:
                    logger.warning("LLM キャッシュ解放に失敗しました (%s)", type(exc).__name__)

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
            busy = (
                self._upload_reservation_token is not None
                or self._active_job_id is not None
                or self._active_proofread_job_id is not None
            )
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

    def _to_proofread_response(self, job_id: str, proofread: ProofreadRecord) -> ProofreadResponse:
        """ProofreadRecord を API 応答モデルへ変換する（ロック保持前提）。"""
        now_mono = self._monotonic()
        if proofread.started_monotonic is None:
            elapsed = 0.0
        elif proofread.finished_monotonic is not None:
            elapsed = max(0.0, proofread.finished_monotonic - proofread.started_monotonic)
        else:
            elapsed = max(0.0, now_mono - proofread.started_monotonic)

        return ProofreadResponse(
            job_id=job_id,
            status=proofread.status,
            stage=proofread.stage,
            llm_model=proofread.llm_model,
            mode=proofread.mode,
            completed_chunks=proofread.completed_chunks,
            total_chunks=proofread.total_chunks,
            text=proofread.text,
            elapsed_seconds=round(elapsed, 3),
            started_at=proofread.started_at,
            finished_at=proofread.finished_at,
            error=proofread.error,
        )

    def _update_proofread_stage(self, proofread: ProofreadRecord, stage: ProofreadStage) -> None:
        with self._lock:
            if proofread.status in TERMINAL_PROOFREAD_STATUSES:
                return
            if proofread.status != ProofreadStatus.CANCELING:
                proofread.stage = stage

    def _update_proofread_progress(
        self,
        proofread: ProofreadRecord,
        completed: int,
        total: int,
        partial_text: str,
    ) -> None:
        with self._lock:
            if proofread.status in TERMINAL_PROOFREAD_STATUSES or proofread.cancel_event.is_set():
                return
            proofread.completed_chunks = completed
            proofread.total_chunks = total
            proofread.text = partial_text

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

    def start_proofread(self, job_id: str, options: ProofreadOptions) -> ProofreadResponse:
        """完了済みジョブの文字起こし本文に対してローカル LLM 文章校正を開始する。"""
        if self._proofread_engine is None:
            raise ServiceUnavailableError(
                "ローカル LLM 文章校正機能が有効ではありません。",
                code="PROOFREAD_UNAVAILABLE",
            )

        with self._lock:
            self._purge_expired_locked()
            if self._shutting_down:
                raise ServiceUnavailableError()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )
            if record.status != JobStatus.COMPLETED:
                raise ConflictError(
                    "文字起こしが完了したジョブのみ文章校正を実行できます。",
                    code="JOB_NOT_READY",
                )
            raw_text = "\n".join(seg.text for seg in record.segments if seg.text.strip()).strip()
            if not raw_text:
                raise ValidationError(
                    "校正対象の文字起こしテキストが空です。",
                    code="EMPTY_TRANSCRIPT",
                )
            if (
                self._upload_reservation_token is not None
                or self._active_job_id is not None
                or self._active_proofread_job_id is not None
            ):
                raise ConflictError(
                    "現在別の処理が実行中です。完了またはキャンセル後に再試行してください。",
                    code="JOB_ALREADY_RUNNING",
                )

            proofread = ProofreadRecord(
                llm_model=options.llm_model,
                mode=options.mode,
                created_monotonic=self._monotonic(),
                status=ProofreadStatus.QUEUED,
                stage=ProofreadStage.QUEUED,
            )
            record.proofread = proofread
            self._active_proofread_job_id = job_id

            worker = threading.Thread(
                target=self._run_proofread_worker,
                args=(record, proofread, raw_text, options),
                name=f"proofread-{job_id[:8]}",
                daemon=True,
            )
            proofread.worker_thread = worker
            self._active_proofread_threads[job_id] = worker
            response = self._to_proofread_response(job_id, proofread)

        try:
            worker.start()
        except Exception as exc:
            logger.exception("校正ワーカースレッドの起動に失敗しました (%s)", type(exc).__name__)
            with self._lock:
                proofread.status = ProofreadStatus.FAILED
                proofread.stage = ProofreadStage.FAILED
                proofread.error = ErrorBody(
                    code="PROOFREAD_FAILED",
                    message="文章校正処理の開始に失敗しました。",
                )
                proofread.finished_at = self._now()
                proofread.finished_monotonic = self._monotonic()
                proofread.worker_thread = None
                self._active_proofread_threads.pop(job_id, None)
                if self._active_proofread_job_id == job_id:
                    self._active_proofread_job_id = None
            raise

        return response

    def _run_proofread_worker(
        self,
        record: JobRecord,
        proofread: ProofreadRecord,
        raw_text: str,
        options: ProofreadOptions,
    ) -> None:
        """daemon 校正ワーカースレッド本体。開始前に Whisper キャッシュを解放する。"""
        callback = _ProofreadProgressCallback(self, record, proofread)
        final_status: ProofreadStatus | None = None
        final_error: ErrorBody | None = None

        try:
            with self._lock:
                if (
                    proofread.status != ProofreadStatus.QUEUED
                    or proofread.cancel_event.is_set()
                    or self._shutting_down
                ):
                    final_status = ProofreadStatus.CANCELED
                    return
                proofread.status = ProofreadStatus.RUNNING
                proofread.stage = ProofreadStage.PREPARING_RUNTIME
                proofread.started_at = self._now()
                proofread.started_monotonic = self._monotonic()

            # 8GB PC でメモリを圧迫しないよう、LLM 起動前に Whisper モデルを解放
            try:
                self._engine.release_cache()
            except Exception as exc:
                logger.warning(
                    "Whisper モデルキャッシュ解放に失敗しました (%s)",
                    type(exc).__name__,
                )

            assert self._proofread_engine is not None
            result = self._proofread_engine.proofread(
                raw_text,
                options,
                proofread.cancel_event,
                callback,
            )

            with self._lock:
                if proofread.cancel_event.is_set():
                    final_status = ProofreadStatus.CANCELED
                else:
                    proofread.text = result.text
                    proofread.total_chunks = result.total_chunks
                    proofread.completed_chunks = result.total_chunks
                    final_status = ProofreadStatus.COMPLETED

        except ProofreadCancelledError:
            final_status = ProofreadStatus.CANCELED
        except EngineError as exc:
            if proofread.cancel_event.is_set():
                final_status = ProofreadStatus.CANCELED
            else:
                final_status = ProofreadStatus.FAILED
                final_error = ErrorBody(code=exc.code, message=exc.message)
        except Exception as exc:
            if proofread.cancel_event.is_set():
                final_status = ProofreadStatus.CANCELED
            else:
                logger.warning("文章校正中に未分類エラーが発生しました (%s)", type(exc).__name__)
                final_status = ProofreadStatus.FAILED
                final_error = ErrorBody(
                    code="PROOFREAD_FAILED",
                    message="文章校正処理中にエラーが発生しました。",
                )
        finally:
            if final_status is None:
                final_status = ProofreadStatus.CANCELED
            with self._lock:
                if proofread.cancel_event.is_set():
                    final_status = ProofreadStatus.CANCELED
                    final_error = None
                if proofread.status not in TERMINAL_PROOFREAD_STATUSES:
                    proofread.status = final_status
                    proofread.stage = ProofreadStage(final_status.value)
                    proofread.error = (
                        final_error if final_status == ProofreadStatus.FAILED else None
                    )
                    proofread.finished_at = self._now()
                    proofread.finished_monotonic = self._monotonic()
                    if final_status in (ProofreadStatus.CANCELED, ProofreadStatus.FAILED):
                        proofread.text = ""
                proofread.worker_thread = None
                self._active_proofread_threads.pop(record.job_id, None)
                if self._active_proofread_job_id == record.job_id:
                    self._active_proofread_job_id = None
                self._purge_expired_locked()

    def get_proofread(self, job_id: str) -> ProofreadResponse:
        """指定ジョブの文章校正状態を取得する。"""
        with self._lock:
            self._purge_expired_locked()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )
            if record.proofread is None:
                raise NotFoundError(
                    "このジョブではまだ文章校正が実行されていません。",
                    code="PROOFREAD_NOT_FOUND",
                )
            return self._to_proofread_response(job_id, record.proofread)

    def request_cancel_proofread(self, job_id: str) -> tuple[int, ProofreadResponse]:
        """文章校正キャンセルを要求し、(HTTPステータス, ProofreadResponse) を返す。"""
        with self._lock:
            self._purge_expired_locked()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )
            proofread = record.proofread
            if proofread is None:
                raise NotFoundError(
                    "このジョブではまだ文章校正が実行されていません。",
                    code="PROOFREAD_NOT_FOUND",
                )

            if proofread.status == ProofreadStatus.QUEUED:
                proofread.cancel_event.set()
                proofread.status = ProofreadStatus.CANCELED
                proofread.stage = ProofreadStage.CANCELED
                proofread.error = None
                proofread.text = ""
                proofread.finished_at = self._now()
                proofread.finished_monotonic = self._monotonic()
                proofread.worker_thread = None
                self._active_proofread_threads.pop(job_id, None)
                if self._active_proofread_job_id == job_id:
                    self._active_proofread_job_id = None
                status_code = 200
            elif proofread.status == ProofreadStatus.RUNNING:
                proofread.cancel_event.set()
                proofread.status = ProofreadStatus.CANCELING
                proofread.stage = ProofreadStage.CANCELING
                status_code = 202
            elif proofread.status == ProofreadStatus.CANCELING:
                status_code = 202
            elif proofread.status == ProofreadStatus.CANCELED:
                status_code = 200
            else:
                raise ConflictError(
                    "完了または失敗済みの文章校正はキャンセルできません。",
                    code="PROOFREAD_NOT_CANCELABLE",
                )

            return status_code, self._to_proofread_response(job_id, proofread)

    def get_completed_proofread_for_download(self, job_id: str) -> tuple[str, str]:
        """ダウンロード用に完了済み校正の元ファイル名と校正本文を返す。"""
        with self._lock:
            self._purge_expired_locked()
            record = self._jobs.get(job_id)
            if record is None:
                raise NotFoundError(
                    "指定されたジョブが見つかりません。期限切れの可能性があります。"
                )
            proofread = record.proofread
            if proofread is None or proofread.status in (
                ProofreadStatus.IDLE,
                ProofreadStatus.QUEUED,
                ProofreadStatus.RUNNING,
                ProofreadStatus.CANCELING,
            ):
                raise ConflictError(
                    "文章校正がまだ完了していません。完了後にダウンロードしてください。",
                    code="PROOFREAD_NOT_READY",
                )
            if proofread.status in (ProofreadStatus.FAILED, ProofreadStatus.CANCELED):
                raise ConflictError(
                    "この文章校正は完了していないため結果をダウンロードできません。",
                    code="PROOFREAD_RESULT_UNAVAILABLE",
                )
            return record.filename, proofread.text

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

                proofread = record.proofread
                if proofread is not None:
                    if proofread.status == ProofreadStatus.QUEUED:
                        proofread.cancel_event.set()
                        proofread.status = ProofreadStatus.CANCELED
                        proofread.stage = ProofreadStage.CANCELED
                        proofread.error = None
                        proofread.text = ""
                        proofread.finished_at = self._now()
                        proofread.finished_monotonic = self._monotonic()
                        proofread.worker_thread = None
                        self._active_proofread_threads.pop(job_id, None)
                        if self._active_proofread_job_id == job_id:
                            self._active_proofread_job_id = None
                    elif proofread.status in (ProofreadStatus.RUNNING, ProofreadStatus.CANCELING):
                        proofread.cancel_event.set()
                        if proofread.status == ProofreadStatus.RUNNING:
                            proofread.status = ProofreadStatus.CANCELING
                            proofread.stage = ProofreadStage.CANCELING

            threads = list(self._active_threads.values()) + list(
                self._active_proofread_threads.values()
            )
        return temp_paths, threads

    def _finalize_shutdown(self, all_stopped: bool) -> None:
        """全ワーカースレッド停止確認後のみキャッシュ解放・upload_dir 一括削除を実行する。"""
        if self._proofread_engine is not None:
            try:
                self._proofread_engine.release_cache()
            except Exception as exc:
                logger.warning("LLM キャッシュ解放に失敗しました (%s)", type(exc).__name__)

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
