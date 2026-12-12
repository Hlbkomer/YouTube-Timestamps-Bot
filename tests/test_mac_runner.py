"""Tests for Mac runner semantic state.json rebase merge."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mac_runner.py"
_SPEC = importlib.util.spec_from_file_location("mac_runner", _SCRIPT)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def test_merge_state_dicts_preserves_mac_post_and_upstream_flags() -> None:
    upstream = {
        "bot_paused": True,
        "mac_runner_paused": False,
        "shadowban_detected": True,
        "shadowban_note": "Paused from dashboard",
        "daily_counts": {"2026-12-11": 2},
        "daily_chapter_counts": {"2026-12-11": 15},
        "daily_channel_comment_counts": {"2026-12-11": {"UC_A": 1}},
        "videos": {
            "OxS5YetSmPQ": {
                "video_id": "OxS5YetSmPQ",
                "status": "published_db_only",
                "shared_published": True,
                "updated_at": "2026-12-11T18:01:07Z",
                "transcript_provider": "shared-chapters",
            },
            "cloud_only": {
                "video_id": "cloud_only",
                "status": "published_db_only",
                "updated_at": "2026-12-12T04:00:00Z",
            },
        },
    }
    local = {
        "bot_paused": False,
        "mac_runner_paused": False,
        "shadowban_detected": False,
        "shadowban_note": "Old note",
        "daily_counts": {"2026-12-11": 3},
        "daily_chapter_counts": {"2026-12-11": 11},
        "daily_channel_comment_counts": {"2026-12-11": {"UC_A": 1, "UC_B": 1}},
        "videos": {
            "OxS5YetSmPQ": {
                "video_id": "OxS5YetSmPQ",
                "status": "posted",
                "comment_id": "UgyZPVjAi3fbcnuoOWt4AaABAg",
                "estimated_cost_usd": 0.015361,
                "input_tokens": 8561,
                "output_tokens": 1200,
                "shared_published": True,
                "updated_at": "2026-12-11T17:12:05Z",
                "transcript_provider": "youtube-transcript-api-direct",
            },
            "mac_only": {
                "video_id": "mac_only",
                "status": "posted",
                "comment_id": "Ugx123",
                "updated_at": "2026-12-11T17:12:05Z",
            },
        },
    }

    merged = _MOD.merge_state_dicts(upstream, local)

    # Dashboard control flags ALWAYS honor upstream
    assert merged["bot_paused"] is True
    assert merged["shadowban_detected"] is True
    assert merged["shadowban_note"] == "Paused from dashboard"

    # Counters take max across both sides
    assert merged["daily_counts"]["2026-12-11"] == 3
    assert merged["daily_chapter_counts"]["2026-12-11"] == 15
    assert merged["daily_channel_comment_counts"]["2026-12-11"] == {"UC_A": 1, "UC_B": 1}

    # Posted comment & cost from Mac win over Cloud's later published_db_only overwrite
    assert merged["videos"]["OxS5YetSmPQ"]["status"] == "posted"
    assert merged["videos"]["OxS5YetSmPQ"]["comment_id"] == "UgyZPVjAi3fbcnuoOWt4AaABAg"
    assert merged["videos"]["OxS5YetSmPQ"]["estimated_cost_usd"] == 0.015361

    # Unique videos from both sides are preserved
    assert "cloud_only" in merged["videos"]
    assert "mac_only" in merged["videos"]
