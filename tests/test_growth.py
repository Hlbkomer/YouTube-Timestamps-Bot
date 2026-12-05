"""Tests for El Chapo Boto growth engine: VIP vs pool scheduling, canary, discovery, and dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from better_chapters.analytics import run_health_and_analytics
from better_chapters.config import (
    Settings,
    append_channel_to_config,
    load_channels_file,
    remove_channel_from_config,
    unblock_rejected_channel,
    update_channel_in_config,
)
from better_chapters.dashboard import build_dashboard_payload
from better_chapters.discovery import (
    ChannelDiscoverer,
    DiscoveredChannel,
    evaluate_candidate_channel,
    pick_diverse_winners,
)
from better_chapters.models import (
    BOT_NAME,
    USER_OWNER,
    ChannelConfig,
    Chapter,
    CommentMode,
    FeedEntry,
    SharedChaptersRecord,
    TranscriptResult,
    TranscriptSegment,
    VideoMetadata,
    VideoStatus,
)
from better_chapters.pipeline import ChapterPipeline
from better_chapters.state import StateStore
from better_chapters.transcripts import ChainedTranscriptFetcher


def _rss_xml(videos: list[tuple[str, str, datetime]]) -> str:
    entries = []
    for vid, title, pub in videos:
        entries.append(
            f"""
            <entry>
              <yt:videoId>{vid}</yt:videoId>
              <title>{title}</title>
              <published>{pub.isoformat().replace("+00:00", "Z")}</published>
              <link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/>
            </entry>
            """
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns="http://www.w3.org/2005/Atom">'
        + "".join(entries)
        + "</feed>"
    )


class _FakeYouTube:
    def __init__(
        self,
        metadata: dict[str, VideoMetadata],
        comment_metrics: dict[str, dict[str, int]] | None = None,
        public_metrics: dict[str, dict[str, int]] | None = None,
    ) -> None:
        self.metadata = metadata
        self.posted: list[str] = []
        self.comment_metrics = comment_metrics or {}
        self.public_metrics = public_metrics if public_metrics is not None else self.comment_metrics

    def get_videos_metadata(self, video_ids: list[str]) -> dict[str, VideoMetadata]:
        return {vid: self.metadata[vid] for vid in video_ids if vid in self.metadata}

    def post_comment(self, video_id: str, _comment_text: str) -> str:
        self.posted.append(video_id)
        return f"cid_{video_id}"

    def get_comment_threads_metrics(
        self, comment_ids: list[str], *, public_only: bool = False
    ) -> tuple[dict[str, dict[str, int]], str]:
        source = self.public_metrics if public_only else self.comment_metrics
        found = {cid: source[cid] for cid in comment_ids if cid in source}
        return found, ("anonymous-api-key" if public_only else "oauth-visibility")


class _FakeSharedClient:
    def __init__(self) -> None:
        self.published: list[str] = []

    def get_existing(self, _video_id: str) -> tuple[SharedChaptersRecord, str] | None:
        return None

    def publish(self, record: SharedChaptersRecord) -> str:
        self.published.append(record.videoId)
        return "add"


class _FakeTranscriptProvider:
    name = "fake"

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        return TranscriptResult(
            video_id=video_id,
            language=languages[0] if languages else "en",
            provider=self.name,
            segments=[
                TranscriptSegment(start=0.0, duration=30.0, text="Intro"),
                TranscriptSegment(start=600.0, duration=30.0, text="Mid"),
                TranscriptSegment(start=1500.0, duration=30.0, text="End"),
            ],
        )


class _FakeGenerator:
    def generate(self, _video: VideoMetadata, _segments: list[TranscriptSegment]) -> list[Chapter]:
        return [
            Chapter(timestamp_seconds=0, title="Intro"),
            Chapter(timestamp_seconds=600, title="Deep Dive"),
            Chapter(timestamp_seconds=1500, title="Takeaways"),
        ]


def test_vip_priority_and_bot_pool_db_only_fallback(tmp_path: Path) -> None:
    """User VIP channels always comment first; bot-pool overflow falls back to DB-only."""
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    vip_ch = ChannelConfig(
        name="VIP User Channel",
        channel_id="UC_VIP_0000000000000001",
        added_by=USER_OWNER,
        min_duration_minutes=15,
    )
    bot_ch_a = ChannelConfig(
        name="Bot Channel A",
        channel_id="UC_BOT_000000000000000A",
        added_by=BOT_NAME,
        min_duration_minutes=15,
    )
    bot_ch_b = ChannelConfig(
        name="Bot Channel B",
        channel_id="UC_BOT_000000000000000B",
        added_by=BOT_NAME,
        min_duration_minutes=15,
    )

    feeds = {
        vip_ch.channel_id: _rss_xml([("vidVIP000001", "VIP Video", now - timedelta(hours=2))]),
        bot_ch_a.channel_id: _rss_xml(
            [
                ("vidBOTA00001", "Bot A Newest", now - timedelta(minutes=10)),
                ("vidBOTA00002", "Bot A Second", now - timedelta(minutes=20)),
            ]
        ),
        bot_ch_b.channel_id: _rss_xml([("vidBOTB00001", "Bot B Video", now - timedelta(minutes=30))]),
    }

    def _handler(req: httpx.Request) -> httpx.Response:
        cid = req.url.params.get("channel_id", "")
        return httpx.Response(200, text=feeds[cid])

    http_client = httpx.Client(transport=httpx.MockTransport(_handler))

    def _meta(vid: str, ch: ChannelConfig, title: str, mins_ago: int) -> VideoMetadata:
        return VideoMetadata(
            video_id=vid,
            channel_id=ch.channel_id,
            channel_title=ch.name,
            title=title,
            description="Long form episode",
            published_at=now - timedelta(minutes=mins_ago),
            duration_seconds=2400,
        )

    meta = {
        "vidVIP000001": _meta("vidVIP000001", vip_ch, "VIP Video", 120),
        "vidBOTA00001": _meta("vidBOTA00001", bot_ch_a, "Bot A Newest", 10),
        "vidBOTA00002": _meta("vidBOTA00002", bot_ch_a, "Bot A Second", 20),
        "vidBOTB00001": _meta("vidBOTB00001", bot_ch_b, "Bot B Video", 30),
    }

    state_path = tmp_path / "state.json"
    yt = _FakeYouTube(meta)
    shared = _FakeSharedClient()
    settings = Settings(
        dry_run=False,
        max_comments_per_day=10,
        max_chapters_per_day=10,
        max_comments_per_run=5,
        max_chapters_per_run=5,
        max_bot_pool_comments_per_day=2,
        max_bot_channel_comments_per_day=1,
        max_comments_per_hour=10,
        comment_delay_seconds=0,
        comment_jitter_seconds=0,
        shared_chapters_token="",
        channels_config_path=tmp_path / "missing_channels.yaml",
        state_file_path=state_path,
    )
    pipeline = ChapterPipeline(
        settings,
        state_store=StateStore(state_path),
        youtube_client=yt,  # type: ignore[arg-type]
        transcript_fetcher=ChainedTranscriptFetcher([_FakeTranscriptProvider()]),
        chapter_generator=_FakeGenerator(),  # type: ignore[arg-type]
        shared_chapters_client=shared,  # type: ignore[arg-type]
        http_client=http_client,
    )

    summary = pipeline.run_once(channels=[bot_ch_a, bot_ch_b, vip_ch], now=now)

    # VIP ran first despite being older, Bot A got 1 comment, Bot B got 1 comment,
    # and Bot A's 2nd video was throttled to DB-only (still published to shared chapters!)
    assert yt.posted[0] == "vidVIP000001"
    assert set(yt.posted) == {"vidVIP000001", "vidBOTA00001", "vidBOTB00001"}
    assert summary.db_only_published == ["vidBOTA00002"]
    assert set(shared.published) == {"vidVIP000001", "vidBOTA00001", "vidBOTA00002", "vidBOTB00001"}

    reloaded = StateStore(state_path)
    assert reloaded.get_video("vidBOTA00002").status == VideoStatus.PUBLISHED_DB_ONLY  # type: ignore[union-attr]
    assert reloaded.bot_pool_comments_today(now) == 2
    assert reloaded.chapters_generated_today(now) == 4


def test_shadowban_canary_pauses_commenting_and_updates_likes(tmp_path: Path) -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    state_path = tmp_path / "state.json"
    store = StateStore(state_path)
    for vid in ("vidCANARY001", "vidCANARY002"):
        store.upsert_video(
            video_id=vid,
            channel_id="UC_TEST_000000000000001",
            channel_name="Test Show",
            title=f"Episode {vid}",
            published_at=now - timedelta(hours=3),
            status=VideoStatus.POSTED,
            comment_id=f"cid_{vid}",
            now=now - timedelta(hours=2),
        )
    store.save()

    settings = Settings(
        channels_config_path=tmp_path / "missing.yaml",
        state_file_path=state_path,
    )

    # Case 1: 0/2 publicly visible -> shadowban detected!
    yt_shadow = _FakeYouTube(
        {},
        comment_metrics={"cid_vidCANARY001": {"like_count": 5, "reply_count": 1}},
        public_metrics={},
    )
    rep1 = run_health_and_analytics(
        settings, state_store=store, youtube_client=yt_shadow, now=now  # type: ignore[arg-type]
    )
    assert rep1.shadowban_detected is True
    assert store.state.shadowban_detected is True
    assert store.get_video("vidCANARY001").like_count == 5  # type: ignore[union-attr]

    # Case 2: Already paused stays paused until explicitly resumed (even if visible again)
    yt_healthy = _FakeYouTube(
        {},
        comment_metrics={
            "cid_vidCANARY001": {"like_count": 12, "reply_count": 2},
            "cid_vidCANARY002": {"like_count": 4, "reply_count": 0},
        },
    )
    rep2 = run_health_and_analytics(
        settings, state_store=store, youtube_client=yt_healthy, now=now  # type: ignore[arg-type]
    )
    assert rep2.shadowban_detected is True
    assert rep2.canary_visible == 2
    assert store.channel_engagement_stats("UC_TEST_000000000000001").avg_likes == 8.0

    # Case 3: After explicit manual resume, healthy canary stays healthy
    store.set_shadowban_status(detected=False, note="Resumed", now=now)
    rep3 = run_health_and_analytics(
        settings, state_store=store, youtube_client=yt_healthy, now=now  # type: ignore[arg-type]
    )
    assert rep3.shadowban_detected is False
    assert rep3.canary_visible == 2


def test_discovery_quality_gate_accepts_good_and_rejects_bad() -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    entries = [
        FeedEntry(
            video_id=f"vidLONG0000{i}",
            channel_id="UC_GOOD_000000000000001",
            channel_name="Mac & AI Deep Dive",
            title=f"Episode #{i} — Apple Silicon M5 & Local AI",
            published_at=now - timedelta(days=i * 2),
            url=f"https://www.youtube.com/watch?v=vidLONG0000{i}",
        )
        for i in range(1, 5)
    ]
    metas = {
        e.video_id: VideoMetadata(
            video_id=e.video_id,
            channel_id=e.channel_id,
            channel_title=e.channel_name,
            title=e.title,
            description="Tech podcast",
            published_at=e.published_at,
            duration_seconds=2700,
            category_id="28",
        )
        for e in entries
    }

    accepted, reason = evaluate_candidate_channel(
        channel_details={
            "channel_id": "UC_GOOD_000000000000001",
            "title": "Mac & AI Deep Dive",
            "description": "Weekly long-form podcast on Apple and AI.",
            "subscriber_count": 320_000,
        },
        feed_entries=entries,
        video_metadata=metas,
        category="tech-apple",
        languages=["en"],
        source="youtube-search",
        min_subscribers=50_000,
        min_avg_duration_minutes=15,
        active_days=14,
        now=now,
    )
    assert reason is None
    assert accepted is not None
    assert accepted.avg_long_duration_minutes == 45.0

    # Reject lofi/music ambient channel even with high subscribers
    rejected, rej_reason = evaluate_candidate_channel(
        channel_details={
            "channel_id": "UC_LOFI_000000000000001",
            "title": "Lofi Beats 24/7 Study Music",
            "description": "Relaxing music streams",
            "subscriber_count": 5_000_000,
        },
        feed_entries=entries,
        video_metadata=metas,
        category="tech-apple",
        languages=["en"],
        source="youtube-search",
        min_subscribers=50_000,
        min_avg_duration_minutes=15,
        active_days=14,
        now=now,
    )
    assert rejected is None
    assert rej_reason == "blocked_music_or_ambient"


def test_config_management_and_dashboard_payload(tmp_path: Path) -> None:
    cfg_path = tmp_path / "channels.yaml"
    state_path = tmp_path / "state.json"

    assert append_channel_to_config(
        cfg_path,
        name="My Fav Podcast",
        channel_id="UC_USER_000000000000001",
        added_by=USER_OWNER,
        category="podcast",
    )
    assert append_channel_to_config(
        cfg_path,
        name="Bot Found Tech",
        channel_id="UC_BOT_0000000000000001",
        added_by=BOT_NAME,
        category="tech-apple",
    )

    updated = update_channel_in_config(
        cfg_path, "UC_BOT_0000000000000001", comment_mode=CommentMode.DB_ONLY
    )
    assert updated is not None and updated.comment_mode == CommentMode.DB_ONLY

    settings = Settings(
        channels_config_path=cfg_path,
        state_file_path=state_path,
    )
    payload = build_dashboard_payload(settings)
    assert len(payload["channels"]) == 2
    assert payload["bot_name"] == BOT_NAME

    removed = remove_channel_from_config(cfg_path, "UC_BOT_0000000000000001")
    assert removed is not None
    loaded = load_channels_file(cfg_path)
    assert len(loaded.channels) == 1
    assert "UC_BOT_0000000000000001" in loaded.rejected_channels

    assert unblock_rejected_channel(cfg_path, "UC_BOT_0000000000000001") is True
    assert load_channels_file(cfg_path).rejected_channels == []


def test_pick_diverse_winners_guarantees_balanced_three_pack() -> None:
    def _cand(cid: str, cat: str, subs: int, score: float) -> DiscoveredChannel:
        return DiscoveredChannel(
            channel_id=cid,
            name=cid,
            category=cat,
            languages=["en"],
            subscriber_count=subs,
            recent_uploads_count=4,
            long_videos_count=5,
            avg_long_duration_minutes=40.0,
            score=score,
            source="gemini-search",
        )

    vetted = [
        _cand("tech_sweet", "tech-apple", 450_000, 11.5),
        _cand("tech_sweet2", "tech-apple", 800_000, 11.2),
        _cand("mega_show", "science-history", 4_500_000, 10.6),
        _cand("wild_sweet", "wildcard", 320_000, 9.9),
        _cand("hist_sweet", "science-history", 500_000, 10.9),
    ]

    winners = pick_diverse_winners(vetted, limit=3)
    assert [w.channel_id for w in winners] == ["tech_sweet", "mega_show", "wild_sweet"]


def test_discovery_auto_pauses_when_pool_reaches_cap(tmp_path: Path) -> None:
    cfg_path = tmp_path / "channels.yaml"
    state_path = tmp_path / "state.json"
    for idx in range(2):
        append_channel_to_config(
            cfg_path,
            name=f"Bot Show {idx}",
            channel_id=f"UC_BOT_CAP_00000000000{idx}",
            added_by=BOT_NAME,
        )

    settings = Settings(
        max_bot_pool_channels=2,
        channels_config_path=cfg_path,
        state_file_path=state_path,
    )
    discoverer = ChannelDiscoverer(
        settings,
        youtube_client=_FakeYouTube({}),  # type: ignore[arg-type]
        state_store=StateStore(state_path),
    )
    report = discoverer.discover_and_add(limit=3, dry_run=False)
    assert report.pool_cap_reached is True
    assert report.current_pool_size == 2
    assert report.added == []


def test_force_db_only_skips_comments_for_vip_and_bot(tmp_path: Path) -> None:
    """Cloud failover with force_db_only=True never posts YouTube comments, even on VIP channels."""
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    vip_ch = ChannelConfig(
        name="VIP Show",
        channel_id="UC_VIP_DBONLY_000000001",
        added_by=USER_OWNER,
        min_duration_minutes=15,
    )
    xml = _rss_xml([("vidDBONLY001", "VIP Episode", now - timedelta(minutes=20))])
    http_client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=xml)))
    meta = {
        "vidDBONLY001": VideoMetadata(
            video_id="vidDBONLY001",
            channel_id=vip_ch.channel_id,
            channel_title=vip_ch.name,
            title="VIP Episode",
            description="Long show",
            published_at=now - timedelta(minutes=20),
            duration_seconds=2400,
        )
    }
    state_path = tmp_path / "state.json"
    yt = _FakeYouTube(meta)
    shared = _FakeSharedClient()
    settings = Settings(
        dry_run=False,
        force_db_only=True,
        shared_chapters_token="",
        channels_config_path=tmp_path / "missing.yaml",
        state_file_path=state_path,
    )
    pipeline = ChapterPipeline(
        settings,
        state_store=StateStore(state_path),
        youtube_client=yt,  # type: ignore[arg-type]
        transcript_fetcher=ChainedTranscriptFetcher([_FakeTranscriptProvider()]),
        chapter_generator=_FakeGenerator(),  # type: ignore[arg-type]
        shared_chapters_client=shared,  # type: ignore[arg-type]
        http_client=http_client,
    )
    summary = pipeline.run_once(channels=[vip_ch], now=now)
    assert yt.posted == []
    assert shared.published == ["vidDBONLY001"]
    assert summary.db_only_published == ["vidDBONLY001"]


def test_shadowban_resume_ignores_pre_resume_hidden_comments(tmp_path: Path) -> None:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    store = StateStore(tmp_path / "state.json")
    for idx in (1, 2):
        store.upsert_video(
            video_id=f"vidOLD00000{idx}",
            channel_id="UC_TEST_000000000000001",
            channel_name="TestShow",
            title=f"Old Episode {idx}",
            published_at=now - timedelta(hours=10),
            status=VideoStatus.POSTED,
            comment_id=f"cid_old_{idx}",
            now=now - timedelta(hours=5),
        )
    store.set_shadowban_status(detected=False, note="Resumed", resumed=True, now=now - timedelta(hours=1))
    settings = Settings(
        channels_config_path=tmp_path / "missing.yaml",
        state_file_path=tmp_path / "state.json",
    )
    yt_shadow = _FakeYouTube({}, comment_metrics={}, public_metrics={})
    rep = run_health_and_analytics(
        settings, state_store=store, youtube_client=yt_shadow, now=now  # type: ignore[arg-type]
    )
    assert rep.shadowban_detected is False
    assert rep.canary_checked == 0
    assert store.state.shadowban_detected is False




