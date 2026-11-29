"""End-to-end pipeline tests covering seeding, dry-run, retries, and daily/run caps."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from better_chapters.config import Settings
from better_chapters.models import (
    ChannelConfig,
    Chapter,
    TranscriptResult,
    TranscriptSegment,
    VideoMetadata,
    VideoStatus,
)
from better_chapters.pipeline import ChapterPipeline, extract_video_id
from better_chapters.state import StateStore
from better_chapters.transcripts import ChainedTranscriptFetcher, TranscriptNotReadyError


def _rss_xml(videos: list[tuple[str, str, datetime]]) -> str:
    entries = []
    for vid, title, pub in videos:
        entries.append(
            f"""
            <entry>
              <yt:videoId>{vid}</yt:videoId>
              <title>{title}</title>
              <published>{pub.isoformat().replace("+00:00", "Z")}</published>
              <link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/>
            </entry>
            """
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns="http://www.w3.org/2005/Atom">'
        + "".join(entries)
        + "</feed>"
    )


class _FakeYouTubeClient:
    def __init__(self, metadata: dict[str, VideoMetadata]) -> None:
        self.metadata = metadata
        self.posted_comments: list[tuple[str, str]] = []

    def get_videos_metadata(self, video_ids: list[str]) -> dict[str, VideoMetadata]:
        return {vid: self.metadata[vid] for vid in video_ids if vid in self.metadata}

    def post_comment(self, video_id: str, comment_text: str) -> str:
        self.posted_comments.append((video_id, comment_text))
        return f"comment_{len(self.posted_comments)}"


class _FakeTranscriptProvider:
    name = "fake-transcript"

    def __init__(self, ready_ids: set[str]) -> None:
        self.ready_ids = ready_ids

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        if video_id not in self.ready_ids:
            raise TranscriptNotReadyError("Captions still processing")
        return TranscriptResult(
            video_id=video_id,
            language="en",
            provider=self.name,
            segments=[
                TranscriptSegment(start=0.0, duration=30.0, text="Welcome to the show"),
                TranscriptSegment(start=600.0, duration=30.0, text="Middle topic"),
                TranscriptSegment(start=1800.0, duration=30.0, text="Final topic"),
            ],
        )


class _FakeGenerator:
    def generate(self, video: VideoMetadata, segments: list[TranscriptSegment]) -> list[Chapter]:
        return [
            Chapter(timestamp_seconds=0, title="Intro"),
            Chapter(timestamp_seconds=600, title="Middle Topic"),
            Chapter(timestamp_seconds=1800, title="Final Topic"),
        ]


def test_extract_video_id() -> None:
    assert extract_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s") == "dQw4w9WgXcQ"
    assert extract_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"


def test_pipeline_dry_run_then_live_with_retry_and_caps(tmp_path: Path) -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    channel = ChannelConfig(
        name="PowerfulJRE",
        channel_id="UCzQUP1qoWDoEbmsQxvdjxgQ",
        min_duration_minutes=30,
    )

    xml = _rss_xml(
        [
            ("vidNEW000001", "Fresh Episode 1", now - timedelta(minutes=20)),
            ("vidNEW000002", "Fresh Episode 2", now - timedelta(minutes=40)),
            ("vidSHORT0003", "Short Clip", now - timedelta(minutes=15)),
            ("vidOLD000004", "Old Episode", now - timedelta(hours=72)),
        ]
    )
    http_client = httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(200, text=xml)))

    meta = {
        "vidNEW000001": VideoMetadata(
            video_id="vidNEW000001",
            channel_id=channel.channel_id,
            channel_title=channel.name,
            title="Fresh Episode 1",
            description="No chapters here.",
            published_at=now - timedelta(minutes=20),
            duration_seconds=5400,
        ),
        "vidNEW000002": VideoMetadata(
            video_id="vidNEW000002",
            channel_id=channel.channel_id,
            channel_title=channel.name,
            title="Fresh Episode 2",
            description="No chapters here either.",
            published_at=now - timedelta(minutes=40),
            duration_seconds=7200,
        ),
        "vidSHORT0003": VideoMetadata(
            video_id="vidSHORT0003",
            channel_id=channel.channel_id,
            channel_title=channel.name,
            title="Short Clip",
            description="Short clip.",
            published_at=now - timedelta(minutes=15),
            duration_seconds=300,
        ),
    }

    state_path = tmp_path / "state.json"
    yt = _FakeYouTubeClient(meta)
    transcript_provider = _FakeTranscriptProvider(ready_ids={"vidNEW000002"})
    fetcher = ChainedTranscriptFetcher([transcript_provider])

    # Run 1: DRY RUN — vidNEW000001 pending transcript, vidNEW000002 dry-run generated, short/old skipped
    dry_settings = Settings(
        dry_run=True,
        max_comments_per_day=5,
        max_comments_per_run=1,
        comment_delay_seconds=0,
        shared_chapters_token="",
        state_file_path=state_path,
        posted_log_path=tmp_path / "POSTED_COMMENTS.md",
    )
    pipeline = ChapterPipeline(
        dry_settings,
        state_store=StateStore(state_path),
        youtube_client=yt,  # type: ignore[arg-type]
        transcript_fetcher=fetcher,
        chapter_generator=_FakeGenerator(),  # type: ignore[arg-type]
        http_client=http_client,
    )
    s1 = pipeline.run_once(channels=[channel], now=now)
    assert s1.dry_run_generated == ["vidNEW000002"]
    assert s1.pending_retry == ["vidNEW000001"]
    assert set(s1.skipped) == {"vidSHORT0003", "vidOLD000004"}
    assert yt.posted_comments == []

    # Run 2: LIVE with max_comments_per_run=1; now vidNEW000001 transcript is ready!
    transcript_provider.ready_ids.add("vidNEW000001")
    live_settings = dry_settings.model_copy(update={"dry_run": False, "max_comments_per_run": 1})
    pipeline_live = ChapterPipeline(
        live_settings,
        state_store=StateStore(state_path),
        youtube_client=yt,  # type: ignore[arg-type]
        transcript_fetcher=fetcher,
        chapter_generator=_FakeGenerator(),  # type: ignore[arg-type]
        http_client=http_client,
    )
    s2 = pipeline_live.run_once(channels=[channel], now=now + timedelta(minutes=15))
    # Newest eligible video posted first, second deferred due to max_comments_per_run=1
    assert s2.posted == ["vidNEW000001"]
    assert s2.cap_reached is True
    assert len(yt.posted_comments) == 1
    assert "00:00 Intro" in yt.posted_comments[0][1]

    # Run 3: Next cron run picks up deferred vidNEW000002 and never re-posts vidNEW000001
    s3 = pipeline_live.run_once(channels=[channel], now=now + timedelta(minutes=30))
    assert s3.posted == ["vidNEW000002"]
    assert len(yt.posted_comments) == 2

    reloaded = StateStore(state_path)
    assert reloaded.comments_posted_today(now) == 2
    assert reloaded.get_video("vidNEW000001").status == VideoStatus.POSTED  # type: ignore[union-attr]
    assert reloaded.get_video("vidNEW000002").status == VideoStatus.POSTED  # type: ignore[union-attr]
