"""Core data models for Better Chapters."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class VideoStatus(StrEnum):
    """Lifecycle states for a tracked YouTube video."""

    SEEDED = "seeded"
    PENDING_LIVE = "pending_live"
    PENDING_TRANSCRIPT = "pending_transcript"
    PENDING_PUBLISH = "pending_publish"
    POSTED = "posted"
    DRY_RUN = "dry_run"
    SKIPPED_TOO_OLD = "skipped_too_old"
    SKIPPED_TOO_SHORT = "skipped_too_short"
    SKIPPED_HAS_CHAPTERS = "skipped_has_chapters"
    SKIPPED_COMMENTS_DISABLED = "skipped_comments_disabled"
    SKIPPED_NO_TRANSCRIPT = "skipped_no_transcript"
    FAILED = "failed"


TERMINAL_STATUSES: frozenset[VideoStatus] = frozenset(
    {
        VideoStatus.SEEDED,
        VideoStatus.POSTED,
        VideoStatus.SKIPPED_TOO_OLD,
        VideoStatus.SKIPPED_TOO_SHORT,
        VideoStatus.SKIPPED_HAS_CHAPTERS,
        VideoStatus.SKIPPED_COMMENTS_DISABLED,
        VideoStatus.SKIPPED_NO_TRANSCRIPT,
    }
)


class ChannelConfig(BaseModel):
    """A single YouTube channel to monitor."""

    name: str
    channel_id: str
    enabled: bool = True
    min_duration_minutes: int | None = None
    languages: list[str] = Field(default_factory=lambda: ["en"])


class ChannelsFile(BaseModel):
    """Top-level schema for config/channels.yaml."""

    defaults: dict[str, object] = Field(default_factory=dict)
    channels: list[ChannelConfig] = Field(default_factory=list)


class FeedEntry(BaseModel):
    """Lightweight video entry parsed from a YouTube Atom RSS feed."""

    video_id: str
    channel_id: str
    channel_name: str
    title: str
    published_at: datetime
    url: str


class VideoMetadata(BaseModel):
    """Detailed video metadata from YouTube Data API videos.list."""

    video_id: str
    channel_id: str
    channel_title: str
    title: str
    description: str
    published_at: datetime
    duration_seconds: int
    live_broadcast_content: str = "none"  # "none", "live", "upcoming"
    default_language: str | None = None
    default_audio_language: str | None = None


class TranscriptSegment(BaseModel):
    """A single timed transcript cue."""

    start: float
    duration: float
    text: str


class TranscriptResult(BaseModel):
    """Fetched transcript plus provenance metadata."""

    video_id: str
    language: str
    provider: str
    segments: list[TranscriptSegment]


class Chapter(BaseModel):
    """A single YouTube video chapter."""

    timestamp_seconds: int = Field(ge=0, description="Start time in whole seconds.")
    title: str = Field(min_length=1, max_length=100, description="Concise chapter title.")


class ChapterListResponse(BaseModel):
    """Structured response schema returned by Gemini."""

    chapters: list[Chapter] = Field(min_length=3)


class SharedChapterEntry(BaseModel):
    """Single chapter item matching YouTube-Shared-Chapters schemaVersion 1."""

    startSeconds: int = Field(ge=0, le=359999)
    title: str = Field(min_length=1, max_length=300)


class SharedChaptersRecord(BaseModel):
    """Record stored at chapters/<videoId>.json in YouTube-Shared-Chapters."""

    schemaVersion: int = 1
    videoId: str
    chapters: list[SharedChapterEntry] = Field(min_length=2, max_length=300)
    generatedAt: str | None = None
    model: str | None = None
    searchGrounded: bool | None = None
    sourceCommentId: str | None = None


class VideoRecord(BaseModel):
    """Persistent state record for a single video."""

    video_id: str
    channel_id: str
    channel_name: str
    title: str
    published_at: datetime
    status: VideoStatus
    updated_at: datetime
    first_seen_at: datetime
    retry_count: int = 0
    comment_id: str | None = None
    transcript_provider: str | None = None
    shared_published: bool = False
    pending_publish: SharedChaptersRecord | None = None
    note: str | None = None


class BotState(BaseModel):
    """Persistent JSON state stored between runs."""

    version: int = 1
    daily_counts: dict[str, int] = Field(default_factory=dict)
    videos: dict[str, VideoRecord] = Field(default_factory=dict)
