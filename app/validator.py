"""入力検証・ストリーミングマルチパート受信・ファイル名サニタイズ・HTTP セキュリティヘッダ検証。"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from fastapi import Request
from python_multipart.exceptions import MultipartParseError, ParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.requests import ClientDisconnect

from app.config import (
    ALLOWED_COMPUTE_TYPE_VALUES,
    ALLOWED_DEVICE_VALUES,
    ALLOWED_LANGUAGE_VALUES,
    ALLOWED_MODEL_VALUES,
    MAX_BEAM_SIZE,
    MIN_BEAM_SIZE,
    AppConfig,
    normalize_host_for_loopback,
)
from app.models import (
    PayloadTooLargeError,
    RequestTimeoutError,
    SecurityError,
    TranscriptionOptions,
    ValidationError,
)

_JOB_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_BEAM_SIZE_RE = re.compile(r"[0-9]+")
_CONTENT_LENGTH_RE = re.compile(r"[0-9]+")
_HOST_IPV6_RE = re.compile(r"\[([0-9a-fA-F:]+)\](?::([0-9]+))?")
_HOST_PLAIN_RE = re.compile(r"([A-Za-z0-9.-]+)(?::([0-9]+))?")
_ASCII_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_INVALID_STEM_CHARS_RE = re.compile(r'[<>:"/\\|?*]')
_PATH_SPLIT_RE = re.compile(r"[/\\]")
_KNOWN_FORM_FIELDS = frozenset({"model_size", "device", "compute_type", "language", "beam_size"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_SEC_FETCH_SITES = frozenset({"same-origin", "none"})
_MAX_DISPLAY_FILENAME_LENGTH = 100
_MAX_BOUNDARY_LENGTH = 200


@dataclass(frozen=True, slots=True)
class SanitizedFilename:
    """検証・サニタイズ済みファイル名。"""

    display_name: str
    extension: str


@dataclass(frozen=True, slots=True)
class ParsedUpload:
    """ストリーミングマルチパート受信・検証結果。"""

    sanitized_filename: SanitizedFilename
    temp_path: Path
    size_bytes: int
    options: TranscriptionOptions


def validate_job_id(job_id: str) -> str:
    """ジョブ ID が厳密な UUIDv4（小文字）形式であることを検証する。"""
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValidationError("ジョブ ID の形式が不正です。", code="INVALID_JOB_ID")
    return job_id


def validate_and_sanitize_filename(
    raw_name: str,
    allowed_extensions: tuple[str, ...],
) -> SanitizedFilename:
    """アップロードファイル名を検証し、安全な表示名と小文字拡張子へサニタイズする。"""
    if not isinstance(raw_name, str) or not raw_name:
        raise ValidationError("ファイル名が空です。", code="INVALID_FILENAME")
    if "\x00" in raw_name:
        raise ValidationError("ファイル名に不正な文字が含まれています。", code="INVALID_FILENAME")

    leaf = _PATH_SPLIT_RE.split(raw_name)[-1]
    leaf = _CONTROL_CHARS_RE.sub("", leaf).strip()
    if not leaf:
        raise ValidationError("ファイル名が不正です。", code="INVALID_FILENAME")

    # ".mp3" のようにステムが空のドット始まりファイル名は拡張子なし扱いとして拒否
    if leaf.startswith(".") and "." not in leaf[1:]:
        raise ValidationError(
            "非対応のファイル形式です。拡張子付きの対応音声ファイルを選択してください。",
            code="UNSUPPORTED_EXTENSION",
        )

    dot_index = leaf.rfind(".")
    if dot_index <= 0 or dot_index == len(leaf) - 1:
        raise ValidationError(
            "非対応のファイル形式です。拡張子付きの対応音声ファイルを選択してください。",
            code="UNSUPPORTED_EXTENSION",
        )

    raw_stem = leaf[:dot_index]
    ext = leaf[dot_index:].lower()
    allowed_set = {e.lower() for e in allowed_extensions}
    if ext not in allowed_set:
        raise ValidationError(
            "非対応のファイル拡張子です。対応形式の音声ファイルを選択してください。",
            code="UNSUPPORTED_EXTENSION",
        )

    safe_stem = _WINDOWS_INVALID_STEM_CHARS_RE.sub("_", raw_stem)
    safe_stem = safe_stem.strip(" .")
    if not safe_stem:
        safe_stem = "transcript"

    # 複合拡張子（例: COM1.backup.mp3）の先頭部分も含め Windows 予約名を確認
    head_token = safe_stem.split(".", 1)[0].strip().upper()
    if head_token in _WINDOWS_RESERVED_NAMES:
        safe_stem = f"_{safe_stem}"

    max_stem_len = max(1, _MAX_DISPLAY_FILENAME_LENGTH - len(ext))
    if len(safe_stem) > max_stem_len:
        safe_stem = safe_stem[:max_stem_len].rstrip(" .") or "transcript"

    return SanitizedFilename(display_name=f"{safe_stem}{ext}", extension=ext)


def validate_options(
    *,
    model_size: str | None,
    device: str | None,
    compute_type: str | None,
    language: str | None,
    beam_size_raw: str | None,
    config: AppConfig,
) -> TranscriptionOptions:
    """文字起こしオプションの厳密検証と正規化を行う。"""
    resolved_model = config.default_model if model_size is None else model_size
    if resolved_model not in ALLOWED_MODEL_VALUES:
        raise ValidationError(
            "指定されたモデルサイズは利用できません。",
            code="VALIDATION_ERROR",
            detail={"field": "model_size"},
        )

    resolved_device = config.default_device if device is None else device
    if resolved_device not in ALLOWED_DEVICE_VALUES:
        raise ValidationError(
            "指定されたデバイスは利用できません。",
            code="VALIDATION_ERROR",
            detail={"field": "device"},
        )

    resolved_compute = config.default_compute_type if compute_type is None else compute_type
    if resolved_compute not in ALLOWED_COMPUTE_TYPE_VALUES:
        raise ValidationError(
            "指定された計算精度は利用できません。",
            code="VALIDATION_ERROR",
            detail={"field": "compute_type"},
        )

    if resolved_device == "cpu" and resolved_compute == "float16":
        raise ValidationError(
            "CPU を選択している場合は計算精度 float16 を使用できません。"
            "int8 または auto を選択してください。",
            code="VALIDATION_ERROR",
            detail={"field": "compute_type"},
        )

    resolved_language_raw = "auto" if language is None else language
    if resolved_language_raw == "":
        normalized_language: str | None = None
    elif resolved_language_raw == "auto":
        normalized_language = None
    elif resolved_language_raw in ALLOWED_LANGUAGE_VALUES:
        normalized_language = resolved_language_raw
    else:
        raise ValidationError(
            "指定された言語は利用できません。",
            code="VALIDATION_ERROR",
            detail={"field": "language"},
        )

    if beam_size_raw is None:
        resolved_beam = config.default_beam_size
    else:
        if not _BEAM_SIZE_RE.fullmatch(beam_size_raw):
            raise ValidationError(
                f"beam_size は {MIN_BEAM_SIZE}〜{MAX_BEAM_SIZE} の半角整数で指定してください。",
                code="VALIDATION_ERROR",
                detail={"field": "beam_size"},
            )
        resolved_beam = int(beam_size_raw)
        if not (MIN_BEAM_SIZE <= resolved_beam <= MAX_BEAM_SIZE):
            raise ValidationError(
                f"beam_size は {MIN_BEAM_SIZE}〜{MAX_BEAM_SIZE} の範囲で指定してください。",
                code="VALIDATION_ERROR",
                detail={"field": "beam_size"},
            )

    return TranscriptionOptions(
        model_size=resolved_model,
        device=resolved_device,
        compute_type=resolved_compute,
        language=normalized_language,
        beam_size=resolved_beam,
    )


def build_content_disposition(filename: str) -> str:
    """RFC 5987 / 6266 準拠の安全な Content-Disposition ヘッダ値を生成する。"""
    cleaned = _CONTROL_CHARS_RE.sub("", filename).strip()
    leaf = _PATH_SPLIT_RE.split(cleaned)[-1]
    dot_idx = leaf.rfind(".")
    if dot_idx > 0 and dot_idx < len(leaf) - 1:
        stem = leaf[:dot_idx]
        ext = leaf[dot_idx:].lower()
        ext_safe = _ASCII_SAFE_RE.sub("", ext)
        if not ext_safe.startswith("."):
            ext_safe = f".{ext_safe}" if ext_safe else ""
    else:
        stem = leaf
        ext_safe = ""

    ascii_stem = _ASCII_SAFE_RE.sub("_", stem)
    ascii_stem = _MULTI_UNDERSCORE_RE.sub("_", ascii_stem).strip("._")
    if not ascii_stem or set(ascii_stem) <= {".", "_"}:
        ascii_stem = "transcript"

    ascii_filename = f"{ascii_stem}{ext_safe}"
    utf8_name = f"{stem or 'transcript'}{ext_safe}"
    encoded_utf8 = quote(utf8_name, safe="")
    return f"attachment; filename=\"{ascii_filename}\"; filename*=UTF-8''{encoded_utf8}"


def _default_port_for_scheme(scheme: str) -> int:
    return 443 if scheme.lower() == "https" else 80


def _parse_host_value(raw_host: str, *, scheme: str) -> tuple[str, int] | None:
    """Host ヘッダまたは netloc 文字列を (正規化ホスト, 実効ポート) に解析する。"""
    if not raw_host or any(ch.isspace() for ch in raw_host) or "@" in raw_host or "/" in raw_host:
        return None
    if raw_host.startswith("["):
        match = _HOST_IPV6_RE.fullmatch(raw_host)
        if not match:
            return None
        host = match.group(1).lower()
        port_str = match.group(2)
    else:
        match = _HOST_PLAIN_RE.fullmatch(raw_host)
        if not match:
            return None
        host = match.group(1).lower()
        port_str = match.group(2)

    if port_str is None:
        return host, _default_port_for_scheme(scheme)
    if len(port_str) > 5:
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return host, port


def get_header_values(headers: list[tuple[bytes, bytes]], name: str) -> list[str]:
    """生 ASGI scope["headers"] から指定ヘッダの全値を Latin-1 デコードして返す。"""
    target = name.lower().encode("latin-1")
    values: list[str] = []
    for raw_key, raw_value in headers:
        if raw_key.lower() == target:
            values.append(raw_value.decode("latin-1"))
    return values


def validate_content_length_header(
    headers: list[tuple[bytes, bytes]],
    config: AppConfig,
) -> int | None:
    """Content-Length ヘッダの重複・不正・上限超過を事前検証する。"""
    values = get_header_values(headers, "content-length")
    if not values:
        return None
    if len(values) > 1:
        raise ValidationError("Content-Length ヘッダが重複しています。", code="VALIDATION_ERROR")
    raw = values[0].strip()
    if not _CONTENT_LENGTH_RE.fullmatch(raw):
        raise ValidationError("Content-Length ヘッダが不正です。", code="VALIDATION_ERROR")
    stripped = raw.lstrip("0") or "0"
    if len(stripped) > 20:
        raise ValidationError("Content-Length ヘッダが不正です。", code="VALIDATION_ERROR")
    try:
        length = int(stripped)
    except ValueError as exc:
        raise ValidationError("Content-Length ヘッダが不正です。", code="VALIDATION_ERROR") from exc
    max_total = config.max_upload_bytes + config.multipart_overhead_bytes
    if length > max_total:
        raise PayloadTooLargeError(
            f"アップロードサイズが上限"
            f"（{config.max_upload_bytes // (1024 * 1024)} MB）を超えています。"
        )
    return length


def validate_host_header(
    headers: list[tuple[bytes, bytes]],
    *,
    scheme: str,
    allowed_hosts: tuple[str, ...],
) -> tuple[str, int]:
    """Host ヘッダの重複・形式・許可ホスト（DNS Rebinding 対策）を検証する。"""
    values = get_header_values(headers, "host")
    if len(values) != 1:
        raise SecurityError("許可されていないリクエストです。", code="INVALID_HOST")
    parsed = _parse_host_value(values[0].strip(), scheme=scheme)
    if parsed is None:
        raise SecurityError("許可されていないリクエストです。", code="INVALID_HOST")
    host, port = parsed
    allowed_normalized = {normalize_host_for_loopback(item) for item in allowed_hosts}
    if host not in allowed_normalized:
        raise SecurityError("許可されていないリクエストです。", code="INVALID_HOST")
    return host, port


def validate_origin_headers(
    headers: list[tuple[bytes, bytes]],
    *,
    method: str,
    scheme: str,
    host_port: tuple[str, int],
) -> None:
    """重複ヘッダ・Sec-Fetch-Site・Origin・Referer を厳密検証する（CSRF 対策）。"""
    origin_values = get_header_values(headers, "origin")
    referer_values = get_header_values(headers, "referer")
    sfs_values = get_header_values(headers, "sec-fetch-site")

    if len(origin_values) > 1:
        raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
    if len(referer_values) > 1:
        raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
    if len(sfs_values) > 1:
        raise SecurityError("許可されていないリクエストです。", code="CROSS_SITE_REQUEST_BLOCKED")

    if method.upper() in _STATE_CHANGING_METHODS and sfs_values:
        sfs = sfs_values[0].strip().lower()
        if sfs not in _ALLOWED_SEC_FETCH_SITES:
            raise SecurityError(
                "許可されていないリクエストです。", code="CROSS_SITE_REQUEST_BLOCKED"
            )

    if origin_values:
        raw_origin = origin_values[0].strip()
        if raw_origin.lower() == "null":
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        try:
            split = urlsplit(raw_origin)
        except ValueError as exc:
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN") from exc
        if (
            split.scheme.lower() not in ("http", "https")
            or split.username is not None
            or split.password is not None
            or split.path != ""
            or split.query != ""
            or split.fragment != ""
            or not split.netloc
        ):
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        if split.scheme.lower() != scheme.lower():
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        origin_host_port = _parse_host_value(split.netloc, scheme=split.scheme)
        if origin_host_port is None or origin_host_port != host_port:
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        return

    if referer_values:
        raw_referer = referer_values[0].strip()
        if raw_referer.lower() == "null":
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        try:
            split = urlsplit(raw_referer)
        except ValueError as exc:
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN") from exc
        if (
            split.scheme.lower() not in ("http", "https")
            or split.username is not None
            or split.password is not None
            or not split.netloc
        ):
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        if split.scheme.lower() != scheme.lower():
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")
        referer_host_port = _parse_host_value(split.netloc, scheme=split.scheme)
        if referer_host_port is None or referer_host_port != host_port:
            raise SecurityError("許可されていないリクエストです。", code="INVALID_ORIGIN")


def _extract_multipart_boundary(headers: list[tuple[bytes, bytes]]) -> bytes:
    """Content-Type ヘッダを検証し、multipart/form-data の boundary を抽出する。"""
    ct_values = get_header_values(headers, "content-type")
    if len(ct_values) != 1:
        raise ValidationError(
            "Content-Type は multipart/form-data で指定してください。",
            code="VALIDATION_ERROR",
        )
    content_type, params = parse_options_header(ct_values[0].encode("latin-1"))
    if content_type.lower() != b"multipart/form-data":
        raise ValidationError(
            "Content-Type は multipart/form-data で指定してください。",
            code="VALIDATION_ERROR",
        )
    boundary = params.get(b"boundary")
    if not boundary or not (1 <= len(boundary) <= _MAX_BOUNDARY_LENGTH):
        raise ValidationError(
            "multipart boundary が不正です。",
            code="VALIDATION_ERROR",
        )
    return boundary


def _extract_disposition_filename(params: dict[bytes, bytes]) -> str | None:
    """Content-Disposition パラメータから filename*（RFC 5987 優先）または filename を復号する。"""
    raw_ext = params.get(b"filename*")
    if raw_ext is not None:
        try:
            text_ext = raw_ext.decode("latin-1")
            charset, _lang, value = text_ext.split("'", 2)
            if charset.lower() != "utf-8":
                raise ValidationError("ファイル名の文字コードが不正です。", code="INVALID_FILENAME")
            return unquote(value, encoding="utf-8", errors="strict")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValidationError("ファイル名の形式が不正です。", code="INVALID_FILENAME") from exc

    raw_name = params.get(b"filename")
    if raw_name is None:
        return None
    try:
        return raw_name.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "ファイル名の文字コードが不正です。", code="INVALID_FILENAME"
        ) from exc


def _extract_disposition_name(params: dict[bytes, bytes]) -> str | None:
    """Content-Disposition パラメータから name を復号する。"""
    raw_name = params.get(b"name")
    if raw_name is None:
        return None
    try:
        return raw_name.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValidationError("フォーム項目名が不正です。", code="VALIDATION_ERROR") from exc


def _open_exclusive_temp_file(upload_dir: Path, extension: str) -> tuple[Path, Any]:
    """upload_dir 配下に排他作成（O_EXCL / 0o600 / バイナリモード）で一時ファイルを開く。"""
    resolved_dir = upload_dir.resolve()
    temp_path = (resolved_dir / f"{uuid4().hex}{extension}").resolve()
    if not temp_path.is_relative_to(resolved_dir):
        raise ValidationError("保存パスの検証に失敗しました。", code="INVALID_FILENAME")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(temp_path), flags, 0o600)
    try:
        stream = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return temp_path, stream


class _StreamingMultipartCollector:
    """python-multipart の MultipartParser コールバックで単一直接書き込みを行う収集器。"""

    def __init__(self, *, upload_dir: Path, config: AppConfig) -> None:
        self._upload_dir = upload_dir
        self._config = config
        self.ended = False

        self.fields: dict[str, str] = {}
        self.file_count = 0
        self.field_count = 0
        self.sanitized_filename: SanitizedFilename | None = None
        self.temp_path: Path | None = None
        self.file_bytes = 0

        self._file_handle: Any | None = None
        self._current_is_file = False
        self._current_field_name: str | None = None
        self._current_field_buf = bytearray()
        self._header_bytes = 0
        self._cur_header_name = bytearray()
        self._cur_header_value = bytearray()
        self._part_headers: dict[str, str] = {}

    def callbacks(self) -> dict[str, Any]:
        return {
            "on_part_begin": self._on_part_begin,
            "on_header_field": self._on_header_field,
            "on_header_value": self._on_header_value,
            "on_header_end": self._on_header_end,
            "on_headers_finished": self._on_headers_finished,
            "on_part_data": self._on_part_data,
            "on_part_end": self._on_part_end,
            "on_end": self._on_end,
        }

    def close_file_handle(self) -> None:
        if self._file_handle is not None:
            try:
                self._file_handle.close()
            except OSError:
                pass
            finally:
                self._file_handle = None

    def cleanup_temp_file(self) -> None:
        self.close_file_handle()
        if self.temp_path is not None:
            try:
                self.temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.temp_path = None

    def _on_part_begin(self) -> None:
        self._current_is_file = False
        self._current_field_name = None
        self._current_field_buf.clear()
        self._header_bytes = 0
        self._cur_header_name.clear()
        self._cur_header_value.clear()
        self._part_headers.clear()

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        chunk_len = end - start
        self._header_bytes += chunk_len
        if self._header_bytes > self._config.max_multipart_header_bytes:
            raise ValidationError(
                "パートヘッダのサイズが上限を超えています。", code="VALIDATION_ERROR"
            )
        self._cur_header_name.extend(data[start:end])

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        chunk_len = end - start
        self._header_bytes += chunk_len
        if self._header_bytes > self._config.max_multipart_header_bytes:
            raise ValidationError(
                "パートヘッダのサイズが上限を超えています。", code="VALIDATION_ERROR"
            )
        self._cur_header_value.extend(data[start:end])

    def _on_header_end(self) -> None:
        name = self._cur_header_name.decode("latin-1").strip().lower()
        value = self._cur_header_value.decode("latin-1").strip()
        if name in self._part_headers:
            raise ValidationError("パートヘッダが重複しています。", code="VALIDATION_ERROR")
        self._part_headers[name] = value
        self._cur_header_name.clear()
        self._cur_header_value.clear()

    def _on_headers_finished(self) -> None:
        raw_cd = self._part_headers.get("content-disposition")
        if not raw_cd:
            raise ValidationError(
                "Content-Disposition ヘッダが不足しています。", code="VALIDATION_ERROR"
            )
        disp_type, params = parse_options_header(raw_cd.encode("latin-1"))
        if disp_type.lower() != b"form-data":
            raise ValidationError("不正なフォームパートです。", code="VALIDATION_ERROR")

        field_name = _extract_disposition_name(params)
        if not field_name:
            raise ValidationError("フォーム項目名が不足しています。", code="VALIDATION_ERROR")
        raw_filename = _extract_disposition_filename(params)

        if field_name == "file":
            self.file_count += 1
            if self.file_count > self._config.max_multipart_files:
                raise ValidationError(
                    "アップロードできるファイルは一度に 1 件のみです。",
                    code="VALIDATION_ERROR",
                )
            if raw_filename is None:
                raise ValidationError(
                    "file 項目には音声ファイルを指定してください。",
                    code="VALIDATION_ERROR",
                )
            sanitized = validate_and_sanitize_filename(
                raw_filename,
                self._config.allowed_extensions,
            )
            self.sanitized_filename = sanitized
            self.temp_path, self._file_handle = _open_exclusive_temp_file(
                self._upload_dir,
                sanitized.extension,
            )
            self._current_is_file = True
            self._current_field_name = "file"
            return

        if field_name not in _KNOWN_FORM_FIELDS:
            raise ValidationError(
                "許可されていないフォーム項目が含まれています。",
                code="VALIDATION_ERROR",
            )
        if raw_filename is not None:
            raise ValidationError(
                "設定項目にファイルは指定できません。",
                code="VALIDATION_ERROR",
            )
        if field_name in self.fields:
            raise ValidationError(
                "フォーム項目が重複しています。",
                code="VALIDATION_ERROR",
            )
        self.field_count += 1
        if self.field_count > self._config.max_multipart_fields:
            raise ValidationError("フォーム項目数が上限を超えています。", code="VALIDATION_ERROR")
        self._current_is_file = False
        self._current_field_name = field_name

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if not chunk:
            return
        if self._current_is_file:
            next_size = self.file_bytes + len(chunk)
            if next_size > self._config.max_upload_bytes:
                raise PayloadTooLargeError(
                    "ファイルサイズが上限"
                    f"（{self._config.max_upload_bytes // (1024 * 1024)} MB）を超えています。"
                )
            if self._file_handle is None:
                raise ValidationError(
                    "アップロード処理の内部状態が不正です。", code="VALIDATION_ERROR"
                )
            self._file_handle.write(chunk)
            self.file_bytes = next_size
            return

        if len(self._current_field_buf) + len(chunk) > self._config.max_part_size_bytes:
            raise PayloadTooLargeError(
                "フォーム項目のサイズが上限を超えています。",
                code="FILE_TOO_LARGE",
            )
        self._current_field_buf.extend(chunk)

    def _on_part_end(self) -> None:
        if self._current_is_file:
            self.close_file_handle()
        elif self._current_field_name is not None:
            try:
                value = self._current_field_buf.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ValidationError(
                    "フォーム項目の文字コードが不正です。", code="VALIDATION_ERROR"
                ) from exc
            self.fields[self._current_field_name] = value
        self._current_field_name = None
        self._current_field_buf.clear()

    def _on_end(self) -> None:
        self.ended = True


async def stream_multipart_upload(
    request: Request,
    upload_dir: Path,
    config: AppConfig,
) -> ParsedUpload:
    """request.stream() を上限・タイムアウト付きで直接 multipart 解析して一時保存する。"""
    raw_headers: list[tuple[bytes, bytes]] = list(request.scope.get("headers", []))
    validate_content_length_header(raw_headers, config)
    boundary = _extract_multipart_boundary(raw_headers)

    max_stream_bytes = config.max_upload_bytes + config.multipart_overhead_bytes
    collector = _StreamingMultipartCollector(upload_dir=upload_dir, config=config)
    parser = MultipartParser(boundary, callbacks=collector.callbacks())

    total_received = 0
    started_at = time.monotonic()
    stream_iter = request.stream().__aiter__()
    success = False

    try:
        while True:
            elapsed = time.monotonic() - started_at
            remaining_total = config.upload_total_timeout_seconds - elapsed
            if remaining_total <= 0:
                raise RequestTimeoutError()
            chunk_timeout = min(config.upload_idle_timeout_seconds, remaining_total)

            try:
                chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=chunk_timeout)
            except StopAsyncIteration:
                break
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise RequestTimeoutError() from exc
            except ClientDisconnect as exc:
                raise ValidationError(
                    "アップロードが途中で切断されました。",
                    code="VALIDATION_ERROR",
                ) from exc

            if not chunk:
                continue

            total_received += len(chunk)
            if total_received > max_stream_bytes:
                raise PayloadTooLargeError(
                    "アップロードサイズが上限"
                    f"（{config.max_upload_bytes // (1024 * 1024)} MB）を超えています。"
                )

            try:
                parser.write(chunk)
            except (MultipartParseError, ParseError) as exc:
                raise ValidationError(
                    "アップロードデータの形式が不正です。",
                    code="VALIDATION_ERROR",
                ) from exc

        try:
            parser.finalize()
        except (MultipartParseError, ParseError) as exc:
            raise ValidationError(
                "アップロードデータが不完全または不正です。",
                code="VALIDATION_ERROR",
            ) from exc

        if not collector.ended:
            raise ValidationError(
                "アップロードデータが途中で切断されました。",
                code="VALIDATION_ERROR",
            )

        collector.close_file_handle()

        if (
            collector.file_count == 0
            or collector.temp_path is None
            or collector.sanitized_filename is None
        ):
            raise ValidationError(
                "音声ファイル（file）が指定されていません。",
                code="VALIDATION_ERROR",
            )
        if collector.file_bytes == 0:
            raise ValidationError(
                "空のファイル（0 バイト）は文字起こしできません。",
                code="EMPTY_FILE",
            )

        options = validate_options(
            model_size=collector.fields.get("model_size"),
            device=collector.fields.get("device"),
            compute_type=collector.fields.get("compute_type"),
            language=collector.fields.get("language"),
            beam_size_raw=collector.fields.get("beam_size"),
            config=config,
        )

        success = True
        return ParsedUpload(
            sanitized_filename=collector.sanitized_filename,
            temp_path=collector.temp_path,
            size_bytes=collector.file_bytes,
            options=options,
        )
    finally:
        if success:
            collector.close_file_handle()
        else:
            collector.cleanup_temp_file()
