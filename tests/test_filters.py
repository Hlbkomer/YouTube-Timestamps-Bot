"""Tests for duration parsing and video eligibility filters."""

from datetime import UTC, datetime, timedelta

from better_chapters.filters import (
    check_video_eligibility,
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


def test_check_video_eligibility_region_restrictions() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    # US-only cable TV episode -> skipped
    ok, status, reason = check_video_eligibility(
        _make_video(region_allowed=["US"]),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_REGION_RESTRICTED
    assert "1 countries" in reason

    # US + LatAm allowlist -> skipped
    ok, status, _ = check_video_eligibility(
        _make_video(region_allowed=["US", "MX", "BR", "AR", "CL", "CO"]),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_REGION_RESTRICTED

    # Blocked in 55 countries -> skipped
    ok, status, _ = check_video_eligibility(
        _make_video(region_blocked=[f"C{i:02d}" for i in range(55)]),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_REGION_RESTRICTED

    # Normal global video blocked in just 2 countries -> still eligible
    ok, status, _ = check_video_eligibility(
        _make_video(region_blocked=["RU", "BY"]),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is True
    assert status is None


def test_check_video_eligibility_skip_livestreams() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    # Finished livestream VOD is allowed by default
    ok, status, _ = check_video_eligibility(
        _make_video(was_livestream=True),
        min_duration_minutes=15,
        max_age_hours=24,
        now=now,
    )
    assert ok is True
    assert status is None

    # Finished livestream VOD is skipped when skip_livestreams=True
    ok, status, _ = check_video_eligibility(
        _make_video(was_livestream=True),
        min_duration_minutes=15,
        max_age_hours=24,
        skip_livestreams=True,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_LIVESTREAM

    # Active livestream is immediately skipped (not pending_live) when skip_livestreams=True
    ok, status, _ = check_video_eligibility(
        _make_video(live_broadcast_content="live"),
        min_duration_minutes=15,
        max_age_hours=24,
        skip_livestreams=True,
        now=now,
    )
    assert ok is False
    assert status == VideoStatus.SKIPPED_LIVESTREAM

    # Regular split-up upload still passes when skip_livestreams=True
    ok, status, _ = check_video_eligibility(
        _make_video(was_livestream=False, live_broadcast_content="none"),
        min_duration_minutes=15,
        max_age_hours=24,
        skip_livestreams=True,
        now=now,
    )
    assert ok is True
    assert status is None
