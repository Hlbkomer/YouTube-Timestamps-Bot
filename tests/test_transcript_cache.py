"""Tests for private LZMA (.json.xz) transcript cache and ChainedTranscriptFetcher integration."""

from __future__ import annotations

import base64
import gzip
import json

import httpx
import pytest

from better_chapters.models import TranscriptResult, TranscriptSegment
from better_chapters.transcript_cache import (
    TranscriptCacheClient,
    TranscriptCacheError,
    decode_transcript_xz,
    encode_transcript_xz,
    transcript_cache_path,
)
from better_chapters.transcripts import ChainedTranscriptFetcher


def test_transcript_cache_path_sharding_and_validation() -> None:
    assert transcript_cache_path("fqUX8m6BqkA") == "transcripts/f/fqUX8m6BqkA.json.xz"
    assert transcript_cache_path("7HxkY_QPg7U") == "transcripts/7/7HxkY_QPg7U.json.xz"
    assert transcript_cache_path("-jOUO0KwD8I") == "transcripts/_/-jOUO0KwD8I.json.xz"
    assert transcript_cache_path("_7w-fd6GSNo") == "transcripts/_/_7w-fd6GSNo.json.xz"

    for bad_id in ("", "../secret", "abc/def", "short", "has space!!"):
        with pytest.raises(ValueError):
            transcript_cache_path(bad_id)


def test_lzma_roundtrip_preserves_utf8_diacritics_and_beats_gzip() -> None:
    segments = [
        TranscriptSegment(
            start=i * 4.2,
            duration=3.8,
            text=f"Příliš žluťoučký kůň úpěl ďábelské ódy — Neuköllner Straßen-ABC #{i}",
        )
        for i in range(60)
    ]
    original = TranscriptResult(
        video_id="fqUX8m6BqkA",
        language="cs",
        provider="youtube-transcript-api-direct",
        segments=segments,
    )

    xz_blob = encode_transcript_xz(original)
    raw_json = json.dumps(
        [s.model_dump() for s in segments], ensure_ascii=False
    ).encode("utf-8")
    gz_blob = gzip.compress(raw_json, compresslevel=9)

    assert len(xz_blob) < len(gz_blob) < len(raw_json)

    decoded = decode_transcript_xz(xz_blob, expected_video_id="fqUX8m6BqkA")
    assert decoded.video_id == "fqUX8m6BqkA"
    assert decoded.language == "cs"
    assert decoded.provider == "transcript-cache"
    assert len(decoded.segments) == 60
    assert decoded.segments[0].start == 0.0
    assert decoded.segments[1].start == 4.2
    assert decoded.segments[1].duration == 3.8
    assert "Příliš žluťoučký" in decoded.segments[0].text
    assert "Neuköllner Straßen-ABC" in decoded.segments[0].text


def test_transcript_cache_client_save_get_and_idempotency() -> None:
    stored: dict[str, str] = {}
    put_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_calls
        assert request.headers["Authorization"] == "Bearer test-pat"
        path = request.url.path
        if request.method == "GET":
            if path not in stored:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"sha": "abc123", "content": stored[path]})
        if request.method == "PUT":
            put_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            stored[path] = body["content"]
            return httpx.Response(201, json={"content": {"sha": "abc123"}})
        return httpx.Response(405)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = TranscriptCacheClient(
        token="test-pat",
        repo="Hlbkomer/YouTube-Transcripts-Private",
        http_client=http,
    )

    assert client.get("fqUX8m6BqkA") is None

    sample = TranscriptResult(
        video_id="fqUX8m6BqkA",
        language="cs",
        provider="supadata",
        segments=[TranscriptSegment(start=1.5, duration=2.0, text="Ahoj světe")],
    )
    assert client.save(sample) is True
    assert put_calls == 1
    # Second save without overwrite must be a no-op
    assert client.save(sample) is False
    assert put_calls == 1

    loaded = client.get("fqUX8m6BqkA")
    assert loaded is not None
    assert loaded.language == "cs"
    assert loaded.provider == "transcript-cache"
    assert loaded.segments[0].text == "Ahoj světe"
    assert loaded.segments[0].start == 1.5


def test_chained_fetcher_uses_cache_and_falls_back_on_cache_error() -> None:
    live_calls = 0
    saved_ids: list[str] = []

    class _LiveProvider:
        name = "youtube-transcript-api-direct"

        def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
            nonlocal live_calls
            live_calls += 1
            return TranscriptResult(
                video_id=video_id,
                language="de",
                provider=self.name,
                segments=[TranscriptSegment(start=0.0, duration=5.0, text="Hallo Welt")],
            )

    class _FakeCache:
        def __init__(self, *, fail: bool = False) -> None:
            self._data: dict[str, TranscriptResult] = {}
            self._fail = fail

        def get(self, video_id: str) -> TranscriptResult | None:
            if self._fail:
                raise TranscriptCacheError("GitHub 500")
            return self._data.get(video_id)

        def save(self, result: TranscriptResult, *, overwrite: bool = False) -> bool:
            if self._fail:
                raise TranscriptCacheError("GitHub 500")
            saved_ids.append(result.video_id)
            self._data[result.video_id] = TranscriptResult(
                video_id=result.video_id,
                language=result.language,
                provider="transcript-cache",
                segments=result.segments,
            )
            return True

    cache = _FakeCache()
    fetcher = ChainedTranscriptFetcher([_LiveProvider()], cache=cache)  # type: ignore[arg-type]

    # 1st fetch: miss -> hits live provider -> saves to cache
    r1 = fetcher.fetch("7HxkY_QPg7U", ["de"])
    assert r1.provider == "youtube-transcript-api-direct"
    assert live_calls == 1
    assert saved_ids == ["7HxkY_QPg7U"]

    # 2nd fetch: cache hit -> 0 live provider calls
    r2 = fetcher.fetch("7HxkY_QPg7U", ["de"])
    assert r2.provider == "transcript-cache"
    assert r2.language == "de"
    assert live_calls == 1

    # Broken cache must never block live fetching
    broken_fetcher = ChainedTranscriptFetcher(
        [_LiveProvider()], cache=_FakeCache(fail=True)  # type: ignore[arg-type]
    )
    r3 = broken_fetcher.fetch("VedMKhkkIcU", ["de"])
    assert r3.provider == "youtube-transcript-api-direct"
    assert live_calls == 2


def test_decode_rejects_corrupt_payload() -> None:
    with pytest.raises(TranscriptCacheError):
        decode_transcript_xz(base64.b64decode("bm90LXh6"))


def test_count_archived_counts_only_transcript_xz_blobs() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/git/trees/main")
        return httpx.Response(
            200,
            json={
                "tree": [
                    {"path": "README.md", "type": "blob"},
                    {"path": "transcripts", "type": "tree"},
                    {"path": "transcripts/f", "type": "tree"},
                    {"path": "transcripts/f/fqUX8m6BqkA.json.xz", "type": "blob"},
                    {"path": "transcripts/7/7HxkY_QPg7U.json.xz", "type": "blob"},
                    {"path": "transcripts/7/notes.txt", "type": "blob"},
                ]
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = TranscriptCacheClient(
        token="test-pat",
        repo="Hlbkomer/YouTube-Transcripts-Private",
        http_client=http,
    )
    assert client.count_archived() == 2
