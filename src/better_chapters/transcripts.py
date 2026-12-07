"""Pluggable YouTube transcript fetchers with automatic cloud fallback."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Protocol

import requests
from supadata import Supadata
from supadata.errors import SupadataError
from supadata.types import BatchJob, Transcript, TranscriptChunk, filter_dict_for_dataclass

from better_chapters.config import Settings
from better_chapters.models import TranscriptResult, TranscriptSegment, VideoMetadata
from better_chapters.state import atomic_write_text, utc_now
from better_chapters.transcript_cache import TranscriptCacheClient

logger = logging.getLogger(__name__)
DIRECT_PROVIDER_NAME = "youtube-transcript-api-direct"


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


class _TimeoutSession(requests.Session):
    """requests.Session that enforces a default timeout on every HTTP call."""

    def __init__(self, timeout: float = 20.0) -> None:
        super().__init__()
        self._timeout = timeout

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self._timeout)
        return super().request(method, url, *args, **kwargs)


class DirectYouTubeTranscriptProvider:
    """Fetches transcripts using youtube-transcript-api (optionally via proxy)."""

    def __init__(
        self,
        *,
        name: str = "youtube-transcript-api",
        proxy_url: str | None = None,
        webshare_username: str | None = None,
        webshare_password: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.name = name
        self.proxy_url = proxy_url
        self.webshare_username = webshare_username
        self.webshare_password = webshare_password
        self.timeout = timeout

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

        return YouTubeTranscriptApi(
            proxy_config=proxy_config,
            http_client=_TimeoutSession(timeout=self.timeout),
        )

    def _classify_direct_error(
        self,
        video_id: str,
        exc: Exception,
        ytt_errors: Any,
        *,
        fallback_not_ready: bool = False,
    ) -> NoReturn:
        cls_name = type(exc).__name__
        msg = str(exc)
        blocked_names = {"RequestBlocked", "IpBlocked", "TooManyRequests"}
        not_ready_names = {"TranscriptsDisabled", "NoTranscriptFound"}
        unavailable_names = {"VideoUnavailable", "InvalidVideoId", "AgeRestricted"}

        if cls_name in blocked_names or "429" in msg or "blocking requests" in msg.lower():
            raise TranscriptBlockedError(f"{self.name} blocked for {video_id}: {exc}") from exc
        if cls_name in not_ready_names:
            raise TranscriptNotReadyError(
                f"{self.name} found no transcript yet for {video_id}: {exc}"
            ) from exc
        if cls_name in unavailable_names:
            raise TranscriptUnavailableError(
                f"{self.name} video unavailable {video_id}: {exc}"
            ) from exc

        exc_module = type(exc).__module__ or ""
        if isinstance(
            exc, getattr(ytt_errors, "YouTubeTranscriptApiException", Exception)
        ) or exc_module.startswith(("requests.", "urllib3.")):
            raise TranscriptBlockedError(f"{self.name} error for {video_id}: {exc}") from exc

        if fallback_not_ready:
            raise TranscriptNotReadyError(
                f"{self.name} found no transcript yet for {video_id}: {exc}"
            ) from exc
        raise exc

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        from youtube_transcript_api import _errors as ytt_errors

        api = self._build_api()
        langs = languages or ["en"]

        try:
            fetched = api.fetch(video_id, languages=langs)
        except Exception as exc:  # noqa: BLE001
            cls_name = type(exc).__name__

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
                except Exception as list_exc:  # noqa: BLE001
                    self._classify_direct_error(
                        video_id, list_exc, ytt_errors, fallback_not_ready=True
                    )
            else:
                self._classify_direct_error(video_id, exc, ytt_errors)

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


class _ResilientSupadata(Supadata):
    """Supadata SDK client with request timeouts and forward-compatible response filtering."""

    def __init__(self, api_key: str, *, timeout: float = 30.0) -> None:
        super().__init__(api_key=api_key)
        self._timeout = timeout

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("timeout", self._timeout)
        data = super()._request(method, path, **kwargs)
        if path == "/transcript" and isinstance(data, dict) and "job_id" not in data:
            data = filter_dict_for_dataclass(data, Transcript)
            if isinstance(data.get("content"), list):
                data["content"] = [
                    filter_dict_for_dataclass(chunk, TranscriptChunk)
                    if isinstance(chunk, dict)
                    else chunk
                    for chunk in data["content"]
                ]
        return data


class SupadataTranscriptProvider:
    """Fallback transcript provider using the official Supadata Python SDK (https://supadata.ai)."""

    def __init__(
        self,
        api_key: str,
        client: Supadata | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.name = "supadata"
        self.api_key = api_key
        self._client = client
        self.timeout = timeout

    def _get_client(self) -> Supadata:
        if self._client is None:
            self._client = _ResilientSupadata(api_key=self.api_key, timeout=self.timeout)
        return self._client

    def _handle_http_error(self, video_id: str, exc: requests.HTTPError) -> NoReturn:
        status_code = exc.response.status_code if exc.response is not None else 0
        if status_code == 429:
            raise TranscriptBlockedError(f"Supadata rate-limited for {video_id}") from exc
        if status_code in (404, 206):
            raise TranscriptNotReadyError(
                f"Supadata transcript not ready for {video_id} (HTTP {status_code})"
            ) from exc
        body = exc.response.text[:200] if exc.response is not None else str(exc)
        raise TranscriptBlockedError(
            f"Supadata HTTP {status_code} for {video_id}: {body}"
        ) from exc

    def fetch(self, video_id: str, languages: list[str]) -> TranscriptResult:
        langs = languages or ["en"]
        primary_lang = langs[0].split("-")[0].lower() or "en"
        url = f"https://www.youtube.com/watch?v={video_id}"
        client = self._get_client()

        try:
            result = client.transcript(
                url=url,
                lang=primary_lang,
                text=False,
                mode="native",
            )
        except SupadataError as exc:
            err_code = (exc.error or "").lower()
            cause = exc.__cause__
            status_code = (
                cause.response.status_code
                if isinstance(cause, requests.HTTPError) and cause.response is not None
                else 0
            )
            if status_code == 429 or any(
                token in err_code
                for token in ("rate", "limit", "quota", "unauthorized", "forbidden")
            ):
                raise TranscriptBlockedError(
                    f"Supadata blocked/rate-limited for {video_id}: {exc}"
                ) from exc
            if status_code in (404, 206) or any(
                token in err_code for token in ("unavailable", "not-found", "no-transcript")
            ):
                raise TranscriptNotReadyError(
                    f"Supadata transcript not ready for {video_id}: {exc}"
                ) from exc
            raise TranscriptBlockedError(f"Supadata API error for {video_id}: {exc}") from exc
        except requests.HTTPError as exc:
            self._handle_http_error(video_id, exc)
        except requests.RequestException as exc:
            raise TranscriptBlockedError(f"Supadata network error for {video_id}: {exc}") from exc
        except TypeError as exc:
            if isinstance(exc.__context__, requests.HTTPError):
                self._handle_http_error(video_id, exc.__context__)
            raise TranscriptBlockedError(f"Supadata SDK parse error for {video_id}: {exc}") from exc
        except ValueError as exc:
            raise TranscriptBlockedError(f"Supadata invalid JSON for {video_id}: {exc}") from exc

        if isinstance(result, BatchJob):
            raise TranscriptNotReadyError(
                f"Supadata returned async job {result.job_id} for {video_id}"
            )

        raw_content = getattr(result, "content", None)
        if not isinstance(raw_content, list) or not raw_content:
            raise TranscriptNotReadyError(f"Supadata returned empty content for {video_id}")

        segments: list[TranscriptSegment] = []
        for item in raw_content:
            if isinstance(item, dict):
                raw_text = item.get("text", "")
                offset_ms = float(item.get("offset", 0.0))
                duration_ms = float(item.get("duration", 0.0))
            else:
                raw_text = getattr(item, "text", "")
                offset_ms = float(getattr(item, "offset", 0.0))
                duration_ms = float(getattr(item, "duration", 0.0))
            text = str(raw_text).strip()
            if not text:
                continue
            # Supadata returns offset and duration in milliseconds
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
            language=str(getattr(result, "lang", None) or langs[0]),
            provider=self.name,
            segments=segments,
        )


class ChainedTranscriptFetcher:
    """Tries configured transcript providers in order until one succeeds (with optional LZMA cache)."""

    def __init__(
        self,
        providers: list[TranscriptProvider],
        *,
        cache: TranscriptCacheClient | None = None,
        direct_cooldown_path: Path | None = None,
        direct_cooldown_hours: float = 48.0,
    ) -> None:
        if not providers:
            raise ValueError("At least one transcript provider must be configured.")
        self.providers = providers
        self.cache = cache
        self.direct_cooldown_path = direct_cooldown_path
        self.direct_cooldown_hours = max(0.0, float(direct_cooldown_hours))

    def _active_direct_cooldown_until(self) -> datetime | None:
        if self.direct_cooldown_path is None or self.direct_cooldown_hours <= 0:
            return None
        if not self.direct_cooldown_path.exists():
            return None
        try:
            payload = json.loads(self.direct_cooldown_path.read_text(encoding="utf-8"))
            raw_until = payload.get("paused_until_utc")
            if not raw_until:
                return None
            until = datetime.fromisoformat(str(raw_until))
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            if utc_now() < until:
                return until
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ignoring unreadable direct cooldown file %s: %s", self.direct_cooldown_path, exc)
        return None

    def _record_direct_cooldown(self, reason: str) -> datetime | None:
        if self.direct_cooldown_path is None or self.direct_cooldown_hours <= 0:
            return None
        now = utc_now()
        until = now + timedelta(hours=self.direct_cooldown_hours)
        payload = {
            "blocked_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "paused_until_utc": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cooldown_hours": self.direct_cooldown_hours,
            "reason": reason[:300],
        }
        try:
            atomic_write_text(
                self.direct_cooldown_path,
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed persisting direct transcript cooldown (%s); continuing.", exc)
            return None
        return until

    def fetch(self, video_id: str, languages: list[str] | None = None) -> TranscriptResult:
        langs = languages or ["en"]

        if self.cache is not None:
            try:
                cached = self.cache.get(video_id)
                if cached is not None:
                    logger.info(
                        "Loaded cached LZMA transcript for %s (lang=%s, %d segments).",
                        video_id,
                        cached.language,
                        len(cached.segments),
                    )
                    return cached
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Transcript cache lookup failed for %s (%s); falling back to live providers.",
                    video_id,
                    exc,
                )

        last_error: Exception | None = None
        has_non_direct_fallback = any(p.name != DIRECT_PROVIDER_NAME for p in self.providers)

        for provider in self.providers:
            if provider.name == DIRECT_PROVIDER_NAME and has_non_direct_fallback:
                cooldown_until = self._active_direct_cooldown_until()
                if cooldown_until is not None:
                    logger.info(
                        "Skipping %s for %s (IP cooldown active until %s); using fallback provider.",
                        provider.name,
                        video_id,
                        cooldown_until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    )
                    continue
            try:
                logger.info("Fetching transcript for %s via %s", video_id, provider.name)
                result = provider.fetch(video_id, langs)
                if self.cache is not None:
                    try:
                        self.cache.save(result)
                    except Exception as cache_exc:  # noqa: BLE001
                        logger.warning(
                            "Failed saving transcript for %s to private cache (%s); continuing.",
                            video_id,
                            cache_exc,
                        )
                return result
            except TranscriptUnavailableError:
                raise
            except TranscriptNotReadyError as exc:
                logger.info("Transcript not ready via %s for %s: %s", provider.name, video_id, exc)
                # Direct / proxy provider already reached YouTube without an IP block and confirmed
                # no captions exist yet; stop immediately so we don't burn paid Supadata credits.
                raise
            except (TranscriptBlockedError, requests.RequestException) as exc:
                if (
                    isinstance(exc, TranscriptBlockedError)
                    and provider.name == DIRECT_PROVIDER_NAME
                    and has_non_direct_fallback
                ):
                    until = self._record_direct_cooldown(str(exc))
                    if until is not None:
                        logger.warning(
                            "Engaged %.0fh direct transcript cooldown until %s after IP block on %s.",
                            self.direct_cooldown_hours,
                            until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            video_id,
                        )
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
    """Build the default provider chain: private cache first, then direct/proxy/API fallbacks."""
    providers: list[TranscriptProvider] = [
        DirectYouTubeTranscriptProvider(name=DIRECT_PROVIDER_NAME)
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

    if settings.has_supadata_api_key:
        providers.append(SupadataTranscriptProvider(api_key=settings.supadata_api_key.strip()))

    cache: TranscriptCacheClient | None = None
    if settings.has_transcript_cache:
        cache = TranscriptCacheClient(
            token=settings.transcript_cache_token.strip(),
            repo=settings.transcript_cache_repo.strip(),
            branch=settings.transcript_cache_branch,
        )

    cooldown_path = settings.state_file_path.parent / "direct_transcript_cooldown.json"
    return ChainedTranscriptFetcher(
        providers,
        cache=cache,
        direct_cooldown_path=cooldown_path,
        direct_cooldown_hours=settings.direct_transcript_cooldown_hours,
    )
