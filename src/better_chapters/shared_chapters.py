"""GitHub Contents API publisher for Hlbkomer/YouTube-Shared-Chapters."""

from __future__ import annotations

import base64
import itertools
import json
import logging
from datetime import UTC, datetime

import httpx
from pydantic import ValidationError

from better_chapters.models import Chapter, SharedChapterEntry, SharedChaptersRecord

logger = logging.getLogger(__name__)

MAX_RECORD_BYTES = 128 * 1024
GITHUB_API_BASE = "https://api.github.com"


class SharedChaptersError(Exception):
    """Raised when reading or publishing to YouTube-Shared-Chapters fails."""


def build_shared_record(
    *,
    video_id: str,
    chapters: list[Chapter],
    generated_at: datetime | None = None,
    model: str | None = None,
    search_grounded: bool | None = None,
    source_comment_id: str | None = None,
) -> SharedChaptersRecord:
    """Convert internal Chapter list to a strictly validated schemaVersion 1 record."""
    entries: list[SharedChapterEntry] = []
    for ch in chapters:
        one_line_title = " ".join(ch.title.replace("\r", " ").replace("\n", " ").split())
        if not one_line_title:
            continue
        entries.append(
            SharedChapterEntry(
                startSeconds=int(ch.timestamp_seconds),
                title=one_line_title[:300],
            )
        )

    if len(entries) < 2 or len(entries) > 300:
        raise SharedChaptersError(
            f"Shared chapters require 2..300 entries; got {len(entries)} for {video_id}."
        )

    for prev, curr in itertools.pairwise(entries):
        if curr.startSeconds <= prev.startSeconds:
            raise SharedChaptersError(
                f"Shared chapters must be strictly increasing ({prev.startSeconds} >= {curr.startSeconds})."
            )

    gen_iso: str | None = None
    if generated_at is not None:
        gen_iso = generated_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    return SharedChaptersRecord(
        schemaVersion=1,
        videoId=video_id,
        chapters=entries,
        generatedAt=gen_iso,
        model=model or None,
        searchGrounded=search_grounded,
        sourceCommentId=source_comment_id or None,
    )


def serialize_shared_record(record: SharedChaptersRecord) -> str:
    """Serialize record with only allowed non-null fields and verify <= 128 KiB."""
    payload = record.model_dump(mode="json", exclude_none=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    size = len(text.encode("utf-8"))
    if size > MAX_RECORD_BYTES:
        raise SharedChaptersError(
            f"Record for {record.videoId} exceeds 128 KiB limit ({size} bytes)."
        )
    return text


def shared_record_to_chapters(record: SharedChaptersRecord) -> list[Chapter]:
    """Convert a fetched SharedChaptersRecord back into internal Chapter objects."""
    chapters: list[Chapter] = []
    for entry in record.chapters:
        cleaned = " ".join(entry.title.split()).strip()[:100].strip() or "Chapter"
        chapters.append(Chapter(timestamp_seconds=entry.startSeconds, title=cleaned))
    return chapters


class SharedChaptersClient:
    """Reads and publishes chapters/<videoId>.json via the GitHub Contents API."""

    def __init__(
        self,
        *,
        token: str,
        repo: str = "Hlbkomer/YouTube-Shared-Chapters",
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
        return f"{GITHUB_API_BASE}/repos/{self.repo}/contents/chapters/{video_id}.json"

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        if self._http_client is not None:
            return self._http_client.request(
                method, url, headers=self._headers(), timeout=self.timeout, **kwargs
            )
        with httpx.Client(timeout=self.timeout) as client:
            return client.request(method, url, headers=self._headers(), **kwargs)

    def get_existing(self, video_id: str) -> tuple[SharedChaptersRecord, str, str] | None:
        """Fetch existing chapters/<videoId>.json from main if present.

        Returns (record, sha, raw_text) or None if the file does not exist (404).
        """
        url = self._contents_url(video_id)
        resp = self._request("GET", url, params={"ref": self.branch})
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise SharedChaptersError(
                f"GitHub GET failed for {video_id} (HTTP {resp.status_code}): {resp.text[:200]}"
            )

        data = resp.json()
        raw_b64 = data.get("content", "")
        try:
            raw_text = base64.b64decode(raw_b64).decode("utf-8")
            record = SharedChaptersRecord.model_validate_json(raw_text)
        except (ValueError, ValidationError) as exc:
            raise SharedChaptersError(
                f"Invalid shared chapters JSON for {video_id}: {exc}"
            ) from exc
        sha = str(data.get("sha", ""))
        return record, sha, raw_text

    def publish(self, record: SharedChaptersRecord, *, max_attempts: int = 3) -> bool:
        """Create or update chapters/<videoId>.json on main with conflict retry.

        Returns True if a commit was created, False if identical content was already present.
        """
        serialized = serialize_shared_record(record)
        encoded = base64.b64encode(serialized.encode("utf-8")).decode("ascii")
        url = self._contents_url(record.videoId)

        for attempt in range(1, max_attempts + 1):
            existing = self.get_existing(record.videoId)
            sha: str | None = None
            if existing is not None:
                _, existing_sha, existing_text = existing
                if existing_text.strip() == serialized.strip():
                    logger.info(
                        "Shared chapters for %s already up to date in %s; skipping commit.",
                        record.videoId,
                        self.repo,
                    )
                    return False
                sha = existing_sha

            action = "Update" if sha else "Add"
            body: dict[str, object] = {
                "message": f"{action} chapters for {record.videoId}",
                "content": encoded,
                "branch": self.branch,
            }
            if sha:
                body["sha"] = sha

            resp = self._request("PUT", url, json=body)
            if resp.status_code in (200, 201):
                logger.info(
                    "Published shared chapters for %s to %s (%s).",
                    record.videoId,
                    self.repo,
                    action.lower(),
                )
                return True

            if resp.status_code in (409, 422) and attempt < max_attempts:
                logger.warning(
                    "Commit conflict publishing %s (attempt %d/%d); retrying with fresh SHA.",
                    record.videoId,
                    attempt,
                    max_attempts,
                )
                continue

            raise SharedChaptersError(
                f"GitHub PUT failed for {record.videoId} (HTTP {resp.status_code}): "
                f"{resp.text[:300]}"
            )

        raise SharedChaptersError(f"Exhausted conflict retries publishing {record.videoId}.")
