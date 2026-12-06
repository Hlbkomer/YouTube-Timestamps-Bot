"""Automated weekly channel discovery engine for El Chapo Boto."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, Field

from better_chapters.config import (
    Settings,
    append_channel_to_config,
    load_channels_file,
)
from better_chapters.models import (
    BOT_NAME,
    ChannelConfig,
    CommentMode,
    FeedEntry,
    VideoMetadata,
)
from better_chapters.pipeline import ChapterPipeline
from better_chapters.state import StateStore, utc_now
from better_chapters.watcher import fetch_channel_feed
from better_chapters.youtube_client import YouTubeClient

logger = logging.getLogger(__name__)

_BLOCKED_TITLE_KEYWORDS = (
    "lofi",
    "lo-fi",
    "relaxing music",
    "sleep music",
    "white noise",
    "rain sounds",
    "ambient",
    "meditation music",
    "study music",
    "asmr sleep",
    "10 hours",
    "24/7",
    "vevo",
    "official music",
    "nursery rhymes",
    "cocomelon",
)

_HANDLE_RE = re.compile(r"@[A-Za-z0-9_.-]{3,40}")


class DiscoveryNiche(BaseModel):
    """Single target niche configured in config/discovery.yaml."""

    name: str
    wildcard: bool = False
    languages: list[str] = Field(default_factory=lambda: ["en"])
    queries: list[str] = Field(default_factory=list)
    gemini_hint: str = ""


class DiscoveryConfig(BaseModel):
    """Schema for config/discovery.yaml."""

    niches: list[DiscoveryNiche] = Field(default_factory=list)


class _GeminiCandidateList(BaseModel):
    handles: list[str] = Field(default_factory=list)


@dataclass
class DiscoveredChannel:
    """A vetted candidate channel that passed El Chapo Boto's quality gate."""

    channel_id: str
    name: str
    category: str
    languages: list[str]
    subscriber_count: int
    recent_uploads_count: int
    long_videos_count: int
    avg_long_duration_minutes: float
    score: float
    source: str


@dataclass
class DiscoveryReport:
    """Outcome summary from a discovery run."""

    niches_checked: list[str] = field(default_factory=list)
    raw_candidates: int = 0
    vetted_candidates: list[DiscoveredChannel] = field(default_factory=list)
    selected_candidates: list[DiscoveredChannel] = field(default_factory=list)
    added: list[DiscoveredChannel] = field(default_factory=list)
    seeded_videos: int = 0
    rejected_reasons: dict[str, int] = field(default_factory=dict)
    pool_cap_reached: bool = False
    current_pool_size: int = 0
    max_pool_size: int = 30


def load_discovery_config(path: Path) -> DiscoveryConfig:
    if not path.exists():
        return DiscoveryConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return DiscoveryConfig.model_validate(raw)


def _has_blocked_keywords(text: str) -> bool:
    lower = text.lower()
    return any(kw in lower for kw in _BLOCKED_TITLE_KEYWORDS)


def evaluate_candidate_channel(
    *,
    channel_details: dict[str, Any],
    feed_entries: list[FeedEntry],
    video_metadata: dict[str, VideoMetadata],
    category: str,
    languages: list[str],
    source: str,
    min_subscribers: int,
    min_avg_duration_minutes: int,
    active_days: int,
    now: datetime,
    sweet_spot_min_subscribers: int = 100_000,
    mega_min_subscribers: int = 2_000_000,
) -> tuple[DiscoveredChannel | None, str | None]:
    """Run El Chapo Boto's quality gate on one candidate channel.

    Returns (DiscoveredChannel, None) if accepted, or (None, rejection_reason) if rejected.
    """
    channel_id = str(channel_details.get("channel_id", "")).strip()
    title = str(channel_details.get("title", "")).strip()
    description = str(channel_details.get("description", ""))
    subs = int(channel_details.get("subscriber_count", 0) or 0)

    if not channel_id or not title:
        return None, "missing_metadata"

    if subs < min_subscribers:
        return None, "below_min_subscribers"

    if _has_blocked_keywords(f"{title} {description[:300]}"):
        return None, "blocked_music_or_ambient"

    if not feed_entries:
        return None, "empty_rss_feed"

    active_cutoff = now - timedelta(days=active_days)
    recent_count = 0
    for entry in feed_entries:
        pub = entry.published_at
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=UTC)
        if pub >= active_cutoff:
            recent_count += 1

    if recent_count < 2:
        return None, "inactive_channel"

    metas = [video_metadata[e.video_id] for e in feed_entries if e.video_id in video_metadata]
    if not metas:
        return None, "missing_video_metadata"

    music_count = sum(1 for m in metas if m.category_id == "10")
    if music_count >= max(2, len(metas) // 2):
        return None, "music_category"

    non_live = [m for m in metas if m.live_broadcast_content == "none" and m.duration_seconds > 0]
    if not non_live:
        return None, "live_only_channel"

    min_long_seconds = min_avg_duration_minutes * 60
    long_videos = [m for m in non_live if m.duration_seconds >= min_long_seconds]
    if len(long_videos) < 3:
        return None, "too_few_long_videos"

    avg_long_min = sum(m.duration_seconds for m in long_videos) / len(long_videos) / 60.0
    if avg_long_min < float(min_avg_duration_minutes):
        return None, "short_average_duration"

    # Reject ambient/loop video spam even if channel title looked normal (>= 50% of long videos)
    if (
        sum(1 for m in long_videos if _has_blocked_keywords(m.title))
        >= (len(long_videos) + 1) // 2
    ):
        return None, "blocked_video_titles"

    # Composite score: favors sweet-spot 100k-2M subs for top-comment visibility,
    # while still keeping 2M+ mega-channels competitive for the dedicated mega slot.
    long_ratio = len(long_videos) / max(1, len(non_live))
    if sweet_spot_min_subscribers <= subs < mega_min_subscribers:
        sub_score = 3.8
    elif subs >= mega_min_subscribers:
        sub_score = 3.0
    else:
        sub_score = 2.0 + (subs / max(1.0, float(sweet_spot_min_subscribers)))
    length_score = min(avg_long_min / 30.0, 3.0)
    activity_score = min(recent_count / 4.0, 2.0)
    score = round(long_ratio * 4.0 + sub_score + length_score + activity_score, 3)

    return (
        DiscoveredChannel(
            channel_id=channel_id,
            name=title,
            category=category,
            languages=languages,
            subscriber_count=subs,
            recent_uploads_count=recent_count,
            long_videos_count=len(long_videos),
            avg_long_duration_minutes=round(avg_long_min, 1),
            score=score,
            source=source,
        ),
        None,
    )


def _suggest_handles_with_gemini(
    settings: Settings,
    niche: DiscoveryNiche,
    existing_names: list[str],
    count: int = 8,
) -> list[str]:
    """Use Gemini 3.8 Flash + Google Search grounding to suggest active long-form YouTube @handles."""
    if not settings.has_gemini_api_key:
        return []

    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=settings.gemini_api_key.strip(),
        http_options=types.HttpOptions(api_version="v1beta", timeout=120_000),
    )
    existing_str = ", ".join(existing_names[:40]) or "(none)"
    prompt = (
        f"Suggest {count} active, popular YouTube channels in this niche:\n"
        f"{niche.gemini_hint or niche.name}\n\n"
        f"Requirements:\n"
        f"- Must regularly publish long-form videos (20+ minutes, podcasts, interviews, essays, or breakdowns).\n"
        f"- Must have at least {settings.discovery_min_subscribers:,} subscribers and upload regularly.\n"
        f"- Return their exact YouTube @handles (starting with '@').\n"
        f"- Do NOT include any of these already-watched channels: {existing_str}\n"
    )
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=_GeminiCandidateList,
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
        tools=[types.Tool(google_search=types.GoogleSearch())],
    )
    try:
        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=config,
        )
        parsed = response.parsed
        if isinstance(parsed, _GeminiCandidateList):
            handles = parsed.handles
        else:
            raw_text = response.text or ""
            handles = _HANDLE_RE.findall(raw_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Gemini discovery suggestion failed for %s: %s", niche.name, exc)
        return []

    cleaned: list[str] = []
    for h in handles:
        val = h.strip()
        if not val:
            continue
        if not val.startswith("@"):
            val = f"@{val}"
        if val not in cleaned:
            cleaned.append(val)
    return cleaned[:count]


def pick_diverse_winners(
    vetted: list[DiscoveredChannel],
    limit: int,
    *,
    wildcard_category: str = "wildcard",
    sweet_spot_min_subs: int = 100_000,
    mega_min_subs: int = 2_000_000,
) -> list[DiscoveredChannel]:
    """Select up to `limit` channels as a balanced 3-pack:
    1. Targeted niche sweet-spot (100k-2M subs) — highest comment ROI
    2. Wildcard sweet-spot (any category) — broad discovery
    3. Mega-channel (2M+ subs, any category) — flagship Shared DB reach (starts in comment mode)
    Falls back cleanly by distinct category and highest score if any bucket is empty.
    """
    if limit <= 0 or not vetted:
        return []

    ranked = sorted(vetted, key=lambda c: c.score, reverse=True)
    chosen: list[DiscoveredChannel] = []
    chosen_ids: set[str] = set()
    used_categories: set[str] = set()

    def _add(cand: DiscoveredChannel) -> None:
        chosen.append(cand)
        chosen_ids.add(cand.channel_id)
        used_categories.add(cand.category)

    def _is_sweet_spot(cand: DiscoveredChannel) -> bool:
        return sweet_spot_min_subs <= cand.subscriber_count < mega_min_subs

    if limit >= 3:
        # Slot A: Wildcard (prefer sweet-spot wildcard first, else any wildcard)
        for cand in ranked:
            if cand.category == wildcard_category and _is_sweet_spot(cand):
                _add(cand)
                break
        else:
            for cand in ranked:
                if cand.category == wildcard_category:
                    _add(cand)
                    break

        # Slot B: Mega-channel (2M+ subs, any category — prefers unused category)
        for cand in ranked:
            if (
                cand.channel_id not in chosen_ids
                and cand.subscriber_count >= mega_min_subs
                and cand.category not in used_categories
            ):
                _add(cand)
                break
        else:
            for cand in ranked:
                if cand.channel_id not in chosen_ids and cand.subscriber_count >= mega_min_subs:
                    _add(cand)
                    break

        # Slot C: Targeted niche sweet-spot (100k-2M subs, distinct non-wildcard category)
        for cand in ranked:
            if len(chosen) >= limit:
                break
            if (
                cand.channel_id not in chosen_ids
                and cand.category != wildcard_category
                and cand.category not in used_categories
                and _is_sweet_spot(cand)
            ):
                _add(cand)
                break

    # Fill any remaining slots preferring distinct categories first
    for cand in ranked:
        if len(chosen) >= limit:
            break
        if cand.channel_id in chosen_ids or cand.category in used_categories:
            continue
        _add(cand)

    # Backfill by highest overall score
    for cand in ranked:
        if len(chosen) >= limit:
            break
        if cand.channel_id in chosen_ids:
            continue
        _add(cand)

    return sorted(chosen, key=lambda c: c.score, reverse=True)


class ChannelDiscoverer:
    """Coordinates weekly channel discovery, quality gating, and auto-adding for El Chapo Boto."""

    def __init__(
        self,
        settings: Settings,
        *,
        youtube_client: YouTubeClient | None = None,
        state_store: StateStore | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.youtube = youtube_client or YouTubeClient(settings)
        self.state = state_store or StateStore(settings.state_file_path)
        self.http_client = http_client

    def select_niches(
        self,
        config: DiscoveryConfig,
        *,
        category_filter: str | None = None,
        niches_per_run: int = 2,
        now: datetime | None = None,
    ) -> list[DiscoveryNiche]:
        if not config.niches:
            return []
        if category_filter:
            matched = [n for n in config.niches if n.name.lower() == category_filter.lower()]
            return matched or config.niches[:1]

        themed = [n for n in config.niches if not n.wildcard]
        wildcards = [n for n in config.niches if n.wildcard]

        selected: list[DiscoveryNiche] = []
        if themed:
            current = now or utc_now()
            week_idx = current.isocalendar().week
            total = len(themed)
            start = (week_idx * niches_per_run) % total
            for offset in range(min(niches_per_run, total)):
                selected.append(themed[(start + offset) % total])

        if wildcards:
            selected.append(wildcards[0])
        return selected

    def discover_and_add(
        self,
        *,
        limit: int | None = None,
        category_filter: str | None = None,
        dry_run: bool = False,
        use_gemini: bool = True,
        now: datetime | None = None,
    ) -> DiscoveryReport:
        current_time = now or utc_now()
        target_limit = limit if limit is not None else self.settings.discovery_max_per_week
        channels_file = load_channels_file(self.settings.channels_config_path)
        current_bot_count = sum(1 for ch in channels_file.channels if ch.is_bot_channel)
        max_pool = self.settings.max_bot_pool_channels
        remaining_slots = max(0, max_pool - current_bot_count)

        if not dry_run and remaining_slots <= 0:
            logger.info(
                "El Chapo Boto pool is full (%d/%d channels); weekly discovery auto-paused.",
                current_bot_count,
                max_pool,
            )
            return DiscoveryReport(
                pool_cap_reached=True,
                current_pool_size=current_bot_count,
                max_pool_size=max_pool,
            )

        if not dry_run:
            target_limit = min(target_limit, remaining_slots)

        existing_ids = {ch.channel_id for ch in channels_file.channels}
        rejected_ids = set(channels_file.rejected_channels)
        blocked_ids = existing_ids | rejected_ids
        existing_names = [ch.name for ch in channels_file.channels]

        disc_config = load_discovery_config(self.settings.discovery_config_path)
        niches = self.select_niches(
            disc_config, category_filter=category_filter, niches_per_run=2, now=current_time
        )

        report = DiscoveryReport(
            niches_checked=[n.name for n in niches],
            current_pool_size=current_bot_count,
            max_pool_size=max_pool,
        )
        # Map channel_id -> (niche, source)
        candidates: dict[str, tuple[DiscoveryNiche, str]] = {}
        published_after = current_time - timedelta(days=7)

        for niche in niches:
            # Source 1: YouTube long-form video search (>20m)
            for query in niche.queries[:2]:
                try:
                    found_ids = self.youtube.search_long_videos(
                        query,
                        published_after=published_after,
                        max_results=12,
                        relevance_language=niche.languages[0] if niche.languages else None,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("YouTube search failed for '%s': %s", query, exc)
                    continue
                for cid in found_ids:
                    if cid not in blocked_ids and cid not in candidates:
                        candidates[cid] = (niche, "youtube-search")

            # Source 2: Gemini 3.8 Flash + Google Search grounding
            if use_gemini and self.settings.has_gemini_api_key:
                handles = _suggest_handles_with_gemini(
                    self.settings, niche, existing_names, count=8
                )
                for handle in handles:
                    try:
                        cid, _ = self.youtube.resolve_channel(handle)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Failed resolving discovered handle %s: %s", handle, exc)
                        continue
                    if cid not in blocked_ids and cid not in candidates:
                        candidates[cid] = (niche, "gemini-search")

        report.raw_candidates = len(candidates)
        if not candidates:
            logger.info("No new candidate channels discovered.")
            return report

        # Batch fetch channel details (1 quota unit per 50 channels)
        details_map = self.youtube.get_channels_details(list(candidates.keys()))

        # Pre-filter by subscribers & blocked keywords before fetching RSS feeds
        pre_passed: list[tuple[str, dict[str, Any], DiscoveryNiche, str]] = []
        for cid, (niche, source) in candidates.items():
            details = details_map.get(cid)
            if details is None:
                report.rejected_reasons["missing_channel_details"] = (
                    report.rejected_reasons.get("missing_channel_details", 0) + 1
                )
                continue
            subs = int(details.get("subscriber_count", 0) or 0)
            if subs < self.settings.discovery_min_subscribers:
                report.rejected_reasons["below_min_subscribers"] = (
                    report.rejected_reasons.get("below_min_subscribers", 0) + 1
                )
                continue
            title = str(details.get("title", ""))
            desc = str(details.get("description", ""))
            if _has_blocked_keywords(f"{title} {desc[:300]}"):
                report.rejected_reasons["blocked_music_or_ambient"] = (
                    report.rejected_reasons.get("blocked_music_or_ambient", 0) + 1
                )
                continue
            pre_passed.append((cid, details, niche, source))

        # Fetch RSS feeds (0 quota) for pre-passed channels
        feeds_by_cid: dict[str, list[FeedEntry]] = {}
        all_video_ids: list[str] = []
        for cid, details, niche, _ in pre_passed:
            temp_ch = ChannelConfig(
                name=str(details.get("title", cid)),
                channel_id=cid,
                languages=niche.languages,
            )
            try:
                entries = fetch_channel_feed(temp_ch, http_client=self.http_client)
            except Exception as exc:  # noqa: BLE001
                logger.debug("RSS fetch failed during discovery for %s: %s", cid, exc)
                report.rejected_reasons["rss_error"] = (
                    report.rejected_reasons.get("rss_error", 0) + 1
                )
                continue
            feeds_by_cid[cid] = entries
            for entry in entries[:15]:
                all_video_ids.append(entry.video_id)

        # Single batched videos.list call (1 quota unit per 50 videos)
        video_meta_map = self.youtube.get_videos_metadata(all_video_ids) if all_video_ids else {}

        # Run full quality gate
        vetted: list[DiscoveredChannel] = []
        for cid, details, niche, source in pre_passed:
            if cid not in feeds_by_cid:
                continue
            entries = feeds_by_cid[cid]
            passed, reason = evaluate_candidate_channel(
                channel_details=details,
                feed_entries=entries,
                video_metadata=video_meta_map,
                category=niche.name,
                languages=niche.languages,
                source=source,
                min_subscribers=self.settings.discovery_min_subscribers,
                min_avg_duration_minutes=self.settings.discovery_min_avg_duration_minutes,
                active_days=self.settings.discovery_active_days,
                now=current_time,
                sweet_spot_min_subscribers=self.settings.discovery_sweet_spot_min_subscribers,
                mega_min_subscribers=self.settings.discovery_mega_min_subscribers,
            )
            if passed is not None:
                vetted.append(passed)
            elif reason:
                report.rejected_reasons[reason] = report.rejected_reasons.get(reason, 0) + 1

        vetted.sort(key=lambda c: c.score, reverse=True)
        report.vetted_candidates = vetted

        chosen = pick_diverse_winners(
            vetted,
            target_limit,
            sweet_spot_min_subs=self.settings.discovery_sweet_spot_min_subscribers,
            mega_min_subs=self.settings.discovery_mega_min_subscribers,
        )
        report.selected_candidates = chosen
        if dry_run or not chosen:
            return report

        added_configs: list[ChannelConfig] = []
        today_str = current_time.astimezone(UTC).strftime("%Y-%m-%d")
        for cand in chosen:
            was_added = append_channel_to_config(
                self.settings.channels_config_path,
                name=cand.name,
                channel_id=cand.channel_id,
                min_duration_minutes=self.settings.min_duration_minutes,
                languages=cand.languages,
                added_by=BOT_NAME,
                comment_mode=CommentMode.COMMENT,
                category=cand.category,
                added_at=today_str,
            )
            if was_added:
                report.added.append(cand)
                added_configs.append(
                    ChannelConfig(
                        name=cand.name,
                        channel_id=cand.channel_id,
                        added_by=BOT_NAME,
                        added_at=today_str,
                        comment_mode=CommentMode.COMMENT,
                        category=cand.category,
                        min_duration_minutes=self.settings.min_duration_minutes,
                        languages=cand.languages,
                    )
                )

        if added_configs:
            pipeline = ChapterPipeline(
                self.settings,
                state_store=self.state,
                youtube_client=self.youtube,
                http_client=self.http_client,
            )
            report.seeded_videos = pipeline.seed_channels(added_configs)

        self.state.state.last_discovery_at = current_time
        self.state.save()
        updated_file = load_channels_file(self.settings.channels_config_path)
        report.current_pool_size = sum(1 for ch in updated_file.channels if ch.is_bot_channel)
        report.pool_cap_reached = report.current_pool_size >= max_pool
        return report
