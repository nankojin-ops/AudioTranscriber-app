"""アプリケーション設定・定数・環境変数ロード・ループバック検証モジュール。"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

ALLOWED_EXTENSIONS: Final[tuple[str, ...]] = (
    ".wav",
    ".mp3",
    ".m4a",
    ".flac",
    ".ogg",
    ".wma",
    ".aac",
    ".mp4",
    ".mov",
    ".webm",
)

AVAILABLE_MODELS: Final[tuple[dict[str, str], ...]] = (
    {"value": "tiny", "label": "tiny（最速・軽量）"},
    {"value": "base", "label": "base（高速）"},
    {"value": "small", "label": "small（標準・推奨）"},
    {"value": "medium", "label": "medium（高精度）"},
    {"value": "large-v3", "label": "large-v3（最高精度・重量）"},
    {"value": "large-v3-turbo", "label": "large-v3-turbo（高精度・高速）"},
)

AVAILABLE_DEVICES: Final[tuple[dict[str, str], ...]] = (
    {"value": "auto", "label": "自動判定（GPU優先・CPUフォールバック）"},
    {"value": "cpu", "label": "CPU"},
    {"value": "cuda", "label": "CUDA（NVIDIA GPU）"},
)

AVAILABLE_COMPUTE_TYPES: Final[tuple[dict[str, str], ...]] = (
    {"value": "auto", "label": "自動選択"},
    {"value": "int8", "label": "int8（軽量・CPU推奨）"},
    {"value": "float16", "label": "float16（GPU推奨）"},
    {"value": "float32", "label": "float32（互換・高精度）"},
)

AVAILABLE_LANGUAGES: Final[tuple[dict[str, str], ...]] = (
    {"value": "auto", "label": "自動検出"},
    {"value": "ja", "label": "日本語 (ja)"},
    {"value": "en", "label": "英語 (en)"},
    {"value": "zh", "label": "中国語 (zh)"},
    {"value": "ko", "label": "韓国語 (ko)"},
    {"value": "fr", "label": "フランス語 (fr)"},
    {"value": "de", "label": "ドイツ語 (de)"},
    {"value": "es", "label": "スペイン語 (es)"},
    {"value": "it", "label": "イタリア語 (it)"},
    {"value": "pt", "label": "ポルトガル語 (pt)"},
    {"value": "ru", "label": "ロシア語 (ru)"},
    {"value": "vi", "label": "ベトナム語 (vi)"},
    {"value": "th", "label": "タイ語 (th)"},
)

ALLOWED_MODEL_VALUES: Final[frozenset[str]] = frozenset(item["value"] for item in AVAILABLE_MODELS)
ALLOWED_DEVICE_VALUES: Final[frozenset[str]] = frozenset(
    item["value"] for item in AVAILABLE_DEVICES
)
ALLOWED_COMPUTE_TYPE_VALUES: Final[frozenset[str]] = frozenset(
    item["value"] for item in AVAILABLE_COMPUTE_TYPES
)
ALLOWED_LANGUAGE_VALUES: Final[frozenset[str]] = frozenset(
    item["value"] for item in AVAILABLE_LANGUAGES
)

ALLOWED_LOOPBACK_HOSTS: Final[tuple[str, ...]] = ("127.0.0.1", "localhost", "::1")

MIN_BEAM_SIZE: Final[int] = 1
MAX_BEAM_SIZE: Final[int] = 10
DEFAULT_BEAM_SIZE: Final[int] = 5

PORT_FALLBACK_START: Final[int] = 8001
PORT_FALLBACK_END: Final[int] = 8010

DEFAULT_MAX_UPLOAD_BYTES: Final[int] = 524_288_000  # 500 MiB
DEFAULT_MULTIPART_OVERHEAD_BYTES: Final[int] = 1_048_576  # 1 MiB
DEFAULT_MAX_PART_SIZE_BYTES: Final[int] = 4_096  # 4 KiB
DEFAULT_MAX_MULTIPART_HEADER_BYTES: Final[int] = 8_192  # 8 KiB
DEFAULT_MAX_MULTIPART_FIELDS: Final[int] = 10
DEFAULT_MAX_MULTIPART_FILES: Final[int] = 1
DEFAULT_UPLOAD_CHUNK_BYTES: Final[int] = 1_048_576  # 1 MiB
DEFAULT_UPLOAD_IDLE_TIMEOUT_SECONDS: Final[float] = 30.0
DEFAULT_UPLOAD_TOTAL_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_MAX_RETAINED_JOBS: Final[int] = 20
DEFAULT_JOB_TTL_SECONDS: Final[float] = 3600.0
DEFAULT_MAX_JOB_TEXT_CHARS: Final[int] = 5_000_000
DEFAULT_SHUTDOWN_WAIT_SECONDS: Final[float] = 5.0

LLAMA_CPP_RELEASE_TAG: Final[str] = "b13678"


@dataclass(frozen=True, slots=True)
class LlmModelSpec:
    """ローカル LLM（GGUF）モデルのメタ情報。"""

    model_id: str
    label: str
    repo_id: str
    files: tuple[str, ...]
    primary_file: str
    disable_thinking: bool = False


LLM_MODEL_SPECS: Final[dict[str, LlmModelSpec]] = {
    "qwen2.5-1.5b": LlmModelSpec(
        model_id="qwen2.5-1.5b",
        label="Qwen2.5 1.5B（軽量・メモリ 8GB 推奨・約 1.1 GB）",
        repo_id="Qwen/Qwen2.5-1.5B-Instruct-GGUF",
        files=("qwen2.5-1.5b-instruct-q4_k_m.gguf",),
        primary_file="qwen2.5-1.5b-instruct-q4_k_m.gguf",
        disable_thinking=False,
    ),
    "qwen2.5-3b": LlmModelSpec(
        model_id="qwen2.5-3b",
        label="Qwen2.5 3B（標準・バランス・メモリ 8GB〜16GB 向け・約 2.1 GB）",
        repo_id="Qwen/Qwen2.5-3B-Instruct-GGUF",
        files=("qwen2.5-3b-instruct-q4_k_m.gguf",),
        primary_file="qwen2.5-3b-instruct-q4_k_m.gguf",
        disable_thinking=False,
    ),
    "qwen3-4b": LlmModelSpec(
        model_id="qwen3-4b",
        label="Qwen3 4B（高精度・メモリ 16GB 推奨・約 2.5 GB）",
        repo_id="Qwen/Qwen3-4B-GGUF",
        files=("Qwen3-4B-Q4_K_M.gguf",),
        primary_file="Qwen3-4B-Q4_K_M.gguf",
        disable_thinking=True,
    ),
    "qwen2.5-7b": LlmModelSpec(
        model_id="qwen2.5-7b",
        label="Qwen2.5 7B（最高精度・メモリ 16GB 以上向け・重め・約 4.7 GB）",
        repo_id="Qwen/Qwen2.5-7B-Instruct-GGUF",
        files=(
            "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
            "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
        ),
        primary_file="qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
        disable_thinking=False,
    ),
    "gemma-3-1b": LlmModelSpec(
        model_id="gemma-3-1b",
        label="Gemma 3 1B（超軽量・メモリ 8GB 推奨・約 0.8 GB）",
        repo_id="ggml-org/gemma-3-1b-it-GGUF",
        files=("gemma-3-1b-it-Q4_K_M.gguf",),
        primary_file="gemma-3-1b-it-Q4_K_M.gguf",
        disable_thinking=False,
    ),
    "gemma-3-4b": LlmModelSpec(
        model_id="gemma-3-4b",
        label="Gemma 3 4B（標準・メモリ 8GB〜16GB 向け・約 2.5 GB）",
        repo_id="ggml-org/gemma-3-4b-it-GGUF",
        files=("gemma-3-4b-it-Q4_K_M.gguf",),
        primary_file="gemma-3-4b-it-Q4_K_M.gguf",
        disable_thinking=False,
    ),
    "gemma-4-e2b": LlmModelSpec(
        model_id="gemma-4-e2b",
        label="Gemma 4 E2B（最新・高性能・メモリ 8GB〜16GB 向け・約 3.1 GB）",
        repo_id="unsloth/gemma-4-E2B-it-GGUF",
        files=("gemma-4-E2B-it-Q4_K_M.gguf",),
        primary_file="gemma-4-E2B-it-Q4_K_M.gguf",
        disable_thinking=True,
    ),
    "gemma-4-e4b": LlmModelSpec(
        model_id="gemma-4-e4b",
        label="Gemma 4 E4B（最新・最高精度・メモリ 16GB 以上向け・約 5.0 GB）",
        repo_id="unsloth/gemma-4-E4B-it-GGUF",
        files=("gemma-4-E4B-it-Q4_K_M.gguf",),
        primary_file="gemma-4-E4B-it-Q4_K_M.gguf",
        disable_thinking=True,
    ),
}

AVAILABLE_LLM_MODELS: Final[tuple[dict[str, str], ...]] = tuple(
    {"value": spec.model_id, "label": spec.label} for spec in LLM_MODEL_SPECS.values()
)

AVAILABLE_PROOFREAD_MODES: Final[tuple[dict[str, str], ...]] = (
    {
        "value": "readable",
        "label": "読みやすく整形（誤字修正・句読点・フィラー除去・段落分け）",
    },
    {
        "value": "light",
        "label": "軽い校正（発言をなるべく残して誤字・句読点のみ修正）",
    },
    {
        "value": "summary",
        "label": "要点整理（箇条書きで要点をまとめる）",
    },
)

ALLOWED_LLM_MODEL_VALUES: Final[frozenset[str]] = frozenset(LLM_MODEL_SPECS.keys())
ALLOWED_PROOFREAD_MODE_VALUES: Final[frozenset[str]] = frozenset(
    item["value"] for item in AVAILABLE_PROOFREAD_MODES
)

DEFAULT_LLM_MODEL: Final[str] = "qwen2.5-1.5b"
DEFAULT_PROOFREAD_MODE: Final[str] = "readable"
DEFAULT_PROOFREAD_CHUNK_CHARS: Final[int] = 1200
DEFAULT_LLM_CTX_SIZE: Final[int] = 4096
DEFAULT_LLM_MAX_TOKENS: Final[int] = 2048
DEFAULT_LLM_TIMEOUT_SECONDS: Final[float] = 300.0


def normalize_host_for_loopback(host: str) -> str:
    """比較用にホスト文字列を小文字化・IPv6 角括弧除去して正規化する。"""
    stripped = host.strip().lower()
    if stripped.startswith("[") and stripped.endswith("]"):
        return stripped[1:-1]
    return stripped


def is_loopback_host(host: str) -> bool:
    """指定ホストがローカルループバックアドレス（127.0.0.1 / localhost / ::1）かを判定する。"""
    normalized = normalize_host_for_loopback(host)
    if not normalized:
        return False
    if normalized == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return addr.is_loopback and normalized in ("127.0.0.1", "::1")


def _parse_int_env(name: str, default: int, *, min_value: int, max_value: int | None = None) -> int:
    """環境変数から範囲制約付き整数を読み込む。"""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"環境変数 {name} は整数で指定してください。") from exc
    if value < min_value or (max_value is not None and value > max_value):
        raise ValueError(f"環境変数 {name} の値が許容範囲外です。")
    return value


def _parse_float_env(name: str, default: float, *, min_value: float) -> float:
    """環境変数から下限付き浮動小数点数を読み込む。"""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"環境変数 {name} は数値で指定してください。") from exc
    if value < min_value:
        raise ValueError(f"環境変数 {name} の値が許容範囲外です。")
    return value


@dataclass(frozen=True, slots=True)
class AppConfig:
    """アプリケーション設定（不変データクラス）。"""

    host: str = "127.0.0.1"
    port: int = 8000
    allowed_hosts: tuple[str, ...] = ALLOWED_LOOPBACK_HOSTS
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    multipart_overhead_bytes: int = DEFAULT_MULTIPART_OVERHEAD_BYTES
    max_part_size_bytes: int = DEFAULT_MAX_PART_SIZE_BYTES
    max_multipart_header_bytes: int = DEFAULT_MAX_MULTIPART_HEADER_BYTES
    max_multipart_fields: int = DEFAULT_MAX_MULTIPART_FIELDS
    max_multipart_files: int = DEFAULT_MAX_MULTIPART_FILES
    upload_chunk_bytes: int = DEFAULT_UPLOAD_CHUNK_BYTES
    upload_idle_timeout_seconds: float = DEFAULT_UPLOAD_IDLE_TIMEOUT_SECONDS
    upload_total_timeout_seconds: float = DEFAULT_UPLOAD_TOTAL_TIMEOUT_SECONDS
    max_retained_jobs: int = DEFAULT_MAX_RETAINED_JOBS
    job_ttl_seconds: float = DEFAULT_JOB_TTL_SECONDS
    max_job_text_chars: int = DEFAULT_MAX_JOB_TEXT_CHARS
    default_model: str = "small"
    default_device: str = "auto"
    default_compute_type: str = "auto"
    default_beam_size: int = DEFAULT_BEAM_SIZE
    shutdown_wait_seconds: float = DEFAULT_SHUTDOWN_WAIT_SECONDS
    no_browser: bool = False
    allowed_extensions: tuple[str, ...] = ALLOWED_EXTENSIONS
    app_root: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    default_llm_model: str = DEFAULT_LLM_MODEL
    default_proofread_mode: str = DEFAULT_PROOFREAD_MODE
    proofread_chunk_chars: int = DEFAULT_PROOFREAD_CHUNK_CHARS
    llm_ctx_size: int = DEFAULT_LLM_CTX_SIZE
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS


def load_config() -> AppConfig:
    """環境変数から設定を読み込み、ループバック限定および既定値の妥当性を検証する。"""
    host = os.getenv("AUDIOTRANSCRIBER_HOST", "127.0.0.1").strip()
    if not is_loopback_host(host):
        raise ValueError(
            "AUDIOTRANSCRIBER_HOST はローカルループバック"
            "（127.0.0.1 / localhost / ::1）のみ指定できます。"
        )
    normalized_host = normalize_host_for_loopback(host)

    port = _parse_int_env("AUDIOTRANSCRIBER_PORT", 8000, min_value=1, max_value=65535)
    max_upload_bytes = _parse_int_env(
        "AUDIOTRANSCRIBER_MAX_UPLOAD_BYTES",
        DEFAULT_MAX_UPLOAD_BYTES,
        min_value=1,
    )
    max_retained_jobs = _parse_int_env(
        "AUDIOTRANSCRIBER_MAX_RETAINED_JOBS",
        DEFAULT_MAX_RETAINED_JOBS,
        min_value=1,
    )
    job_ttl_seconds = _parse_float_env(
        "AUDIOTRANSCRIBER_JOB_TTL_SECONDS",
        DEFAULT_JOB_TTL_SECONDS,
        min_value=1.0,
    )

    default_model = os.getenv("AUDIOTRANSCRIBER_DEFAULT_MODEL", "small")
    if default_model not in ALLOWED_MODEL_VALUES:
        raise ValueError("AUDIOTRANSCRIBER_DEFAULT_MODEL の値が不正です。")

    default_device = os.getenv("AUDIOTRANSCRIBER_DEFAULT_DEVICE", "auto")
    if default_device not in ALLOWED_DEVICE_VALUES:
        raise ValueError("AUDIOTRANSCRIBER_DEFAULT_DEVICE の値が不正です。")

    default_compute_type = os.getenv("AUDIOTRANSCRIBER_DEFAULT_COMPUTE_TYPE", "auto")
    if default_compute_type not in ALLOWED_COMPUTE_TYPE_VALUES:
        raise ValueError("AUDIOTRANSCRIBER_DEFAULT_COMPUTE_TYPE の値が不正です。")

    default_beam_size = _parse_int_env(
        "AUDIOTRANSCRIBER_DEFAULT_BEAM_SIZE",
        DEFAULT_BEAM_SIZE,
        min_value=MIN_BEAM_SIZE,
        max_value=MAX_BEAM_SIZE,
    )

    default_llm_model = os.getenv("AUDIOTRANSCRIBER_DEFAULT_LLM_MODEL", DEFAULT_LLM_MODEL)
    if default_llm_model not in ALLOWED_LLM_MODEL_VALUES:
        raise ValueError("AUDIOTRANSCRIBER_DEFAULT_LLM_MODEL の値が不正です。")

    default_proofread_mode = os.getenv(
        "AUDIOTRANSCRIBER_DEFAULT_PROOFREAD_MODE", DEFAULT_PROOFREAD_MODE
    )
    if default_proofread_mode not in ALLOWED_PROOFREAD_MODE_VALUES:
        raise ValueError("AUDIOTRANSCRIBER_DEFAULT_PROOFREAD_MODE の値が不正です。")

    no_browser_raw = os.getenv("AUDIOTRANSCRIBER_NO_BROWSER", "").strip().lower()
    no_browser = no_browser_raw in ("1", "true", "yes")

    return AppConfig(
        host=normalized_host,
        port=port,
        max_upload_bytes=max_upload_bytes,
        max_retained_jobs=max_retained_jobs,
        job_ttl_seconds=job_ttl_seconds,
        default_model=default_model,
        default_device=default_device,
        default_compute_type=default_compute_type,
        default_beam_size=default_beam_size,
        no_browser=no_browser,
        default_llm_model=default_llm_model,
        default_proofread_mode=default_proofread_mode,
    )
