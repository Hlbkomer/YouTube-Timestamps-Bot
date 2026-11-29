"""Tests for persistent JSON state store and daily quota tracking."""

from datetime import UTC, datetime
from pathlib import Path

from better_chapters.config import append_channel_to_config, load_channels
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


def test_write_posted_markdown(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    md_path = tmp_path / "POSTED_COMMENTS.md"
    now = datetime(2026, 11, 29, 14, 44, tzinfo=UTC)

    store = StateStore(state_path)
    store.upsert_video(
        video_id="Xq4QJm7zCZg",
        channel_id="UCVOdVp54jLrFhRUm4S29HeA",
        channel_name="The Ariel Helwani Show",
        title="Fight Breakdown | Part 1",
        published_at=now,
        status=VideoStatus.POSTED,
        comment_id="Ugws1T7cccHV3iK1rn54AaABAg",
        note="Posted 9 chapters.",
        now=now,
    )
    store.upsert_video(
        video_id="skipped0001",
        channel_id="UC123",
        channel_name="Other",
        title="Skipped Short",
        published_at=now,
        status=VideoStatus.SKIPPED_TOO_SHORT,
        now=now,
    )
    store.write_posted_markdown(md_path)

    content = md_path.read_text(encoding="utf-8")
    assert "Total posted: **1**" in content
    assert "Fight Breakdown \\| Part 1" in content
    assert "https://www.youtube.com/watch?v=Xq4QJm7zCZg&lc=Ugws1T7cccHV3iK1rn54AaABAg" in content
    assert "Skipped Short" not in content


def test_append_channel_to_config_deduplicates_and_loads(tmp_path: Path) -> None:
    cfg = tmp_path / "channels.yaml"
    cfg.write_text(
        "# Header comment\ndefaults:\n  min_duration_minutes: 15\n\nchannels:\n"
        "  - name: Existing\n    channel_id: UC1111111111111111111111\n    enabled: true\n",
        encoding="utf-8",
    )

    assert (
        append_channel_to_config(
            cfg,
            name="Existing",
            channel_id="UC1111111111111111111111",
        )
        is False
    )
    assert (
        append_channel_to_config(
            cfg,
            name="New Channel",
            channel_id="UC2222222222222222222222",
            min_duration_minutes=30,
        )
        is True
    )

    loaded = load_channels(cfg)
    assert [ch.channel_id for ch in loaded] == [
        "UC1111111111111111111111",
        "UC2222222222222222222222",
    ]
    assert loaded[1].min_duration_minutes == 30
    assert "# Header comment" in cfg.read_text(encoding="utf-8")
