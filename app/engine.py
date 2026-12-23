"""faster-whisper 推論エンジン抽象化・CUDA 判定/フォールバック・モデルキャッシュ管理。"""

from __future__ import annotations

import gc
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.models import (
    AudioDecodeError,
    EngineDependencyError,
    JobStage,
    ModelLoadError,
    ResolvedRuntime,
    Segment,
    TranscriptionCancelledError,
    TranscriptionError,
    TranscriptionOptions,
    TranscriptionResult,
)

logger = logging.getLogger(__name__)

_CUDA_ERROR_KEYWORDS: tuple[str, ...] = (
    "cuda",
    "cudnn",
    "cublas",
    "curand",
    "cusolver",
    "cufft",
    "nvrtc",
    "libcuda",
    "out of memory",
    "no kernel image",
    "insufficient driver",
    "float16",
)


class TranscriptionProgressCallback(Protocol):
    """推論進捗を受け取るコールバック契約。"""

    def on_stage_change(self, stage: JobStage, runtime: ResolvedRuntime | None = None) -> None: ...

    def on_metadata(self, language: str | None, language_probability: float | None) -> None: ...

    def on_segment(self, segment: Segment) -> None: ...


@dataclass
class _RunState:
    """1 回の推論試行内で例外送出後も保持するミュータブル状態。"""

    first_segment_emitted: bool = False


class WhisperEngine(Protocol):
    """文字起こしエンジン共通インターフェース。"""

    def transcribe(
        self,
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: TranscriptionProgressCallback,
    ) -> TranscriptionResult: ...

    def release_cache(self) -> None: ...


def detect_cuda_available() -> bool:
    """CTranslate2 経由で CUDA デバイスの利用可否を安全に判定する。"""
    try:
        import ctranslate2  # type: ignore[import-not-found]
    except Exception:
        return False
    try:
        return int(ctranslate2.get_cuda_device_count()) > 0
    except Exception:
        return False


def _is_av_error(exc: BaseException) -> bool:
    """PyAV（av.error 配下）の例外かどうかを遅延判定する。"""
    cls = type(exc)
    for base in cls.__mro__:
        mod = getattr(base, "__module__", "") or ""
        if mod.startswith("av.error") or mod == "av":
            return True
    return False


def _is_hf_hub_network_error(exc: BaseException) -> bool:
    """Hugging Face Hub / HTTP 通信系例外かどうかをクラス・モジュール名で判定する。"""
    for base in type(exc).__mro__:
        mod = getattr(base, "__module__", "") or ""
        if mod.startswith(("huggingface_hub", "httpx", "requests", "urllib3")):
            return True
    return False


def is_cuda_runtime_error(exc: BaseException) -> bool:
    """CPU フォールバック対象の CUDA ランタイム系例外かを判定する。"""
    if isinstance(
        exc,
        (
            FileNotFoundError,
            PermissionError,
            ConnectionError,
            TimeoutError,
            MemoryError,
            TranscriptionCancelledError,
            AudioDecodeError,
        ),
    ):
        return False
    if _is_av_error(exc) or _is_hf_hub_network_error(exc):
        return False
    if not isinstance(exc, (RuntimeError, OSError)):
        return False
    lowered = str(exc).lower()
    return any(keyword in lowered for keyword in _CUDA_ERROR_KEYWORDS)


def resolve_runtime(
    device: str,
    compute_type: str,
    cuda_available: bool,
) -> ResolvedRuntime:
    """要求オプションと CUDA 可否から実効デバイス・計算精度を解決する。"""
    if device == "cpu":
        if compute_type == "float16":
            raise ModelLoadError("CPU では float16 を使用できません。")
        resolved_ct = "int8" if compute_type == "auto" else compute_type
        return ResolvedRuntime(
            requested_device=device,
            resolved_device="cpu",
            requested_compute_type=compute_type,
            resolved_compute_type=resolved_ct,
            fallback_used=False,
            fallback_reason=None,
        )

    if device == "cuda":
        if not cuda_available:
            raise ModelLoadError(
                "CUDA（NVIDIA GPU）が利用できません。"
                "デバイスを「自動判定」または「CPU」に変更してください。",
                code="CUDA_UNAVAILABLE",
            )
        resolved_ct = "float16" if compute_type == "auto" else compute_type
        return ResolvedRuntime(
            requested_device=device,
            resolved_device="cuda",
            requested_compute_type=compute_type,
            resolved_compute_type=resolved_ct,
            fallback_used=False,
            fallback_reason=None,
        )

    # device == "auto"
    if cuda_available:
        resolved_ct = "float16" if compute_type == "auto" else compute_type
        return ResolvedRuntime(
            requested_device=device,
            resolved_device="cuda",
            requested_compute_type=compute_type,
            resolved_compute_type=resolved_ct,
            fallback_used=False,
            fallback_reason=None,
        )

    fallback_ct = "int8" if compute_type in ("auto", "float16") else compute_type
    reason = f"CUDA が利用できないため CPU ({fallback_ct}) に切り替えました。"
    return ResolvedRuntime(
        requested_device=device,
        resolved_device="cpu",
        requested_compute_type=compute_type,
        resolved_compute_type=fallback_ct,
        fallback_used=True,
        fallback_reason=reason,
    )


def _cpu_fallback_runtime(options: TranscriptionOptions) -> ResolvedRuntime:
    """CUDA 失敗時に切り替える CPU ランタイム設定を生成する。"""
    fallback_ct = "int8" if options.compute_type in ("auto", "float16") else options.compute_type
    return ResolvedRuntime(
        requested_device=options.device,
        resolved_device="cpu",
        requested_compute_type=options.compute_type,
        resolved_compute_type=fallback_ct,
        fallback_used=True,
        fallback_reason=f"CUDA の実行に失敗したため CPU ({fallback_ct}) に切り替えました。",
    )


def ensure_pyav_compat() -> None:
    """PyAV 19+ で削除された metadata_errors 引数を吸収し faster-whisper と互換にする。"""
    try:
        import av  # type: ignore[import-not-found]
    except Exception:
        return
    orig_open = getattr(av, "open", None)
    if orig_open is None or getattr(orig_open, "_at_metadata_errors_compat", False):
        return

    def _compat_open(*args: Any, **kwargs: Any) -> Any:
        try:
            return orig_open(*args, **kwargs)
        except TypeError as exc:
            if "metadata_errors" in kwargs and "metadata_errors" in str(exc):
                filtered = {k: v for k, v in kwargs.items() if k != "metadata_errors"}
                return orig_open(*args, **filtered)
            raise

    _compat_open._at_metadata_errors_compat = True  # type: ignore[attr-defined]
    av.open = _compat_open


def _default_model_factory(model_size: str, *, device: str, compute_type: str) -> Any:
    """faster-whisper を遅延インポートして WhisperModel を生成する。"""
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError as exc:
        raise EngineDependencyError() from exc
    ensure_pyav_compat()
    return WhisperModel(model_size, device=device, compute_type=compute_type)


class FasterWhisperEngine:
    """faster-whisper 本番エンジン実装（DI 対応・モデルキャッシュ・協調キャンセル）。"""

    def __init__(
        self,
        *,
        cuda_detector: Callable[[], bool] | None = None,
        model_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._cuda_detector = cuda_detector if cuda_detector is not None else detect_cuda_available
        self._model_factory = model_factory if model_factory is not None else _default_model_factory
        self._lock = threading.Lock()
        self._cached_model: Any | None = None
        self._cached_key: tuple[str, str, str] | None = None

    def release_cache(self) -> None:
        """キャッシュ済みモデル参照を破棄し GC を実行する。"""
        with self._lock:
            self._cached_model = None
            self._cached_key = None
            gc.collect()

    def _get_or_load_model(self, model_size: str, runtime: ResolvedRuntime) -> Any:
        """キャッシュキー一致時は再利用し、切替時は新ロード前に旧モデルを破棄する。"""
        key = (model_size, runtime.resolved_device, runtime.resolved_compute_type)
        with self._lock:
            if self._cached_key == key and self._cached_model is not None:
                return self._cached_model

            if self._cached_model is not None or self._cached_key is not None:
                self._cached_model = None
                self._cached_key = None
                gc.collect()

            model = self._model_factory(
                model_size,
                device=runtime.resolved_device,
                compute_type=runtime.resolved_compute_type,
            )
            self._cached_model = model
            self._cached_key = key
            return model

    def _run_once(
        self,
        audio_path: Path,
        options: TranscriptionOptions,
        runtime: ResolvedRuntime,
        cancel_event: threading.Event,
        progress: TranscriptionProgressCallback,
        run_state: _RunState,
    ) -> TranscriptionResult:
        """1 回のモデルロード＋推論試行を実行し、送出状態を run_state へ即時反映する。"""
        if cancel_event.is_set():
            raise TranscriptionCancelledError()

        progress.on_stage_change(JobStage.LOADING_MODEL, runtime)
        model = self._get_or_load_model(options.model_size, runtime)

        if cancel_event.is_set():
            raise TranscriptionCancelledError()

        progress.on_stage_change(JobStage.TRANSCRIBING, runtime)
        segments_iter, info = model.transcribe(
            str(audio_path),
            beam_size=options.beam_size,
            language=options.language,
        )

        detected_language = getattr(info, "language", None)
        raw_prob = getattr(info, "language_probability", None)
        language_probability = float(raw_prob) if raw_prob is not None else None
        progress.on_metadata(detected_language, language_probability)

        collected: list[Segment] = []
        for raw_segment in segments_iter:
            if cancel_event.is_set():
                raise TranscriptionCancelledError()
            segment = Segment(
                start=float(raw_segment.start),
                end=float(raw_segment.end),
                text=str(raw_segment.text),
            )
            run_state.first_segment_emitted = True
            progress.on_segment(segment)
            collected.append(segment)

        if cancel_event.is_set():
            raise TranscriptionCancelledError()

        return TranscriptionResult(
            detected_language=detected_language,
            language_probability=language_probability,
            segments=collected,
            runtime=runtime,
        )

    def _classify_exception(self, exc: BaseException) -> Exception:
        """エンジン内部で発生した生例外を安全なドメイン例外へ変換する。"""
        if isinstance(
            exc,
            (
                TranscriptionCancelledError,
                EngineDependencyError,
                ModelLoadError,
                AudioDecodeError,
                TranscriptionError,
            ),
        ):
            return exc
        if _is_av_error(exc):
            return AudioDecodeError()
        if isinstance(exc, (FileNotFoundError, PermissionError)):
            return AudioDecodeError()
        if _is_hf_hub_network_error(exc):
            return ModelLoadError(
                "モデルのダウンロードまたは読み込みに失敗しました。ネットワーク接続と空き容量を確認してください。"
            )
        return TranscriptionError()

    def transcribe(
        self,
        audio_path: Path,
        options: TranscriptionOptions,
        cancel_event: threading.Event,
        progress: TranscriptionProgressCallback,
    ) -> TranscriptionResult:
        """音声ファイルを文字起こしする（auto の初回前 CUDA 障害時は CPU へ 1 回復旧）。"""
        if cancel_event.is_set():
            raise TranscriptionCancelledError()

        cuda_available = (
            bool(self._cuda_detector()) if options.device in ("auto", "cuda") else False
        )
        runtime = resolve_runtime(options.device, options.compute_type, cuda_available)

        run_state = _RunState()
        try:
            return self._run_once(audio_path, options, runtime, cancel_event, progress, run_state)
        except TranscriptionCancelledError:
            raise
        except EngineDependencyError:
            raise
        except Exception as exc:
            can_fallback = (
                options.device == "auto"
                and runtime.resolved_device == "cuda"
                and not cancel_event.is_set()
                and not run_state.first_segment_emitted
                and is_cuda_runtime_error(exc)
            )
            if not can_fallback:
                classified = self._classify_exception(exc)
                if classified is exc:
                    raise
                logger.warning("文字起こしエンジンエラー (%s)", type(exc).__name__)
                raise classified from exc

            logger.warning(
                "CUDA 実行失敗を検出したため CPU フォールバックを実行します (%s)",
                type(exc).__name__,
            )
            fallback_runtime = _cpu_fallback_runtime(options)
            fallback_state = _RunState()
            try:
                return self._run_once(
                    audio_path, options, fallback_runtime, cancel_event, progress, fallback_state
                )
            except TranscriptionCancelledError:
                raise
            except EngineDependencyError:
                raise
            except Exception as fallback_exc:
                classified = self._classify_exception(fallback_exc)
                logger.warning("CPU フォールバック後エラー (%s)", type(fallback_exc).__name__)
                raise classified from fallback_exc
