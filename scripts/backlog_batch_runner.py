#!/usr/bin/env python3
"""Automated daily backlog drip + OpenAI Batch API (50% off) + single-commit publisher.

Designed to run hourly via launchd (`com.hlbkomer.better-chapters-backlog`) while Mac is awake:
1. If an OpenAI Batch job is pending, check status:
   - If still running -> exit cleanly and re-check next hour.
   - If completed -> download JSONL results, parse verbatim H:MM:SS timestamps, validate chapters,
     write all chapters/*.json to a local clone of YouTube-Shared-Chapters, push ONE commit,
     and sync data/state.json + docs/dashboard.json in ONE commit.
2. If no batch is pending, today has not dripped yet, completed < target_total, and neither
   mac_runner_paused nor bot_paused is set:
   - Fetch up to `daily_limit` (default 20) unindexed episodes via DirectYouTubeTranscriptProvider
     (0 Supadata credits, 20s spacing, immediate abort on first IpBlocked).
   - Compress transcripts to LZMA (.json.xz) in a local clone of YouTube-Transcripts-Private and
     push ONE commit.
   - Submit ONE OpenAI Batch API (.jsonl) job at 50% off (gpt-6-luna: $0.05/1M in, $0.25/1M out).
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "src"))

from better_chapters.chapters import (
    format_timestamp,
    format_transcript_for_llm,
    validate_and_clean_chapters,
)
from better_chapters.config import Settings
from better_chapters.dashboard import export_dashboard_json
from better_chapters.models import Chapter, VideoMetadata, VideoStatus
from better_chapters.shared_chapters import (
    build_shared_record,
    serialize_shared_record,
)
from better_chapters.state import StateStore, atomic_write_text, utc_now
from better_chapters.transcript_cache import (
    decode_transcript_xz,
    encode_transcript_xz,
    transcript_cache_path,
)
from better_chapters.transcripts import (
    DirectYouTubeTranscriptProvider,
    TranscriptBlockedError,
    TranscriptNotReadyError,
    TranscriptUnavailableError,
    resolve_preferred_languages,
)
from better_chapters.youtube_client import YouTubeClient

BACKLOG_STATE_FILE = REPO_DIR / "data" / "backlog_state.json"
BACKLOG_LOCK_FILE = REPO_DIR / "data" / "backlog_runner.lock"
BACKLOG_LOG_FILE = REPO_DIR / "data" / "backlog_runner.log"
MAC_LOCK_FILE = REPO_DIR / "data" / "mac_runner.lock"
CLONES_DIR = REPO_DIR / "data" / "clones"
MAX_LOG_BYTES = 1_000_000

LUNA_SYSTEM_INSTRUCTION = """\
You write standout, comprehensive YouTube chapter timestamps from raw video transcripts—the kind viewers immediately upvote to the top of the comments.

Rules:
1. Cover EVERY real topic shift, fight, story, segment, argument, or standout moment across the ENTIRE video in chronological order. Never skip sections of the video.
2. Aim for clean, natural YouTube chapter pacing (~3 to 6 minutes per chapter on average for long podcasts). Break long (>8–10 minute) discussions into separate chapters whenever the story, example, or angle shifts—never leave 20+ minute gaps—while avoiding tiny micro-chapters every 60–90 seconds. Skip sponsor/ad reads.
3. Always start the first chapter at "00:00".
4. Copy every `timestamp` VERBATIM as an "MM:SS" or "H:MM:SS" string directly from the `[...]` bracket markers in the transcript (never convert to raw seconds or invent timestamps past the end of the transcript).
5. Write punchy, vivid Title Case chapter titles (plain text, no emojis, no markdown, no em-dashes, no leading numbers or timestamps).
   - Name the actual person, matchup, game, book, or specific moment being discussed.
   - NEVER use generic filler titles like "Introduction", "Discussion", "Wrap Up", or "Final Thoughts".
   - Fix obvious auto-caption misspellings of proper nouns using context from the video title and description.
6. Match the language of the video/transcript, and ALWAYS use proper native UTF-8 orthography and diacritics (never strip accents to plain ASCII, even alongside foreign names).
"""

_TS_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})\s*$")

CHAPTER_JSON_SCHEMA: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "string_chapter_list",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "chapters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "timestamp": {"type": "string"},
                            "title": {"type": "string"},
                        },
                        "required": ["timestamp", "title"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["chapters"],
            "additionalProperties": False,
        },
    },
}


class _StringChapter(BaseModel):
    timestamp: str
    title: str


class _StringChapterList(BaseModel):
    chapters: list[_StringChapter]


def parse_timestamp_str(ts_raw: str) -> int | None:
    """Deterministically parse verbatim 'MM:SS' or 'H:MM:SS' strings into seconds."""
    cleaned = ts_raw.strip().strip("[]")
    match = _TS_RE.match(cleaned)
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    if minutes >= 60 or seconds >= 60:
        return None
    return hours * 3600 + minutes * 60 + seconds


def estimate_luna_batch_cost_usd(
    *, input_tokens: int, output_tokens: int, cached_tokens: int = 0
) -> float:
    """OpenAI Batch API 50%-off pricing for gpt-6-luna ($0.05/1M in, $0.005/1M cached, $0.25/1M out)."""
    cached = max(0, min(cached_tokens, input_tokens))
    non_cached = max(0, input_tokens - cached)
    cost = (non_cached * 0.05 + cached * 0.005 + max(0, output_tokens) * 0.25) / 1_000_000.0
    return round(cost, 6)


def _ts() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_local() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _log(msg: str) -> None:
    line = f"[{_ts()}] {msg}"
    if sys.stdout.isatty():
        print(line, flush=True)
    BACKLOG_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    if BACKLOG_LOG_FILE.exists() and BACKLOG_LOG_FILE.stat().st_size > MAX_LOG_BYTES:
        tail = BACKLOG_LOG_FILE.read_bytes()[-MAX_LOG_BYTES // 2 :]
        tmp_log = BACKLOG_LOG_FILE.with_suffix(".log.tmp")
        tmp_log.write_bytes(tail)
        os.replace(tmp_log, BACKLOG_LOG_FILE)
    with BACKLOG_LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _read_env_var(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    env_path = REPO_DIR / ".env"
    if not env_path.exists():
        return ""
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == name:
            return v.strip().strip('"').strip("'")
    return ""


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    current = env.get("PATH", "")
    parts = [p for p in extra_paths if p not in current.split(":")]
    env["PATH"] = ":".join(parts + ([current] if current else []))
    return env


def _git_env_with_token(token: str | None = None) -> dict[str, str]:
    """Build subprocess env with transient GitHub PAT auth header (never written to disk or argv)."""
    env = _base_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token and token.strip():
        basic = base64.b64encode(f"x-access-token:{token.strip()}".encode()).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"
    return env


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env or _base_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(
            cmd, returncode=124, stdout="", stderr=f"Timed out after {timeout}s. {stderr}".strip()
        )


def _ensure_clone(repo_slug: str, branch: str, token: str) -> Path:
    """Ensure an up-to-date shallow local clone exists under data/clones/<repo_name>."""
    repo_name = repo_slug.strip("/").split("/")[-1]
    clone_dir = CLONES_DIR / repo_name
    env = _git_env_with_token(token)
    remote_url = f"https://github.com/{repo_slug.strip('/')}.git"

    CLONES_DIR.mkdir(parents=True, exist_ok=True)
    if not (clone_dir / ".git").exists():
        res = _run_cmd(
            ["git", "clone", "--depth", "1", "--branch", branch, remote_url, str(clone_dir)],
            cwd=CLONES_DIR,
            env=env,
            timeout=120,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Failed cloning {repo_slug}: {res.stderr.strip()}")
    else:
        _run_cmd(["git", "reset", "--hard", "HEAD"], cwd=clone_dir, env=env)
        _run_cmd(["git", "clean", "-fd"], cwd=clone_dir, env=env)
        res = _run_cmd(
            ["git", "pull", "--rebase", "origin", branch], cwd=clone_dir, env=env, timeout=90
        )
        if res.returncode != 0:
            _run_cmd(["git", "rebase", "--abort"], cwd=clone_dir, env=env)
            raise RuntimeError(f"Failed pulling {repo_slug}: {res.stderr.strip()}")
    return clone_dir


def _single_commit_push(clone_dir: Path, branch: str, token: str, message: str) -> bool:
    """Stage all changes in a local clone and push ONE single commit."""
    env = _git_env_with_token(token)
    status = _run_cmd(["git", "status", "--porcelain"], cwd=clone_dir, env=env)
    if not status.stdout.strip():
        return False

    _run_cmd(["git", "config", "user.name", "El Chapo Boto"], cwd=clone_dir, env=env)
    _run_cmd(
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        cwd=clone_dir,
        env=env,
    )
    add_res = _run_cmd(["git", "add", "-A"], cwd=clone_dir, env=env)
    if add_res.returncode != 0:
        raise RuntimeError(f"git add failed in {clone_dir.name}: {add_res.stderr.strip()}")

    commit_res = _run_cmd(["git", "commit", "-m", message], cwd=clone_dir, env=env)
    if commit_res.returncode != 0:
        raise RuntimeError(f"git commit failed in {clone_dir.name}: {commit_res.stderr.strip()}")

    pull_res = _run_cmd(
        ["git", "pull", "--rebase", "origin", branch], cwd=clone_dir, env=env, timeout=90
    )
    if pull_res.returncode != 0:
        _run_cmd(["git", "rebase", "--abort"], cwd=clone_dir, env=env)
        raise RuntimeError(f"git pull --rebase failed in {clone_dir.name}: {pull_res.stderr.strip()}")

    push_res = _run_cmd(["git", "push", "origin", branch], cwd=clone_dir, env=env, timeout=120)
    if push_res.returncode != 0:
        raise RuntimeError(f"git push failed in {clone_dir.name}: {push_res.stderr.strip()}")
    return True


def _load_backlog_state() -> dict[str, Any]:
    if not BACKLOG_STATE_FILE.exists():
        return {}
    try:
        data = json.loads(BACKLOG_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_backlog_state(data: dict[str, Any]) -> None:
    atomic_write_text(
        BACKLOG_STATE_FILE,
        json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
    )


def _read_bot_pause_flags() -> tuple[bool, bool]:
    state_path = REPO_DIR / "data" / "state.json"
    if not state_path.exists():
        return False, False
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return bool(data.get("mac_runner_paused", False)), bool(data.get("bot_paused", False))
    except (OSError, json.JSONDecodeError):
        return False, False


def _uploads_playlist_id(channel_id: str) -> str:
    if channel_id.startswith("UC") and len(channel_id) == 24:
        return "UU" + channel_id[2:]
    raise ValueError(f"Expected UC... channel ID, got {channel_id!r}")


def _find_next_unindexed_episodes(
    youtube: YouTubeClient,
    *,
    channel_id: str,
    existing_ids: set[str],
    skipped_ids: set[str],
    min_duration_seconds: int,
    limit: int,
    max_scan_pages: int = 25,
) -> list[VideoMetadata]:
    """Walk the channel's uploads playlist and return up to `limit` newest unindexed long videos."""
    service = youtube._get_read_service()
    playlist_id = _uploads_playlist_id(channel_id)
    selected: list[VideoMetadata] = []
    seen: set[str] = set()
    page_token: str | None = None

    for _ in range(max_scan_pages):
        resp = (
            service.playlistItems()
            .list(
                part="contentDetails",
                playlistId=playlist_id,
                maxResults=50,
                pageToken=page_token,
            )
            .execute()
        )
        items = resp.get("items", [])
        if not items:
            break

        page_vids: list[str] = []
        for item in items:
            vid = str(item.get("contentDetails", {}).get("videoId", "")).strip()
            if vid and vid not in seen and vid not in existing_ids and vid not in skipped_ids:
                seen.add(vid)
                page_vids.append(vid)

        if page_vids:
            meta_map = youtube.get_videos_metadata(page_vids)
            for vid in page_vids:
                meta = meta_map.get(vid)
                if meta is None:
                    continue
                if meta.live_broadcast_content in ("live", "upcoming"):
                    continue
                if meta.duration_seconds < min_duration_seconds:
                    continue
                selected.append(meta)
                if len(selected) >= limit:
                    return selected

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return selected


def build_batch_request_line(
    *,
    video: VideoMetadata,
    transcript_text: str,
    model: str = "gpt-6-luna",
) -> dict[str, Any]:
    """Build one OpenAI Batch API JSONL request object for a video transcript."""
    desc_snippet = " ".join(video.description.split())[:600]
    desc_block = f"Description context: {desc_snippet}\n" if desc_snippet else ""
    prompt = (
        f"Video title: {video.title}\n"
        f"Channel: {video.channel_title}\n"
        f"{desc_block}"
        f"Total duration: {format_timestamp(video.duration_seconds)} ({video.duration_seconds} seconds)\n\n"
        f"Create complete, accurate chapters covering every topic/segment in this transcript:\n\n"
        f"Transcript:\n{transcript_text}"
    )
    return {
        "custom_id": video.video_id,
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": {
            "model": model,
            "messages": [
                {"role": "system", "content": LUNA_SYSTEM_INSTRUCTION},
                {"role": "user", "content": prompt},
            ],
            "response_format": CHAPTER_JSON_SCHEMA,
        },
    }


def _submit_openai_batch(api_key: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
    jsonl_bytes = ("\n".join(json.dumps(row, ensure_ascii=False) for row in lines) + "\n").encode(
        "utf-8"
    )
    headers = {"Authorization": f"Bearer {api_key}"}

    with httpx.Client(timeout=120.0) as client:
        upload_resp = client.post(
            "https://api.openai.com/v1/files",
            headers=headers,
            data={"purpose": "batch"},
            files={"file": ("backlog_batch.jsonl", jsonl_bytes, "application/jsonl")},
        )
        if upload_resp.status_code >= 400:
            raise RuntimeError(
                f"OpenAI file upload HTTP {upload_resp.status_code}: {upload_resp.text[:300]}"
            )
        file_id = str(upload_resp.json()["id"])

        batch_resp = client.post(
            "https://api.openai.com/v1/batches",
            headers={**headers, "Content-Type": "application/json"},
            json={
                "input_file_id": file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": "24h",
            },
        )
        if batch_resp.status_code >= 400:
            raise RuntimeError(
                f"OpenAI batch create HTTP {batch_resp.status_code}: {batch_resp.text[:300]}"
            )
        return batch_resp.json()


def _parse_batch_result_line(
    row: dict[str, Any],
    *,
    duration_seconds: int,
    fallback_model: str,
) -> tuple[list[Chapter], dict[str, Any]]:
    response = row.get("response") or {}
    if int(response.get("status_code", 0) or 0) != 200:
        raise RuntimeError(f"Batch item HTTP {response.get('status_code')}: {row.get('error')}")
    body = response.get("body") or {}
    content = body["choices"][0]["message"]["content"]
    parsed = _StringChapterList.model_validate_json(content)

    raw_chapters: list[Chapter] = []
    for item in parsed.chapters:
        sec = parse_timestamp_str(item.timestamp)
        if sec is None:
            continue
        title = " ".join(item.title.split()).strip()[:100]
        if title:
            raw_chapters.append(Chapter(timestamp_seconds=sec, title=title))

    validated = validate_and_clean_chapters(raw_chapters, duration_seconds=duration_seconds)

    usage = body.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens", 0) or 0)
    cached_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0)
    out_tok = int(usage.get("completion_tokens", 0) or 0)
    reason_tok = int(
        (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
    )
    cost_usd = estimate_luna_batch_cost_usd(
        input_tokens=in_tok, output_tokens=out_tok, cached_tokens=cached_tok
    )
    return validated, {
        "model": str(body.get("model") or fallback_model),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "thoughts_tokens": reason_tok,
        "estimated_cost_usd": cost_usd,
    }


def _sync_bot_repo_state(
    settings: Settings,
    published_records: list[dict[str, Any]],
    channel_name: str,
) -> None:
    """Merge published batch records into data/state.json and push 1 commit (serialized via mac lock)."""
    MAC_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with MAC_LOCK_FILE.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        env = _base_env()
        _run_cmd(["git", "checkout", "--", "docs/dashboard.json"], cwd=REPO_DIR, env=env)
        pull_res = _run_cmd(
            ["git", "pull", "--rebase", "origin", "main"], cwd=REPO_DIR, env=env, timeout=60
        )
        if pull_res.returncode != 0:
            _run_cmd(["git", "rebase", "--abort"], cwd=REPO_DIR, env=env)
            raise RuntimeError(f"Failed pulling main before state sync: {pull_res.stderr.strip()}")

        store = StateStore(settings.state_file_path)
        now = utc_now()
        for rec in published_records:
            store.upsert_video(
                video_id=rec["video_id"],
                channel_id=rec["channel_id"],
                channel_name=rec["channel_name"],
                title=rec["title"],
                published_at=datetime.fromisoformat(rec["published_at"]),
                status=VideoStatus.PUBLISHED_DB_ONLY,
                transcript_provider=rec["transcript_provider"],
                shared_published=True,
                clear_pending_publish=True,
                note=f"Published {rec['chapters_count']} chapters via OpenAI Batch API (DB-only).",
                model=rec["model"],
                input_tokens=rec["input_tokens"],
                output_tokens=rec["output_tokens"],
                thoughts_tokens=rec["thoughts_tokens"],
                estimated_cost_usd=rec["estimated_cost_usd"],
                now=now,
            )
            store.increment_daily_chapter_count(now=now)
        store.save()
        export_dashboard_json(settings)

        _run_cmd(["git", "add", "data/state.json", "docs/dashboard.json"], cwd=REPO_DIR, env=env)
        msg = f"chore(batch): record {len(published_records)} {channel_name} GPT-6 Luna batch episodes [skip ci]"
        c_res = _run_cmd(["git", "commit", "-m", msg], cwd=REPO_DIR, env=env)
        if c_res.returncode != 0:
            _log(f"State commit skipped/failed: {c_res.stderr.strip()}")
            return

        p_pull = _run_cmd(
            ["git", "pull", "--rebase", "origin", "main"], cwd=REPO_DIR, env=env, timeout=60
        )
        if p_pull.returncode != 0:
            conflicts = [
                p.strip()
                for p in _run_cmd(
                    ["git", "diff", "--name-only", "--diff-filter=U"], cwd=REPO_DIR, env=env
                ).stdout.splitlines()
                if p.strip()
            ]
            if conflicts == ["docs/dashboard.json"]:
                export_dashboard_json(settings)
                _run_cmd(["git", "add", "docs/dashboard.json"], cwd=REPO_DIR, env=env)
                cont_env = dict(env)
                cont_env["GIT_EDITOR"] = "true"
                cont = _run_cmd(["git", "rebase", "--continue"], cwd=REPO_DIR, env=cont_env)
                if cont.returncode != 0:
                    _run_cmd(["git", "rebase", "--abort"], cwd=REPO_DIR, env=env)
                    raise RuntimeError(f"Could not continue rebase: {cont.stderr.strip()}")
            else:
                _run_cmd(["git", "rebase", "--abort"], cwd=REPO_DIR, env=env)
                raise RuntimeError(f"Rebase conflict on {conflicts}")

        push = _run_cmd(["git", "push", "origin", "main"], cwd=REPO_DIR, env=env, timeout=90)
        if push.returncode != 0:
            raise RuntimeError(f"Failed pushing main state sync: {push.stderr.strip()}")
        _log(f"Synced {len(published_records)} batch records into main state.json + dashboard.json.")


def _collect_pending_batch(
    settings: Settings, state: dict[str, Any], openai_key: str
) -> bool:
    """Check and collect pending OpenAI Batch. Returns True if still pending (caller should stop)."""
    pending = state.get("pending_batch")
    if not pending:
        return False

    batch_id = str(pending["batch_id"])
    headers = {"Authorization": f"Bearer {openai_key}"}
    with httpx.Client(timeout=120.0) as client:
        resp = client.get(f"https://api.openai.com/v1/batches/{batch_id}", headers=headers)
        if resp.status_code >= 400:
            _log(f"Error polling OpenAI batch {batch_id} (HTTP {resp.status_code}): {resp.text[:200]}")
            return True
        info = resp.json()
        status = str(info.get("status", ""))
        counts = info.get("request_counts") or {}
        _log(f"OpenAI batch {batch_id}: status={status} counts={counts}")

        if status in ("validating", "in_progress", "finalizing"):
            return True

        if status in ("failed", "expired", "cancelled"):
            _log(f"OpenAI batch {batch_id} ended with {status}; clearing pending slot for retry.")
            state["pending_batch"] = None
            _save_backlog_state(state)
            return False

        if status != "completed":
            return True

        output_file_id = info.get("output_file_id")
        if not output_file_id:
            _log(f"OpenAI batch {batch_id} completed without output_file_id; clearing.")
            state["pending_batch"] = None
            _save_backlog_state(state)
            return False

        out_resp = client.get(
            f"https://api.openai.com/v1/files/{output_file_id}/content", headers=headers
        )
        out_resp.raise_for_status()
        raw_lines = [ln for ln in out_resp.text.splitlines() if ln.strip()]

    videos_meta: dict[str, dict[str, Any]] = pending.get("videos") or {}
    model_name = str(pending.get("model") or state.get("model") or "gpt-6-luna")

    shared_clone = _ensure_clone(
        settings.shared_chapters_repo,
        settings.shared_chapters_branch,
        settings.shared_chapters_token,
    )
    chapters_dir = shared_clone / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    published_records: list[dict[str, Any]] = []
    total_cost = 0.0
    total_chapters = 0
    now = utc_now()

    for raw_line in raw_lines:
        row = json.loads(raw_line)
        vid = str(row.get("custom_id", "")).strip()
        meta = videos_meta.get(vid)
        if not meta:
            continue
        try:
            chapters, usage = _parse_batch_result_line(
                row,
                duration_seconds=int(meta["duration_seconds"]),
                fallback_model=model_name,
            )
            record = build_shared_record(
                video_id=vid,
                chapters=chapters,
                generated_at=now,
                model=usage["model"],
                search_grounded=False,
            )
            serialized = serialize_shared_record(record)
            (chapters_dir / f"{vid}.json").write_text(serialized, encoding="utf-8")
            total_cost += float(usage["estimated_cost_usd"])
            total_chapters += len(chapters)
            published_records.append(
                {
                    "video_id": vid,
                    "channel_id": meta["channel_id"],
                    "channel_name": meta["channel_name"],
                    "title": meta["title"],
                    "published_at": meta["published_at"],
                    "transcript_provider": meta["transcript_provider"],
                    "chapters_count": len(chapters),
                    **usage,
                }
            )
        except Exception as exc:  # noqa: BLE001
            _log(f"Failed parsing batch result for {vid}: {exc}")

    channel_name = str(state.get("channel_name") or "backlog")
    if published_records:
        pushed = _single_commit_push(
            shared_clone,
            settings.shared_chapters_branch,
            settings.shared_chapters_token,
            f"Add {len(published_records)} {channel_name} batch chapters ({model_name})",
        )
        _log(
            f"Published {len(published_records)} chapters files ({total_chapters} chapters, "
            f"${total_cost:.4f} exact Batch API cost, pushed={pushed}) in 1 commit."
        )
        _sync_bot_repo_state(settings, published_records, channel_name)

    state["completed_count"] = int(state.get("completed_count", 0)) + len(published_records)
    state["total_cost_usd"] = round(float(state.get("total_cost_usd", 0.0)) + total_cost, 6)
    state["batches_completed"] = int(state.get("batches_completed", 0)) + 1
    state["pending_batch"] = None
    if state["completed_count"] >= int(state.get("target_total", 200)):
        state["enabled"] = False
        _log(
            f"Backlog campaign COMPLETE! {state['completed_count']}/{state['target_total']} "
            f"episodes processed for ${state['total_cost_usd']:.4f} total."
        )
    _save_backlog_state(state)
    return False


def _run_daily_drip(settings: Settings, state: dict[str, Any], openai_key: str, force: bool) -> None:
    if not state.get("enabled", False):
        return
    target_total = int(state.get("target_total", 200))
    completed = int(state.get("completed_count", 0))
    remaining = target_total - completed
    if remaining <= 0:
        state["enabled"] = False
        _save_backlog_state(state)
        return

    today = _today_local()
    if not force and state.get("last_drip_date") == today:
        _log(f"Daily drip already completed for {today} ({completed}/{target_total} done); idling.")
        return

    paused_until_raw = state.get("paused_until_utc")
    if not force and paused_until_raw:
        try:
            paused_until = datetime.fromisoformat(str(paused_until_raw))
            if paused_until.tzinfo is None:
                paused_until = paused_until.replace(tzinfo=UTC)
            if utc_now() < paused_until:
                _log(f"Backlog drip paused until {paused_until_raw}; idling.")
                return
            state["paused_until_utc"] = None
            _save_backlog_state(state)
        except ValueError:
            pass

    mac_paused, bot_paused = _read_bot_pause_flags()
    if mac_paused or bot_paused:
        _log(
            f"Skipping backlog drip because bot is paused "
            f"(mac_runner_paused={mac_paused}, bot_paused={bot_paused})."
        )
        return

    daily_limit = min(int(state.get("daily_limit", 20)), remaining)
    channel_id = str(state["channel_id"])
    channel_name = str(state.get("channel_name") or channel_id)
    min_dur_sec = int(state.get("min_duration_minutes", 30)) * 60
    delay_sec = float(state.get("delay_seconds", 20.0))
    model_name = str(state.get("model") or "gpt-6-luna")

    shared_clone = _ensure_clone(
        settings.shared_chapters_repo,
        settings.shared_chapters_branch,
        settings.shared_chapters_token,
    )
    existing_ids = {p.stem for p in (shared_clone / "chapters").glob("*.json")}

    cache_clone: Path | None = None
    if settings.has_transcript_cache:
        cache_clone = _ensure_clone(
            settings.transcript_cache_repo,
            settings.transcript_cache_branch,
            settings.transcript_cache_token,
        )

    skipped_ids = set(state.get("skipped_ids") or [])
    youtube = YouTubeClient(settings)
    candidates = _find_next_unindexed_episodes(
        youtube,
        channel_id=channel_id,
        existing_ids=existing_ids,
        skipped_ids=skipped_ids,
        min_duration_seconds=min_dur_sec,
        limit=daily_limit,
    )
    if not candidates:
        _log(f"No more unindexed episodes >= {min_dur_sec // 60}m found for {channel_name}.")
        state["enabled"] = False
        _save_backlog_state(state)
        return

    _log(
        f"Starting daily drip for {channel_name}: {len(candidates)} episode(s) "
        f"(0 Supadata, {delay_sec:.0f}s spacing, {completed}/{target_total} done so far)..."
    )

    direct = DirectYouTubeTranscriptProvider(name="youtube-transcript-api-direct")
    batch_lines: list[dict[str, Any]] = []
    batch_videos_meta: dict[str, dict[str, Any]] = {}
    new_cached_count = 0
    direct_fetches = 0

    for idx, video in enumerate(candidates):
        transcript = None
        provider_used = "youtube-transcript-api-direct"

        # 1. Reuse local private LZMA clone if already cached (0 YouTube calls!)
        if cache_clone is not None:
            local_xz = cache_clone / transcript_cache_path(video.video_id)
            if local_xz.exists():
                try:
                    transcript = decode_transcript_xz(
                        local_xz.read_bytes(), expected_video_id=video.video_id
                    )
                    provider_used = "transcript-cache"
                    _log(f"  [{idx + 1}/{len(candidates)}] {video.video_id} loaded from LZMA cache.")
                except Exception as exc:  # noqa: BLE001
                    _log(f"  [{idx + 1}/{len(candidates)}] Corrupt local cache for {video.video_id}: {exc}")

        # 2. Otherwise fetch directly on residential IP with randomized jitter
        if transcript is None:
            if direct_fetches > 0 and delay_sec > 0:
                jittered = random.uniform(delay_sec * 0.75, delay_sec * 1.4)
                time.sleep(jittered)
            preferred_langs = resolve_preferred_languages(video, ["en"])
            try:
                transcript = direct.fetch(video.video_id, preferred_langs)
                direct_fetches += 1
                _log(
                    f"  [{idx + 1}/{len(candidates)}] {video.video_id} fetched direct "
                    f"({len(transcript.segments)} segs, lang={transcript.language}) — {video.title[:50]}"
                )
            except TranscriptBlockedError as exc:
                cooldown_until = (utc_now() + timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
                state["paused_until_utc"] = cooldown_until
                _log(
                    f"  CIRCUIT BREAKER: IpBlocked/throttle on {video.video_id}: {exc}. "
                    f"Pausing backlog drips for 48h until {cooldown_until}!"
                )
                break
            except (TranscriptNotReadyError, TranscriptUnavailableError) as exc:
                _log(f"  [{idx + 1}/{len(candidates)}] Skipping {video.video_id} (no captions): {exc}")
                skipped_ids.add(video.video_id)
                continue

            # Write .json.xz into local transcript cache clone
            if cache_clone is not None:
                xz_path = cache_clone / transcript_cache_path(video.video_id)
                xz_path.parent.mkdir(parents=True, exist_ok=True)
                xz_path.write_bytes(encode_transcript_xz(transcript))
                new_cached_count += 1

        transcript_text = format_transcript_for_llm(transcript.segments)
        if not transcript_text:
            skipped_ids.add(video.video_id)
            continue

        batch_lines.append(
            build_batch_request_line(
                video=video, transcript_text=transcript_text, model=model_name
            )
        )
        batch_videos_meta[video.video_id] = {
            "channel_id": video.channel_id or channel_id,
            "channel_name": video.channel_title or channel_name,
            "title": video.title,
            "published_at": video.published_at.isoformat(),
            "duration_seconds": video.duration_seconds,
            "transcript_provider": provider_used,
        }

    state["skipped_ids"] = sorted(skipped_ids)

    # Push ALL new .json.xz transcripts in ONE single commit
    if cache_clone is not None and new_cached_count > 0:
        pushed = _single_commit_push(
            cache_clone,
            settings.transcript_cache_branch,
            settings.transcript_cache_token,
            f"Cache {new_cached_count} {channel_name} LZMA transcripts (daily drip {today})",
        )
        _log(f"Archived {new_cached_count} .json.xz transcripts in 1 commit (pushed={pushed}).")

    if not batch_lines:
        _log("No transcripts collected in this drip; skipping OpenAI Batch submission.")
        _save_backlog_state(state)
        return

    batch_info = _submit_openai_batch(openai_key, batch_lines)
    batch_id = str(batch_info["id"])
    state["last_drip_date"] = today
    state["pending_batch"] = {
        "batch_id": batch_id,
        "submitted_at": _ts(),
        "model": model_name,
        "count": len(batch_lines),
        "videos": batch_videos_meta,
    }
    _save_backlog_state(state)
    _log(
        f"Submitted OpenAI Batch {batch_id} ({len(batch_lines)} episodes, model={model_name}, 50% off). "
        "Will collect & publish automatically once completed."
    )


def _cmd_configure(args: argparse.Namespace) -> int:
    existing = _load_backlog_state()
    state = {
        "enabled": True,
        "channel_id": args.channel.strip(),
        "channel_name": args.channel_name.strip(),
        "target_total": args.target_total,
        "daily_limit": args.daily_limit,
        "min_duration_minutes": args.min_duration,
        "delay_seconds": args.delay,
        "model": args.model,
        "completed_count": 0 if args.reset else int(existing.get("completed_count", 0)),
        "total_cost_usd": 0.0 if args.reset else float(existing.get("total_cost_usd", 0.0)),
        "batches_completed": 0 if args.reset else int(existing.get("batches_completed", 0)),
        "last_drip_date": None if args.reset else existing.get("last_drip_date"),
        "paused_until_utc": None if args.reset else existing.get("paused_until_utc"),
        "pending_batch": None if args.reset else existing.get("pending_batch"),
        "skipped_ids": [] if args.reset else list(existing.get("skipped_ids") or []),
    }
    _save_backlog_state(state)
    print(json.dumps(state, indent=2))
    return 0


def _cmd_status() -> int:
    state = _load_backlog_state()
    if not state:
        print("No backlog campaign configured.")
        return 0
    pending = state.get("pending_batch")
    paused_until = state.get("paused_until_utc")
    print(
        f"Campaign: {state.get('channel_name')} ({state.get('channel_id')}) | "
        f"enabled={state.get('enabled')} | progress={state.get('completed_count', 0)}/{state.get('target_total', 0)} | "
        f"daily_limit={state.get('daily_limit')} | last_drip={state.get('last_drip_date')} | "
        f"paused_until={paused_until or 'none'} | "
        f"cost=${float(state.get('total_cost_usd', 0.0)):.4f} | "
        f"pending_batch={pending['batch_id'] if pending else 'none'}"
    )
    return 0


def _cmd_run(force: bool) -> int:
    BACKLOG_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with BACKLOG_LOCK_FILE.open("a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0

        state = _load_backlog_state()
        if not state:
            return 0
        if not state.get("enabled", False) and not state.get("pending_batch"):
            return 0

        openai_key = _read_env_var("OPENAI_API_KEY")
        if not openai_key:
            _log("OPENAI_API_KEY missing in .env; cannot run backlog batch.")
            return 1

        settings = Settings(_env_file=REPO_DIR / ".env")
        if not settings.has_shared_chapters:
            _log("SHARED_CHAPTERS_TOKEN missing in .env; cannot publish batch chapters.")
            return 1

        still_pending = _collect_pending_batch(settings, state, openai_key)
        if still_pending:
            return 0

        _run_daily_drip(settings, state, openai_key, force=force)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Automated daily backlog drip + OpenAI Batch API.")
    sub = parser.add_subparsers(dest="command")

    cfg = sub.add_parser("configure", help="Configure a multi-day backlog drip campaign.")
    cfg.add_argument("--channel", required=True, help="YouTube UC... channel ID.")
    cfg.add_argument("--channel-name", required=True, help="Display name (e.g. PowerfulJRE).")
    cfg.add_argument("--target-total", type=int, default=200)
    cfg.add_argument("--daily-limit", type=int, default=20)
    cfg.add_argument("--min-duration", type=int, default=30)
    cfg.add_argument("--delay", type=float, default=20.0)
    cfg.add_argument("--model", default="gpt-6-luna")
    cfg.add_argument("--reset", action="store_true", help="Reset progress counters.")

    run_p = sub.add_parser("run", help="Check pending OpenAI batch and/or run today's daily drip.")
    run_p.add_argument("--force", action="store_true", help="Ignore last_drip_date check for today.")

    sub.add_parser("status", help="Show current backlog campaign progress.")

    args = parser.parse_args()
    if args.command == "configure":
        return _cmd_configure(args)
    if args.command == "status":
        return _cmd_status()
    return _cmd_run(force=bool(getattr(args, "force", False)))


if __name__ == "__main__":
    sys.exit(main())
