"""Pluggable YouTube transcript fetchers with automatic cloud fallback."""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

from better_chapters.config import Settings
from better_chapters.models import TranscriptResult, TranscriptSegment, VideoMetadata

logger = logging.getLogger(__name__)


def resolve_preferred_languages(
    video: VideoMetadata | None,
    fallback_languages: list[str] | None = None,
) -> list[str]:
    """Build ordered transcript language list prioritizing the video's native audio language."""
    ordered: list[str] = []

    def _add(code: str | None) -> None:
        if not code:
            return
        cleaned = code.strip()
        if not cleaned:
            return
        if cleaned not in ordered:
            ordered.append(cleaned)
        base = cleaned.split("-")[0].lower()
        if base and base not in ordered:
            ordered.append(base)

    if video is not None:
        _add(video.default_audio_language)
        _add(video.default_language)

    for lang in fallback_languages or ["en"]:
        _add(lang)

    return ordered or ["en"]


class TranscriptError(Exception):
    """Base error for transcript retrieval."""


class TranscriptNotReadyError(TranscriptError):
    """Captions are not yet available for this video (retryable)."""


class TranscriptBlockedError(TranscriptError):
    """Provider was rate-limited or IP-blocked by YouTube (triggers fallback)."""


class TranscriptUnavailableError(TranscriptError):
    """Video is unavailable or transcript cannot be fetched permanently."""


class TranscriptProvider(Protocol):
    """Interface for transcript providers."""

    name: str

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        """Fetch timed transcript segments for a video."""
        ...


class DirectYouTubeTranscriptProvider:
    """Fetches transcripts using youtube-transcript-api (optionally via proxy)."""

    def __init__(
        self,
        *,
        name: str = "youtube-transcript-api",
        proxy_url: str | None = None,
        webshare_username: str | None = None,
        webshare_password: str | None = None,
    ) -> None:
        self.name = name
        self.proxy_url = proxy_url
        self.webshare_username = webshare_username
        self.webshare_password = webshare_password

    def _build_api(self):
        from youtube_transcript_api import YouTubeTranscriptApi

        proxy_config = None
        if self.webshare_username and self.webshare_password:
            from youtube_transcript_api.proxies import WebshareProxyConfig

            proxy_config = WebshareProxyConfig(
                proxy_username=self.webshare_username,
                proxy_password=self.webshare_password,
            )
        elif self.proxy_url:
            from youtube_transcript_api.proxies import GenericProxyConfig

            proxy_config = GenericProxyConfig(
                http_url=self.proxy_url,
                https_url=self.proxy_url,
            )

        return YouTubeTranscriptApi(proxy_config=proxy_config)

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        from youtube_transcript_api import _errors as ytt_errors

        api = self._build_api()
        langs = languages or ["en"]

        try:
            fetched = api.fetch(video_id, languages=langs)
        except Exception as exc:
            cls_name = type(exc).__name__
            msg = str(exc)

            # If preferred languages weren't found (e.g. non-English video without metadata),
            # pick the first available original transcript track instead of failing over.
            if cls_name == "NoTranscriptFound":
                try:
                    available = list(api.list(video_id))
                    manual = [t for t in available if not getattr(t, "is_generated", False)]
                    chosen = manual[0] if manual else (available[0] if available else None)
                    if chosen is not None:
                        logger.info(
                            "Requested languages %s unavailable for %s; using native track '%s'.",
                            langs,
                            video_id,
                            getattr(chosen, "language_code", "unknown"),
                        )
                        fetched = chosen.fetch()
                    else:
                        raise TranscriptNotReadyError(
                            f"{self.name} found no transcript yet for {video_id}: {exc}"
                        ) from exc
                except TranscriptNotReadyError:
                    raise
                except Exception as list_exc:
                    raise TranscriptNotReadyError(
                        f"{self.name} found no transcript yet for {video_id}: {list_exc}"
                    ) from list_exc
            else:
                blocked_names = {"RequestBlocked", "IpBlocked", "TooManyRequests"}
                not_ready_names = {"TranscriptsDisabled"}
                unavailable_names = {"VideoUnavailable", "InvalidVideoId", "AgeRestricted"}

                if cls_name in blocked_names or "429" in msg or "blocking requests" in msg.lower():
                    raise TranscriptBlockedError(
                        f"{self.name} blocked for {video_id}: {exc}"
                    ) from exc
                if cls_name in not_ready_names:
                    raise TranscriptNotReadyError(
                        f"{self.name} found no transcript yet for {video_id}: {exc}"
                    ) from exc
                if cls_name in unavailable_names:
                    raise TranscriptUnavailableError(
                        f"{self.name} video unavailable {video_id}: {exc}"
                    ) from exc

                # Treat other youtube-transcript-api or requests network failures as IP/network blocks
                exc_module = type(exc).__module__ or ""
                if isinstance(
                    exc, getattr(ytt_errors, "YouTubeTranscriptApiException", Exception)
                ) or exc_module.startswith(("requests.", "urllib3.")):
                    raise TranscriptBlockedError(f"{self.name} error for {video_id}: {exc}") from exc
                raise

        raw_snippets = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else list(fetched)
        segments = [
            TranscriptSegment(
                start=float(item["start"]),
                duration=float(item.get("duration", 0.0)),
                text=str(item.get("text", "")).strip(),
            )
            for item in raw_snippets
            if str(item.get("text", "")).strip()
        ]
        if not segments:
            raise TranscriptNotReadyError(f"{self.name} returned empty transcript for {video_id}")

        language = getattr(fetched, "language_code", langs[0])
        return TranscriptResult(
            video_id=video_id,
            language=language,
            provider=self.name,
            segments=segments,
        )


class SupadataTranscriptProvider:
    """Fallback transcript provider using Supadata API (https://supadata.ai)."""

    BASE_URL = "https://api.supadata.ai/v1/youtube/transcript"

    def __init__(
        self,
        api_key: str,
        http_client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.name = "supadata"
        self.api_key = api_key
        self._http_client = http_client
        self.timeout = timeout

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        langs = languages or ["en"]
        params = {
            "videoId": video_id,
            "text": "false",
            "lang": langs[0],
        }
        headers = {"x-api-key": self.api_key}

        def _do_request(client: httpx.Client) -> httpx.Response:
            return client.get(self.BASE_URL, params=params, headers=headers, timeout=self.timeout)

        if self._http_client is not None:
            resp = _do_request(self._http_client)
        else:
            with httpx.Client(timeout=self.timeout) as client:
                resp = _do_request(client)

        if resp.status_code == 429:
            raise TranscriptBlockedError(f"Supadata rate-limited for {video_id}")
        if resp.status_code in (404, 206):
            raise TranscriptNotReadyError(
                f"Supadata transcript not ready for {video_id} (HTTP {resp.status_code})"
            )
        if resp.status_code >= 400:
            raise TranscriptBlockedError(
                f"Supadata HTTP {resp.status_code} for {video_id}: {resp.text[:200]}"
            )

        data = resp.json()
        raw_content = data.get("content")
        if not isinstance(raw_content, list) or not raw_content:
            raise TranscriptNotReadyError(f"Supadata returned empty content for {video_id}")

        segments: list[TranscriptSegment] = []
        for item in raw_content:
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            # Supadata returns offset and duration in milliseconds
            offset_ms = float(item.get("offset", 0.0))
            duration_ms = float(item.get("duration", 0.0))
            segments.append(
                TranscriptSegment(
                    start=offset_ms / 1000.0,
                    duration=duration_ms / 1000.0,
                    text=text,
                )
            )

        if not segments:
            raise TranscriptNotReadyError(f"Supadata returned no usable segments for {video_id}")

        return TranscriptResult(
            video_id=video_id,
            language=str(data.get("lang", langs[0])),
            provider=self.name,
            segments=segments,
        )


class ChainedTranscriptFetcher:
    """Tries configured transcript providers in order until one succeeds."""

    def __init__(self, providers: list[TranscriptProvider]) -> None:
        if not providers:
            raise ValueError("At least one transcript provider must be configured.")
        self.providers = providers

    def fetch(self, video_id: str, languages: list[str] | None = None) -> TranscriptResult:
        langs = languages or ["en"]
        last_error: Exception | None = None

        for provider in self.providers:
            try:
                logger.info("Fetching transcript for %s via %s", video_id, provider.name)
                return provider.fetch(video_id, langs)
            except TranscriptUnavailableError:
                raise
            except TranscriptNotReadyError as exc:
                logger.info("Transcript not ready via %s for %s: %s", provider.name, video_id, exc)
                # Direct / proxy provider already reached YouTube without an IP block and confirmed
                # no captions exist yet; stop immediately so we don't burn paid Supadata credits.
                raise
            except (TranscriptBlockedError, httpx.HTTPError) as exc:
                logger.warning(
                    "Transcript provider %s failed/blocked for %s (%s); trying next provider.",
                    provider.name,
                    video_id,
                    exc,
                )
                last_error = exc

        if last_error is not None:
            raise last_error
        raise TranscriptNotReadyError(f"Unable to fetch transcript for {video_id}")


def build_transcript_fetcher(settings: Settings) -> ChainedTranscriptFetcher:
    """Build the default provider chain: direct first, then proxy/API fallbacks."""
    providers: list[TranscriptProvider] = [
        DirectYouTubeTranscriptProvider(name="youtube-transcript-api-direct")
    ]

    if settings.webshare_proxy_username and settings.webshare_proxy_password:
        providers.append(
            DirectYouTubeTranscriptProvider(
                name="youtube-transcript-api-webshare",
                webshare_username=settings.webshare_proxy_username,
                webshare_password=settings.webshare_proxy_password,
            )
        )
    elif settings.transcript_proxy_url:
        providers.append(
            DirectYouTubeTranscriptProvider(
                name="youtube-transcript-api-proxy",
                proxy_url=settings.transcript_proxy_url,
            )
        )

    if settings.supadata_api_key:
        providers.append(SupadataTranscriptProvider(api_key=settings.supadata_api_key))

    return ChainedTranscriptFetcher(providers)
