"""Video eligibility filters: duration parsing, existing chapter detection, and age checks."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from better_chapters.models import VideoMetadata, VideoStatus

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)

# Matches timestamps like 0:00, 00:00, 1:23:45, (00:15), [1:02:03] at line start or separated by spaces
_TIMESTAMP_LINE_RE = re.compile(
    r"(?:^|[\s(\[-])(?P<ts>(?:\d{1,2}:)?[0-5]?\d:[0-5]\d)(?:[\s)\]-]|$)"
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


def _timestamp_to_seconds(ts: str) -> int:
    parts = [int(p) for p in ts.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return -1


def description_has_chapters(description: str) -> bool:
    """Return True if the video description already contains chapters/timestamps.

    Matches both:
    - Official YouTube chapters (>= 3 ascending timestamps starting at 0:00)
    - Informal timestamp lists (>= 4 ascending timestamps on separate lines)
    """
    if not description:
        return False

    line_timestamps: list[int] = []
    for line in description.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _TIMESTAMP_LINE_RE.search(stripped)
        if not match:
            continue
        secs = _timestamp_to_seconds(match.group("ts"))
        if secs >= 0:
            line_timestamps.append(secs)

    if len(line_timestamps) < 3:
        return False

    # Find longest strictly ascending subsequence/run (handles descriptions with random times above/below)
    best_run: list[int] = []
    current_run: list[int] = []
    for secs in line_timestamps:
        if not current_run or secs > current_run[-1]:
            current_run.append(secs)
        else:
            if len(current_run) > len(best_run):
                best_run = current_run
            current_run = [secs]
    if len(current_run) > len(best_run):
        best_run = current_run

    # Official YouTube chapters start at 0:00 and need at least 3 entries
    if len(best_run) >= 3 and best_run[0] == 0:
        return True

    # Informal chapter list in description even if creator skipped 0:00
    return len(best_run) >= 4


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

    if description_has_chapters(video.description):
        return (
            False,
            VideoStatus.SKIPPED_HAS_CHAPTERS,
            "Video description already contains chapters/timestamps.",
        )

    return True, None, "Eligible for chapter generation."
