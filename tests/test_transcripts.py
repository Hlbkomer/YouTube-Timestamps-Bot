"""Tests for pluggable transcript fetcher fallback chain and Supadata parsing."""

import httpx
import pytest

from better_chapters.models import TranscriptResult, TranscriptSegment
from better_chapters.transcripts import (
    ChainedTranscriptFetcher,
    SupadataTranscriptProvider,
    TranscriptBlockedError,
    TranscriptNotReadyError,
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


def test_supadata_provider_converts_ms_to_seconds() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "test-key"
        return httpx.Response(
            200,
            json={
                "lang": "en",
                "content": [
                    {"text": "First line", "offset": 1500, "duration": 3000},
                    {"text": "Second line", "offset": 62000, "duration": 2500},
                ],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = SupadataTranscriptProvider(api_key="test-key", http_client=client)
    res = provider.fetch("abc12345678", ["en"])

    assert res.provider == "supadata"
    assert res.segments[0].start == 1.5
    assert res.segments[0].duration == 3.0
    assert res.segments[1].start == 62.0
