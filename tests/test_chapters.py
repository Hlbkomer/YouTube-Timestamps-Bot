"""Tests for chapter formatting, transcript bucketing, and deterministic validation."""

import pytest

from better_chapters.chapters import (
    ChapterGenerationError,
    clean_chapter_title,
    format_chapters_comment,
    format_timestamp,
    format_transcript_for_llm,
    validate_and_clean_chapters,
)
from better_chapters.models import Chapter, TranscriptSegment


def test_format_timestamp() -> None:
    assert format_timestamp(0) == "00:00"
    assert format_timestamp(65) == "01:05"
    assert format_timestamp(3661) == "1:01:01"


def test_clean_chapter_title() -> None:
    assert clean_chapter_title("**1. 00:00 - Opening Remarks**") == "Opening Remarks"
    assert clean_chapter_title("- Deep Dive into AI") == "Deep Dive into AI"


def test_format_transcript_for_llm_groups_segments() -> None:
    segs = [
        TranscriptSegment(start=0.0, duration=5.0, text="Hello everyone"),
        TranscriptSegment(start=5.0, duration=5.0, text="welcome back"),
        TranscriptSegment(start=25.0, duration=5.0, text="now onto topic two"),
    ]
    formatted = format_transcript_for_llm(segs, block_seconds=20.0)
    lines = formatted.splitlines()
    assert len(lines) == 2
    assert lines[0] == "[00:00] Hello everyone welcome back"
    assert lines[1] == "[00:25] now onto topic two"


def test_validate_and_clean_chapters_normalizes_and_bounds() -> None:
    raw = [
        Chapter(timestamp_seconds=12, title="**Intro & Guest Background**"),
        Chapter(timestamp_seconds=500, title="2. Space Exploration"),
        Chapter(timestamp_seconds=520, title="Too close duplicate"),
        Chapter(timestamp_seconds=1800, title="AI Safety Debate"),
        Chapter(timestamp_seconds=9999, title="Out of bounds hallucination"),
    ]
    cleaned = validate_and_clean_chapters(raw, duration_seconds=3600, min_gap_seconds=60)
    assert [c.timestamp_seconds for c in cleaned] == [0, 500, 1800]
    assert cleaned[0].title == "Intro & Guest Background"
    assert cleaned[1].title == "Space Exploration"
    assert cleaned[2].title == "AI Safety Debate"


def test_validate_prepends_intro_when_first_chapter_is_late() -> None:
    raw = [
        Chapter(timestamp_seconds=180, title="First Big Topic"),
        Chapter(timestamp_seconds=600, title="Second Topic"),
        Chapter(timestamp_seconds=1200, title="Third Topic"),
    ]
    cleaned = validate_and_clean_chapters(raw, duration_seconds=2400, min_gap_seconds=60)
    assert cleaned[0] == Chapter(timestamp_seconds=0, title="Intro")
    assert len(cleaned) == 4


def test_validate_raises_when_fewer_than_three_chapters() -> None:
    raw = [
        Chapter(timestamp_seconds=0, title="Intro"),
        Chapter(timestamp_seconds=100, title="Only One More"),
    ]
    with pytest.raises(ChapterGenerationError):
        validate_and_clean_chapters(raw, duration_seconds=600, min_gap_seconds=60)


def test_format_chapters_comment() -> None:
    chapters = [
        Chapter(timestamp_seconds=0, title="Intro"),
        Chapter(timestamp_seconds=905, title="Training Routine"),
        Chapter(timestamp_seconds=3722, title="Future of AI"),
    ]
    assert format_chapters_comment(chapters) == (
        "00:00 Intro\n"
        "15:05 Training Routine\n"
        "1:02:02 Future of AI"
    )


def test_estimate_gemini_cost_usd_intro_vs_standard() -> None:
    from datetime import UTC, datetime

    from better_chapters.chapters import estimate_gemini_cost_usd

    # Intro rate through Dec 31, 2026: $0.75/1M in, $0.075/1M cached, $3.75/1M out
    intro = estimate_gemini_cost_usd(
        input_tokens=40_000,
        cached_tokens=10_000,
        output_tokens=4_000,
        now=datetime(2026, 12, 5, tzinfo=UTC),
    )
    assert intro == round((30_000 * 0.75 + 10_000 * 0.075 + 4_000 * 3.75) / 1_000_000, 6)

    # Standard rate from Jan 1, 2027: $1.50/1M in, $0.15/1M cached, $7.50/1M out
    std = estimate_gemini_cost_usd(
        input_tokens=40_000,
        cached_tokens=10_000,
        output_tokens=4_000,
        now=datetime(2027, 1, 2, tzinfo=UTC),
    )
    assert std == round(intro * 2, 6)

    # Gemini Helium standard ($1.50/$7.50) vs Flex 50% off ($0.75/$3.75)
    helium_std = estimate_gemini_cost_usd(
        input_tokens=40_000,
        cached_tokens=10_000,
        output_tokens=4_000,
        model="gemini-helium",
        service_tier="standard",
        now=datetime(2026, 12, 18, tzinfo=UTC),
    )
    assert helium_std == std
    helium_flex = estimate_gemini_cost_usd(
        input_tokens=40_000,
        cached_tokens=10_000,
        output_tokens=4_000,
        model="gemini-helium",
        service_tier="flex",
        now=datetime(2026, 12, 18, tzinfo=UTC),
    )
    assert helium_flex == round(helium_std * 0.5, 6)

