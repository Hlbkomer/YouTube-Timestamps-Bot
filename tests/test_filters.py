"""Tests for duration parsing, chapter detection, and video eligibility filters."""

from datetime import UTC, datetime, timedelta

from better_chapters.filters import (
    check_video_eligibility,
    description_has_chapters,
    parse_iso8601_duration,
)
from better_chapters.models import VideoMetadata, VideoStatus


def test_parse_iso8601_duration() -> None:
    assert parse_iso8601_duration("PT2H41M8S") == 2 * 3600 + 41 * 60 + 8
    assert parse_iso8601_duration("PT15M") == 900
    assert parse_iso8601_duration("PT45S") == 45
    assert parse_iso8601_duration("P1DT1H") == 86400 + 3600
    assert parse_iso8601_duration("") == 0
    assert parse_iso8601_duration("invalid") == 0


def test_description_has_chapters_official() -> None:
    desc = """
    Subscribe for more!
    0:00 Intro
    12:34 Training Talk
    1:05:10 AI Future
    """
    assert description_has_chapters(desc) is True


def test_description_has_chapters_informal_without_zero() -> None:
    desc = """
    Timestamps:
    (01:15) Opening topic
    (15:40) Second topic
    (42:10) Third topic
    (1:10:00) Wrap up
    """
    assert description_has_chapters(desc) is True


def test_description_has_chapters_false_for_plain_description() -> None:
    desc = """
    Joe sits down with a guest to discuss science, MMA, and history.
    New episodes every Tuesday and Thursday at 1:00 PM.
    Sponsors:
    https://example.com
    """
    assert description_has_chapters(desc) is False


def _make_video(**overrides) -> VideoMetadata:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    defaults = {
        "video_id": "abc12345678",
        "channel_id": "UCzQUP1qoWDoEbmsQxvdjxgQ",
        "channel_title": "PowerfulJRE",
        "title": "Episode #2500",
        "description": "A long conversation without chapters.",
        "published_at": now - timedelta(hours=1),
        "duration_seconds": 7200,
        "live_broadcast_content": "none",
    }
    defaults.update(overrides)
    return VideoMetadata(**defaults)


def test_check_video_eligibility() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    ok, status, _ = check_video_eligibility(
        _make_video(), min_duration_minutes=30, max_age_hours=24, now=now
    )
    assert ok is True
    assert status is None

    ok, status, _ = check_video_eligibility(
        _make_video(live_broadcast_content="live"),
        min_duration_minutes=30,
        max_age_hours=24,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.PENDING_LIVE

    ok, status, _ = check_video_eligibility(
        _make_video(duration_seconds=120),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_TOO_SHORT

    ok, status, _ = check_video_eligibility(
        _make_video(published_at=now - timedelta(hours=48)),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_TOO_OLD

    # Videos that already have creator chapters in the description should still be processed
    ok, status, _ = check_video_eligibility(
        _make_video(description="00:00 Start\n10:00 Mid\n25:00 End"),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is True
    assert status is None
