"""Tests for automated backlog drip + OpenAI Batch API (50% off) helper functions."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import backlog_batch_runner as bbr

from better_chapters.models import VideoMetadata


def test_parse_timestamp_str() -> None:
    assert bbr.parse_timestamp_str("00:00") == 0
    assert bbr.parse_timestamp_str("[12:34]") == 12 * 60 + 34
    assert bbr.parse_timestamp_str("1:45:52") == 3600 + 45 * 60 + 52
    assert bbr.parse_timestamp_str("1:65:00") is None
    assert bbr.parse_timestamp_str("invalid") is None


def test_estimate_luna_batch_cost_usd() -> None:
    # 1M non-cached input ($0.05) + 1M output ($0.25) = $0.30
    assert bbr.estimate_luna_batch_cost_usd(input_tokens=1_000_000, output_tokens=1_000_000) == 0.3
    # 500k cached ($0.0025) + 500k non-cached ($0.025) + 100k out ($0.025) = $0.0525
    assert (
        bbr.estimate_luna_batch_cost_usd(
            input_tokens=1_000_000, output_tokens=100_000, cached_tokens=500_000
        )
        == 0.0525
    )


def test_build_and_parse_openai_batch_jsonl_roundtrip() -> None:
    video = VideoMetadata(
        video_id="abc12345678",
        channel_id="UCzQUP1qoWDoEbmsQxvdjxgQ",
        channel_title="PowerfulJRE",
        title="Joe Rogan Experience #2450 - Guest Name",
        description="A long conversation.",
        published_at=datetime(2026, 3, 1, tzinfo=UTC),
        duration_seconds=7200,
    )
    req = bbr.build_batch_request_line(
        video=video,
        transcript_text="[00:00] Welcome back\n[05:30] Talking science\n[1:45:52] Final story",
        model="gpt-6-luna",
    )
    assert req["custom_id"] == "abc12345678"
    assert req["url"] == "/v1/chat/completions"
    assert req["body"]["model"] == "gpt-6-luna"
    assert req["body"]["response_format"]["json_schema"]["strict"] is True

    fake_batch_row = {
        "custom_id": "abc12345678",
        "response": {
            "status_code": 200,
            "body": {
                "model": "gpt-6-luna",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "chapters": [
                                        {"timestamp": "00:00", "title": "Opening Banter"},
                                        {"timestamp": "05:30", "title": "Deep Dive Into Science"},
                                        {"timestamp": "1:45:52", "title": "Closing Story"},
                                    ]
                                }
                            )
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 40_000,
                    "completion_tokens": 3_000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                    "completion_tokens_details": {"reasoning_tokens": 500},
                },
            },
        },
    }
    chapters, usage = bbr._parse_batch_result_line(
        fake_batch_row, duration_seconds=7200, fallback_model="gpt-6-luna"
    )
    assert [c.timestamp_seconds for c in chapters] == [0, 330, 6352]
    assert usage["model"] == "gpt-6-luna"
    assert usage["input_tokens"] == 40_000
    assert usage["output_tokens"] == 3_000
    assert usage["thoughts_tokens"] == 500
    # 40k * 0.05/1M ($0.002) + 3k * 0.25/1M ($0.00075) = $0.00275
    assert usage["estimated_cost_usd"] == pytest.approx(0.00275)
