"""Tests for YouTube-Shared-Chapters client, schema validation, and pipeline retry flow."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from better_chapters.config import Settings
from better_chapters.models import (
    ChannelConfig,
    Chapter,
    TranscriptResult,
    TranscriptSegment,
    VideoMetadata,
    VideoStatus,
)
from better_chapters.pipeline import ChapterPipeline
from better_chapters.shared_chapters import (
    SharedChaptersClient,
    SharedChaptersError,
    build_shared_record,
    serialize_shared_record,
)
from better_chapters.state import StateStore
from better_chapters.transcripts import ChainedTranscriptFetcher
from better_chapters.youtube_client import CommentsDisabledError


def test_build_and_serialize_shared_record_schema() -> None:
    record = build_shared_record(
        video_id="9mFfyMWGKiw",
        chapters=[
            Chapter(timestamp_seconds=0, title="Intro\nLine"),
            Chapter(timestamp_seconds=171, title="Next topic"),
        ],
        generated_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        model="gemini-3.8-flash",
        search_grounded=True,
        source_comment_id="Ug123",
    )
    raw = serialize_shared_record(record)
    parsed = json.loads(raw)

    assert parsed == {
        "schemaVersion": 1,
        "videoId": "9mFfyMWGKiw",
        "chapters": [
            {"startSeconds": 0, "title": "Intro Line"},
            {"startSeconds": 171, "title": "Next topic"},
        ],
        "generatedAt": "2026-11-29T12:00:00Z",
        "model": "gemini-3.8-flash",
        "searchGrounded": True,
        "sourceCommentId": "Ug123",
    }


def test_build_shared_record_rejects_non_increasing() -> None:
    with pytest.raises(SharedChaptersError):
        build_shared_record(
            video_id="9mFfyMWGKiw",
            chapters=[
                Chapter(timestamp_seconds=10, title="First"),
                Chapter(timestamp_seconds=10, title="Duplicate timestamp"),
            ],
        )


def test_shared_chapters_client_publish_idempotent_and_conflict_retry() -> None:
    record = build_shared_record(
        video_id="abc12345678",
        chapters=[
            Chapter(timestamp_seconds=0, title="Start"),
            Chapter(timestamp_seconds=120, title="Second"),
        ],
        generated_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        model="gemini-3.8-flash",
        search_grounded=True,
    )
    expected_text = serialize_shared_record(record)
    stored: dict[str, tuple[str, str]] = {}
    put_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_calls
        if request.method == "GET":
            if "abc12345678" not in stored:
                return httpx.Response(404, json={"message": "Not Found"})
            sha, text = stored["abc12345678"]
            return httpx.Response(
                200,
                json={
                    "sha": sha,
                    "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                },
            )
        if request.method == "PUT":
            put_calls += 1
            if put_calls == 1:
                return httpx.Response(409, json={"message": "sha conflict"})
            payload = json.loads(request.content)
            decoded = base64.b64decode(payload["content"]).decode("utf-8")
            stored["abc12345678"] = ("sha_v1", decoded)
            return httpx.Response(201, json={"content": {"sha": "sha_v1"}})
        raise AssertionError(f"Unexpected method {request.method}")

    client = SharedChaptersClient(
        token="tok",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # First publish retries 409 conflict and succeeds
    assert client.publish(record) is True
    assert put_calls == 2
    assert stored["abc12345678"][1] == expected_text

    # Second publish with identical content skips commit
    assert client.publish(record) is False
    assert put_calls == 2


def test_pipeline_retries_pending_publish_without_regenerating_and_handles_disabled_comments(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    channel = ChannelConfig(name="TestCh", channel_id="UC1234567890123456789012", min_duration_minutes=15)

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns="http://www.w3.org/2005/Atom">'
        f"<entry><yt:videoId>vidPUB000001</yt:videoId><title>Ep 1</title>"
        f"<published>{(now - timedelta(minutes=20)).isoformat().replace('+00:00', 'Z')}</published>"
        '<link rel="alternate" href="https://www.youtube.com/watch?v=vidPUB000001"/></entry>'
        "</feed>"
    )
    rss_http = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=xml)))

    class _DisabledCommentsYT:
        def get_videos_metadata(self, video_ids: list[str]) -> dict[str, VideoMetadata]:
            return {
                "vidPUB000001": VideoMetadata(
                    video_id="vidPUB000001",
                    channel_id=channel.channel_id,
                    channel_title=channel.name,
                    title="Ep 1",
                    description="No chapters.",
                    published_at=now - timedelta(minutes=20),
                    duration_seconds=1800,
                )
            }

        def post_comment(self, video_id: str, comment_text: str) -> str:
            raise CommentsDisabledError("disabled")

    class _CountingTranscript:
        name = "fake"
        calls = 0

        def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
            self.calls += 1
            return TranscriptResult(
                video_id=video_id,
                language="en",
                provider=self.name,
                segments=[
                    TranscriptSegment(start=0.0, duration=30.0, text="Start"),
                    TranscriptSegment(start=600.0, duration=30.0, text="Middle"),
                ],
            )

    class _CountingGenerator:
        calls = 0

        def generate(self, video: VideoMetadata, segments: list[TranscriptSegment]) -> list[Chapter]:
            self.calls += 1
            return [
                Chapter(timestamp_seconds=0, title="Opening Topic"),
                Chapter(timestamp_seconds=600, title="Main Topic"),
            ]

    class _FlakySharedClient:
        def __init__(self) -> None:
            self.should_fail = True
            self.published: list[str] = []

        def get_existing(self, video_id: str):
            return None

        def publish(self, record) -> bool:
            if self.should_fail:
                raise SharedChaptersError("Temporary GitHub outage")
            self.published.append(record.videoId)
            return True

    state_path = tmp_path / "state.json"
    settings = Settings(
        dry_run=False,
        max_comments_per_day=5,
        max_comments_per_run=2,
        comment_delay_seconds=0,
        state_file_path=state_path,
    )
    tr = _CountingTranscript()
    gen = _CountingGenerator()
    shared = _FlakySharedClient()

    pipeline = ChapterPipeline(
        settings,
        state_store=StateStore(state_path),
        youtube_client=_DisabledCommentsYT(),  # type: ignore[arg-type]
        transcript_fetcher=ChainedTranscriptFetcher([tr]),
        chapter_generator=gen,  # type: ignore[arg-type]
        shared_chapters_client=shared,  # type: ignore[arg-type]
        http_client=rss_http,
    )

    # Run 1: comments disabled, shared publish fails -> saved as PENDING_PUBLISH
    s1 = pipeline.run_once(channels=[channel], now=now)
    assert s1.pending_retry == ["vidPUB000001"]
    assert gen.calls == 1
    assert tr.calls == 1

    # Run 2: GitHub recovers -> retries publish WITHOUT calling transcript or Gemini again!
    shared.should_fail = False
    pipeline2 = ChapterPipeline(
        settings,
        state_store=StateStore(state_path),
        youtube_client=_DisabledCommentsYT(),  # type: ignore[arg-type]
        transcript_fetcher=ChainedTranscriptFetcher([tr]),
        chapter_generator=gen,  # type: ignore[arg-type]
        shared_chapters_client=shared,  # type: ignore[arg-type]
        http_client=rss_http,
    )
    s2 = pipeline2.run_once(channels=[channel], now=now + timedelta(minutes=15))
    assert s2.shared_published == ["vidPUB000001"]
    assert gen.calls == 1  # NOT regenerated!
    assert tr.calls == 1  # NOT re-fetched!

    rec = StateStore(state_path).get_video("vidPUB000001")
    assert rec is not None
    assert rec.shared_published is True
    assert rec.pending_publish is None
    assert rec.status == VideoStatus.SKIPPED_COMMENTS_DISABLED


def test_shared_record_to_chapters_truncates_long_titles() -> None:
    from better_chapters.models import SharedChapterEntry, SharedChaptersRecord
    from better_chapters.shared_chapters import shared_record_to_chapters

    rec = SharedChaptersRecord(
        videoId="abc12345678",
        chapters=[
            SharedChapterEntry(startSeconds=0, title="Intro"),
            SharedChapterEntry(startSeconds=120, title="A" * 180),
        ],
    )
    chapters = shared_record_to_chapters(rec)
    assert len(chapters) == 2
    assert len(chapters[1].title) == 100

