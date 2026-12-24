"""状態 Enum・Pydantic 入出力モデル・内部ジョブ記録・例外階層定義モジュール。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict


class JobStatus(str, Enum):
    """ジョブのライフサイクル状態。"""

    QUEUED = "queued"
    RUNNING = "running"
    CANCELING = "canceling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELED}
)


class JobStage(str, Enum):
    """ジョブ処理の進行ステージ。"""

    QUEUED = "queued"
    LOADING_MODEL = "loading_model"
    TRANSCRIBING = "transcribing"
    CANCELING = "canceling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class TranscriptionOptions(BaseModel):
    """検証済み文字起こしオプション。"""

    model_config = ConfigDict(frozen=True)

    model_size: str
    device: str
    compute_type: str
    language: str | None = None
    beam_size: int = 5

    def to_public_dict(self) -> dict[str, Any]:
        """API 応答向け辞書（language=None は "auto" 表示）を返す。"""
        return {
            "model_size": self.model_size,
            "device": self.device,
            "compute_type": self.compute_type,
            "language": self.language if self.language is not None else "auto",
            "beam_size": self.beam_size,
        }


class Segment(BaseModel):
    """文字起こし結果の 1 セグメント。"""

    model_config = ConfigDict(frozen=True)

    start: float
    end: float
    text: str


class ResolvedRuntime(BaseModel):
    """デバイス・計算精度の解決結果とフォールバック情報。"""

    model_config = ConfigDict(frozen=True)

    requested_device: str
    resolved_device: str
    requested_compute_type: str
    resolved_compute_type: str
    fallback_used: bool = False
    fallback_reason: str | None = None


class TranscriptionResult(BaseModel):
    """エンジンが返す文字起こし完了結果。"""

    model_config = ConfigDict(frozen=True)

    detected_language: str | None = None
    language_probability: float | None = None
    segments: list[Segment] = []
    runtime: ResolvedRuntime | None = None


class ErrorBody(BaseModel):
    """共通エラーレスポンスの本体。"""

    code: str
    message: str
    detail: dict[str, Any] | None = None


class ErrorResponse(BaseModel):
    """共通エラーレスポンスのルート構造。"""

    error: ErrorBody


class JobResponse(BaseModel):
    """ジョブ状態 API の応答スキーマ。"""

    job_id: str
    status: JobStatus
    stage: JobStage
    filename: str
    options: dict[str, Any]
    runtime: ResolvedRuntime | None = None
    detected_language: str | None = None
    language_probability: float | None = None
    segments: list[Segment]
    segment_offset: int
    total_segments: int
    elapsed_seconds: float
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: ErrorBody | None = None


class HealthResponse(BaseModel):
    """ヘルスチェック API の応答スキーマ。"""

    status: str = "ok"
    busy: bool
    active_job_id: str | None = None


@dataclass(slots=True)
class JobRecord:
    """JobManager 内部で保持するジョブ状態記録。"""

    job_id: str
    filename: str
    temp_path: Path
    options: TranscriptionOptions
    created_at: datetime
    created_monotonic: float
    status: JobStatus = JobStatus.QUEUED
    stage: JobStage = JobStage.QUEUED
    runtime: ResolvedRuntime | None = None
    detected_language: str | None = None
    language_probability: float | None = None
    segments: list[Segment] = field(default_factory=list)
    total_text_chars: int = 0
    started_at: datetime | None = None
    started_monotonic: float | None = None
    finished_at: datetime | None = None
    finished_monotonic: float | None = None
    error: ErrorBody | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    worker_thread: threading.Thread | None = None
    temp_deleted: bool = False
    proofread: ProofreadRecord | None = None


class ProofreadStatus(str, Enum):
    """文章校正ジョブの状態。"""

    IDLE = "idle"
    QUEUED = "queued"
    RUNNING = "running"
    CANCELING = "canceling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_PROOFREAD_STATUSES: frozenset[ProofreadStatus] = frozenset(
    {ProofreadStatus.COMPLETED, ProofreadStatus.FAILED, ProofreadStatus.CANCELED}
)


class ProofreadStage(str, Enum):
    """文章校正の進行ステージ。"""

    QUEUED = "queued"
    PREPARING_RUNTIME = "preparing_runtime"
    DOWNLOADING_MODEL = "downloading_model"
    LOADING_MODEL = "loading_model"
    PROOFREADING = "proofreading"
    CANCELING = "canceling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class ProofreadRequest(BaseModel):
    """文章校正開始 API のリクエストボディ。"""

    llm_model: str = "qwen2.5-1.5b"
    mode: str = "readable"


class ProofreadOptions(BaseModel):
    """検証済み文章校正オプション。"""

    model_config = ConfigDict(frozen=True)

    llm_model: str
    mode: str


class ProofreadResult(BaseModel):
    """校正エンジンが返す完了結果。"""

    model_config = ConfigDict(frozen=True)

    text: str
    llm_model: str
    mode: str
    total_chunks: int


class ProofreadResponse(BaseModel):
    """文章校正 API の応答スキーマ。"""

    job_id: str
    status: ProofreadStatus
    stage: ProofreadStage
    llm_model: str
    mode: str
    completed_chunks: int = 0
    total_chunks: int = 0
    text: str = ""
    elapsed_seconds: float = 0.0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: ErrorBody | None = None


@dataclass(slots=True)
class ProofreadRecord:
    """JobRecord 内で保持する文章校正の実行記録。"""

    llm_model: str
    mode: str
    created_monotonic: float
    status: ProofreadStatus = ProofreadStatus.QUEUED
    stage: ProofreadStage = ProofreadStage.QUEUED
    completed_chunks: int = 0
    total_chunks: int = 0
    text: str = ""
    started_at: datetime | None = None
    started_monotonic: float | None = None
    finished_at: datetime | None = None
    finished_monotonic: float | None = None
    error: ErrorBody | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    worker_thread: threading.Thread | None = None


# --- 例外階層 ---


class AppError(Exception):
    """HTTP エラー応答へ正規化されるアプリケーション基底例外。"""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail

    def to_error_body(self) -> ErrorBody:
        """API 共通エラー本体を生成する。"""
        return ErrorBody(code=self.code, message=self.message, detail=self.detail)


class ValidationError(AppError):
    """HTTP 400 入力検証エラー。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "VALIDATION_ERROR",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=400, code=code, message=message, detail=detail)


class SecurityError(AppError):
    """HTTP 403 セキュリティ境界拒否エラー。"""

    def __init__(
        self,
        message: str = "許可されていないリクエストです。",
        *,
        code: str = "INVALID_ORIGIN",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=403, code=code, message=message, detail=detail)


class NotFoundError(AppError):
    """HTTP 404 リソース未存在エラー。"""

    def __init__(
        self,
        message: str = "指定されたジョブが見つかりません。",
        *,
        code: str = "JOB_NOT_FOUND",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=404, code=code, message=message, detail=detail)


class RequestTimeoutError(AppError):
    """HTTP 408 アップロードタイムアウトエラー。"""

    def __init__(
        self,
        message: str = "アップロードがタイムアウトしました。時間をおいて再度お試しください。",
        *,
        code: str = "REQUEST_TIMEOUT",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=408, code=code, message=message, detail=detail)


class ConflictError(AppError):
    """HTTP 409 状態競合エラー。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "JOB_ALREADY_RUNNING",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=409, code=code, message=message, detail=detail)


class PayloadTooLargeError(AppError):
    """HTTP 413 サイズ上限超過エラー。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "FILE_TOO_LARGE",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=413, code=code, message=message, detail=detail)


class ServiceUnavailableError(AppError):
    """HTTP 503 終了処理中・利用不可エラー。"""

    def __init__(
        self,
        message: str = "サーバを終了処理中です。しばらくしてから再度お試しください。",
        *,
        code: str = "SERVICE_SHUTTING_DOWN",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=503, code=code, message=message, detail=detail)


# --- エンジン層ドメイン例外 ---


class EngineError(Exception):
    """文字起こしエンジン内部例外の基底クラス。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class EngineDependencyError(EngineError):
    """faster-whisper などの必須依存が未導入の場合の例外。"""

    def __init__(
        self,
        message: str = (
            "音声認識エンジン（faster-whisper）が見つかりません。"
            "依存パッケージが正しくインストールされているか確認してください。"
        ),
        *,
        code: str = "ENGINE_UNAVAILABLE",
    ) -> None:
        super().__init__(message, code=code)


class ModelLoadError(EngineError):
    """モデルのロード・CUDA 初期化失敗時の例外。"""

    def __init__(
        self,
        message: str = (
            "モデルの読み込みに失敗しました。"
            "ネットワーク接続、空きディスク容量、CUDA 設定を確認してください。"
        ),
        *,
        code: str = "MODEL_LOAD_FAILED",
    ) -> None:
        super().__init__(message, code=code)


class AudioDecodeError(EngineError):
    """音声ファイルのデコード失敗時の例外。"""

    def __init__(
        self,
        message: str = (
            "音声ファイルの読み込みまたはデコードに失敗しました。"
            "ファイルが破損していないか、対応形式かを確認してください。"
        ),
        *,
        code: str = "AUDIO_DECODE_ERROR",
    ) -> None:
        super().__init__(message, code=code)


class TranscriptionError(EngineError):
    """文字起こし処理中の一般失敗・出力上限超過時の例外。"""

    def __init__(
        self,
        message: str = "文字起こし処理中にエラーが発生しました。",
        *,
        code: str = "TRANSCRIPTION_FAILED",
    ) -> None:
        super().__init__(message, code=code)


class TranscriptionCancelledError(Exception):
    """協調キャンセル到達時に送出する内部制御例外。"""


class LlmRuntimeError(EngineError):
    """llama.cpp 実行バイナリの取得・検証・展開・起動失敗時の例外。"""

    def __init__(
        self,
        message: str = (
            "ローカル LLM 実行エンジン（llama.cpp）の準備に失敗しました。"
            "ネットワーク接続と空きディスク容量を確認してください。"
        ),
        *,
        code: str = "LLM_RUNTIME_ERROR",
    ) -> None:
        super().__init__(message, code=code)


class LlmModelDownloadError(EngineError):
    """GGUF モデルのダウンロード失敗時の例外。"""

    def __init__(
        self,
        message: str = (
            "ローカル LLM モデルのダウンロードに失敗しました。"
            "ネットワーク接続と空きディスク容量を確認してください。"
        ),
        *,
        code: str = "LLM_MODEL_DOWNLOAD_FAILED",
    ) -> None:
        super().__init__(message, code=code)


class ProofreadError(EngineError):
    """文章校正処理中の一般失敗時の例外。"""

    def __init__(
        self,
        message: str = "文章校正処理中にエラーが発生しました。",
        *,
        code: str = "PROOFREAD_FAILED",
    ) -> None:
        super().__init__(message, code=code)


class ProofreadCancelledError(Exception):
    """文章校正の協調キャンセル到達時に送出する内部制御例外。"""
