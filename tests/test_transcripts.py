"""Tests for pluggable transcript fetcher fallback chain and Supadata parsing."""

import json
from datetime import UTC, datetime

import pytest
import requests
from supadata.errors import SupadataError

from better_chapters.models import TranscriptResult, TranscriptSegment, VideoMetadata
from better_chapters.transcripts import (
    ChainedTranscriptFetcher,
    SupadataTranscriptProvider,
    TranscriptBlockedError,
    TranscriptNotReadyError,
    _ResilientSupadata,
    resolve_preferred_languages,
)


class _BlockedProvider:
    name = "blocked-direct"

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        raise TranscriptBlockedError("IP blocked")


class _NotReadyProvider:
    name = "not-ready"

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        raise TranscriptNotReadyError("No captions yet")


class _SuccessProvider:
    name = "fallback-ok"

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        return TranscriptResult(
            video_id=video_id,
            language="en",
            provider=self.name,
            segments=[TranscriptSegment(start=0.0, duration=4.0, text="Hello world")],
        )


def test_chained_fetcher_falls_back_on_block() -> None:
    fetcher = ChainedTranscriptFetcher([_BlockedProvider(), _SuccessProvider()])
    res = fetcher.fetch("abc12345678", ["en"])
    assert res.provider == "fallback-ok"
    assert len(res.segments) == 1


def test_chained_fetcher_raises_not_ready_when_all_unready() -> None:
    fetcher = ChainedTranscriptFetcher([_NotReadyProvider()])
    with pytest.raises(TranscriptNotReadyError):
        fetcher.fetch("abc12345678", ["en"])


def test_chained_fetcher_stops_on_not_ready_without_burning_fallback() -> None:
    calls = 0

    class _CountingFallback:
        name = "supadata"

        def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
            nonlocal calls
            calls += 1
            return _SuccessProvider().fetch(video_id, languages)

    fetcher = ChainedTranscriptFetcher([_NotReadyProvider(), _CountingFallback()])
    with pytest.raises(TranscriptNotReadyError):
        fetcher.fetch("abc12345678", ["en"])
    assert calls == 0


def _fake_requests_response(status_code: int, payload: dict) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = json.dumps(payload).encode("utf-8")
    resp.headers["Content-Type"] = "application/json"
    return resp


def test_supadata_provider_converts_ms_to_seconds_and_ignores_extra_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sdk_client = _ResilientSupadata(api_key="test-key", timeout=15.0)
    captured: dict = {}

    def fake_request(method: str, url: str, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["kwargs"] = kwargs
        return _fake_requests_response(
            200,
            {
                "lang": "en",
                "availableLangs": ["en"],
                "source": "native",
                "content": [
                    {"text": "First line", "offset": 1500, "duration": 3000, "lang": "en"},
                    {"text": "Second line", "offset": 62000, "duration": 2500, "lang": "en"},
                ],
            },
        )

    monkeypatch.setattr(sdk_client.session, "request", fake_request)
    assert sdk_client.session.headers["x-api-key"] == "test-key"
    assert "Supadata-Python-SDK/" in sdk_client.session.headers["User-Agent"]

    provider = SupadataTranscriptProvider(api_key="test-key", client=sdk_client)
    res = provider.fetch("abc12345678", ["cs-CZ", "en"])

    assert captured["method"] == "GET"
    assert captured["url"].endswith("/transcript")
    assert captured["kwargs"]["params"] == {
        "url": "https://www.youtube.com/watch?v=abc12345678",
        "mode": "native",
        "lang": "cs",
    }
    assert captured["kwargs"]["timeout"] == 15.0
    assert res.provider == "supadata"
    assert res.language == "en"
    assert res.segments[0].start == 1.5
    assert res.segments[0].duration == 3.0
    assert res.segments[1].start == 62.0


def test_supadata_provider_maps_sdk_errors() -> None:
    class _ErrorClient:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def transcript(self, **kwargs):
            raise self._exc

    not_ready_provider = SupadataTranscriptProvider(
        api_key="test-key",
        client=_ErrorClient(
            SupadataError(
                error="transcript-unavailable",
                message="No Transcript",
                details="No transcript available",
            )
        ),
    )
    with pytest.raises(TranscriptNotReadyError):
        not_ready_provider.fetch("abc12345678", ["en"])

    rate_limited_provider = SupadataTranscriptProvider(
        api_key="test-key",
        client=_ErrorClient(
            SupadataError(
                error="limit-exceeded",
                message="Rate limit exceeded",
                details="Too many requests",
            )
        ),
    )
    with pytest.raises(TranscriptBlockedError):
        rate_limited_provider.fetch("abc12345678", ["en"])


def test_resolve_preferred_languages_prioritizes_native_audio() -> None:
    video = VideoMetadata(
        video_id="vid12345678",
        channel_id="UC123",
        channel_title="CzechChannel",
        title="Test",
        description="",
        published_at=datetime(2026, 11, 29, tzinfo=UTC),
        duration_seconds=900,
        default_audio_language="cs-CZ",
        default_language="cs",
    )
    assert resolve_preferred_languages(video, ["en"]) == ["cs-CZ", "cs", "en"]
    assert resolve_preferred_languages(None, ["en"]) == ["en"]
