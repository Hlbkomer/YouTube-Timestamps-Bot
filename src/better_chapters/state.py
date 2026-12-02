"""Persistent JSON state store for tracking processed videos, budgets, and analytics."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from better_chapters.models import (
    BOT_NAME,
    USER_OWNER,
    BotState,
    ChannelsFile,
    SharedChaptersRecord,
    VideoRecord,
    VideoStatus,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.state.model_dump(mode="json")
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(serialized)
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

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
        now: datetime | None = None,
    ) -> None:
        self.state.shadowban_detected = detected
        self.state.shadowban_checked_at = now or utc_now()
        self.state.shadowban_note = note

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
        clear_pending_publish: bool = False,
        increment_retry: bool = False,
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
        elif pending_publish is not None:
            resolved_pending = pending_publish
        else:
            resolved_pending = existing.pending_publish if existing else None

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
            like_count=existing.like_count if existing else None,
            reply_count=existing.reply_count if existing else None,
            metrics_updated_at=existing.metrics_updated_at if existing else None,
            publicly_visible=existing.publicly_visible if existing else None,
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

    def write_posted_markdown(self, path: Path) -> None:
        """Render a clean Markdown table of all posted comments sorted newest-first."""
        posted = [
            rec for rec in self.state.videos.values() if rec.status == VideoStatus.POSTED
        ]
        posted.sort(key=lambda rec: rec.updated_at, reverse=True)

        lines = [
            "# Posted Comments",
            "",
            f"Total posted: **{len(posted)}**",
            "",
            "| Posted (UTC) | Channel | Video | Comment | Likes | Details |",
            "| --- | --- | --- | --- | --- | --- |",
        ]

        for rec in posted:
            ts = rec.updated_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
            channel = rec.channel_name.replace("|", "\\|")
            title = rec.title.replace("|", "\\|")
            video_url = f"https://www.youtube.com/watch?v={rec.video_id}"
            if rec.comment_id:
                comment_url = f"{video_url}&lc={rec.comment_id}"
                comment_cell = f"[View comment]({comment_url})"
            else:
                comment_cell = "—"
            likes_cell = str(rec.like_count) if rec.like_count is not None else "—"
            note = (rec.note or "").replace("|", "\\|")
            lines.append(
                f"| {ts} | {channel} | [{title}]({video_url}) | {comment_cell} | {likes_cell} | {note} |"
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def write_channels_markdown(self, path: Path, channels_file: ChannelsFile) -> None:
        """Render a readable Markdown roster grouped by Added by You vs El Chapo Boto."""
        user_channels = [ch for ch in channels_file.channels if not ch.is_bot_channel]
        bot_channels = [ch for ch in channels_file.channels if ch.is_bot_channel]

        canary_label = (
            "PAUSED (shadowban alert)"
            if self.state.shadowban_detected
            else "Healthy"
        )
        lines = [
            "# Watched Channels",
            "",
            f"- **Added by You (`{USER_OWNER}`):** {len(user_channels)} (VIP — always gets comments)",
            f"- **Added by El Chapo Boto (`{BOT_NAME}`):** {len(bot_channels)} (smart comment pool)",
            f"- **Rejected / blocked:** {len(channels_file.rejected_channels)}",
            f"- **Comment Canary:** {canary_label}",
            "",
        ]

        def _render_table(heading: str, items: list) -> None:
            lines.append(f"## {heading}")
            lines.append("")
            if not items:
                lines.append("_None yet._")
                lines.append("")
                return
            lines.append(
                "| Channel | Status | Mode | Category | Min Len | Posted | DB-Only | Avg Likes | Last Posted (UTC) |"
            )
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
            for ch in items:
                stats = self.channel_engagement_stats(ch.channel_id)
                safe_name = ch.name.replace("|", "\\|")
                ch_url = f"https://www.youtube.com/channel/{ch.channel_id}"
                status_str = "Active" if ch.enabled else "Paused"
                mode_str = str(ch.comment_mode)
                cat_str = ch.category or "—"
                min_len = f"{ch.min_duration_minutes or 15}m"
                avg_likes = f"{stats.avg_likes:.1f}" if stats.checked_comments else "—"
                last_ts = (
                    stats.last_posted_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
                    if stats.last_posted_at
                    else "—"
                )
                lines.append(
                    f"| [{safe_name}]({ch_url}) | {status_str} | `{mode_str}` | {cat_str} | "
                    f"{min_len} | {stats.posted_count} | {stats.db_only_count} | {avg_likes} | {last_ts} |"
                )
            lines.append("")

        _render_table("Added by You (VIP Priority)", user_channels)
        _render_table("Added by El Chapo Boto (Smart Pool)", bot_channels)

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
