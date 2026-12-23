"""app/validator.py の単体テスト（ファイル名・オプション・CDヘッダ・ストリーミング境界）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from starlette.requests import Request

from app.config import ALLOWED_EXTENSIONS, AppConfig
from app.models import ValidationError
from app.validator import (
    build_content_disposition,
    stream_multipart_upload,
    validate_and_sanitize_filename,
    validate_job_id,
    validate_options,
)


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("../../etc/passwd.wav", "passwd.wav"),
        (r"..\..\evil.mp3", "evil.mp3"),
        (r"C:\dir\sample.wav", "sample.wav"),
        ("CON.wav", "_CON.wav"),
        ("COM1.backup.mp3", "_COM1.backup.mp3"),
        ("nul.mp3", "_nul.mp3"),
        ("LPT9.txt.wav", "_LPT9.txt.wav"),
        ("VOICE.WAV", "VOICE.wav"),
    ],
)
def test_validate_and_sanitize_filename_paths_and_reserved(raw_name: str, expected: str) -> None:
    """TST-103 / TST-104: パストラバーサル除去・Windows 予約名回避・拡張子小文字化を確認する。"""
    result = validate_and_sanitize_filename(raw_name, ALLOWED_EXTENSIONS)
    assert result.display_name == expected


def test_validate_and_sanitize_filename_length_and_unicode() -> None:
    """TST-105: 100/150 文字の ASCII・日本語名が拡張子保持で 100 文字以内に収まることを確認する。"""
    for base_name in ("a" * 100 + ".wav", "b" * 150 + ".mp3", "あ" * 150 + ".flac"):
        result = validate_and_sanitize_filename(base_name, ALLOWED_EXTENSIONS)
        assert len(result.display_name) <= 100
        assert result.display_name.endswith(result.extension)


@pytest.mark.parametrize(
    "raw_name", ["evil\x00.wav", "", "sampleaudio", ".mp3", ".wav", "a.txt", "a.wav.txt"]
)
def test_validate_and_sanitize_filename_rejects_invalid(raw_name: str) -> None:
    """TST-008〜TST-010 / TST-102: 不正ファイル名・拡張子なし・空ステムを拒否する。"""
    with pytest.raises(ValidationError):
        validate_and_sanitize_filename(raw_name, ALLOWED_EXTENSIONS)


def test_validate_options_normalization_and_valid_ranges() -> None:
    """TST-021〜TST-023: 言語自動正規化と全オプション伝播を確認する。"""
    cfg = AppConfig()
    for lang in ("auto", "", None):
        opts = validate_options(
            model_size="small",
            device="auto",
            compute_type="auto",
            language=lang,
            beam_size_raw="5",
            config=cfg,
        )
        assert opts.language is None

    for beam in ("1", "5", "10"):
        opts = validate_options(
            model_size="large-v3-turbo",
            device="cpu",
            compute_type="int8",
            language="ja",
            beam_size_raw=beam,
            config=cfg,
        )
        assert opts.beam_size == int(beam)
        assert opts.language == "ja"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model_size": "large-v2"},
        {"model_size": "gpt-4"},
        {"model_size": ""},
        {"model_size": " tiny "},
        {"device": "mps"},
        {"device": "gpu"},
        {"device": "rocm"},
        {"device": "CPU"},
        {"compute_type": "fp16"},
        {"compute_type": "int4"},
        {"compute_type": "bfloat16"},
        {"compute_type": "INT8"},
        {"language": "xx"},
        {"language": "jp"},
        {"language": "eng"},
        {"language": "JA"},
        {"beam_size_raw": "0"},
        {"beam_size_raw": "-1"},
        {"beam_size_raw": "11"},
        {"beam_size_raw": "100"},
        {"beam_size_raw": "5.0"},
        {"beam_size_raw": "+5"},
        {"beam_size_raw": "5\n"},
        {"beam_size_raw": " 5 "},
        {"beam_size_raw": "abc"},
        {"beam_size_raw": ""},
        {"beam_size_raw": "５"},
        {"device": "cpu", "compute_type": "float16"},
    ],
)
def test_validate_options_rejects_invalid(kwargs: dict[str, str]) -> None:
    """TST-024〜TST-030: 不正オプション値および cpu + float16 組合せを拒否する。"""
    params = {
        "model_size": "small",
        "device": "auto",
        "compute_type": "auto",
        "language": "auto",
        "beam_size_raw": "5",
    }
    params.update(kwargs)
    with pytest.raises(ValidationError):
        validate_options(**params, config=AppConfig())


@pytest.mark.parametrize(
    "bad_id",
    [
        "550e8400-e29b-41d4-a716-446655440000\n",
        "550e8400-e29b-11d4-a716-446655440000",  # v1
        "550e8400-e29b-51d4-a716-446655440000",  # v5
        "550e8400-e29b-41d4-0716-446655440000",  # variantNG
        "not-a-uuid",
        "550E8400-E29B-41D4-A716-446655440000",  # 大文字
    ],
)
def test_validate_job_id_rejects_invalid(bad_id: str) -> None:
    """TST-106: 厳密な UUIDv4 以外を拒否する。"""
    with pytest.raises(ValidationError) as exc_info:
        validate_job_id(bad_id)
    assert exc_info.value.code == "INVALID_JOB_ID"


def test_build_content_disposition_safe() -> None:
    """TST-071: RFC 5987 形式・非 ASCII のみフォールバック・CRLF/引用符無害化を確認する。"""
    cd_jp = build_content_disposition("日本語のみ.txt")
    assert 'filename="transcript.txt"' in cd_jp
    assert "filename*=UTF-8''" in cd_jp

    cd_inject = build_content_disposition('bad"\r\nX-Inject: 1.srt')
    assert "\r" not in cd_inject
    assert "\n" not in cd_inject
    assert cd_inject.count('"') == 2


def test_stream_multipart_chunked_header_assembly(tmp_path: Path) -> None:
    """申し送り1: on_header_field / on_header_value が 1 バイトずつ分割されても正しく結合される。"""
    boundary = "----SplitBoundary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="split.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
        "RIFF1234\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="beam_size"\r\n\r\n'
        "7\r\n"
        f"--{boundary}--\r\n"
    ).encode()

    async def _run() -> None:
        chunks = [body[i : i + 1] for i in range(len(body))]
        index = 0

        async def receive() -> dict[str, object]:
            nonlocal index
            if index < len(chunks):
                chunk = chunks[index]
                index += 1
                return {"type": "http.request", "body": chunk, "more_body": index < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "headers": [
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
            ],
        }
        request = Request(scope, receive)
        parsed = await stream_multipart_upload(request, tmp_path, AppConfig())
        try:
            assert parsed.sanitized_filename.display_name == "split.wav"
            assert parsed.size_bytes == len(b"RIFF1234")
            assert parsed.options.beam_size == 7
            assert parsed.temp_path.read_bytes() == b"RIFF1234"
        finally:
            parsed.temp_path.unlink(missing_ok=True)

    asyncio.run(_run())


def test_stream_multipart_header_limit_exceeded(tmp_path: Path) -> None:
    """申し送り1: パートヘッダサイズが上限超過したら 400 で拒否し一時ファイルを残さない。"""
    boundary = "----HugeHeaderBoundary"
    huge_header = "X-Big: " + ("a" * 9000)
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        f"{huge_header}\r\n\r\n"
        "data\r\n"
        f"--{boundary}--\r\n"
    ).encode()

    async def _run() -> None:
        sent = False

        async def receive() -> dict[str, object]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "headers": [
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
            ],
        }
        request = Request(scope, receive)
        with pytest.raises(ValidationError):
            await stream_multipart_upload(request, tmp_path, AppConfig())
        assert list(tmp_path.iterdir()) == []

    asyncio.run(_run())


def test_stream_multipart_truncated_calls_finalize_and_cleans_up(tmp_path: Path) -> None:
    """申し送り1: 終端 boundary 欠損の切断データで finalize により 400 となり一時削除される。"""
    boundary = "----TruncatedBoundary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="cut.wav"\r\n\r\n'
        "partialdata"
    ).encode()

    async def _run() -> None:
        sent = False

        async def receive() -> dict[str, object]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "headers": [
                (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
            ],
        }
        request = Request(scope, receive)
        with pytest.raises(ValidationError):
            await stream_multipart_upload(request, tmp_path, AppConfig())
        assert list(tmp_path.iterdir()) == []

    asyncio.run(_run())
