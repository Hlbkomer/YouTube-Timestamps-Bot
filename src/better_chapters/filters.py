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


_REGION_ALLOWLIST_MAX_COUNTRIES = 100
_REGION_BLOCKLIST_THRESHOLD = 50


def is_region_restricted(video: VideoMetadata) -> tuple[bool, str]:
    """Return (True, reason) if a video is heavily geo-locked (e.g. US-only cable TV uploads)."""
    if video.region_allowed and len(video.region_allowed) < _REGION_ALLOWLIST_MAX_COUNTRIES:
        sample = ", ".join(video.region_allowed[:5])
        suffix = "..." if len(video.region_allowed) > 5 else ""
        return (
            True,
            f"Video is region-restricted to {len(video.region_allowed)} countries ({sample}{suffix}).",
        )
    if len(video.region_blocked) >= _REGION_BLOCKLIST_THRESHOLD:
        return (
            True,
            f"Video is region-blocked in {len(video.region_blocked)} countries.",
        )
    return False, ""


def check_video_eligibility(
    video: VideoMetadata,
    *,
    min_duration_minutes: int,
    max_age_hours: int,
    skip_livestreams: bool = False,
    now: datetime | None = None,
) -> tuple[bool, VideoStatus | None, str]:
    """Determine if a video should have chapters generated.

    Returns (is_eligible, non_eligible_status, reason).
    """
    current_time = now or datetime.now(UTC)

    if skip_livestreams and (
        video.live_broadcast_content in ("live", "upcoming") or video.was_livestream
    ):
        return (
            False,
            VideoStatus.SKIPPED_LIVESTREAM,
            "Channel is configured to skip livestreams and livestream VODs.",
        )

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

    restricted, reason = is_region_restricted(video)
    if restricted:
        return False, VideoStatus.SKIPPED_REGION_RESTRICTED, reason

    return True, None, "Eligible for chapter generation."
