"""Persistent JSON state store for tracking processed videos, budgets, and analytics."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from better_chapters.models import (
    BotState,
    SharedChaptersRecord,
    VideoRecord,
    VideoStatus,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to path via a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def utc_date_key(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(UTC).strftime("%Y-%m-%d")


def utc_hour_key(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(UTC).strftime("%Y-%m-%dT%H")


@dataclass
class ChannelStats:
    """Aggregated posting and engagement stats for a single channel."""

    posted_count: int = 0
    db_only_count: int = 0
    total_likes: int = 0
    total_replies: int = 0
    checked_comments: int = 0
    avg_likes: float = 0.0
    last_posted_at: datetime | None = None
    zero_like_checked: bool = False


class StateStore:
    """Manages loading, updating, and atomically saving BotState."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.state: BotState = self._load()

    def _load(self) -> BotState:
        if not self.path.exists():
            return BotState()
        raw_text = self.path.read_text(encoding="utf-8").strip()
        if not raw_text:
            return BotState()
        return BotState.model_validate_json(raw_text)

    def save(self) -> None:
        """Atomically persist state as deterministic pretty JSON (git-diff friendly)."""
        self._prune_old_counters()
        payload = self.state.model_dump(mode="json", exclude_none=True)
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        atomic_write_text(self.path, serialized)

    def _prune_old_counters(self, keep_days: int = 30) -> None:
        cutoff = (utc_now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        hour_cutoff = (utc_now() - timedelta(days=3)).strftime("%Y-%m-%dT%H")
        self.state.daily_counts = {
            day: count for day, count in self.state.daily_counts.items() if day >= cutoff
        }
        self.state.daily_chapter_counts = {
            day: count
            for day, count in self.state.daily_chapter_counts.items()
            if day >= cutoff
        }
        self.state.daily_bot_pool_counts = {
            day: count
            for day, count in self.state.daily_bot_pool_counts.items()
            if day >= cutoff
        }
        self.state.daily_bot_pool_chapter_counts = {
            day: count
            for day, count in self.state.daily_bot_pool_chapter_counts.items()
            if day >= cutoff
        }
        self.state.daily_channel_comment_counts = {
            day: counts
            for day, counts in self.state.daily_channel_comment_counts.items()
            if day >= cutoff
        }
        self.state.hourly_comment_counts = {
            hour: count
            for hour, count in self.state.hourly_comment_counts.items()
            if hour >= hour_cutoff
        }

    def get_video(self, video_id: str) -> VideoRecord | None:
        return self.state.videos.get(video_id)

    # --- Comment budget counters ---

    def comments_posted_today(self, now: datetime | None = None) -> int:
        return self.state.daily_counts.get(utc_date_key(now), 0)

    def remaining_daily_quota(self, max_per_day: int, now: datetime | None = None) -> int:
        return max(0, max_per_day - self.comments_posted_today(now))

    def increment_daily_count(self, now: datetime | None = None) -> int:
        key = utc_date_key(now)
        new_count = self.state.daily_counts.get(key, 0) + 1
        self.state.daily_counts[key] = new_count
        return new_count

    def comments_posted_this_hour(self, now: datetime | None = None) -> int:
        return self.state.hourly_comment_counts.get(utc_hour_key(now), 0)

    def increment_hourly_comment_count(self, now: datetime | None = None) -> int:
        key = utc_hour_key(now)
        new_count = self.state.hourly_comment_counts.get(key, 0) + 1
        self.state.hourly_comment_counts[key] = new_count
        return new_count

    def bot_pool_comments_today(self, now: datetime | None = None) -> int:
        return self.state.daily_bot_pool_counts.get(utc_date_key(now), 0)

    def increment_bot_pool_count(self, now: datetime | None = None) -> int:
        key = utc_date_key(now)
        new_count = self.state.daily_bot_pool_counts.get(key, 0) + 1
        self.state.daily_bot_pool_counts[key] = new_count
        return new_count

    def channel_comments_today(self, channel_id: str, now: datetime | None = None) -> int:
        day_map = self.state.daily_channel_comment_counts.get(utc_date_key(now), {})
        return day_map.get(channel_id, 0)

    def increment_channel_comment_count(
        self, channel_id: str, now: datetime | None = None
    ) -> int:
        key = utc_date_key(now)
        day_map = self.state.daily_channel_comment_counts.setdefault(key, {})
        new_count = day_map.get(channel_id, 0) + 1
        day_map[channel_id] = new_count
        return new_count

    def record_comment_posted(
        self,
        *,
        channel_id: str,
        is_bot_channel: bool,
        now: datetime | None = None,
    ) -> None:
        """Increment all comment counters atomically for one posted comment."""
        self.increment_daily_count(now=now)
        self.increment_hourly_comment_count(now=now)
        self.increment_channel_comment_count(channel_id, now=now)
        if is_bot_channel:
            self.increment_bot_pool_count(now=now)

    # --- Chapter generation budget counters ---

    def chapters_generated_today(self, now: datetime | None = None) -> int:
        return self.state.daily_chapter_counts.get(utc_date_key(now), 0)

    def remaining_daily_chapters(self, max_per_day: int, now: datetime | None = None) -> int:
        return max(0, max_per_day - self.chapters_generated_today(now))

    def increment_daily_chapter_count(self, now: datetime | None = None) -> int:
        key = utc_date_key(now)
        new_count = self.state.daily_chapter_counts.get(key, 0) + 1
        self.state.daily_chapter_counts[key] = new_count
        return new_count

    def bot_pool_chapters_today(self, now: datetime | None = None) -> int:
        return self.state.daily_bot_pool_chapter_counts.get(utc_date_key(now), 0)

    def remaining_bot_pool_chapters(
        self, max_per_day: int, now: datetime | None = None
    ) -> int:
        return max(0, max_per_day - self.bot_pool_chapters_today(now))

    def increment_bot_pool_chapter_count(self, now: datetime | None = None) -> int:
        key = utc_date_key(now)
        new_count = self.state.daily_bot_pool_chapter_counts.get(key, 0) + 1
        self.state.daily_bot_pool_chapter_counts[key] = new_count
        return new_count

    # --- Shadowban & engagement analytics ---

    def set_shadowban_status(
        self,
        *,
        detected: bool,
        note: str,
        resumed: bool = False,
        now: datetime | None = None,
    ) -> None:
        ts = now or utc_now()
        self.state.shadowban_detected = detected
        self.state.shadowban_checked_at = ts
        self.state.shadowban_note = note
        if resumed and not detected:
            self.state.shadowban_resumed_at = ts

    def set_runner_pause_flags(
        self,
        *,
        mac_runner_paused: bool | None = None,
        bot_paused: bool | None = None,
    ) -> None:
        if mac_runner_paused is not None:
            self.state.mac_runner_paused = mac_runner_paused
        if bot_paused is not None:
            self.state.bot_paused = bot_paused

    def update_comment_metrics(
        self,
        video_id: str,
        *,
        like_count: int | None = None,
        reply_count: int | None = None,
        publicly_visible: bool | None = None,
        now: datetime | None = None,
    ) -> VideoRecord | None:
        rec = self.state.videos.get(video_id)
        if rec is None:
            return None
        updates: dict[str, object] = {"metrics_updated_at": now or utc_now()}
        if like_count is not None:
            updates["like_count"] = like_count
        if reply_count is not None:
            updates["reply_count"] = reply_count
        if publicly_visible is not None:
            updates["publicly_visible"] = publicly_visible
        updated = rec.model_copy(update=updates)
        self.state.videos[video_id] = updated
        return updated

    def channel_engagement_stats(self, channel_id: str) -> ChannelStats:
        stats = ChannelStats()
        for rec in self.state.videos.values():
            if rec.channel_id != channel_id:
                continue
            if rec.status == VideoStatus.POSTED:
                stats.posted_count += 1
                ts = rec.updated_at
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                if stats.last_posted_at is None or ts > stats.last_posted_at:
                    stats.last_posted_at = ts
                if rec.like_count is not None:
                    stats.checked_comments += 1
                    stats.total_likes += rec.like_count
                if rec.reply_count is not None:
                    stats.total_replies += rec.reply_count
            elif rec.status == VideoStatus.PUBLISHED_DB_ONLY:
                stats.db_only_count += 1

        if stats.checked_comments > 0:
            stats.avg_likes = round(stats.total_likes / stats.checked_comments, 2)
            stats.zero_like_checked = stats.checked_comments >= 3 and stats.total_likes == 0
        return stats

    def upsert_video(
        self,
        *,
        video_id: str,
        channel_id: str,
        channel_name: str,
        title: str,
        published_at: datetime,
        status: VideoStatus,
        note: str | None = None,
        comment_id: str | None = None,
        transcript_provider: str | None = None,
        shared_published: bool | None = None,
        pending_publish: SharedChaptersRecord | None = None,
        pending_target_status: VideoStatus | None = None,
        clear_pending_publish: bool = False,
        increment_retry: bool = False,
        model: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        thoughts_tokens: int | None = None,
        estimated_cost_usd: float | None = None,
        now: datetime | None = None,
    ) -> VideoRecord:
        timestamp = now or utc_now()
        existing = self.state.videos.get(video_id)
        first_seen = existing.first_seen_at if existing else timestamp
        retry_count = existing.retry_count if existing else 0
        if increment_retry:
            retry_count += 1

        resolved_shared = (
            shared_published
            if shared_published is not None
            else (existing.shared_published if existing else False)
        )
        if clear_pending_publish:
            resolved_pending = None
            resolved_pending_target = None
        elif pending_publish is not None:
            resolved_pending = pending_publish
            resolved_pending_target = (
                pending_target_status
                if pending_target_status is not None
                else (existing.pending_target_status if existing else None)
            )
        else:
            resolved_pending = existing.pending_publish if existing else None
            resolved_pending_target = (
                pending_target_status
                if pending_target_status is not None
                else (existing.pending_target_status if existing else None)
            )

        record = VideoRecord(
            video_id=video_id,
            channel_id=channel_id,
            channel_name=channel_name,
            title=title,
            published_at=published_at,
            status=status,
            updated_at=timestamp,
            first_seen_at=first_seen,
            retry_count=retry_count,
            comment_id=comment_id or (existing.comment_id if existing else None),
            transcript_provider=transcript_provider
            or (existing.transcript_provider if existing else None),
            shared_published=resolved_shared,
            pending_publish=resolved_pending,
            pending_target_status=resolved_pending_target,
            like_count=existing.like_count if existing else None,
            reply_count=existing.reply_count if existing else None,
            metrics_updated_at=existing.metrics_updated_at if existing else None,
            publicly_visible=existing.publicly_visible if existing else None,
            model=model or (existing.model if existing else None),
            input_tokens=input_tokens
            if input_tokens is not None
            else (existing.input_tokens if existing else None),
            output_tokens=output_tokens
            if output_tokens is not None
            else (existing.output_tokens if existing else None),
            thoughts_tokens=thoughts_tokens
            if thoughts_tokens is not None
            else (existing.thoughts_tokens if existing else None),
            estimated_cost_usd=estimated_cost_usd
            if estimated_cost_usd is not None
            else (existing.estimated_cost_usd if existing else None),
            note=note,
        )
        self.state.videos[video_id] = record
        return record

    def get_retryable_videos(self) -> list[VideoRecord]:
        """Return videos waiting for a livestream to end, captions to appear, or shared publish retry."""
        retryable = {
            VideoStatus.PENDING_LIVE,
            VideoStatus.PENDING_TRANSCRIPT,
            VideoStatus.PENDING_PUBLISH,
        }
        return [rec for rec in self.state.videos.values() if rec.status in retryable]
