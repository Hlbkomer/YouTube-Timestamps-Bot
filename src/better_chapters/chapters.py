"""Gemini chapter generation, deterministic validation, and YouTube comment formatting."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from better_chapters.models import (
    Chapter,
    ChapterListResponse,
    TranscriptSegment,
    VideoMetadata,
)

logger = logging.getLogger(__name__)

_LEADING_NOISE_RE = re.compile(
    r"^(?:[-•*]\s+|\d+[.)]\s+|(?:\d{1,2}:)?\d{1,2}:\d{2}\s*[-–—:]?\s*)+"
)
_MARKDOWN_RE = re.compile(r"[*_`]+")

SYSTEM_INSTRUCTION = """\
You write standout, comprehensive YouTube chapter timestamps from raw video transcripts—the kind viewers immediately upvote to the top of the comments.

Rules:
1. Cover EVERY real topic shift, fight, story, segment, argument, or standout moment across the ENTIRE video in chronological order. Never skip sections or merge distinct topics just to keep the list short.
2. Always start the first chapter at 0 seconds (0:00).
3. Ground every timestamp strictly in the transcript timestamps provided—never invent times past the end of the transcript.
4. Make every chapter title specific, vivid, and worth clicking (plain text, no emojis, no markdown, no leading numbers or timestamps).
   - Name the actual person, matchup, game, feature, hot take, or specific moment being discussed.
   - NEVER use generic filler titles like "Introduction", "Initial Impressions", "Gameplay Review", "Discussion", "Wrap Up", or "Final Thoughts".
   - Match the vibe of the channel (punchy/conversational for commentary & streamers; crisp/informative for interviews, fight breakdowns, & podcasts).
5. Auto-captions frequently mangle proper nouns (fighters, guests, streamers, games, recent events). Actively use the video title, description, and Google Search (when available) to verify and fix misspelled names.
6. Match the language of the video/transcript, and ALWAYS use proper native UTF-8 orthography and diacritics (e.g., full Czech/Slovak háčky a čárky like á, č, ď, é, ě, í, ĺ, ľ, ň, ó, ô, ŕ, ř, š, ť, ú, ů, ý, ž — never strip accents to plain ASCII, even alongside foreign names).
"""


class ChapterGenerationError(Exception):
    """Raised when Gemini fails to produce valid chapters."""


_INTRO_PRICING_END_UTC = datetime(2027, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class GeminiUsage:
    """Token counts and estimated USD cost captured from Gemini usage_metadata."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    thoughts_tokens: int = 0
    search_queries: int = 0
    service_tier: str = "standard"
    estimated_cost_usd: float = 0.0


def estimate_gemini_cost_usd(
    *,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    model: str = "gemini-3.8-flash",
    service_tier: str = "standard",
    now: datetime | None = None,
) -> float:
    """Estimate Gemini USD cost across models and service tiers (Flex = 50% off)."""
    ts = now or datetime.now(UTC)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)

    model_lower = (model or "").lower()
    if "helium" in model_lower:
        in_rate, cached_rate, out_rate = 1.50, 0.15, 7.50
    elif ts < _INTRO_PRICING_END_UTC:
        in_rate, cached_rate, out_rate = 0.75, 0.075, 3.75
    else:
        in_rate, cached_rate, out_rate = 1.50, 0.15, 7.50

    tier_lower = (service_tier or "standard").strip().lower()
    tier_mult = 0.5 if tier_lower == "flex" else 1.0

    cached = max(0, min(cached_tokens, input_tokens))
    non_cached = max(0, input_tokens - cached)
    cost = (
        (non_cached * in_rate + cached * cached_rate + max(0, output_tokens) * out_rate)
        / 1_000_000.0
        * tier_mult
    )
    return round(cost, 6)


def format_timestamp(seconds: int) -> str:
    """Format seconds into YouTube-clickable timestamp (MM:SS or H:MM:SS)."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_transcript_for_llm(
    segments: list[TranscriptSegment],
    block_seconds: float = 10.0,
) -> str:
    """Group short caption cues into ~10-second timestamped blocks for precise chapter timing."""
    if not segments:
        return ""

    lines: list[str] = []
    block_start = segments[0].start
    block_texts: list[str] = []

    for seg in segments:
        clean_text = " ".join(seg.text.replace("\n", " ").split())
        if not clean_text:
            continue

        if block_texts and (seg.start - block_start) >= block_seconds:
            lines.append(f"[{format_timestamp(int(block_start))}] {' '.join(block_texts)}")
            block_start = seg.start
            block_texts = [clean_text]
        else:
            if not block_texts:
                block_start = seg.start
            block_texts.append(clean_text)

    if block_texts:
        lines.append(f"[{format_timestamp(int(block_start))}] {' '.join(block_texts)}")

    return "\n".join(lines)


def clean_chapter_title(raw_title: str) -> str:
    """Strip markdown, leading bullets/timestamps, and normalize whitespace."""
    title = _MARKDOWN_RE.sub("", raw_title).strip()
    title = _LEADING_NOISE_RE.sub("", title).strip()
    title = " ".join(title.split())
    title = title.strip("-–—: ")
    if len(title) > 90:
        title = title[:87].rstrip() + "..."
    return title


def validate_and_clean_chapters(
    chapters: list[Chapter],
    *,
    duration_seconds: int,
    max_transcript_seconds: float | None = None,
    min_gap_seconds: int = 10,
) -> list[Chapter]:
    """Deterministically verify, deduplicate, bound, and normalize generated chapters.

    Enforces only YouTube's technical chapter requirements: 0:00 start, strictly ascending
    timestamps within video bounds, and at least `min_gap_seconds` (default 10s) apart.
    """
    effective_max = duration_seconds
    if effective_max <= 0 and max_transcript_seconds is not None:
        effective_max = int(max_transcript_seconds) + 10

    # 1. Clean titles & filter out-of-bounds timestamps
    upper_bound = max(effective_max - 5, 0) if effective_max > 10 else None
    cleaned: list[Chapter] = []
    for ch in chapters:
        title = clean_chapter_title(ch.title)
        if not title:
            continue
        ts = max(0, int(ch.timestamp_seconds))
        if upper_bound is not None and ts > upper_bound:
            continue
        cleaned.append(Chapter(timestamp_seconds=ts, title=title))

    if not cleaned:
        raise ChapterGenerationError("No valid chapters remained after cleanup.")

    # 2. Sort chronologically and enforce minimum spacing
    cleaned.sort(key=lambda c: c.timestamp_seconds)

    deduped: list[Chapter] = []
    for ch in cleaned:
        if not deduped:
            deduped.append(ch)
            continue
        if ch.timestamp_seconds - deduped[-1].timestamp_seconds < min_gap_seconds:
            continue
        deduped.append(ch)

    # 3. Guarantee chapter 1 starts at 0:00 (required for YouTube chapters)
    if deduped[0].timestamp_seconds <= 45:
        deduped[0] = Chapter(timestamp_seconds=0, title=deduped[0].title)
    else:
        deduped.insert(0, Chapter(timestamp_seconds=0, title="Intro"))

    if len(deduped) < 3:
        raise ChapterGenerationError(
            f"Only {len(deduped)} valid chapters remained after validation (need at least 3)."
        )

    return deduped


def format_chapters_comment(chapters: list[Chapter]) -> str:
    """Format validated chapters into a clean, chapter-only YouTube comment."""
    lines = [f"{format_timestamp(ch.timestamp_seconds)} {ch.title}" for ch in chapters]
    comment = "\n".join(lines)
    if len(comment) > 9500:
        raise ChapterGenerationError("Formatted comment exceeds YouTube length limit.")
    return comment


class GeminiChapterGenerator:
    """Generates and validates YouTube chapters via the official google-genai SDK."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-helium",
        enable_search: bool = True,
        thinking_level: str = "low",
        service_tier: str = "flex",
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key or cleaned_key.startswith("your-"):
            raise ValueError("GEMINI_API_KEY is required to generate chapters.")
        self.api_key = cleaned_key
        self.model = model
        self.enable_search = enable_search
        self.thinking_level = thinking_level.strip().lower()
        self.service_tier = (service_tier or "standard").strip().lower()
        self.last_usage: GeminiUsage | None = None

    def generate(
        self,
        video: VideoMetadata,
        segments: list[TranscriptSegment],
    ) -> list[Chapter]:
        from google import genai
        from google.genai import errors as genai_errors
        from google.genai import types

        self.last_usage = None

        transcript_text = format_transcript_for_llm(segments)
        if not transcript_text:
            raise ChapterGenerationError("Transcript is empty; cannot generate chapters.")

        max_seg_end = max((s.start + s.duration for s in segments), default=0.0)
        effective_duration = video.duration_seconds or int(max_seg_end)

        desc_snippet = " ".join(video.description.split())[:600]
        desc_block = f"Description context: {desc_snippet}\n" if desc_snippet else ""

        prompt = (
            f"Video title: {video.title}\n"
            f"Channel: {video.channel_title}\n"
            f"{desc_block}"
            f"Total duration: {format_timestamp(effective_duration)} ({effective_duration} seconds)\n\n"
            f"Create complete, accurate chapters covering every topic/segment in this transcript:\n\n"
            f"Transcript:\n{transcript_text}"
        )

        logger.info(
            "Generating chapters for %s with %s (tier=%s, thinking=%s, %d chars transcript)",
            video.video_id,
            self.model,
            self.service_tier or "standard",
            self.thinking_level or "default",
            len(transcript_text),
        )

        thinking_cfg = None
        if self.thinking_level:
            tl_enum = getattr(types.ThinkingLevel, self.thinking_level.upper(), None)
            if tl_enum is not None:
                thinking_cfg = types.ThinkingConfig(thinking_level=tl_enum)
            else:
                logger.warning(
                    "Unknown GEMINI_THINKING_LEVEL=%r; using model default.", self.thinking_level
                )

        tools = [types.Tool(google_search=types.GoogleSearch())] if self.enable_search else None

        def _call_tier(tier_name: str):
            timeout_ms = 300_000 if tier_name == "flex" else 120_000
            client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(api_version="v1beta", timeout=timeout_ms),
            )
            cfg_kwargs: dict = {
                "system_instruction": SYSTEM_INSTRUCTION,
                "response_mime_type": "application/json",
                "response_schema": ChapterListResponse,
                "temperature": 0.2,
                "tools": tools,
            }
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            tier_enum = getattr(types.ServiceTier, tier_name.upper(), None) if tier_name else None
            if tier_enum is not None:
                cfg_kwargs["service_tier"] = tier_enum
            return client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )

        effective_tier = self.service_tier or "standard"
        try:
            response = _call_tier(effective_tier)
        except Exception as exc:
            is_retryable_flex = effective_tier == "flex" and (
                isinstance(exc, (genai_errors.ServerError, TimeoutError))
                or any(
                    token in str(exc)
                    for token in ("503", "504", "429", "UNAVAILABLE", "DEADLINE_EXCEEDED", "timed out")
                )
            )
            if not is_retryable_flex:
                raise
            logger.warning(
                "Gemini Flex tier temporarily unavailable for %s (%s); falling back to standard tier.",
                video.video_id,
                exc,
            )
            effective_tier = "standard"
            response = _call_tier("standard")

        search_query_count = 0
        if self.enable_search and response.candidates:
            gm = getattr(response.candidates[0], "grounding_metadata", None)
            queries = getattr(gm, "web_search_queries", None) if gm else None
            if queries:
                search_query_count = len(queries)
                logger.info("Gemini search grounding queries: %s", queries)

        um = getattr(response, "usage_metadata", None)
        if um is not None:
            prompt_toks = int(getattr(um, "prompt_token_count", 0) or 0)
            cached_toks = int(getattr(um, "cached_content_token_count", 0) or 0)
            cand_toks = int(getattr(um, "candidates_token_count", 0) or 0)
            thoughts_toks = int(getattr(um, "thoughts_token_count", 0) or 0)
            total_out_toks = cand_toks + thoughts_toks
            cost_usd = estimate_gemini_cost_usd(
                input_tokens=prompt_toks,
                output_tokens=total_out_toks,
                cached_tokens=cached_toks,
                model=self.model,
                service_tier=effective_tier,
            )
            self.last_usage = GeminiUsage(
                input_tokens=prompt_toks,
                cached_tokens=cached_toks,
                output_tokens=total_out_toks,
                thoughts_tokens=thoughts_toks,
                search_queries=search_query_count,
                service_tier=effective_tier,
                estimated_cost_usd=cost_usd,
            )
            logger.info(
                "Gemini usage for %s (%s/%s): in=%d (cached=%d) out=%d (thoughts=%d) queries=%d est=$%.4f",
                video.video_id,
                self.model,
                effective_tier,
                prompt_toks,
                cached_toks,
                total_out_toks,
                thoughts_toks,
                search_query_count,
                cost_usd,
            )

        parsed: ChapterListResponse | None = getattr(response, "parsed", None)
        if parsed is None:
            raw_text = getattr(response, "text", None) or ""
            if not raw_text:
                raise ChapterGenerationError("Gemini returned an empty response.")
            parsed = ChapterListResponse.model_validate_json(raw_text)

        return validate_and_clean_chapters(
            parsed.chapters,
            duration_seconds=effective_duration,
            max_transcript_seconds=max_seg_end,
        )
