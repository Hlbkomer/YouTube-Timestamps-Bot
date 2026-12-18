"""Configuration loader and editor for environment variables and channels.yaml."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from better_chapters.models import (
    USER_OWNER,
    ChannelConfig,
    ChannelsFile,
    CommentMode,
)
from better_chapters.state import atomic_write_text

_CHANNELS_HEADER = """\
# Channels watched by Better Chapters (managed by you + El Chapo Boto).
# Manage via the Control Panel (https://hlbkomer.github.io/YouTube-Timestamps-Bot/) or `uv run better-chapters dashboard`.
#
# Per-channel options:
#   - added_by: "user" (VIP: always gets comments) or "el-chapo-boto" (smart comment pool)
#   - comment_mode: "comment" (Shared DB + YouTube comment) or "db_only" (Shared DB only)
#   - min_duration_minutes: override global minimum length
#   - max_comments_per_day: optional per-channel daily comment cap
#   - skip_livestreams: set to true to skip live, upcoming, and finished livestream VODs
#   - languages: preferred transcript languages (defaults to ["en"])
#   - enabled: set to false to pause a channel without removing it
"""


class Settings(BaseSettings):
    """Application settings loaded from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Safety guardrails & separated VIP vs El Chapo Boto pool budgets
    dry_run: bool = True
    force_db_only: bool = False
    runner_label: str = "mac-local"
    mac_heartbeat_utc: str = ""
    # Global emergency safety fuses (high so user-added VIP channels always run)
    max_comments_per_day: int = Field(default=60, ge=0)
    max_chapters_per_day: int = Field(default=60, ge=0)
    max_comments_per_run: int = Field(default=2, ge=1)
    max_chapters_per_run: int = Field(default=4, ge=1)
    # Independent El Chapo Boto pool limits
    max_bot_pool_channels: int = Field(default=30, ge=1)
    max_bot_pool_chapters_per_day: int = Field(default=20, ge=0)
    max_bot_pool_comments_per_day: int = Field(default=20, ge=0)
    max_bot_channel_comments_per_day: int = Field(default=1, ge=1)
    max_comments_per_hour: int = Field(default=6, ge=1)
    comment_delay_seconds: float = Field(default=15.0, ge=0.0)
    comment_jitter_seconds: float = Field(default=15.0, ge=0.0)

    # Gemini API
    gemini_api_key: str = ""
    gemini_model: str = "gemini-helium"
    gemini_enable_search: bool = True
    gemini_thinking_level: str = "low"
    gemini_service_tier: str = "flex"

    # YouTube Data API v3
    youtube_api_key: str = ""
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_refresh_token: str = ""

    # Optional transcript fallbacks
    supadata_api_key: str = ""
    transcript_proxy_url: str = ""
    webshare_proxy_username: str = ""
    webshare_proxy_password: str = ""
    direct_transcript_cooldown_hours: float = Field(default=48.0, ge=0.0)

    # Shared chapters GitHub repository (for Safari extension instant lookup)
    shared_chapters_token: str = ""
    shared_chapters_repo: str = "Hlbkomer/YouTube-Shared-Chapters"
    shared_chapters_branch: str = "main"

    # Private LZMA transcript cache repository (optional, strictly private)
    transcript_cache_token: str = ""
    transcript_cache_repo: str = ""
    transcript_cache_branch: str = "main"

    # Timing & filtering
    min_duration_minutes: int = Field(default=15, ge=1)
    max_video_age_hours: int = Field(default=24, ge=1)
    max_transcript_wait_hours: int = Field(default=6, ge=1)

    # Automated channel discovery (El Chapo Boto)
    discovery_max_per_week: int = Field(default=3, ge=1)
    discovery_min_subscribers: int = Field(default=50_000, ge=0)
    discovery_sweet_spot_min_subscribers: int = Field(default=100_000, ge=0)
    discovery_mega_min_subscribers: int = Field(default=2_000_000, ge=0)
    discovery_min_avg_duration_minutes: int = Field(default=15, ge=1)
    discovery_active_days: int = Field(default=14, ge=1)

    # Paths & logging
    channels_config_path: Path = Path("config/channels.yaml")
    discovery_config_path: Path = Path("config/discovery.yaml")
    state_file_path: Path = Path("data/state.json")
    dashboard_json_path: Path = Path("docs/dashboard.json")
    log_level: str = "INFO"

    @property
    def has_shared_chapters(self) -> bool:
        tok = self.shared_chapters_token.strip()
        return bool(tok and not tok.startswith("your-") and self.shared_chapters_repo.strip())

    @property
    def has_transcript_cache(self) -> bool:
        tok = self.transcript_cache_token.strip()
        return bool(tok and not tok.startswith("your-") and self.transcript_cache_repo.strip())

    @property
    def has_youtube_oauth(self) -> bool:
        vals = (
            self.youtube_client_id,
            self.youtube_client_secret,
            self.youtube_refresh_token,
        )
        return all(v and not v.startswith("your-") for v in vals)

    @property
    def has_youtube_api_key(self) -> bool:
        val = self.youtube_api_key.strip()
        return bool(val and not val.startswith("your-"))

    @property
    def has_gemini_api_key(self) -> bool:
        val = self.gemini_api_key.strip()
        return bool(val and not val.startswith("your-"))

    @property
    def has_supadata_api_key(self) -> bool:
        val = self.supadata_api_key.strip()
        return bool(val and not val.startswith("your-"))


def load_channels_file(path: Path) -> ChannelsFile:
    """Load the full channels.yaml structure including disabled and rejected channels."""
    if not path.exists():
        raise FileNotFoundError(f"Channels config not found at {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return ChannelsFile.model_validate(raw)


def load_channels(path: Path, default_min_duration_minutes: int = 15) -> list[ChannelConfig]:
    """Load enabled channels from YAML config, applying default overrides."""
    parsed = load_channels_file(path)

    yaml_default_min = parsed.defaults.get("min_duration_minutes", default_min_duration_minutes)
    yaml_default_langs = parsed.defaults.get("languages", ["en"])

    channels: list[ChannelConfig] = []
    for ch in parsed.channels:
        if not ch.enabled:
            continue
        min_dur = (
            ch.min_duration_minutes
            if ch.min_duration_minutes is not None
            else int(yaml_default_min)  # type: ignore[arg-type]
        )
        langs = ch.languages or list(yaml_default_langs)  # type: ignore[arg-type]
        channels.append(
            ch.model_copy(
                update={
                    "min_duration_minutes": min_dur,
                    "languages": langs,
                }
            )
        )
    return channels


def save_channels_file(path: Path, data: ChannelsFile) -> None:
    """Write channels.yaml cleanly with deterministic formatting and helpful header."""
    defaults = data.defaults or {"min_duration_minutes": 15, "languages": ["en"]}
    serialized_channels: list[dict[str, object]] = []
    for ch in data.channels:
        item: dict[str, object] = {
            "name": ch.name.strip(),
            "channel_id": ch.channel_id.strip(),
            "enabled": ch.enabled,
            "added_by": ch.added_by,
        }
        if ch.added_at:
            item["added_at"] = ch.added_at
        item["comment_mode"] = str(ch.comment_mode)
        if ch.category:
            item["category"] = ch.category
        if ch.min_duration_minutes is not None:
            item["min_duration_minutes"] = ch.min_duration_minutes
        if ch.max_comments_per_day is not None:
            item["max_comments_per_day"] = ch.max_comments_per_day
        if ch.skip_livestreams:
            item["skip_livestreams"] = True
        item["languages"] = list(ch.languages or ["en"])
        serialized_channels.append(item)

    payload: dict[str, object] = {
        "defaults": defaults,
        "channels": serialized_channels,
    }
    if data.rejected_channels:
        payload["rejected_channels"] = sorted(dict.fromkeys(data.rejected_channels))
    else:
        payload["rejected_channels"] = []
    if data.rejected_channel_names:
        kept_names = {
            cid: name
            for cid, name in sorted(data.rejected_channel_names.items())
            if cid in payload["rejected_channels"] and name
        }
        if kept_names:
            payload["rejected_channel_names"] = kept_names

    header = _CHANNELS_HEADER
    if path.exists():
        leading_comments: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or (leading_comments and not line.strip()):
                leading_comments.append(line)
            else:
                break
        if leading_comments:
            header = "\n".join(leading_comments).rstrip() + "\n"

    body = yaml.safe_dump(
        payload,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    atomic_write_text(path, header + "\n" + body)


def append_channel_to_config(
    path: Path,
    *,
    name: str,
    channel_id: str,
    min_duration_minutes: int = 15,
    languages: list[str] | None = None,
    added_by: str = USER_OWNER,
    comment_mode: CommentMode = CommentMode.COMMENT,
    category: str | None = None,
    added_at: str | None = None,
) -> bool:
    """Add a channel entry to channels.yaml if not already present.

    If manually added by the user, also removes channel_id from rejected_channels.
    Returns True if added, False if channel_id is already present.
    """
    if path.exists():
        parsed = load_channels_file(path)
    else:
        parsed = ChannelsFile(defaults={"min_duration_minutes": 15, "languages": ["en"]})

    clean_id = channel_id.strip()
    if any(ch.channel_id == clean_id for ch in parsed.channels):
        return False

    if added_by == USER_OWNER and clean_id in parsed.rejected_channels:
        parsed.rejected_channels = [cid for cid in parsed.rejected_channels if cid != clean_id]
        parsed.rejected_channel_names.pop(clean_id, None)

    new_ch = ChannelConfig(
        name=name.strip(),
        channel_id=clean_id,
        enabled=True,
        added_by=added_by,
        added_at=added_at or datetime.now(UTC).strftime("%Y-%m-%d"),
        comment_mode=comment_mode,
        category=category,
        min_duration_minutes=min_duration_minutes,
        languages=languages or ["en"],
    )
    parsed.channels.append(new_ch)
    save_channels_file(path, parsed)
    return True


def remove_channel_from_config(
    path: Path,
    channel_id: str,
    *,
    record_rejection: bool = True,
) -> ChannelConfig | None:
    """Remove a channel from channels.yaml and optionally add its ID to rejected_channels."""
    parsed = load_channels_file(path)
    clean_id = channel_id.strip()
    removed: ChannelConfig | None = None
    remaining: list[ChannelConfig] = []

    for ch in parsed.channels:
        if ch.channel_id == clean_id and removed is None:
            removed = ch
        else:
            remaining.append(ch)

    if removed is None:
        return None

    parsed.channels = remaining
    if record_rejection:
        if clean_id not in parsed.rejected_channels:
            parsed.rejected_channels.append(clean_id)
        if removed.name.strip():
            parsed.rejected_channel_names[clean_id] = removed.name.strip()
    save_channels_file(path, parsed)
    return removed


def update_channel_in_config(
    path: Path,
    channel_id: str,
    *,
    enabled: bool | None = None,
    comment_mode: CommentMode | None = None,
    added_by: str | None = None,
    min_duration_minutes: int | None = None,
    category: str | None = None,
) -> ChannelConfig | None:
    """Update fields on an existing channel in channels.yaml."""
    parsed = load_channels_file(path)
    clean_id = channel_id.strip()
    updated: ChannelConfig | None = None

    for idx, ch in enumerate(parsed.channels):
        if ch.channel_id != clean_id:
            continue
        updates: dict[str, object] = {}
        if enabled is not None:
            updates["enabled"] = enabled
        if comment_mode is not None:
            updates["comment_mode"] = comment_mode
        if added_by is not None:
            updates["added_by"] = added_by
        if min_duration_minutes is not None:
            updates["min_duration_minutes"] = min_duration_minutes
        if category is not None:
            updates["category"] = category or None
        updated = ch.model_copy(update=updates)
        parsed.channels[idx] = updated
        break

    if updated is None:
        return None

    save_channels_file(path, parsed)
    return updated


def unblock_rejected_channel(path: Path, channel_id: str) -> bool:
    """Remove a channel ID from rejected_channels so discovery can consider it again."""
    parsed = load_channels_file(path)
    clean_id = channel_id.strip()
    if clean_id not in parsed.rejected_channels:
        return False
    parsed.rejected_channels = [cid for cid in parsed.rejected_channels if cid != clean_id]
    parsed.rejected_channel_names.pop(clean_id, None)
    save_channels_file(path, parsed)
    return True
