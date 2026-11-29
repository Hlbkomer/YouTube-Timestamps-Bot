"""Configuration loader for environment variables and channels.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from better_chapters.models import ChannelConfig, ChannelsFile


class Settings(BaseSettings):
    """Application settings loaded from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Safety guardrails
    dry_run: bool = True
    max_comments_per_day: int = Field(default=5, ge=0)
    max_comments_per_run: int = Field(default=2, ge=1)

    # Gemini API
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_enable_search: bool = True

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

    # Shared chapters GitHub repository (for Safari extension instant lookup)
    shared_chapters_token: str = ""
    shared_chapters_repo: str = "Hlbkomer/YouTube-Shared-Chapters"
    shared_chapters_branch: str = "main"

    # Timing & filtering
    min_duration_minutes: int = Field(default=15, ge=1)
    max_video_age_hours: int = Field(default=24, ge=1)
    max_transcript_wait_hours: int = Field(default=6, ge=1)
    comment_delay_seconds: float = Field(default=15.0, ge=0.0)

    # Paths & logging
    channels_config_path: Path = Path("config/channels.yaml")
    state_file_path: Path = Path("data/state.json")
    posted_log_path: Path = Path("POSTED_COMMENTS.md")
    log_level: str = "INFO"

    @property
    def has_shared_chapters(self) -> bool:
        tok = self.shared_chapters_token.strip()
        return bool(tok and not tok.startswith("your-") and self.shared_chapters_repo.strip())

    @property
    def has_youtube_oauth(self) -> bool:
        vals = (
            self.youtube_client_id,
            self.youtube_client_secret,
            self.youtube_refresh_token,
        )
        return all(v and not v.startswith("your-") for v in vals)


def load_channels(path: Path, default_min_duration_minutes: int = 15) -> list[ChannelConfig]:
    """Load enabled channels from YAML config, applying default overrides."""
    if not path.exists():
        raise FileNotFoundError(f"Channels config not found at {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    parsed = ChannelsFile.model_validate(raw)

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


def append_channel_to_config(
    path: Path,
    *,
    name: str,
    channel_id: str,
    min_duration_minutes: int = 15,
    languages: list[str] | None = None,
) -> bool:
    """Append a channel entry to channels.yaml while preserving comments/formatting.

    Returns True if added, False if channel_id is already present.
    """
    existing_text = path.read_text(encoding="utf-8") if path.exists() else ""
    raw = yaml.safe_load(existing_text) or {}
    parsed = ChannelsFile.model_validate(raw)
    if any(ch.channel_id == channel_id for ch in parsed.channels):
        return False

    langs = languages or ["en"]
    safe_name = name.strip()
    langs_block = "\n".join(f"      - {lang}" for lang in langs)
    entry = (
        f"\n  - name: {safe_name}\n"
        f"    channel_id: {channel_id}\n"
        f"    enabled: true\n"
        f"    min_duration_minutes: {min_duration_minutes}\n"
        f"    languages:\n"
        f"{langs_block}\n"
    )

    separator = "" if existing_text.endswith("\n") else "\n"
    path.write_text(existing_text + separator + entry, encoding="utf-8")
    return True
