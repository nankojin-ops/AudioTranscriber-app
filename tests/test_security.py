"""セキュリティ境界テスト（Host/Origin/重複ヘッダ/CSP/偽装CL/TO/権限/XSS/ログ非出力）。"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig, load_config
from app.main import SecurityMiddleware, create_app
from app.models import Segment
from tests.conftest import FakeWhisperEngine, wait_for_terminal_job


def _call_raw_asgi(
    app: Any,
    scope: dict[str, Any],
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    """生 ASGI スコープ（重複ヘッダ等）でアプリを呼び出すヘルパー。"""
    messages: list[dict[str, Any]] = []
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start_msg = next(m for m in messages if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start_msg["headers"]}
    payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return int(start_msg["status"]), headers, payload


async def _run_asgi_in_lifespan(
    app: Any,
    scope: dict[str, Any],
    receive: Any,
) -> tuple[int, dict[str, str], bytes, dict[str, Any]]:
    """lifespan を維持したまま /api/transcribe を呼び出し、直後の /api/health も確認する。"""
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    async with app.router.lifespan_context(app):
        scope.setdefault("query_string", b"")
        await app(scope, receive, send)
        # 同一 lifespan 内で /api/health が busy=False へ回復したことを確認
        health_msgs: list[dict[str, Any]] = []

        async def h_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def h_send(message: dict[str, Any]) -> None:
            health_msgs.append(message)

        await app(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/health",
                "query_string": b"",
                "scheme": "http",
                "headers": [(b"host", b"127.0.0.1:8000")],
            },
            h_receive,
            h_send,
        )
        upload_dir_files = list(app.state.job_manager.upload_dir.iterdir())

    start_msg = next(m for m in messages if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start_msg["headers"]}
    payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")

    import json

    health_body = b"".join(
        m.get("body", b"") for m in health_msgs if m["type"] == "http.response.body"
    )
    meta = {
        "health": json.loads(health_body.decode("utf-8")),
        "upload_dir_files": upload_dir_files,
    }
    return int(start_msg["status"]), headers, payload, meta


def _assert_all_security_headers(headers: dict[str, str], *, is_api: bool = False) -> None:
    lowered = {k.lower(): v for k, v in headers.items()}
    assert "content-security-policy" in lowered
    assert lowered["x-content-type-options"] == "nosniff"
    assert lowered["x-frame-options"] == "DENY"
    assert lowered["referrer-policy"] == "no-referrer"
    if is_api:
        assert lowered["cache-control"] == "no-store"


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.168.1.10", "example.com"])
def test_load_config_rejects_non_loopback(monkeypatch: pytest.MonkeyPatch, bad_host: str) -> None:
    """TST-087: load_config() が非ループバックホスト指定を拒否する。"""
    monkeypatch.setenv("AUDIOTRANSCRIBER_HOST", bad_host)
    with pytest.raises(ValueError):
        load_config()


def test_security_middleware_passes_through_non_http_scopes() -> None:
    """TST-088 / 申し送り3: lifespan / websocket スコープは検査せず素通しする。"""
    seen: list[str] = []

    async def dummy_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    middleware = SecurityMiddleware(dummy_app, config=AppConfig())

    async def _run() -> None:
        for scope_type in ("lifespan", "websocket"):
            await middleware({"type": scope_type, "headers": []}, None, None)

    asyncio.run(_run())
    assert seen == ["lifespan", "websocket"]


def test_duplicate_headers_rejected() -> None:
    """TST-089/090: Host/Origin/Referer/SFS 重複は 403、Content-Length 重複は 400。"""
    app = create_app(config=AppConfig(), engine=FakeWhisperEngine())

    for dup_header in (
        [(b"host", b"127.0.0.1:8000"), (b"host", b"127.0.0.1:8000")],
        [
            (b"host", b"127.0.0.1:8000"),
            (b"origin", b"http://127.0.0.1:8000"),
            (b"origin", b"http://evil"),
        ],
        [
            (b"host", b"127.0.0.1:8000"),
            (b"referer", b"http://127.0.0.1:8000/"),
            (b"referer", b"http://evil/"),
        ],
        [
            (b"host", b"127.0.0.1:8000"),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-site", b"cross-site"),
        ],
    ):
        status, headers, _ = _call_raw_asgi(
            app,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": dup_header,
            },
        )
        assert status == 403
        _assert_all_security_headers(headers, is_api=True)

    status_cl, headers_cl, _ = _call_raw_asgi(
        app,
        {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "scheme": "http",
            "headers": [
                (b"host", b"127.0.0.1:8000"),
                (b"content-length", b"10"),
                (b"content-length", b"20"),
            ],
        },
    )
    assert status_cl == 400
    _assert_all_security_headers(headers_cl, is_api=True)


def test_host_origin_referer_and_sec_fetch_site(client_factory: Callable[..., Any]) -> None:
    """TST-091〜TST-095: Host / Origin / Referer / Sec-Fetch-Site の厳密検証を確認する。"""
    client = client_factory()

    for good_host in ("127.0.0.1", "127.0.0.1:8000", "localhost:8000", "[::1]:8000"):
        assert client.get("/api/options", headers={"Host": good_host}).status_code == 200

    app = create_app(config=AppConfig(), engine=FakeWhisperEngine())
    for bad_host in (None, "evil.example", "user@127.0.0.1:8000", "127.0.0.1:99999"):
        hdrs = [] if bad_host is None else [(b"host", bad_host.encode("latin-1"))]
        st, h, _ = _call_raw_asgi(
            app,
            {
                "type": "http",
                "method": "GET",
                "path": "/api/options",
                "scheme": "http",
                "headers": hdrs,
            },
        )
        assert st == 403
        _assert_all_security_headers(h, is_api=True)

    # Sec-Fetch-Site: 拒否値 + 許可値（same-origin / none）
    for bad_sfs in ("cross-site", "same-site", "unknown"):
        r = client.post(
            "/api/transcribe",
            headers={"Host": "127.0.0.1:8000", "Sec-Fetch-Site": bad_sfs},
        )
        assert r.status_code == 403
        _assert_all_security_headers(dict(r.headers), is_api=True)
    for good_sfs in ("same-origin", "none"):
        r_ok_sfs = client.post(
            "/api/transcribe",
            headers={"Host": "127.0.0.1:8000", "Sec-Fetch-Site": good_sfs},
        )
        assert r_ok_sfs.status_code == 400

    # Origin 厳密一致
    for bad_origin in (
        "null",
        "http://user@127.0.0.1:8000",
        "http://127.0.0.1:8000/path",
        "http://127.0.0.1:8000?x=1",
        "http://127.0.0.1:8000#frag",
        "http://127.0.0.1:9000",
        "https://127.0.0.1:8000",
    ):
        r = client.get("/api/options", headers={"Host": "127.0.0.1:8000", "Origin": bad_origin})
        assert r.status_code == 403

    assert (
        client.get(
            "/api/options",
            headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"},
        ).status_code
        == 200
    )

    # Referer（Origin 欠落時）
    for bad_ref in (
        "null",
        "http://evil.example/",
        "http://127.0.0.1:9000/",
        "http://user@127.0.0.1:8000/",
    ):
        r = client.get("/api/options", headers={"Host": "127.0.0.1:8000", "Referer": bad_ref})
        assert r.status_code == 403
    assert (
        client.get(
            "/api/options",
            headers={"Host": "127.0.0.1:8000", "Referer": "http://127.0.0.1:8000/"},
        ).status_code
        == 200
    )


def test_security_headers_and_no_leak_on_error(client_factory: Callable[..., Any]) -> None:
    """TST-096/097/107: 正常・403・404・422・500 の全ヘッダと生入力/例外非露出を確認する。"""
    client = client_factory()

    for path in ("/", "/api/health", "/api/options", "/api/jobs/not-a-uuid"):
        r = client.get(path)
        _assert_all_security_headers(dict(r.headers), is_api=path.startswith("/api/"))

    # 404
    r404 = client.get("/api/does-not-exist")
    assert r404.status_code == 404
    _assert_all_security_headers(dict(r404.headers), is_api=True)

    # 422（RequestValidationError の生 input / 英語原文非露出）と 500
    app = create_app(config=AppConfig(), engine=FakeWhisperEngine())

    @app.get("/api/val-test")
    async def _val(count: int) -> dict[str, int]:
        return {"count": count}

    @app.get("/api/boom-test")
    async def _boom() -> None:
        raise RuntimeError("SECRET_INTERNAL_CANARY /etc/passwd")

    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False) as tc:
        r422 = tc.get("/api/val-test?count=CANARY_RAW_INPUT_987")
        assert r422.status_code == 422
        assert "CANARY_RAW_INPUT_987" not in r422.text
        assert "Input should be" not in r422.text
        _assert_all_security_headers(dict(r422.headers), is_api=True)

        res500 = tc.get("/api/boom-test")
        assert res500.status_code == 500
        assert "SECRET_INTERNAL_CANARY" not in res500.text
        assert "Traceback" not in res500.text
        _assert_all_security_headers(dict(res500.headers), is_api=True)


def test_upload_dir_and_temp_file_permissions_posix(client_factory: Callable[..., Any]) -> None:
    """TST-098: POSIX で upload_dir が 0o700、一時ファイルが 0o600 であることを確認する。"""
    if os.name == "nt":
        pytest.skip("POSIX 専用テスト")

    observed_mode: list[int] = []

    def _on_start(audio_path: Path, options: Any, cancel_event: Any, progress: Any) -> None:
        observed_mode.append(stat.S_IMODE(audio_path.stat().st_mode))

    client = client_factory(engine=FakeWhisperEngine(on_start=_on_start))
    dir_mode = stat.S_IMODE(client.app.state.job_manager.upload_dir.stat().st_mode)
    assert dir_mode == 0o700

    res = client.post("/api/transcribe", files={"file": ("perm.wav", b"RIFF", "audio/wav")})
    assert res.status_code == 202
    wait_for_terminal_job(client, res.json()["job_id"])
    assert observed_mode == [0o600]


def test_spoofed_content_length_and_null_byte_filename_api() -> None:
    """TST-099 / TST-102: 偽装 Content-Length 実データ超過 413 と API 経由 NUL 名拒否を確認。"""
    cfg = AppConfig(max_upload_bytes=16, multipart_overhead_bytes=512)
    boundary = "----SpoofBoundary"
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="spoof.wav"\r\n\r\n'
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()

    ct_header = (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1"))

    # 1) 小さな Content-Length を偽装して max_upload_bytes 超過
    app1 = create_app(config=cfg, engine=FakeWhisperEngine())
    chunks1 = [head, b"x" * 20, tail]
    idx1 = 0

    async def recv1() -> dict[str, Any]:
        nonlocal idx1
        if idx1 < len(chunks1):
            c = chunks1[idx1]
            idx1 += 1
            return {"type": "http.request", "body": c, "more_body": idx1 < len(chunks1)}
        return {"type": "http.request", "body": b"", "more_body": False}

    st1, _, body1, meta1 = asyncio.run(
        _run_asgi_in_lifespan(
            app1,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": [(b"host", b"127.0.0.1:8000"), (b"content-length", b"10"), ct_header],
            },
            recv1,
        )
    )
    assert st1 == 413
    assert "FILE_TOO_LARGE" in body1.decode("utf-8")
    assert meta1["health"]["busy"] is False
    assert meta1["upload_dir_files"] == []

    # 2) 小さな Content-Length を偽装して max_stream_bytes 超過
    app2 = create_app(config=cfg, engine=FakeWhisperEngine())
    chunks2 = [head, b"y" * 600, tail]
    idx2 = 0

    async def recv2() -> dict[str, Any]:
        nonlocal idx2
        if idx2 < len(chunks2):
            c = chunks2[idx2]
            idx2 += 1
            return {"type": "http.request", "body": c, "more_body": idx2 < len(chunks2)}
        return {"type": "http.request", "body": b"", "more_body": False}

    st2, _, body2, meta2 = asyncio.run(
        _run_asgi_in_lifespan(
            app2,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": [(b"host", b"127.0.0.1:8000"), (b"content-length", b"10"), ct_header],
            },
            recv2,
        )
    )
    assert st2 == 413
    assert "FILE_TOO_LARGE" in body2.decode("utf-8")
    assert meta2["health"]["busy"] is False
    assert meta2["upload_dir_files"] == []

    # 3) TST-102: API 経由で evil\x00.wav を送信 → 400 INVALID_FILENAME
    app3 = create_app(config=cfg, engine=FakeWhisperEngine())
    nul_body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="evil\x00.wav"\r\n\r\n'
        "RIFF\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    sent_nul = False

    async def recv_nul() -> dict[str, Any]:
        nonlocal sent_nul
        if not sent_nul:
            sent_nul = True
            return {"type": "http.request", "body": nul_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    st3, _, body3, meta3 = asyncio.run(
        _run_asgi_in_lifespan(
            app3,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": [(b"host", b"127.0.0.1:8000"), ct_header],
            },
            recv_nul,
        )
    )
    assert st3 == 400
    assert "INVALID_FILENAME" in body3.decode("utf-8")
    assert meta3["health"]["busy"] is False
    assert meta3["upload_dir_files"] == []


def test_api_stream_timeouts_and_disconnect_recover_slot() -> None:
    """TST-100 / TST-101 / TST-019: /api/transcribe 経由で TO・途中切断後にスロット回復。"""
    boundary = "----SlowApiBoundary"
    first_chunk = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="slow.wav"\r\n\r\n'
        "abc"
    ).encode()
    headers = [
        (b"host", b"127.0.0.1:8000"),
        (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
    ]

    # TST-100: アイドル TO → 408 / busy=False / 一時ファイル非残存
    app_idle = create_app(
        config=AppConfig(upload_idle_timeout_seconds=0.05, upload_total_timeout_seconds=1.0),
        engine=FakeWhisperEngine(),
    )
    sent_idle = False

    async def recv_idle() -> dict[str, Any]:
        nonlocal sent_idle
        if not sent_idle:
            sent_idle = True
            return {"type": "http.request", "body": first_chunk, "more_body": True}
        await asyncio.sleep(1.0)
        return {"type": "http.request", "body": b"", "more_body": False}

    st_idle, _, _, meta_idle = asyncio.run(
        _run_asgi_in_lifespan(
            app_idle,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": headers,
            },
            recv_idle,
        )
    )
    assert st_idle == 408
    assert meta_idle["health"]["busy"] is False
    assert meta_idle["upload_dir_files"] == []

    # TST-101: 全体 TO → 408 / busy=False / 一時ファイル非残存
    app_total = create_app(
        config=AppConfig(upload_idle_timeout_seconds=1.0, upload_total_timeout_seconds=0.06),
        engine=FakeWhisperEngine(),
    )
    sent_total = False

    async def recv_total() -> dict[str, Any]:
        nonlocal sent_total
        if not sent_total:
            sent_total = True
            return {"type": "http.request", "body": first_chunk, "more_body": True}
        await asyncio.sleep(0.03)
        return {"type": "http.request", "body": b"x", "more_body": True}

    st_total, _, _, meta_total = asyncio.run(
        _run_asgi_in_lifespan(
            app_total,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": headers,
            },
            recv_total,
        )
    )
    assert st_total == 408
    assert meta_total["health"]["busy"] is False
    assert meta_total["upload_dir_files"] == []

    # TST-019: 途中切断（ClientDisconnect / EOF）→ 400 / busy=False / 一時ファイル非残存
    app_cut = create_app(config=AppConfig(), engine=FakeWhisperEngine())
    sent_cut = False

    async def recv_cut() -> dict[str, Any]:
        nonlocal sent_cut
        if not sent_cut:
            sent_cut = True
            return {"type": "http.request", "body": first_chunk, "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    st_cut, _, _, meta_cut = asyncio.run(
        _run_asgi_in_lifespan(
            app_cut,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": headers,
            },
            recv_cut,
        )
    )
    assert st_cut == 400
    assert meta_cut["health"]["busy"] is False
    assert meta_cut["upload_dir_files"] == []


def test_asyncio_timeout_and_client_disconnect_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR-002 / CR-004: 非継承 asyncio.TimeoutError→408、http.disconnect→400 回復を検証。"""
    boundary = "----DisconnectBoundary"
    first_chunk = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="disc.wav"\r\n\r\n'
        "abc"
    ).encode()
    headers = [
        (b"host", b"127.0.0.1:8000"),
        (b"content-type", f"multipart/form-data; boundary={boundary}".encode("latin-1")),
    ]

    # CR-002: Python 3.10 互換の非継承 TimeoutError を模擬して 408 変換を検証
    class _LegacyAsyncioTimeout(Exception):
        pass

    monkeypatch.setattr(asyncio, "TimeoutError", _LegacyAsyncioTimeout)

    async def _fake_wait_for(coro: Any, timeout: float | None = None) -> Any:
        coro.close()
        raise _LegacyAsyncioTimeout("py310 timeout")

    monkeypatch.setattr(asyncio, "wait_for", _fake_wait_for)
    app_to = create_app(config=AppConfig(), engine=FakeWhisperEngine())

    async def recv_to() -> dict[str, Any]:
        return {"type": "http.request", "body": first_chunk, "more_body": True}

    st_to, h_to, body_to, meta_to = asyncio.run(
        _run_asgi_in_lifespan(
            app_to,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": headers,
            },
            recv_to,
        )
    )
    assert st_to == 408
    assert "REQUEST_TIMEOUT" in body_to.decode("utf-8")
    _assert_all_security_headers(h_to, is_api=True)
    assert meta_to["health"]["busy"] is False
    assert meta_to["upload_dir_files"] == []

    # CR-004: http.disconnect 受信（ClientDisconnect）で 400 VALIDATION_ERROR・回復
    monkeypatch.undo()
    app_disc = create_app(config=AppConfig(), engine=FakeWhisperEngine())
    sent_disc = False

    async def recv_disc() -> dict[str, Any]:
        nonlocal sent_disc
        if not sent_disc:
            sent_disc = True
            return {"type": "http.request", "body": first_chunk, "more_body": True}
        return {"type": "http.disconnect"}

    st_disc, h_disc, body_disc, meta_disc = asyncio.run(
        _run_asgi_in_lifespan(
            app_disc,
            {
                "type": "http",
                "method": "POST",
                "path": "/api/transcribe",
                "scheme": "http",
                "headers": headers,
            },
            recv_disc,
        )
    )
    assert st_disc == 400
    assert "VALIDATION_ERROR" in body_disc.decode("utf-8")
    _assert_all_security_headers(h_disc, is_api=True)
    assert meta_disc["health"]["busy"] is False
    assert meta_disc["upload_dir_files"] == []


def test_malformed_url_and_huge_integers_return_normalized_errors(
    client_factory: Callable[..., Any],
) -> None:
    """CR-003 / SEC-001: 不正 IPv6 Origin/Referer と 4301 桁整数を 403/400 正規化する。"""
    app = create_app(config=AppConfig(), engine=FakeWhisperEngine())
    huge_digits = "9" * 4301

    # Origin: http://[::1
    st_o, h_o, b_o = _call_raw_asgi(
        app,
        {
            "type": "http",
            "method": "GET",
            "path": "/api/options",
            "query_string": b"",
            "scheme": "http",
            "headers": [(b"host", b"127.0.0.1:8000"), (b"origin", b"http://[::1")],
        },
    )
    assert st_o == 403
    assert "INVALID_ORIGIN" in b_o.decode("utf-8")
    _assert_all_security_headers(h_o, is_api=True)

    # Referer: http://[::1
    st_r, h_r, b_r = _call_raw_asgi(
        app,
        {
            "type": "http",
            "method": "GET",
            "path": "/api/options",
            "query_string": b"",
            "scheme": "http",
            "headers": [(b"host", b"127.0.0.1:8000"), (b"referer", b"http://[::1")],
        },
    )
    assert st_r == 403
    assert "INVALID_ORIGIN" in b_r.decode("utf-8")
    _assert_all_security_headers(h_r, is_api=True)

    # Host: 127.0.0.1:<4301桁>
    st_h, h_h, b_h = _call_raw_asgi(
        app,
        {
            "type": "http",
            "method": "GET",
            "path": "/api/options",
            "query_string": b"",
            "scheme": "http",
            "headers": [(b"host", f"127.0.0.1:{huge_digits}".encode("latin-1"))],
        },
    )
    assert st_h == 403
    assert "INVALID_HOST" in b_h.decode("utf-8")
    _assert_all_security_headers(h_h, is_api=True)

    # Content-Length: <4301桁>
    st_cl, h_cl, b_cl = _call_raw_asgi(
        app,
        {
            "type": "http",
            "method": "POST",
            "path": "/api/transcribe",
            "query_string": b"",
            "scheme": "http",
            "headers": [
                (b"host", b"127.0.0.1:8000"),
                (b"content-length", huge_digits.encode("latin-1")),
            ],
        },
    )
    assert st_cl == 400
    assert "VALIDATION_ERROR" in b_cl.decode("utf-8")
    _assert_all_security_headers(h_cl, is_api=True)

    # since_index=<4301桁>
    client = client_factory()
    valid_id = "550e8400-e29b-41d4-a716-446655440000"
    res = client.get(f"/api/jobs/{valid_id}?since_index={huge_digits}")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    _assert_all_security_headers(dict(res.headers), is_api=True)


def test_app_js_no_dangerous_sinks_and_no_transcript_in_logs(
    client_factory: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TST-108 / TST-109: JS 禁止 sink 不使用およびログへの本文・バイナリ非出力を確認する。"""
    js_path = Path(__file__).resolve().parent.parent / "app" / "static" / "app.js"
    js_code = js_path.read_text(encoding="utf-8")
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "document.write",
        "insertAdjacentHTML",
        "eval(",
        "new Function",
    ):
        assert forbidden not in js_code

    html_path = Path(__file__).resolve().parent.parent / "app" / "static" / "index.html"
    html_code = html_path.read_text(encoding="utf-8")
    assert "<style>" not in html_code
    assert "onclick=" not in html_code.lower()

    canary_text = "秘密文字起こしカナリア_999"
    canary_bin = b"SECRET_AUDIO_BYTES_777"
    with caplog.at_level(logging.DEBUG):
        client = client_factory(
            engine=FakeWhisperEngine(segments=[Segment(start=0.0, end=1.0, text=canary_text)])
        )
        res = client.post(
            "/api/transcribe",
            files={"file": ("secret.wav", canary_bin, "audio/wav")},
        )
        assert res.status_code == 202
        wait_for_terminal_job(client, res.json()["job_id"])

    all_logs = caplog.text
    assert canary_text not in all_logs
    assert "SECRET_AUDIO_BYTES_777" not in all_logs
