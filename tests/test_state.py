"""Tests for persistent JSON state store and daily quota tracking."""

from datetime import UTC, datetime
from pathlib import Path

from better_chapters.models import VideoStatus
from better_chapters.state import StateStore


def test_state_store_roundtrip_and_daily_cap(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    store = StateStore(state_path)
    assert store.comments_posted_today(now) == 0
    assert store.remaining_daily_quota(5, now) == 5

    store.increment_daily_count(now)
    store.increment_daily_count(now)
    store.upsert_video(
        video_id="vid12345678",
        channel_id="UC123",
        channel_name="TestChannel",
        title="Test Video",
        published_at=now,
        status=VideoStatus.PENDING_TRANSCRIPT,
        increment_retry=True,
        now=now,
    )
    store.save()

    reloaded = StateStore(state_path)
    assert reloaded.comments_posted_today(now) == 2
    assert reloaded.remaining_daily_quota(5, now) == 3

    rec = reloaded.get_video("vid12345678")
    assert rec is not None
    assert rec.retry_count == 1
    assert len(reloaded.get_retryable_videos()) == 1
