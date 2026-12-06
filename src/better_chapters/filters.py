"""Video eligibility filters: duration parsing and age/livestream checks."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from better_chapters.models import VideoMetadata, VideoStatus

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def parse_iso8601_duration(duration: str) -> int:
    """Parse a YouTube ISO-8601 duration string (e.g. 'PT2H41M8S') into total seconds."""
    if not duration:
        return 0
    match = _ISO_DURATION_RE.match(duration.strip())
    if not match:
        return 0
    days = int(match.group("days") or 0)
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def check_video_eligibility(
    video: VideoMetadata,
    *,
    min_duration_minutes: int,
    max_age_hours: int,
    now: datetime | None = None,
) -> tuple[bool, VideoStatus | None, str]:
    """Determine if a video should have chapters generated.

    Returns (is_eligible, non_eligible_status, reason).
    """
    current_time = now or datetime.now(UTC)

    if video.live_broadcast_content in ("live", "upcoming"):
        return (
            False,
            VideoStatus.PENDING_LIVE,
            f"Video is currently '{video.live_broadcast_content}'; will re-check later.",
        )

    published = video.published_at
    if published.tzinfo is None:
        published = published.replace(tzinfo=UTC)

    age = current_time - published
    if age > timedelta(hours=max_age_hours):
        return (
            False,
            VideoStatus.SKIPPED_TOO_OLD,
            f"Video is {age.total_seconds() / 3600:.1f}h old (limit: {max_age_hours}h).",
        )

    min_seconds = min_duration_minutes * 60
    if video.duration_seconds < min_seconds:
        return (
            False,
            VideoStatus.SKIPPED_TOO_SHORT,
            f"Duration {video.duration_seconds}s is below minimum {min_seconds}s.",
        )

    return True, None, "Eligible for chapter generation."
