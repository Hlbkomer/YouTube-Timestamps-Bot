"""Gemini chapter generation, deterministic validation, and YouTube comment formatting."""

from __future__ import annotations

import logging
import re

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
You create accurate, concise, high-signal YouTube video chapters from timestamped transcripts.

Rules:
1. Identify the main topic transitions in chronological order.
2. Always start the first chapter at 0 seconds (0:00).
3. Ground every timestamp strictly in the transcript timestamps provided—never invent times past the end of the transcript.
4. Keep chapter titles natural, specific, and concise (3 to 8 words, plain text, no emojis, no markdown, no clickbait, no leading numbers or timestamps).
5. Capture genuine topic shifts rather than minor digressions; avoid overlapping or back-to-back timestamps.
6. Match the language of the video/transcript.
"""


class ChapterGenerationError(Exception):
    """Raised when Gemini fails to produce valid chapters."""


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
    block_seconds: float = 20.0,
) -> str:
    """Group short caption cues into ~20-second timestamped blocks for cleaner LLM prompting."""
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


def recommend_chapter_range(duration_seconds: int) -> tuple[int, int, int]:
    """Return (min_chapters, max_chapters, min_gap_seconds) scaled to video duration."""
    if duration_seconds < 1800:  # < 30 min
        return 5, 10, 45
    if duration_seconds < 4500:  # 30–75 min
        return 8, 15, 75
    if duration_seconds < 9000:  # 75–150 min
        return 12, 20, 105
    return 15, 26, 120  # 2.5h+ marathon podcasts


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
    min_gap_seconds: int | None = None,
) -> list[Chapter]:
    """Deterministically verify, deduplicate, bound, and normalize generated chapters."""
    effective_max = duration_seconds
    if effective_max <= 0 and max_transcript_seconds is not None:
        effective_max = int(max_transcript_seconds) + 10

    if min_gap_seconds is None:
        _, _, min_gap_seconds = recommend_chapter_range(effective_max or 3600)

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

    def __init__(self, api_key: str, model: str = "gemini-2.5-flash") -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required to generate chapters.")
        self.api_key = api_key
        self.model = model

    def generate(
        self,
        video: VideoMetadata,
        segments: list[TranscriptSegment],
    ) -> list[Chapter]:
        from google import genai
        from google.genai import types

        transcript_text = format_transcript_for_llm(segments)
        if not transcript_text:
            raise ChapterGenerationError("Transcript is empty; cannot generate chapters.")

        max_seg_end = max((s.start + s.duration for s in segments), default=0.0)
        effective_duration = video.duration_seconds or int(max_seg_end)
        min_ch, max_ch, min_gap = recommend_chapter_range(effective_duration)

        prompt = (
            f"Video title: {video.title}\n"
            f"Channel: {video.channel_title}\n"
            f"Total duration: {format_timestamp(effective_duration)} ({effective_duration} seconds)\n"
            f"Target chapter count: {min_ch} to {max_ch} well-spaced chapters.\n\n"
            f"Transcript:\n{transcript_text}"
        )

        logger.info(
            "Generating chapters for %s with %s (%d chars transcript)",
            video.video_id,
            self.model,
            len(transcript_text),
        )

        client = genai.Client(
            api_key=self.api_key,
            http_options=types.HttpOptions(api_version="v1beta"),
        )
        response = client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                response_mime_type="application/json",
                response_schema=ChapterListResponse,
                temperature=0.2,
            ),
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
            min_gap_seconds=min_gap,
        )
