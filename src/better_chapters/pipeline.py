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
    Chapter,
    FeedEntry,
    SharedChaptersRecord,
    VideoMetadata,
    VideoStatus,
)
from better_chapters.shared_chapters import (
    SharedChaptersClient,
    SharedChaptersError,
    build_shared_record,
    shared_record_to_chapters,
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
    shared_published: list[str] = field(default_factory=list)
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
        shared_chapters_client: SharedChaptersClient | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.state = state_store or StateStore(settings.state_file_path)
        self.youtube = youtube_client or YouTubeClient(settings)
        self.transcripts = transcript_fetcher or build_transcript_fetcher(settings)
        self._generator = chapter_generator
        if shared_chapters_client is not None:
            self.shared_chapters: SharedChaptersClient | None = shared_chapters_client
        elif settings.has_shared_chapters:
            self.shared_chapters = SharedChaptersClient(
                token=settings.shared_chapters_token,
                repo=settings.shared_chapters_repo,
                branch=settings.shared_chapters_branch,
                http_client=http_client,
            )
        else:
            self.shared_chapters = None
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

    def _retry_pending_publishes(self, *, now: datetime, summary: RunSummary) -> None:
        """Retry publishing saved chapter payloads without calling Gemini again."""
        if self.settings.dry_run or self.shared_chapters is None:
            return

        pending_recs = [
            rec
            for rec in self.state.get_retryable_videos()
            if rec.status == VideoStatus.PENDING_PUBLISH and rec.pending_publish is not None
        ]
        for rec in pending_recs:
            assert rec.pending_publish is not None
            try:
                self.shared_chapters.publish(rec.pending_publish)
            except (SharedChaptersError, httpx.HTTPError) as exc:
                logger.warning(
                    "Retry publish to shared chapters failed for %s: %s", rec.video_id, exc
                )
                self.state.upsert_video(
                    video_id=rec.video_id,
                    channel_id=rec.channel_id,
                    channel_name=rec.channel_name,
                    title=rec.title,
                    published_at=rec.published_at,
                    status=VideoStatus.PENDING_PUBLISH,
                    note=f"Shared publish retry failed: {exc}",
                    increment_retry=True,
                    now=now,
                )
                summary.pending_retry.append(rec.video_id)
                continue

            final_status = (
                VideoStatus.POSTED if rec.comment_id else VideoStatus.SKIPPED_COMMENTS_DISABLED
            )
            self.state.upsert_video(
                video_id=rec.video_id,
                channel_id=rec.channel_id,
                channel_name=rec.channel_name,
                title=rec.title,
                published_at=rec.published_at,
                status=final_status,
                shared_published=True,
                clear_pending_publish=True,
                note=f"Posted {len(rec.pending_publish.chapters)} chapters (shared retry succeeded).",
                now=now,
            )
            self.state.save()
            if final_status == VideoStatus.POSTED:
                self.state.write_posted_markdown(self.settings.posted_log_path)
            summary.shared_published.append(rec.video_id)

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

        # 0. Retry any saved shared-library publishes without calling Gemini again
        self._retry_pending_publishes(now=current_time, summary=summary)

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
            if pending.status == VideoStatus.PENDING_PUBLISH:
                continue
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

            # 4. Check shared chapters library first to avoid unnecessary transcript/Gemini calls
            reused_shared_record: SharedChaptersRecord | None = None
            chapters: list[Chapter] | None = None
            transcript_provider_name: str | None = None

            if self.shared_chapters is not None:
                try:
                    existing_shared = self.shared_chapters.get_existing(video.video_id)
                except (SharedChaptersError, httpx.HTTPError) as exc:
                    logger.warning(
                        "Failed checking shared chapters for %s (%s); falling back to generation.",
                        video.video_id,
                        exc,
                    )
                    existing_shared = None

                if existing_shared is not None:
                    reused_shared_record = existing_shared[0]
                    chapters = shared_record_to_chapters(reused_shared_record)
                    transcript_provider_name = "shared-chapters"
                    logger.info(
                        "Reusing %d existing shared chapters for %s from %s.",
                        len(chapters),
                        video.video_id,
                        self.settings.shared_chapters_repo,
                    )

            generated_at: datetime | None = None
            if chapters is None:
                # Fetch transcript
                try:
                    transcript = self.transcripts.fetch(video.video_id, languages=channel.languages)
                    transcript_provider_name = transcript.provider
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
                    logger.warning(
                        "Transcript permanently unavailable for %s: %s", video.video_id, exc
                    )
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
                    generated_at = utc_now()
                except (ChapterGenerationError, Exception) as exc:
                    logger.exception("Chapter generation failed for %s", video.video_id)
                    self.state.upsert_video(
                        video_id=video.video_id,
                        channel_id=channel.channel_id,
                        channel_name=channel.name,
                        title=video.title,
                        published_at=video.published_at,
                        status=VideoStatus.FAILED,
                        transcript_provider=transcript_provider_name,
                        note=f"Generation failed: {exc}",
                        increment_retry=True,
                        now=current_time,
                    )
                    summary.failed.append(video.video_id)
                    continue

            try:
                comment_text = format_chapters_comment(chapters)
            except ChapterGenerationError as exc:
                logger.exception("Chapter formatting failed for %s", video.video_id)
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.FAILED,
                    transcript_provider=transcript_provider_name,
                    note=f"Formatting failed: {exc}",
                    increment_retry=True,
                    now=current_time,
                )
                summary.failed.append(video.video_id)
                continue

            # 6. Post YouTube comment + publish to YouTube-Shared-Chapters (or log in dry-run mode)
            if self.settings.dry_run:
                logger.info(
                    "[DRY RUN] Would post %d chapters on %s (%s) and publish to %s:\n%s",
                    len(chapters),
                    video.video_id,
                    video.title,
                    self.settings.shared_chapters_repo if self.shared_chapters else "(disabled)",
                    comment_text,
                )
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.DRY_RUN,
                    transcript_provider=transcript_provider_name,
                    note=f"Dry-run generated {len(chapters)} chapters.",
                    now=current_time,
                )
                summary.dry_run_generated.append(video.video_id)
                self.state.save()
                continue

            if comments_this_run > 0 and self.settings.comment_delay_seconds > 0:
                time.sleep(self.settings.comment_delay_seconds)

            comment_id: str | None = None
            comments_disabled = False
            comment_failed_exc: Exception | None = None

            try:
                comment_id = self.youtube.post_comment(video.video_id, comment_text)
            except CommentsDisabledError as exc:
                logger.info(
                    "Comments disabled on %s (%s); will still publish to shared chapters.",
                    video.video_id,
                    exc,
                )
                comments_disabled = True
            except QuotaExceededError as exc:
                logger.error("YouTube API quota exceeded: %s", exc)
                self.state.save()
                summary.cap_reached = True
                break
            except Exception as exc:
                logger.exception("Failed posting comment on %s", video.video_id)
                comment_failed_exc = exc

            if comment_id is not None:
                self.state.increment_daily_count(now=current_time)
                comments_this_run += 1
                summary.posted.append(video.video_id)

            # Build & publish shared chapters record (even if comments were disabled)
            shared_published_ok = False
            pending_record: SharedChaptersRecord | None = None
            if self.shared_chapters is not None:
                if reused_shared_record is not None:
                    shared_record = reused_shared_record.model_copy(
                        update={
                            "sourceCommentId": comment_id or reused_shared_record.sourceCommentId
                        }
                    )
                else:
                    shared_record = build_shared_record(
                        video_id=video.video_id,
                        chapters=chapters,
                        generated_at=generated_at or current_time,
                        model=self.settings.gemini_model,
                        search_grounded=self.settings.gemini_enable_search,
                        source_comment_id=comment_id,
                    )

                try:
                    self.shared_chapters.publish(shared_record)
                    shared_published_ok = True
                    summary.shared_published.append(video.video_id)
                except (SharedChaptersError, httpx.HTTPError) as exc:
                    logger.error(
                        "Failed publishing %s to shared chapters (%s); saving payload for retry.",
                        video.video_id,
                        exc,
                    )
                    pending_record = shared_record

            if pending_record is not None:
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.PENDING_PUBLISH,
                    comment_id=comment_id,
                    transcript_provider=transcript_provider_name,
                    shared_published=False,
                    pending_publish=pending_record,
                    note="Saved generated chapters for shared-library publish retry.",
                    increment_retry=True,
                    now=current_time,
                )
                summary.pending_retry.append(video.video_id)
            elif comment_failed_exc is not None:
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.FAILED,
                    transcript_provider=transcript_provider_name,
                    shared_published=shared_published_ok,
                    clear_pending_publish=True,
                    note=f"Post failed: {comment_failed_exc}",
                    increment_retry=True,
                    now=current_time,
                )
                summary.failed.append(video.video_id)
            elif comments_disabled:
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.SKIPPED_COMMENTS_DISABLED,
                    transcript_provider=transcript_provider_name,
                    shared_published=shared_published_ok,
                    clear_pending_publish=True,
                    note=(
                        f"Published {len(chapters)} chapters to shared library; YouTube comments disabled."
                        if shared_published_ok
                        else "YouTube comments disabled."
                    ),
                    now=current_time,
                )
                summary.skipped.append(video.video_id)
            else:
                self.state.upsert_video(
                    video_id=video.video_id,
                    channel_id=channel.channel_id,
                    channel_name=channel.name,
                    title=video.title,
                    published_at=video.published_at,
                    status=VideoStatus.POSTED,
                    comment_id=comment_id,
                    transcript_provider=transcript_provider_name,
                    shared_published=shared_published_ok,
                    clear_pending_publish=True,
                    note=f"Posted {len(chapters)} chapters.",
                    now=current_time,
                )
                self.state.write_posted_markdown(self.settings.posted_log_path)

            self.state.save()

        self.state.save()
        return summary

    def preview_single_video(
        self,
        video_id_or_url: str,
        *,
        languages: list[str] | None = None,
        post: bool = False,
        publish_shared: bool = False,
    ) -> tuple[VideoMetadata, str, str | None, bool]:
        """Generate chapters for one video (optionally posting to YouTube and/or shared chapters)."""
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
        generated_at = utc_now()
        comment_text = format_chapters_comment(chapters)

        existing_rec = self.state.get_video(video_id)
        comment_id: str | None = existing_rec.comment_id if existing_rec else None

        if post:
            comment_id = self.youtube.post_comment(video_id, comment_text)
            self.state.increment_daily_count(now=generated_at)

        shared_published = False
        if publish_shared or (post and self.shared_chapters is not None):
            if self.shared_chapters is None:
                raise SharedChaptersError(
                    "SHARED_CHAPTERS_TOKEN is not configured in environment/.env."
                )
            shared_record = build_shared_record(
                video_id=video_id,
                chapters=chapters,
                generated_at=generated_at,
                model=self.settings.gemini_model,
                search_grounded=self.settings.gemini_enable_search,
                source_comment_id=comment_id,
            )
            self.shared_chapters.publish(shared_record)
            shared_published = True

        if post or shared_published:
            self.state.upsert_video(
                video_id=video.video_id,
                channel_id=video.channel_id,
                channel_name=video.channel_title,
                title=video.title,
                published_at=video.published_at,
                status=VideoStatus.POSTED if comment_id else (existing_rec.status if existing_rec else VideoStatus.DRY_RUN),
                comment_id=comment_id,
                transcript_provider=transcript.provider,
                shared_published=shared_published,
                clear_pending_publish=shared_published,
                note=f"Posted {len(chapters)} chapters." if post else f"Published {len(chapters)} chapters to shared library.",
                now=generated_at,
            )
            self.state.save()
            if post:
                self.state.write_posted_markdown(self.settings.posted_log_path)

        return video, comment_text, comment_id, shared_published
