"""FastAPI アプリケーションファクトリ・純 ASGI SecurityMiddleware・API ルーティング。"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import (
    ALLOWED_LLM_MODEL_VALUES,
    ALLOWED_PROOFREAD_MODE_VALUES,
    AVAILABLE_COMPUTE_TYPES,
    AVAILABLE_DEVICES,
    AVAILABLE_LANGUAGES,
    AVAILABLE_LLM_MODELS,
    AVAILABLE_MODELS,
    AVAILABLE_PROOFREAD_MODES,
    DEFAULT_BEAM_SIZE,
    MAX_BEAM_SIZE,
    MIN_BEAM_SIZE,
    AppConfig,
    load_config,
)
from app.engine import FasterWhisperEngine, WhisperEngine
from app.formatter import format_transcript
from app.job_manager import JobManager
from app.llm_engine import LlamaCppProofreadEngine, ProofreadEngine
from app.models import (
    AppError,
    ErrorBody,
    ErrorResponse,
    HealthResponse,
    JobResponse,
    ProofreadOptions,
    ProofreadRequest,
    ProofreadResponse,
    ValidationError,
)
from app.validator import (
    build_content_disposition,
    stream_multipart_upload,
    validate_content_length_header,
    validate_host_header,
    validate_job_id,
    validate_origin_headers,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_NON_NEG_INT_RE = re.compile(r"[0-9]+")

CSP_HEADER_VALUE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


def _security_headers(*, is_api: bool) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": CSP_HEADER_VALUE,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
    if is_api:
        headers["Cache-Control"] = "no-store"
    return headers


def _error_json_response(
    *,
    status_code: int,
    code: str,
    message: str,
    detail: dict[str, Any] | None = None,
    is_api: bool = True,
) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(code=code, message=message, detail=detail))
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(),
        headers=_security_headers(is_api=is_api),
    )


class SecurityMiddleware:
    """Host/Origin/Referer/SFS/重複ヘッダ検証とヘッダ付与を行う純 ASGI ミドルウェア。"""

    def __init__(self, app: ASGIApp, *, config: AppConfig) -> None:
        self.app = app
        self._config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # lifespan / websocket などは一切検査せず下位アプリへ素通しする
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        is_api = path.startswith("/api/")
        headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
        scheme: str = scope.get("scheme", "http")
        method: str = scope.get("method", "GET")

        try:
            host_port = validate_host_header(
                headers,
                scheme=scheme,
                allowed_hosts=self._config.allowed_hosts,
            )
            validate_origin_headers(
                headers,
                method=method,
                scheme=scheme,
                host_port=host_port,
            )
            validate_content_length_header(headers, self._config)
        except AppError as exc:
            response = _error_json_response(
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                detail=exc.detail,
                is_api=is_api,
            )
            await response(scope, receive, send)
            return

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_out: list[tuple[bytes, bytes]] = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in raw_out}
                for key, value in _security_headers(is_api=is_api).items():
                    key_b = key.lower().encode("latin-1")
                    if key_b not in existing_keys:
                        raw_out.append((key_b, value.encode("latin-1")))
                message["headers"] = raw_out
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def _create_private_upload_dir() -> Path:
    """0o700 パーミッションの専用一時ディレクトリを作成する。"""
    temp_dir = Path(tempfile.mkdtemp(prefix="audiotranscriber_"))
    try:
        os.chmod(temp_dir, 0o700)
    except OSError:
        # Windows 等で chmod の一部が効かない環境を許容
        pass
    return temp_dir


def _parse_since_index(raw: str | None) -> int | None:
    if raw is None:
        return None
    if not _NON_NEG_INT_RE.fullmatch(raw):
        raise ValidationError(
            "since_index は 0 以上の半角整数で指定してください。",
            code="VALIDATION_ERROR",
            detail={"field": "since_index"},
        )
    stripped = raw.lstrip("0") or "0"
    if len(stripped) > 18:
        raise ValidationError(
            "since_index は 0 以上の半角整数で指定してください。",
            code="VALIDATION_ERROR",
            detail={"field": "since_index"},
        )
    try:
        return int(stripped)
    except ValueError as exc:
        raise ValidationError(
            "since_index は 0 以上の半角整数で指定してください。",
            code="VALIDATION_ERROR",
            detail={"field": "since_index"},
        ) from exc


def _parse_download_format(raw: str | None) -> str:
    fmt = "txt" if raw is None else raw
    if fmt not in ("txt", "srt"):
        raise ValidationError(
            "format は txt または srt を指定してください。",
            code="VALIDATION_ERROR",
            detail={"field": "format"},
        )
    return fmt


def _parse_bool_query(raw: str | None, *, default: bool, field: str) -> bool:
    if raw is None:
        return default
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise ValidationError(
        f"{field} は true または false を指定してください。",
        code="VALIDATION_ERROR",
        detail={"field": field},
    )


def create_app(
    *,
    config: AppConfig | None = None,
    engine: WhisperEngine | None = None,
    proofread_engine: ProofreadEngine | None = None,
) -> FastAPI:
    """DI 可能な FastAPI アプリケーションを生成する。"""
    resolved_config = config if config is not None else load_config()
    resolved_engine: WhisperEngine = engine if engine is not None else FasterWhisperEngine()
    resolved_proofread_engine: ProofreadEngine = (
        proofread_engine
        if proofread_engine is not None
        else LlamaCppProofreadEngine(config=resolved_config)
    )

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        upload_dir = _create_private_upload_dir()
        manager = JobManager(
            config=resolved_config,
            engine=resolved_engine,
            upload_dir=upload_dir,
            proofread_engine=resolved_proofread_engine,
        )
        fastapi_app.state.config = resolved_config
        fastapi_app.state.engine = resolved_engine
        fastapi_app.state.proofread_engine = resolved_proofread_engine
        fastapi_app.state.job_manager = manager
        try:
            yield
        finally:
            await manager.shutdown(timeout_seconds=resolved_config.shutdown_wait_seconds)

    fastapi_app = FastAPI(
        title="音声文字起こし (AudioTranscriber)",
        version="2.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    fastapi_app.state.config = resolved_config
    fastapi_app.state.engine = resolved_engine

    fastapi_app.add_middleware(SecurityMiddleware, config=resolved_config)

    @fastapi_app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return _error_json_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            detail=exc.detail,
            is_api=request.url.path.startswith("/api/"),
        )

    @fastapi_app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        field_name: str | None = None
        if exc.errors():
            loc = exc.errors()[0].get("loc", ())
            if loc:
                field_name = str(loc[-1])
        detail = {"field": field_name} if field_name else None
        return _error_json_response(
            status_code=422,
            code="VALIDATION_ERROR",
            message="リクエストパラメータの形式が正しくありません。入力内容を確認してください。",
            detail=detail,
            is_api=request.url.path.startswith("/api/"),
        )

    @fastapi_app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        status = exc.status_code
        if status == 404:
            code, message = "NOT_FOUND", "指定されたリソースが見つかりません。"
        elif status == 405:
            code, message = "METHOD_NOT_ALLOWED", "許可されていない HTTP メソッドです。"
        else:
            code, message = "HTTP_ERROR", "リクエストを処理できませんでした。"
        return _error_json_response(
            status_code=status,
            code=code,
            message=message,
            is_api=request.url.path.startswith("/api/"),
        )

    @fastapi_app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.warning("未処理エラーが発生しました (%s)", type(exc).__name__)
        return _error_json_response(
            status_code=500,
            code="INTERNAL_ERROR",
            message="内部エラーが発生しました。",
            is_api=request.url.path.startswith("/api/"),
        )

    @fastapi_app.get("/api/health", response_model=HealthResponse)
    async def health(request: Request) -> HealthResponse:
        manager: JobManager = request.app.state.job_manager
        return manager.get_health()

    @fastapi_app.get("/api/options")
    async def options() -> dict[str, Any]:
        return {
            "models": list(AVAILABLE_MODELS),
            "devices": list(AVAILABLE_DEVICES),
            "compute_types": list(AVAILABLE_COMPUTE_TYPES),
            "languages": list(AVAILABLE_LANGUAGES),
            "allowed_extensions": list(resolved_config.allowed_extensions),
            "beam_size": {
                "min": MIN_BEAM_SIZE,
                "max": MAX_BEAM_SIZE,
                "default": DEFAULT_BEAM_SIZE,
            },
            "max_upload_bytes": resolved_config.max_upload_bytes,
            "defaults": {
                "model_size": resolved_config.default_model,
                "device": resolved_config.default_device,
                "compute_type": resolved_config.default_compute_type,
                "language": "auto",
                "beam_size": resolved_config.default_beam_size,
            },
            "proofread": {
                "models": list(AVAILABLE_LLM_MODELS),
                "modes": list(AVAILABLE_PROOFREAD_MODES),
                "defaults": {
                    "llm_model": resolved_config.default_llm_model,
                    "mode": resolved_config.default_proofread_mode,
                },
            },
        }

    @fastapi_app.post("/api/transcribe", response_model=JobResponse, status_code=202)
    async def transcribe(request: Request) -> JobResponse:
        manager: JobManager = request.app.state.job_manager
        async with manager.upload_slot() as reservation:
            parsed = await stream_multipart_upload(
                request,
                manager.upload_dir,
                resolved_config,
            )
            reservation.register_temp_path(parsed.temp_path)
            return manager.create_and_start_job(
                reservation,
                filename=parsed.sanitized_filename.display_name,
                temp_path=parsed.temp_path,
                options=parsed.options,
            )

    @fastapi_app.get("/api/jobs/{job_id}", response_model=JobResponse)
    async def get_job(
        request: Request,
        job_id: str,
        since_index: str | None = None,
    ) -> JobResponse:
        validated_id = validate_job_id(job_id)
        parsed_since = _parse_since_index(since_index)
        manager: JobManager = request.app.state.job_manager
        return manager.get_job(validated_id, since_index=parsed_since)

    @fastapi_app.post("/api/jobs/{job_id}/cancel", response_model=JobResponse)
    async def cancel_job(request: Request, job_id: str) -> JSONResponse:
        validated_id = validate_job_id(job_id)
        manager: JobManager = request.app.state.job_manager
        status_code, job_response = manager.request_cancel(validated_id)
        return JSONResponse(
            status_code=status_code,
            content=job_response.model_dump(mode="json"),
        )

    @fastapi_app.post(
        "/api/jobs/{job_id}/proofread",
        response_model=ProofreadResponse,
        status_code=202,
    )
    async def start_proofread_job(
        request: Request,
        job_id: str,
        body: ProofreadRequest,
    ) -> ProofreadResponse:
        validated_id = validate_job_id(job_id)
        llm_model = body.llm_model.strip()
        mode = body.mode.strip()
        if llm_model not in ALLOWED_LLM_MODEL_VALUES:
            raise ValidationError(
                "指定されたローカル LLM モデルは許可されていません。",
                code="INVALID_LLM_MODEL",
                detail={"field": "llm_model"},
            )
        if mode not in ALLOWED_PROOFREAD_MODE_VALUES:
            raise ValidationError(
                "指定された校正モードは許可されていません。",
                code="INVALID_PROOFREAD_MODE",
                detail={"field": "mode"},
            )
        manager: JobManager = request.app.state.job_manager
        return manager.start_proofread(
            validated_id,
            ProofreadOptions(llm_model=llm_model, mode=mode),
        )

    @fastapi_app.get("/api/jobs/{job_id}/proofread", response_model=ProofreadResponse)
    async def get_proofread_job(request: Request, job_id: str) -> ProofreadResponse:
        validated_id = validate_job_id(job_id)
        manager: JobManager = request.app.state.job_manager
        return manager.get_proofread(validated_id)

    @fastapi_app.post(
        "/api/jobs/{job_id}/proofread/cancel",
        response_model=ProofreadResponse,
    )
    async def cancel_proofread_job(request: Request, job_id: str) -> JSONResponse:
        validated_id = validate_job_id(job_id)
        manager: JobManager = request.app.state.job_manager
        status_code, proofread_response = manager.request_cancel_proofread(validated_id)
        return JSONResponse(
            status_code=status_code,
            content=proofread_response.model_dump(mode="json"),
        )

    @fastapi_app.get("/api/jobs/{job_id}/download")
    async def download_job(
        request: Request,
        job_id: str,
        format: str | None = None,
        timestamps: str | None = None,
        source: str | None = None,
    ) -> Response:
        validated_id = validate_job_id(job_id)
        fmt = _parse_download_format(format)
        resolved_source = "original" if source is None else source.strip().lower()
        if resolved_source not in ("original", "proofread"):
            raise ValidationError(
                "source は original または proofread を指定してください。",
                code="VALIDATION_ERROR",
                detail={"field": "source"},
            )

        manager: JobManager = request.app.state.job_manager
        if resolved_source == "proofread":
            if fmt != "txt":
                raise ValidationError(
                    "校正済みテキストのダウンロードは txt 形式のみ対応しています。",
                    code="VALIDATION_ERROR",
                    detail={"field": "format"},
                )
            original_filename, proofread_text = manager.get_completed_proofread_for_download(
                validated_id
            )
            stem = (
                original_filename.rsplit(".", 1)[0]
                if "." in original_filename
                else original_filename
            )
            download_name = f"{stem or 'transcript'}_proofread.txt"
            return Response(
                content=proofread_text.encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": build_content_disposition(download_name),
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                },
            )

        include_ts = _parse_bool_query(timestamps, default=True, field="timestamps")
        original_filename, segments = manager.get_completed_job_for_download(validated_id)

        content = format_transcript(segments, fmt, include_timestamps=include_ts)
        stem = (
            original_filename.rsplit(".", 1)[0] if "." in original_filename else original_filename
        )
        download_name = f"{stem or 'transcript'}.{fmt}"
        media_type = (
            "application/x-subrip; charset=utf-8" if fmt == "srt" else "text/plain; charset=utf-8"
        )
        return Response(
            content=content.encode("utf-8"),
            media_type=media_type,
            headers={
                "Content-Disposition": build_content_disposition(download_name),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @fastapi_app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")

    fastapi_app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return fastapi_app


def _build_default_app() -> FastAPI:
    return create_app(config=load_config())


app = _build_default_app()
