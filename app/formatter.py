"""文字起こし結果の TXT / SRT 整形モジュール。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

from app.models import Segment

_BLANK_LINES_RE = re.compile(r"\n(?:\s*\n)+")


def _safe_seconds(seconds: float) -> float:
    """非有限値（NaN / inf / -inf）や負値を 0.0 へ正規化する。"""
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return 0.0
    value = float(seconds)
    if not math.isfinite(value) or value < 0.0:
        return 0.0
    return value


def format_timestamp_srt(seconds: float) -> str:
    """秒数を SRT 形式（HH:MM:SS,mmm）へ丸め安全に変換する。"""
    safe = _safe_seconds(seconds)
    total_ms = round(safe * 1000)
    total_seconds, ms = divmod(total_ms, 1000)
    total_minutes, sec = divmod(total_seconds, 60)
    hours, minute = divmod(total_minutes, 60)
    return f"{hours:02d}:{minute:02d}:{sec:02d},{ms:03d}"


def normalize_segment_text(text: str) -> str:
    """改行コードを LF に統一し、前後空白と連続空行を縮約する。"""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = unified.strip()
    if not stripped:
        return ""
    return _BLANK_LINES_RE.sub("\n", stripped)


def _iter_clean_segments(segments: Sequence[Segment]) -> list[tuple[float, float, str]]:
    """空セグメントを除外し、end < start をクランプしたセグメント列を返す。"""
    cleaned: list[tuple[float, float, str]] = []
    for segment in segments:
        text = normalize_segment_text(segment.text)
        if not text:
            continue
        start = _safe_seconds(segment.start)
        end = _safe_seconds(segment.end)
        if end < start:
            end = start
        cleaned.append((start, end, text))
    return cleaned


def format_txt(segments: Sequence[Segment], include_timestamps: bool = True) -> str:
    """セグメント列をプレーンテキスト（.txt）へ整形する。"""
    cleaned = _iter_clean_segments(segments)
    if not cleaned:
        return ""
    lines: list[str] = []
    for start, end, text in cleaned:
        if include_timestamps:
            start_ts = format_timestamp_srt(start)
            end_ts = format_timestamp_srt(end)
            lines.append(f"[{start_ts} --> {end_ts}] {text}")
        else:
            lines.append(text)
    return "\n".join(lines) + "\n"


def format_srt(segments: Sequence[Segment]) -> str:
    """セグメント列を SRT 字幕形式（.srt）へ整形する。"""
    cleaned = _iter_clean_segments(segments)
    if not cleaned:
        return ""
    blocks: list[str] = []
    for index, (start, end, text) in enumerate(cleaned, start=1):
        start_ts = format_timestamp_srt(start)
        end_ts = format_timestamp_srt(end)
        blocks.append(f"{index}\n{start_ts} --> {end_ts}\n{text}")
    return "\n\n".join(blocks) + "\n"


def format_transcript(
    segments: Sequence[Segment],
    fmt: str,
    include_timestamps: bool = True,
) -> str:
    """指定フォーマット（txt / srt）に応じて文字起こし結果を整形する。"""
    if fmt == "srt":
        return format_srt(segments)
    if fmt == "txt":
        return format_txt(segments, include_timestamps=include_timestamps)
    raise ValueError(f"未対応の出力形式です: {fmt}")
