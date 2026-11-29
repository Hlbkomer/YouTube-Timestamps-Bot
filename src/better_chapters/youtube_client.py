"""YouTube Data API v3 client for video metadata, channel resolution, and comment posting."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from better_chapters.config import Settings
from better_chapters.filters import parse_iso8601_duration
from better_chapters.models import VideoMetadata

logger = logging.getLogger(__name__)

YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
_CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")


class YouTubeClientError(Exception):
    """Base error for YouTube Data API operations."""


class CommentsDisabledError(YouTubeClientError):
    """Raised when comments are disabled on a target video."""


class QuotaExceededError(YouTubeClientError):
    """Raised when YouTube Data API daily quota is exhausted."""


class YouTubeClient:
    """Thin wrapper over YouTube Data API v3 supporting OAuth2 and optional API key reads."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._oauth_service: Any | None = None
        self._read_service: Any | None = None

    def _get_oauth_service(self) -> Any:
        if self._oauth_service is not None:
            return self._oauth_service

        if not self.settings.has_youtube_oauth:
            raise YouTubeClientError(
                "YouTube OAuth credentials are not configured "
                "(YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN)."
            )

        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials(
            token=None,
            refresh_token=self.settings.youtube_refresh_token,
            token_uri=TOKEN_URI,
            client_id=self.settings.youtube_client_id,
            client_secret=self.settings.youtube_client_secret,
            scopes=YOUTUBE_SCOPES,
        )
        creds.refresh(Request())
        self._oauth_service = build("youtube", "v3", credentials=creds, cache_discovery=False)
        return self._oauth_service

    def _get_read_service(self) -> Any:
        """Prefer OAuth service if available; fall back to read-only API key."""
        if self._read_service is not None:
            return self._read_service

        if self.settings.has_youtube_oauth:
            self._read_service = self._get_oauth_service()
            return self._read_service

        if self.settings.youtube_api_key:
            from googleapiclient.discovery import build

            self._read_service = build(
                "youtube",
                "v3",
                developerKey=self.settings.youtube_api_key,
                cache_discovery=False,
            )
            return self._read_service

        raise YouTubeClientError(
            "Configure either YouTube OAuth credentials or YOUTUBE_API_KEY to fetch video metadata."
        )

    def get_videos_metadata(self, video_ids: list[str]) -> dict[str, VideoMetadata]:
        """Batch-fetch video metadata in chunks of 50 (costs 1 quota unit per batch)."""
        if not video_ids:
            return {}

        service = self._get_read_service()
        results: dict[str, VideoMetadata] = {}

        # Deduplicate while preserving order
        unique_ids = list(dict.fromkeys(video_ids))
        for start in range(0, len(unique_ids), 50):
            batch = unique_ids[start : start + 50]
            try:
                response = (
                    service.videos()
                    .list(
                        part="snippet,contentDetails",
                        id=",".join(batch),
                        maxResults=50,
                    )
                    .execute()
                )
            except Exception as exc:  # noqa: BLE001
                self._raise_classified_error(exc, context="videos.list")

            for item in response.get("items", []):
                vid = item["id"]
                snippet = item.get("snippet", {})
                content_details = item.get("contentDetails", {})

                pub_raw = snippet.get("publishedAt", "")
                published_at = (
                    datetime.fromisoformat(pub_raw)
                    if pub_raw
                    else datetime.now(UTC)
                )

                results[vid] = VideoMetadata(
                    video_id=vid,
                    channel_id=snippet.get("channelId", ""),
                    channel_title=snippet.get("channelTitle", ""),
                    title=snippet.get("title", ""),
                    description=snippet.get("description", ""),
                    published_at=published_at,
                    duration_seconds=parse_iso8601_duration(content_details.get("duration", "")),
                    live_broadcast_content=snippet.get("liveBroadcastContent", "none"),
                    default_language=snippet.get("defaultLanguage"),
                    default_audio_language=snippet.get("defaultAudioLanguage"),
                )

        return results

    def post_comment(self, video_id: str, comment_text: str) -> str:
        """Post a top-level comment via commentThreads.insert (50 quota units)."""
        service = self._get_oauth_service()
        try:
            response = (
                service.commentThreads()
                .insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "videoId": video_id,
                            "topLevelComment": {
                                "snippet": {
                                    "textOriginal": comment_text,
                                }
                            },
                        }
                    },
                )
                .execute()
            )
        except Exception as exc:  # noqa: BLE001
            self._raise_classified_error(exc, context=f"commentThreads.insert({video_id})")

        comment_id = str(response.get("id", ""))
        logger.info("Posted comment %s on video %s", comment_id, video_id)
        return comment_id

    def resolve_channel(self, handle_or_id: str) -> tuple[str, str]:
        """Resolve a YouTube @handle, URL, or UC... ID to (channel_id, channel_title)."""
        cleaned = handle_or_id.strip().rstrip("/")
        if "youtube.com/" in cleaned:
            cleaned = cleaned.split("youtube.com/", 1)[1].lstrip("/")
            if cleaned.startswith("channel/"):
                cleaned = cleaned.split("/", 1)[1].split("/")[0]
            else:
                cleaned = cleaned.split("/")[0]

        service = self._get_read_service()
        if _CHANNEL_ID_RE.match(cleaned):
            resp = service.channels().list(part="snippet", id=cleaned).execute()
        else:
            handle = cleaned if cleaned.startswith("@") else f"@{cleaned}"
            resp = service.channels().list(part="snippet", forHandle=handle).execute()

        items = resp.get("items", [])
        if not items:
            raise YouTubeClientError(f"Channel not found for '{handle_or_id}'")

        item = items[0]
        return str(item["id"]), str(item["snippet"]["title"])

    @staticmethod
    def _raise_classified_error(exc: Exception, *, context: str) -> None:
        msg = str(exc)
        if "commentsDisabled" in msg:
            raise CommentsDisabledError(f"Comments disabled ({context}): {exc}") from exc
        if "quotaExceeded" in msg:
            raise QuotaExceededError(f"YouTube API quota exceeded ({context}): {exc}") from exc
        raise YouTubeClientError(f"YouTube API error ({context}): {exc}") from exc


def run_interactive_oauth_flow(client_secrets_path: Path) -> dict[str, str]:
    """Run one-time local browser OAuth consent flow and return credentials for CI secrets."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not client_secrets_path.exists():
        raise FileNotFoundError(f"OAuth client secrets file not found: {client_secrets_path}")

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets_path), YOUTUBE_SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        raise YouTubeClientError(
            "Google did not return a refresh_token. Revoke previous app access at "
            "https://myaccount.google.com/permissions and re-run with prompt='consent'."
        )
    return {
        "YOUTUBE_CLIENT_ID": creds.client_id or "",
        "YOUTUBE_CLIENT_SECRET": creds.client_secret or "",
        "YOUTUBE_REFRESH_TOKEN": creds.refresh_token,
    }
