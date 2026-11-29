"""Persistent JSON state store for tracking processed videos and daily limits."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from better_chapters.models import BotState, SharedChaptersRecord, VideoRecord, VideoStatus


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_date_key(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(UTC).strftime("%Y-%m-%d")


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
        self._prune_old_daily_counts()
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

    def _prune_old_daily_counts(self, keep_days: int = 30) -> None:
        cutoff = (utc_now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
        self.state.daily_counts = {
            day: count for day, count in self.state.daily_counts.items() if day >= cutoff
        }

    def get_video(self, video_id: str) -> VideoRecord | None:
        return self.state.videos.get(video_id)

    def comments_posted_today(self, now: datetime | None = None) -> int:
        return self.state.daily_counts.get(utc_date_key(now), 0)

    def remaining_daily_quota(self, max_per_day: int, now: datetime | None = None) -> int:
        return max(0, max_per_day - self.comments_posted_today(now))

    def increment_daily_count(self, now: datetime | None = None) -> int:
        key = utc_date_key(now)
        new_count = self.state.daily_counts.get(key, 0) + 1
        self.state.daily_counts[key] = new_count
        return new_count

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
            "| Posted (UTC) | Channel | Video | Comment | Details |",
            "| --- | --- | --- | --- | --- |",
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
            note = (rec.note or "").replace("|", "\\|")
            lines.append(
                f"| {ts} | {channel} | [{title}]({video_url}) | {comment_cell} | {note} |"
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
