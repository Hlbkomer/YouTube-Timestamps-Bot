"""Private LZMA-compressed (.json.xz) YouTube transcript cache via GitHub Contents API."""

from __future__ import annotations

import base64
import json
import logging
import lzma
import re
from datetime import UTC, datetime

import httpx

from better_chapters.models import TranscriptResult, TranscriptSegment

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
_SAFE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
_CACHE_SCHEMA_VERSION = 1


class TranscriptCacheError(Exception):
    """Raised when reading or writing the private transcript cache fails."""


def transcript_cache_path(video_id: str) -> str:
    """Return sharded repository path transcripts/<bucket>/<videoId>.json.xz.

    Uses 37 lowercase buckets (a-z, 0-9, _) so directories stay small and case-safe on macOS/Windows.
    """
    cleaned = video_id.strip()
    if not _SAFE_VIDEO_ID_RE.match(cleaned):
        raise ValueError(f"Invalid video ID for transcript cache path: {video_id!r}")
    first = cleaned[0].lower()
    bucket = first if first.isalnum() else "_"
    return f"transcripts/{bucket}/{cleaned}.json.xz"


def encode_transcript_xz(
    result: TranscriptResult,
    *,
    fetched_at: datetime | None = None,
    preset: int = 6,
) -> bytes:
    """Encode a TranscriptResult into compact LZMA-compressed (.json.xz) bytes.

    Timestamps and durations are stored as integer deciseconds (0.1s precision) for maximum
    compression while retaining full segment timing for both chapters and summaries.
    """
    ts = (fetched_at or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    compact_segments = [
        [max(0, round(seg.start * 10)), max(0, round(seg.duration * 10)), seg.text.strip()]
        for seg in result.segments
        if seg.text.strip()
    ]
    if not compact_segments:
        raise TranscriptCacheError(f"Cannot cache empty transcript for {result.video_id}")

    payload = {
        "v": _CACHE_SCHEMA_VERSION,
        "videoId": result.video_id,
        "lang": result.language,
        "provider": result.provider,
        "fetchedAt": ts,
        "segments": compact_segments,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return lzma.compress(raw, format=lzma.FORMAT_XZ, preset=preset)


def decode_transcript_xz(blob: bytes, *, expected_video_id: str | None = None) -> TranscriptResult:
    """Decode LZMA-compressed (.json.xz) bytes back into a TranscriptResult."""
    try:
        raw = lzma.decompress(blob)
        data = json.loads(raw.decode("utf-8"))
    except (lzma.LZMAError, UnicodeDecodeError, ValueError) as exc:
        raise TranscriptCacheError(f"Corrupt compressed transcript payload: {exc}") from exc

    if not isinstance(data, dict):
        raise TranscriptCacheError("Transcript cache payload must be a JSON object.")

    video_id = str(data.get("videoId") or expected_video_id or "").strip()
    if not video_id:
        raise TranscriptCacheError("Transcript cache payload missing videoId.")
    if expected_video_id and video_id != expected_video_id:
        raise TranscriptCacheError(
            f"Transcript cache videoId mismatch: expected {expected_video_id}, got {video_id}."
        )

    raw_segments = data.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        raise TranscriptCacheError(f"Transcript cache for {video_id} has no segments.")

    segments: list[TranscriptSegment] = []
    for item in raw_segments:
        if not isinstance(item, list) or len(item) < 3:
            continue
        try:
            start_s = float(item[0]) / 10.0
            dur_s = float(item[1]) / 10.0
            text = str(item[2]).strip()
        except (TypeError, ValueError):
            continue
        if text:
            segments.append(TranscriptSegment(start=start_s, duration=dur_s, text=text))

    if not segments:
        raise TranscriptCacheError(f"Transcript cache for {video_id} produced no usable segments.")

    language = str(data.get("lang") or "en").strip() or "en"
    return TranscriptResult(
        video_id=video_id,
        language=language,
        provider="transcript-cache",
        segments=segments,
    )


class TranscriptCacheClient:
    """Reads and writes .json.xz transcripts in a private GitHub repository."""

    def __init__(
        self,
        *,
        token: str,
        repo: str,
        branch: str = "main",
        http_client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.token = token
        self.repo = repo.strip("/")
        self.branch = branch
        self._http_client = http_client
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "YouTubeTimestampsBot/0.1",
        }

    def _contents_url(self, video_id: str) -> str:
        rel_path = transcript_cache_path(video_id)
        return f"{GITHUB_API_BASE}/repos/{self.repo}/contents/{rel_path}"

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.request(
                method, url, headers=self._headers(), timeout=self.timeout, **kwargs
            )
        with httpx.Client(timeout=self.timeout) as client:
            return client.request(method, url, headers=self._headers(), timeout=self.timeout, **kwargs)

    def get(self, video_id: str) -> TranscriptResult | None:
        """Fetch a cached transcript from the private repo, or None on cache miss (404)."""
        url = self._contents_url(video_id)
        resp = self._request("GET", url, params={"ref": self.branch})
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise TranscriptCacheError(
                f"GitHub cache GET failed for {video_id} (HTTP {resp.status_code}): {resp.text[:200]}"
            )

        data = resp.json()
        raw_b64 = data.get("content", "")
        if not raw_b64:
            raise TranscriptCacheError(f"GitHub cache GET returned empty content for {video_id}")
        try:
            blob = base64.b64decode(raw_b64)
        except ValueError as exc:
            raise TranscriptCacheError(f"Invalid base64 content for {video_id}: {exc}") from exc
        return decode_transcript_xz(blob, expected_video_id=video_id)

    def save(self, result: TranscriptResult, *, overwrite: bool = False) -> bool:
        """Persist a fetched transcript as .json.xz in the private repo.

        Returns True if a new/updated file was committed, False if already cached.
        """
        url = self._contents_url(result.video_id)
        existing_sha: str | None = None

        check_resp = self._request("GET", url, params={"ref": self.branch})
        if check_resp.status_code == 200:
            if not overwrite:
                logger.debug(
                    "Transcript for %s already cached in %s; skipping upload.",
                    result.video_id,
                    self.repo,
                )
                return False
            existing_sha = str(check_resp.json().get("sha", "")) or None
        elif check_resp.status_code != 404:
            raise TranscriptCacheError(
                f"GitHub cache check failed for {result.video_id} "
                f"(HTTP {check_resp.status_code}): {check_resp.text[:200]}"
            )

        blob = encode_transcript_xz(result)
        encoded = base64.b64encode(blob).decode("ascii")
        action = "Update" if existing_sha else "Cache"
        body: dict[str, object] = {
            "message": f"{action} transcript for {result.video_id} ({result.language})",
            "content": encoded,
            "branch": self.branch,
        }
        if existing_sha:
            body["sha"] = existing_sha

        put_resp = self._request("PUT", url, json=body)
        if put_resp.status_code in (200, 201):
            logger.info(
                "Cached LZMA transcript for %s in %s (%d bytes, lang=%s).",
                result.video_id,
                self.repo,
                len(blob),
                result.language,
            )
            return True

        if put_resp.status_code in (409, 422) and not overwrite:
            logger.info(
                "Transcript for %s was cached concurrently in %s; skipping.",
                result.video_id,
                self.repo,
            )
            return False

        raise TranscriptCacheError(
            f"GitHub cache PUT failed for {result.video_id} "
            f"(HTTP {put_resp.status_code}): {put_resp.text[:250]}"
        )

    def count_archived(self) -> int:
        """Return the number of .json.xz transcripts stored in the private repo."""
        url = f"{GITHUB_API_BASE}/repos/{self.repo}/git/trees/{self.branch}"
        resp = self._request("GET", url, params={"recursive": "1"})
        if resp.status_code in (404, 409):
            return 0
        if resp.status_code >= 400:
            raise TranscriptCacheError(
                f"GitHub tree GET failed for {self.repo} (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        tree = resp.json().get("tree")
        if not isinstance(tree, list):
            return 0
        return sum(
            1
            for item in tree
            if isinstance(item, dict)
            and item.get("type") == "blob"
            and str(item.get("path", "")).startswith("transcripts/")
            and str(item.get("path", "")).endswith(".json.xz")
        )
