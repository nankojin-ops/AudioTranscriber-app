"""app/engine.py の単体テスト（CUDA 判定・フォールバック・例外分類・キャッシュ・キャンセル）。"""

from __future__ import annotations

import gc
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.engine import (
    FasterWhisperEngine,
    ensure_pyav_compat,
    is_cuda_runtime_error,
    resolve_runtime,
)
from app.models import (
    AudioDecodeError,
    JobStage,
    ModelLoadError,
    ResolvedRuntime,
    Segment,
    TranscriptionCancelledError,
    TranscriptionError,
    TranscriptionOptions,
)


class _RecordingProgress:
    def __init__(self) -> None:
        self.stages: list[tuple[JobStage, ResolvedRuntime | None]] = []
        self.metadata: list[tuple[str | None, float | None]] = []
        self.segments: list[Segment] = []

    def on_stage_change(self, stage: JobStage, runtime: ResolvedRuntime | None = None) -> None:
        self.stages.append((stage, runtime))

    def on_metadata(self, language: str | None, language_probability: float | None) -> None:
        self.metadata.append((language, language_probability))

    def on_segment(self, segment: Segment) -> None:
        self.segments.append(segment)


def test_resolve_runtime_matrix() -> None:
    """TST-031 / TST-045: device=auto / cpu / cuda の解決規則と fallback_used を確認する。"""
    r_auto_cuda = resolve_runtime("auto", "auto", True)
    assert (
        r_auto_cuda.resolved_device,
        r_auto_cuda.resolved_compute_type,
        r_auto_cuda.fallback_used,
    ) == (
        "cuda",
        "float16",
        False,
    )
    r_auto_no_cuda = resolve_runtime("auto", "auto", False)
    assert (
        r_auto_no_cuda.resolved_device,
        r_auto_no_cuda.resolved_compute_type,
        r_auto_no_cuda.fallback_used,
    ) == (
        "cpu",
        "int8",
        True,
    )
    r_auto_fp16_no_cuda = resolve_runtime("auto", "float16", False)
    assert (
        r_auto_fp16_no_cuda.resolved_device,
        r_auto_fp16_no_cuda.resolved_compute_type,
        r_auto_fp16_no_cuda.fallback_used,
    ) == ("cpu", "int8", True)

    r_cpu_auto = resolve_runtime("cpu", "auto", True)
    assert (
        r_cpu_auto.resolved_device,
        r_cpu_auto.resolved_compute_type,
        r_cpu_auto.fallback_used,
    ) == (
        "cpu",
        "int8",
        False,
    )
    with pytest.raises(ModelLoadError) as exc_info:
        resolve_runtime("cuda", "auto", False)
    assert exc_info.value.code == "CUDA_UNAVAILABLE"


def test_is_cuda_runtime_error_classification() -> None:
    """TST-048: CUDA 例外認定と非対象例外（通信/ファイル/メモリ等）除外を確認する。"""
    assert is_cuda_runtime_error(RuntimeError("Library cublas64_12.dll is not found"))
    assert is_cuda_runtime_error(OSError("libcuda.so.1: cannot open shared object file"))
    assert is_cuda_runtime_error(RuntimeError("CUDA out of memory"))
    assert is_cuda_runtime_error(RuntimeError("float16 is not supported on this backend"))

    assert not is_cuda_runtime_error(FileNotFoundError("cuda model file missing"))
    assert not is_cuda_runtime_error(PermissionError("cuda denied"))
    assert not is_cuda_runtime_error(ConnectionError("cuda download failed"))
    assert not is_cuda_runtime_error(TimeoutError("cuda timeout"))
    assert not is_cuda_runtime_error(MemoryError("out of memory"))
    assert not is_cuda_runtime_error(TranscriptionCancelledError())
    assert not is_cuda_runtime_error(AudioDecodeError())


def test_engine_fallback_on_init_cuda_error(tmp_path: Path) -> None:
    """TST-046: auto で初期化時に CUDA 例外が起きたら CPU へ 1 回フォールバックする。"""
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")
    calls: list[tuple[str, str, str]] = []

    class _FakeModel:
        def transcribe(self, path: str, *, beam_size: int, language: str | None) -> tuple[Any, Any]:
            assert beam_size == 5
            assert language == "ja"
            segs = [SimpleNamespace(start=0.0, end=1.0, text="復旧成功")]
            return iter(segs), SimpleNamespace(language="ja", language_probability=0.99)

    def factory(model_size: str, *, device: str, compute_type: str) -> Any:
        calls.append((model_size, device, compute_type))
        if device == "cuda":
            raise RuntimeError("cublas64_12.dll not found")
        return _FakeModel()

    engine = FasterWhisperEngine(cuda_detector=lambda: True, model_factory=factory)
    progress = _RecordingProgress()
    opts = TranscriptionOptions(
        model_size="small",
        device="auto",
        compute_type="auto",
        language="ja",
        beam_size=5,
    )
    result = engine.transcribe(audio, opts, threading.Event(), progress)
    assert calls == [("small", "cuda", "float16"), ("small", "cpu", "int8")]
    assert result.runtime is not None
    assert result.runtime.resolved_device == "cpu"
    assert result.runtime.fallback_used is True
    assert [s.text for s in result.segments] == ["復旧成功"]


def test_engine_fallback_before_first_segment(tmp_path: Path) -> None:
    """TST-047: 初回セグメント確定前の CUDA 推論例外でも CPU へフォールバックする。"""
    audio = tmp_path / "b.wav"
    audio.write_bytes(b"RIFF")

    class _CudaFailModel:
        def transcribe(self, path: str, *, beam_size: int, language: str | None) -> tuple[Any, Any]:
            def _gen() -> Any:
                raise RuntimeError("CUDA driver version is insufficient")
                yield  # pragma: no cover

            return _gen(), SimpleNamespace(language="en", language_probability=0.5)

    class _CpuOkModel:
        def transcribe(self, path: str, *, beam_size: int, language: str | None) -> tuple[Any, Any]:
            return (
                iter([SimpleNamespace(start=0.0, end=2.0, text="CPU完了")]),
                SimpleNamespace(language="ja", language_probability=0.97),
            )

    def factory(model_size: str, *, device: str, compute_type: str) -> Any:
        return _CudaFailModel() if device == "cuda" else _CpuOkModel()

    engine = FasterWhisperEngine(cuda_detector=lambda: True, model_factory=factory)
    progress = _RecordingProgress()
    opts = TranscriptionOptions(
        model_size="tiny", device="auto", compute_type="auto", language=None, beam_size=5
    )
    result = engine.transcribe(audio, opts, threading.Event(), progress)
    assert result.detected_language == "ja"
    assert result.runtime is not None and result.runtime.fallback_used is True
    assert progress.metadata == [("en", 0.5), ("ja", 0.97)]


def test_engine_no_fallback_after_first_segment_or_explicit_cuda(tmp_path: Path) -> None:
    """TST-048 / TST-049: 初回送出後の CUDA 例外や device=cuda 明示指定ではフォールバックしない。"""
    audio = tmp_path / "c.wav"
    audio.write_bytes(b"RIFF")

    class _FailAfterFirst:
        def transcribe(self, path: str, *, beam_size: int, language: str | None) -> tuple[Any, Any]:
            def _gen() -> Any:
                yield SimpleNamespace(start=0.0, end=1.0, text="先頭")
                raise RuntimeError("CUDA out of memory")

            return _gen(), SimpleNamespace(language="ja", language_probability=0.9)

    first_calls: list[str] = []

    def _fail_after_first_factory(model_size: str, *, device: str, compute_type: str) -> Any:
        first_calls.append(device)
        return _FailAfterFirst()

    engine = FasterWhisperEngine(
        cuda_detector=lambda: True, model_factory=_fail_after_first_factory
    )
    progress = _RecordingProgress()
    with pytest.raises(TranscriptionError):
        engine.transcribe(
            audio,
            TranscriptionOptions(model_size="small", device="auto", compute_type="auto"),
            threading.Event(),
            progress,
        )
    assert first_calls == ["cuda"]
    assert len(progress.segments) == 1
    assert progress.segments[0].text == "先頭"

    calls: list[str] = []

    def _cuda_only_fail(model_size: str, *, device: str, compute_type: str) -> Any:
        calls.append(device)
        raise RuntimeError("CUDA error")

    engine2 = FasterWhisperEngine(cuda_detector=lambda: True, model_factory=_cuda_only_fail)
    with pytest.raises(TranscriptionError):
        engine2.transcribe(
            audio,
            TranscriptionOptions(model_size="small", device="cuda", compute_type="float16"),
            threading.Event(),
            _RecordingProgress(),
        )
    assert calls == ["cuda"]


def test_engine_no_fallback_on_file_not_found(tmp_path: Path) -> None:
    """TST-048: FileNotFoundError はフォールバックせず AudioDecodeError になる。"""
    calls: list[str] = []

    def _factory(model_size: str, *, device: str, compute_type: str) -> Any:
        calls.append(device)
        raise FileNotFoundError("cuda file missing")

    engine = FasterWhisperEngine(cuda_detector=lambda: True, model_factory=_factory)
    with pytest.raises(AudioDecodeError):
        engine.transcribe(
            tmp_path / "missing.wav",
            TranscriptionOptions(model_size="tiny", device="auto", compute_type="auto"),
            threading.Event(),
            _RecordingProgress(),
        )
    assert calls == ["cuda"]


def test_engine_cache_reuse_release_order_and_failure_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TST-050〜052: キャッシュ再利用・切替時破棄→gc→新ロード順・失敗後回復を確認する。"""
    audio = tmp_path / "d.wav"
    audio.write_bytes(b"RIFF")
    events: list[str] = []
    fail_once = {"flag": True}

    real_collect = gc.collect

    def spy_collect(*args: Any, **kwargs: Any) -> int:
        events.append("gc.collect")
        return real_collect(*args, **kwargs)

    monkeypatch.setattr(gc, "collect", spy_collect)

    class _DummyModel:
        def __init__(self, key: str) -> None:
            self.key = key

        def transcribe(self, path: str, *, beam_size: int, language: str | None) -> tuple[Any, Any]:
            return iter([SimpleNamespace(start=0.0, end=0.5, text=self.key)]), SimpleNamespace(
                language="ja", language_probability=1.0
            )

    def factory(model_size: str, *, device: str, compute_type: str) -> Any:
        events.append(f"load:{model_size}")
        if model_size == "base" and fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient error")
        return _DummyModel(model_size)

    engine = FasterWhisperEngine(cuda_detector=lambda: False, model_factory=factory)
    opts_tiny = TranscriptionOptions(model_size="tiny", device="cpu", compute_type="int8")
    opts_base = TranscriptionOptions(model_size="base", device="cpu", compute_type="int8")

    # 同一キー 2 回は 1 回だけロード
    engine.transcribe(audio, opts_tiny, threading.Event(), _RecordingProgress())
    engine.transcribe(audio, opts_tiny, threading.Event(), _RecordingProgress())
    assert events.count("load:tiny") == 1

    # キー切替 B 失敗時に旧破棄→gc.collect→新ロードの順で実行
    with pytest.raises(TranscriptionError):
        engine.transcribe(audio, opts_base, threading.Event(), _RecordingProgress())
    assert events.index("gc.collect") < events.index("load:base")
    assert engine._cached_model is None
    assert engine._cached_key is None

    # 次の B 試行が成功する
    res = engine.transcribe(audio, opts_base, threading.Event(), _RecordingProgress())
    assert res.segments[0].text == "base"


def test_ensure_pyav_compat_handles_pyav19_metadata_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PyAV 19+ の metadata_errors 非対応 TypeError のみを吸収し冪等に動作することを確認する。"""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_open(*args: Any, **kwargs: Any) -> str:
        calls.append((args, dict(kwargs)))
        if "metadata_errors" in kwargs:
            raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")
        if "bad_kwarg" in kwargs:
            raise TypeError("open() got an unexpected keyword argument 'bad_kwarg'")
        return f"opened:{args[0]}"

    fake_av = SimpleNamespace(open=fake_open)
    monkeypatch.setitem(sys.modules, "av", fake_av)

    ensure_pyav_compat()
    wrapped_once = fake_av.open
    ensure_pyav_compat()
    assert fake_av.open is wrapped_once

    result = fake_av.open("sample.mp3", mode="r", metadata_errors="ignore")
    assert result == "opened:sample.mp3"
    assert calls == [
        (("sample.mp3",), {"mode": "r", "metadata_errors": "ignore"}),
        (("sample.mp3",), {"mode": "r"}),
    ]

    with pytest.raises(TypeError, match="bad_kwarg"):
        fake_av.open("sample.mp3", bad_kwarg=1)
