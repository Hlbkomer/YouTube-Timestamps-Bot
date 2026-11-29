"""End-to-end Better Chapters pipeline orchestrator."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from better_chapters.chapters import (
    ChapterGenerationError,
    GeminiChapterGenerator,
    format_chapters_comment,
)
from better_chapters.config import Settings, load_channels
from better_chapters.filters import check_video_eligibility
from better_chapters.models import (
    TERMINAL_STATUSES,
    ChannelConfig,
    FeedEntry,
    VideoMetadata,
    VideoStatus,
)
from better_chapters.state import StateStore, utc_now
from better_chapters.transcripts import (
    ChainedTranscriptFetcher,
    TranscriptBlockedError,
    TranscriptNotReadyError,
    TranscriptUnavailableError,
    build_transcript_fetcher,
)
from better_chapters.watcher import fetch_channel_feed
from better_chapters.youtube_client import (
    CommentsDisabledError,
    QuotaExceededError,
    YouTubeClient,
)

logger = logging.getLogger(__name__)

_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/)?([A-Za-z0-9_-]{11})(?:[?&/#]|$)")


def extract_video_id(video_id_or_url: str) -> str:
    """Extract an 11-character YouTube video ID from a raw ID or URL."""
    raw = video_id_or_url.strip()
    if len(raw) == 11 and re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        return raw
    match = _VIDEO_ID_RE.search(raw)
    if not match:
        raise ValueError(f"Could not extract a valid YouTube video ID from '{video_id_or_url}'")
    return match.group(1)


@dataclass
class RunSummary:
    """Counters and outcomes from a single pipeline execution."""

    channels_checked: int = 0
    feed_errors: int = 0
    candidates_evaluated: int = 0
    posted: list[str] = field(default_factory=list)
    dry_run_generated: list[str] = field(default_factory=list)
    pending_retry: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    cap_reached: bool = False


class ChapterPipeline:
    """Coordinates RSS watching, filtering, transcript fetching, Gemini generation, and posting."""

    def __init__(
        self,
        settings: Settings,
        *,
        state_store: StateStore | None = None,
        youtube_client: YouTubeClient | None = None,
        transcript_fetcher: ChainedTranscriptFetcher | None = None,
        chapter_generator: GeminiChapterGenerator | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.state = state_store or StateStore(settings.state_file_path)
        self.youtube = youtube_client or YouTubeClient(settings)
        self.transcripts = transcript_fetcher or build_transcript_fetcher(settings)
        self._generator = chapter_generator
        self.http_client = http_client

    @property
    def generator(self) -> GeminiChapterGenerator:
        if self._generator is None:
            self._generator = GeminiChapterGenerator(
                api_key=self.settings.gemini_api_key,
                model=self.settings.gemini_model,
                enable_search=self.settings.gemini_enable_search,
            )
        return self._generator

    def seed_channels(self, channels: list[ChannelConfig] | None = None) -> int:
        """Mark all current RSS videos as SEEDED so new channels don't get old comments."""
        watched = channels if channels is not None else load_channels(
            self.settings.channels_config_path, self.settings.min_duration_minutes
        )
        now = utc_now()
        seeded_count = 0

        for channel in watched:
            try:
                entries = fetch_channel_feed(channel, http_client=self.http_client)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to fetch feed for %s (%s): %s", channel.name, channel.channel_id, exc)
                continue

            for entry in entries:
                if self.state.get_video(entry.video_id) is not None:
                    continue
                self.state.upsert_video(
                    video_id=entry.video_id,
                    channel_id=entry.channel_id,
                    channel_name=entry.channel_name,
                    title=entry.title,
                    published_at=entry.published_at,
                    status=VideoStatus.SEEDED,
                    note="Seeded existing feed entry.",
                    now=now,
                )
                seeded_count += 1

        self.state.save()
        logger.info("Seeded %d existing videos across %d channels.", seeded_count, len(watched))
        return seeded_count

    def run_once(
        self,
        *,
        channels: list[ChannelConfig] | None = None,
        now: datetime | None = None,
    ) -> RunSummary:
        """Run one complete check-and-post cycle across all configured channels."""
        current_time = now or utc_now()
        watched = channels if channels is not None else load_channels(
            self.settings.channels_config_path, self.settings.min_duration_minutes
        )
        channel_by_id = {ch.channel_id: ch for ch in watched}
        summary = RunSummary()

        # 1. Discover new videos from Atom RSS feeds (0 YouTube API quota)
        candidate_entries: dict[str, tuple[FeedEntry, ChannelConfig]] = {}
        max_age = timedelta(hours=self.settings.max_video_age_hours)

        for channel in watched:
            summary.channels_checked += 1
            try:
                entries = fetch_channel_feed(channel, http_client=self.http_client)
            except Exception as exc:  # noqa: BLE001
                summary.feed_errors += 1
                logger.error(
                    "RSS fetch failed for %s (%s): %s", channel.name, channel.channel_id, exc
                )
                continue

            for entry in entries:
                existing = self.state.get_video(entry.video_id)
                if existing is not None:
                    if existing.status in TERMINAL_STATUSES:
                        continue
                    if self.settings.dry_run and existing.status == VideoStatus.DRY_RUN:
                        continue

                published = entry.published_at
                if published.tzinfo is None:
                    published = published.replace(tzinfo=UTC)

                if existing is None and (current_time - published) > max_age:
                    self.state.upsert_video(
                        video_id=entry.video_id,
                        channel_id=entry.channel_id,
                        channel_name=entry.channel_name,
                        title=entry.title,
                        published_at=published,
                        status=VideoStatus.SKIPPED_TOO_OLD,
                        note=f"Older than {self.settings.max_video_age_hours}h on first discovery.",
                        now=current_time,
                    )
                    summary.skipped.append(entry.video_id)
                    continue

                candidate_entries[entry.video_id] = (entry, channel)

        # 2. Include previously pending videos (waiting for livestream end or auto-captions)
        max_wait = timedelta(hours=self.settings.max_transcript_wait_hours)
        for pending in self.state.get_retryable_videos():
            ch = channel_by_id.get(pending.channel_id)
            if ch is None:
                continue

            if pending.status == VideoStatus.PENDING_TRANSCRIPT:
                first_seen = pending.first_seen_at
                if first_seen.tzinfo is None:
                    first_seen = first_seen.replace(tzinfo=UTC)
                if (current_time - first_seen) > max_wait:
                    self.state.upsert_video(
                        video_id=pending.video_id,
                        channel_id=pending.channel_id,
                        channel_name=pending.channel_name,
                        title=pending.title,
                        published_at=pending.published_at,
                        status=VideoStatus.SKIPPED_NO_TRANSCRIPT,
                        note=f"No transcript appeared within {self.settings.max_transcript_wait_hours}h.",
                        now=current_time,
                    )
                    summary.skipped.append(pending.video_id)
                    continue

            if pending.video_id not in candidate_entries:
                candidate_entries[pending.video_id] = (
                    FeedEntry(
                        video_id=pending.video_id,
                        channel_id=pending.channel_id,
                        channel_name=pending.channel_name,
                        title=pending.title,
                        published_at=pending.published_at,
                        url=f"https://www.youtube.com/watch?v={pending.video_id}",
                    ),
                    ch,
                )

        if not candidate_entries:
            logger.info("No new or pending videos to process.")
            self.state.save()
            return summary

        # 3. Batch-fetch video metadata via YouTube Data API (1 quota unit per 50 videos)
        candidate_ids = list(candidate_entries.keys())
        logger.info("Fetching metadata for %d candidate video(s).", len(candidate_ids))
        metadata_map = self.youtube.get_videos_metadata(candidate_ids)

        # Process newest uploads first for maximum visibility
        ordered_candidates = sorted(
            candidate_entries.values(),
            key=lambda pair: pair[0].published_at,
            reverse=True,
        )

        comments_this_run = 0

        for entry, channel in ordered_candidates:
            summary.candidates_evaluated += 1
            video = metadata_map.get(entry.video_id)
            if video is None:
                logger.warning("Video %s missing from YouTube API response; skipping.", entry.video_id)
                continue

            min_dur = channel.min_duration_minutes or self.settings.min_duration_minutes
            eligible, skip_status, reason = check_video_eligibility(
                video,
                min_duration_minutes=min_dur,
                max_age_hours=self.settings.max_video_age_hours,
                now=current_time,
            )

            if not eligible and skip_status is not None:
                logger.info("Skipping %s (%s): %s", video.video_id, video.title, reason)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=skip_status,
                    note=reason,
                    increment_retry=(skip_status == VideoStatus.PENDING_LIVE),
                    now=current_time,
                )
                if skip_status == VideoStatus.PENDING_LIVE:
                    summary.pending_retry.append(video.video_id)
                else:
                    summary.skipped.append(video.video_id)
                continue

            # Guardrail: enforce daily and per-run comment caps before spending Gemini/YouTube quota
            if not self.settings.dry_run:
                remaining_today = self.state.remaining_daily_quota(
                    self.settings.max_comments_per_day, now=current_time
                )
                if remaining_today <= 0:
                    logger.warning(
                        "Daily comment cap reached (%d/%d). Deferring remaining videos.",
                        self.state.comments_posted_today(current_time),
                        self.settings.max_comments_per_day,
                    )
                    summary.cap_reached = True
                    break
                if comments_this_run >= self.settings.max_comments_per_run:
                    logger.info(
                        "Per-run comment cap reached (%d). Deferring remaining videos to next run.",
                        self.settings.max_comments_per_run,
                    )
                    summary.cap_reached = True
                    break

            # 4. Fetch transcript
            try:
                transcript = self.transcripts.fetch(video.video_id, languages=channel.languages)
            except TranscriptNotReadyError as exc:
                logger.info("Transcript not ready for %s (%s); will retry.", video.video_id, exc)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.PENDING_TRANSCRIPT,
                    note=str(exc),
                    increment_retry=True,
                    now=current_time,
                )
                summary.pending_retry.append(video.video_id)
                continue
            except TranscriptBlockedError as exc:
                logger.error(
                    "All transcript providers blocked for %s (%s). Consider configuring "
                    "SUPADATA_API_KEY or TRANSCRIPT_PROXY_URL.",
                    video.video_id,
                    exc,
                )
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.PENDING_TRANSCRIPT,
                    note=f"Blocked: {exc}",
                    increment_retry=True,
                    now=current_time,
                )
                summary.pending_retry.append(video.video_id)
                continue
            except TranscriptUnavailableError as exc:
                logger.warning("Transcript permanently unavailable for %s: %s", video.video_id, exc)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.SKIPPED_NO_TRANSCRIPT,
                    note=str(exc),
                    now=current_time,
                )
                summary.skipped.append(video.video_id)
                continue

            # 5. Generate and validate chapters via Gemini
            try:
                chapters = self.generator.generate(video, transcript.segments)
                comment_text = format_chapters_comment(chapters)
            except (ChapterGenerationError, Exception) as exc:
                logger.exception("Chapter generation failed for %s", video.video_id)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.FAILED,
                    transcript_provider=transcript.provider,
                    note=f"Generation failed: {exc}",
                    increment_retry=True,
                    now=current_time,
                )
                summary.failed.append(video.video_id)
                continue

            # 6. Post comment (or log in dry-run mode)
            if self.settings.dry_run:
                logger.info(
                    "[DRY RUN] Would post %d chapters on %s (%s):\n%s",
                    len(chapters),
                    video.video_id,
                    video.title,
                    comment_text,
                )
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.DRY_RUN,
                    transcript_provider=transcript.provider,
                    note=f"Dry-run generated {len(chapters)} chapters.",
                    now=current_time,
                )
                summary.dry_run_generated.append(video.video_id)
                self.state.save()
                continue

            if comments_this_run > 0 and self.settings.comment_delay_seconds > 0:
                time.sleep(self.settings.comment_delay_seconds)

            try:
                comment_id = self.youtube.post_comment(video.video_id, comment_text)
            except CommentsDisabledError as exc:
                logger.info("Comments disabled on %s: %s", video.video_id, exc)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.SKIPPED_COMMENTS_DISABLED,
                    transcript_provider=transcript.provider,
                    note=str(exc),
                    now=current_time,
                )
                summary.skipped.append(video.video_id)
                self.state.save()
                continue
            except QuotaExceededError as exc:
                logger.error("YouTube API quota exceeded: %s", exc)
                self.state.save()
                summary.cap_reached = True
                break
            except Exception as exc:
                logger.exception("Failed posting comment on %s", video.video_id)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.FAILED,
                    transcript_provider=transcript.provider,
                    note=f"Post failed: {exc}",
                    increment_retry=True,
                    now=current_time,
                )
                summary.failed.append(video.video_id)
                self.state.save()
                continue

            # Persist immediately after posting to prevent any duplicate comment on crash
            self.state.increment_daily_count(now=current_time)
            self.state.upsert_video(
                video_id=video.video_id,
                channel_id=channel.channel_id,
                channel_name=channel.name,
                title=video.title,
                published_at=video.published_at,
                status=VideoStatus.POSTED,
                comment_id=comment_id,
                transcript_provider=transcript.provider,
                note=f"Posted {len(chapters)} chapters.",
                now=current_time,
            )
            self.state.save()
            self.state.write_posted_markdown(self.settings.posted_log_path)
            comments_this_run += 1
            summary.posted.append(video.video_id)

        self.state.save()
        return summary

    def preview_single_video(
        self,
        video_id_or_url: str,
        *,
        languages: list[str] | None = None,
        post: bool = False,
    ) -> tuple[VideoMetadata, str, str | None]:
        """Generate chapters for one video (works even without YouTube API key for local preview)."""
        video_id = extract_video_id(video_id_or_url)
        video: VideoMetadata | None = None

        if self.settings.has_youtube_oauth or self.settings.youtube_api_key:
            meta_map = self.youtube.get_videos_metadata([video_id])
            video = meta_map.get(video_id)

        transcript = self.transcripts.fetch(video_id, languages=languages or ["en"])

        if video is None:
            est_duration = int(max((s.start + s.duration for s in transcript.segments), default=0))
            video = VideoMetadata(
                video_id=video_id,
                channel_id="",
                channel_title="Unknown Channel",
                title=f"YouTube Video {video_id}",
                description="",
                published_at=utc_now(),
                duration_seconds=est_duration,
            )

        chapters = self.generator.generate(video, transcript.segments)
        comment_text = format_chapters_comment(chapters)

        comment_id: str | None = None
        if post:
            comment_id = self.youtube.post_comment(video_id, comment_text)
            now = utc_now()
            self.state.increment_daily_count(now=now)
            self.state.upsert_video(
                video_id=video.video_id,
                channel_id=video.channel_id,
                channel_name=video.channel_title,
                title=video.title,
                published_at=video.published_at,
                status=VideoStatus.POSTED,
                comment_id=comment_id,
                transcript_provider=transcript.provider,
                note=f"Posted {len(chapters)} chapters.",
                now=now,
            )
            self.state.save()
            self.state.write_posted_markdown(self.settings.posted_log_path)

        return video, comment_text, comment_id
