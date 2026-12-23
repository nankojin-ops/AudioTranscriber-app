"""app/formatter.py の単体テスト（TST-062〜TST-066 など）。"""

from __future__ import annotations

import math

import pytest

from app.formatter import (
    format_srt,
    format_timestamp_srt,
    format_transcript,
    format_txt,
    normalize_segment_text,
)
from app.models import Segment


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.0, "00:00:00,000"),
        (1.9999, "00:00:02,000"),
        (59.9999, "00:01:00,000"),
        (3599.9999, "01:00:00,000"),
        (36000.0, "10:00:00,000"),
        (math.nan, "00:00:00,000"),
        (math.inf, "00:00:00,000"),
        (-math.inf, "00:00:00,000"),
        (-1.5, "00:00:00,000"),
    ],
)
def test_format_timestamp_srt_boundaries(seconds: float, expected: str) -> None:
    """TST-062 / TST-063: 丸め繰り上がり境界と非有限値・負値の安全クランプを確認する。"""
    assert format_timestamp_srt(seconds) == expected


def test_normalize_segment_text() -> None:
    """TST-065: CRLF/CR 統一と連続空行の縮約を確認する。"""
    assert normalize_segment_text("  a\r\nb\rc\n\n\n\nd  ") == "a\nb\nc\nd"
    assert normalize_segment_text("a\n   \n\t\nb") == "a\nb"
    assert normalize_segment_text("   \r\n  ") == ""


def test_format_srt_clamps_end_and_renumbers() -> None:
    """TST-064 / TST-066: end < start クランプ・空セグメント除外・SRT 連番再採番を確認する。"""
    segments = [
        Segment(start=5.0, end=3.2, text="最初"),
        Segment(start=6.0, end=7.0, text="   \r\n\t  "),
        Segment(start=7.0, end=9.5, text="次\r\n\r\n行"),
    ]
    srt = format_srt(segments)
    expected = (
        "1\n00:00:05,000 --> 00:00:05,000\n最初\n\n2\n00:00:07,000 --> 00:00:09,500\n次\n行\n"
    )
    assert srt == expected


def test_format_txt_with_and_without_timestamps() -> None:
    """TXT のタイムスタンプ有無形式を確認する。"""
    segments = [
        Segment(start=0.0, end=1.25, text="テスト1"),
        Segment(start=2.0, end=3.5, text="テスト2"),
    ]
    with_ts = format_txt(segments, include_timestamps=True)
    assert with_ts == (
        "[00:00:00,000 --> 00:00:01,250] テスト1\n[00:00:02,000 --> 00:00:03,500] テスト2\n"
    )
    without_ts = format_txt(segments, include_timestamps=False)
    assert without_ts == "テスト1\nテスト2\n"


def test_format_empty_segments() -> None:
    """有効セグメントが 0 件のときは空文字列を返す。"""
    only_whitespace = [Segment(start=0.0, end=1.0, text="   \n  ")]
    assert format_txt([], include_timestamps=True) == ""
    assert format_txt(only_whitespace, include_timestamps=False) == ""
    assert format_srt([]) == ""
    assert format_srt(only_whitespace) == ""


def test_format_transcript_rejects_unknown_format() -> None:
    """未知フォーマットは ValueError となる。"""
    with pytest.raises(ValueError):
        format_transcript([], "vtt")
