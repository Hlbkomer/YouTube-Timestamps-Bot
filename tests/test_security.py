"""Security and reliability tests: SSRF allowlist, dashboard CSRF, pause flags, direct error mapping."""

from __future__ import annotations

import io
import json
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from better_chapters.config import Settings, save_channels_file
from better_chapters.dashboard import create_dashboard_server
from better_chapters.models import ChannelsFile
from better_chapters.pipeline import ChapterPipeline
from better_chapters.state import StateStore
from better_chapters.transcripts import (
    DirectYouTubeTranscriptProvider,
    TranscriptBlockedError,
)
from better_chapters.watcher import _validate_youtube_url


def test_validate_youtube_url_allows_only_youtube_hosts() -> None:
    assert _validate_youtube_url("https://www.youtube.com/@joerogan") == (
        "https://www.youtube.com/@joerogan"
    )
    assert _validate_youtube_url("http://youtu.be/abc12345678") == (
        "https://youtu.be/abc12345678"
    )

    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8765/api/state",
        "https://evil.example/youtube.com/@joerogan",
        "https://user:pass@www.youtube.com/@joerogan",
        "https://www.youtube.com:8443/@joerogan",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            _validate_youtube_url(bad_url)


def _invoke_handler(
    handler_cls: type,
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes = b"",
    port: int = 8765,
) -> tuple[int, dict]:
    """Invoke a BaseHTTPRequestHandler subclass in-process with zero TCP sockets."""
    handler = handler_cls.__new__(handler_cls)
    handler.path = path
    handler.command = method
    handler.request_version = "HTTP/1.1"
    handler.server = SimpleNamespace(server_address=("127.0.0.1", port))
    msg = Message()
    for k, v in headers.items():
        msg[k] = v
    if body and "Content-Length" not in headers:
        msg["Content-Length"] = str(len(body))
    handler.headers = msg
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()

    status_holder: dict[str, int] = {"code": 0}

    def fake_send_response(code: int, message: str | None = None) -> None:
        status_holder["code"] = int(code)

    handler.send_response = fake_send_response  # type: ignore[method-assign]
    handler.send_header = lambda k, v: None  # type: ignore[method-assign]
    handler.end_headers = lambda: None  # type: ignore[method-assign]

    getattr(handler, f"do_{method}")()
    raw = handler.wfile.getvalue().decode("utf-8")
    return status_holder["code"], json.loads(raw)


def test_dashboard_server_blocks_csrf_and_allows_same_origin_json(tmp_path: Path) -> None:
    channels_path = tmp_path / "channels.yaml"
    state_path = tmp_path / "state.json"
    dash_path = tmp_path / "dashboard.json"
    save_channels_file(channels_path, ChannelsFile())

    settings = Settings(
        channels_config_path=channels_path,
        state_file_path=state_path,
        dashboard_json_path=dash_path,
        supadata_api_key="",
    )
    server = create_dashboard_server(settings, host="127.0.0.1", port=0)
    try:
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        handler_cls = server.RequestHandlerClass

        # Cross-origin POST must be blocked (403)
        status, _ = _invoke_handler(
            handler_cls,
            method="POST",
            path="/api/canary/reset",
            headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
            body=b"{}",
            port=port,
        )
        assert status == 403

        # Non-JSON POST (simple CSRF form post) must be rejected (415)
        status, _ = _invoke_handler(
            handler_cls,
            method="POST",
            path="/api/canary/reset",
            headers={"Origin": base, "Content-Type": "text/plain"},
            body=b"{}",
            port=port,
        )
        assert status == 415

        # Same-origin JSON POST succeeds (200)
        status, payload = _invoke_handler(
            handler_cls,
            method="POST",
            path="/api/canary/reset",
            headers={"Origin": base, "Content-Type": "application/json"},
            body=b"{}",
            port=port,
        )
        assert status == 200
        assert payload == {"ok": True}
    finally:
        server.server_close()


def test_pipeline_run_once_respects_bot_paused(tmp_path: Path) -> None:
    channels_path = tmp_path / "channels.yaml"
    state_path = tmp_path / "state.json"
    save_channels_file(channels_path, ChannelsFile())

    store = StateStore(state_path)
    store.set_runner_pause_flags(bot_paused=True)
    store.save()

    settings = Settings(
        channels_config_path=channels_path,
        state_file_path=state_path,
    )
    pipeline = ChapterPipeline(settings)
    summary = pipeline.run_once()
    assert summary.channels_checked == 0
    assert summary.candidates_evaluated == 0


def test_direct_provider_no_transcript_fallback_propagates_ip_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoTranscriptFound(Exception):
        pass

    class IpBlocked(Exception):
        pass

    class _FakeApi:
        def fetch(self, video_id: str, languages: list[str]):
            raise NoTranscriptFound("no en")

        def list(self, video_id: str):
            raise IpBlocked("YouTube is blocking requests from your IP")

    provider = DirectYouTubeTranscriptProvider(name="youtube-transcript-api-direct")
    monkeypatch.setattr(provider, "_build_api", lambda: _FakeApi())

    with pytest.raises(TranscriptBlockedError):
        provider.fetch("abc12345678", ["en"])
