#!/usr/bin/env python3
"""Primary residential-IP runner for Better Chapters on macOS (invoked by launchd every 15m).

Workflow:
1. Acquire non-blocking file lock (prevents overlapping runs on wake-from-sleep).
2. Publish MAC_HEARTBEAT_UTC to GitHub Actions repository variables so cloud failover stands down.
3. Wait briefly if a GitHub Actions chapter-bot run is currently in progress.
4. Pull latest origin/main (picks up dashboard edits / channel additions).
5. Run `better-chapters run --live` on home residential IP ($0 Supadata transcripts!).
6. Export `docs/dashboard.json` (with live Supadata balance + runner status).
7. Commit & push ONLY state/dashboard files if anything changed.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
LOCK_FILE = REPO_DIR / "data" / "mac_runner.lock"
LOG_FILE = REPO_DIR / "data" / "mac_runner.log"
STATE_FILES = [
    "data/state.json",
    "docs/dashboard.json",
]
STATE_FILE = REPO_DIR / "data" / "state.json"
DASHBOARD_FILE = REPO_DIR / "docs" / "dashboard.json"
MAX_LOG_BYTES = 1_000_000
HEALTH_INTERVAL_HOURS = 20.0
DASHBOARD_HEARTBEAT_REFRESH_MINUTES = 22.0


def _ts() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    line = f"[{_ts()}] {msg}"
    if sys.stdout.isatty():
        print(line, flush=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > MAX_LOG_BYTES:
        # Atomically keep the newest half of the log (only called while holding LOCK_FILE)
        tail = LOG_FILE.read_bytes()[-MAX_LOG_BYTES // 2 :]
        tmp_log = LOG_FILE.with_suffix(".log.tmp")
        tmp_log.write_bytes(tail)
        os.replace(tmp_log, LOG_FILE)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    current = env.get("PATH", "")
    parts = [p for p in extra_paths if p not in current.split(":")]
    env["PATH"] = ":".join(parts + ([current] if current else []))
    return env


def _run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = False,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=REPO_DIR,
            env=env or _base_env(),
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(
            cmd,
            returncode=124,
            stdout="",
            stderr=f"Command timed out after {timeout}s. {stderr}".strip(),
        )


def _find_gh() -> str | None:
    return shutil.which("gh", path=_base_env()["PATH"])


def _send_heartbeat(gh_bin: str, now_iso: str) -> bool:
    for attempt in range(2):
        res = _run([gh_bin, "variable", "set", "MAC_HEARTBEAT_UTC", "--body", now_iso], timeout=30)
        if res.returncode == 0:
            _log(f"Heartbeat updated: MAC_HEARTBEAT_UTC={now_iso}")
            return True
        if attempt == 0:
            _log(f"Heartbeat attempt 1 failed ({res.stderr.strip()}); retrying in 5s...")
            time.sleep(5)
    _log("Failed updating MAC_HEARTBEAT_UTC (offline or auth issue); skipping run.")
    return False


def _wait_for_cloud_runs(gh_bin: str, max_wait_seconds: int = 90) -> None:
    deadline = time.monotonic() + max_wait_seconds
    while time.monotonic() < deadline:
        active_count = 0
        for status in ("in_progress", "queued"):
            res = _run(
                [gh_bin, "run", "list", "--status", status, "--limit", "5", "--json", "databaseId"],
                timeout=20,
            )
            if res.returncode != 0:
                return
            try:
                active_count += len(json.loads(res.stdout or "[]"))
            except json.JSONDecodeError:
                return
        if active_count == 0:
            return
        _log(f"Waiting for {active_count} active GitHub Actions run(s) to finish...")
        time.sleep(10)


def _has_dirty_code_files() -> list[str]:
    res = _run(["git", "status", "--porcelain"])
    dirty: list[str] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip()
        if path not in STATE_FILES:
            dirty.append(path)
    return dirty


_VIDEO_STATUS_RANK: dict[str, int] = {
    "posted": 100,
    "published_db_only": 80,
    "dry_run": 70,
    "seeded": 60,
    "skipped_too_old": 50,
    "skipped_too_short": 50,
    "skipped_has_chapters": 50,
    "skipped_comments_disabled": 50,
    "skipped_no_transcript": 50,
    "skipped_region_restricted": 50,
    "skipped_livestream": 50,
    "pending_publish": 40,
    "pending_transcript": 30,
    "pending_live": 20,
    "failed": 10,
}

_FLAT_COUNTER_KEYS = (
    "daily_counts",
    "daily_chapter_counts",
    "daily_bot_pool_counts",
    "daily_bot_pool_chapter_counts",
    "hourly_comment_counts",
)


def _merge_video_record(upstream: dict, local: dict) -> dict:
    up_rank = _VIDEO_STATUS_RANK.get(str(upstream.get("status", "")), 0)
    loc_rank = _VIDEO_STATUS_RANK.get(str(local.get("status", "")), 0)
    if loc_rank > up_rank:
        primary, secondary = dict(local), upstream
    elif up_rank > loc_rank:
        primary, secondary = dict(upstream), local
    elif str(local.get("updated_at") or "") > str(upstream.get("updated_at") or ""):
        primary, secondary = dict(local), upstream
    else:
        primary, secondary = dict(upstream), local

    # Preserve non-null metadata (e.g., cost/tokens from Mac, likes/visibility from health checks)
    for field in (
        "comment_id",
        "model",
        "input_tokens",
        "output_tokens",
        "thoughts_tokens",
        "estimated_cost_usd",
        "like_count",
        "reply_count",
        "metrics_updated_at",
        "publicly_visible",
    ):
        if primary.get(field) is None and secondary.get(field) is not None:
            primary[field] = secondary[field]
    if secondary.get("shared_published") and not primary.get("shared_published"):
        primary["shared_published"] = True
    return primary


def merge_state_dicts(upstream: dict, local: dict) -> dict:
    """Losslessly merge upstream (origin/main) and local (Mac) BotState dicts.

    Control flags (bot_paused, mac_runner_paused, shadowban_*) always follow upstream so
    dashboard clicks on GitHub are never overwritten. Video records and counters take the
    strictly richer/higher union so neither Mac posts nor Cloud Failover runs are lost.
    """
    merged = dict(upstream)

    for key in _FLAT_COUNTER_KEYS:
        up_map = upstream.get(key) or {}
        loc_map = local.get(key) or {}
        if isinstance(up_map, dict) and isinstance(loc_map, dict):
            merged[key] = {
                k: max(int(up_map.get(k, 0)), int(loc_map.get(k, 0)))
                for k in sorted(set(up_map) | set(loc_map))
            }

    up_nested = upstream.get("daily_channel_comment_counts") or {}
    loc_nested = local.get("daily_channel_comment_counts") or {}
    if isinstance(up_nested, dict) and isinstance(loc_nested, dict):
        nested_merged: dict[str, dict[str, int]] = {}
        for day in sorted(set(up_nested) | set(loc_nested)):
            u_day = up_nested.get(day) or {}
            l_day = loc_nested.get(day) or {}
            nested_merged[day] = {
                cid: max(int(u_day.get(cid, 0)), int(l_day.get(cid, 0)))
                for cid in sorted(set(u_day) | set(l_day))
            }
        merged["daily_channel_comment_counts"] = nested_merged

    up_videos = upstream.get("videos") or {}
    loc_videos = local.get("videos") or {}
    if isinstance(up_videos, dict) and isinstance(loc_videos, dict):
        merged_videos: dict[str, dict] = {}
        for vid in sorted(set(up_videos) | set(loc_videos)):
            if vid in up_videos and vid in loc_videos:
                merged_videos[vid] = _merge_video_record(up_videos[vid], loc_videos[vid])
            elif vid in up_videos:
                merged_videos[vid] = dict(up_videos[vid])
            else:
                merged_videos[vid] = dict(loc_videos[vid])
        merged["videos"] = merged_videos

    return merged


def _resolve_state_rebase(run_env: dict[str, str] | None = None) -> bool:
    """Auto-resolve rebase conflicts when ONLY data/state.json and/or docs/dashboard.json conflict."""
    env = dict(run_env or _base_env())
    env["GIT_EDITOR"] = "true"
    state_set = set(STATE_FILES)

    for _ in range(10):
        conflicts = [
            p.strip()
            for p in _run(["git", "diff", "--name-only", "--diff-filter=U"]).stdout.splitlines()
            if p.strip()
        ]
        if not conflicts or not set(conflicts).issubset(state_set):
            return False

        if "data/state.json" in conflicts:
            up_res = _run(["git", "show", ":2:data/state.json"])
            loc_res = _run(["git", "show", ":3:data/state.json"])
            if up_res.returncode != 0 or loc_res.returncode != 0:
                return False
            try:
                up_state = json.loads(up_res.stdout)
                loc_state = json.loads(loc_res.stdout)
                merged = merge_state_dicts(up_state, loc_state)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                _log(f"Could not semantically merge data/state.json: {exc}")
                return False
            _log("Auto-merging rebase conflict on data/state.json...")
            tmp_state = STATE_FILE.with_suffix(".json.tmp")
            tmp_state.write_text(
                json.dumps(merged, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_state, STATE_FILE)
            _run(["git", "add", "data/state.json"])

        if "docs/dashboard.json" in conflicts:
            _log("Auto-resolving rebase conflict on derived docs/dashboard.json...")
            if "data/state.json" in conflicts and run_env is not None:
                _run(
                    [str(REPO_DIR / ".venv" / "bin" / "better-chapters"), "export-dashboard"],
                    env=env,
                    timeout=60,
                )
            else:
                # During rebase, --ours is upstream origin/main; take upstream and refresh on run.
                _run(["git", "checkout", "--ours", "docs/dashboard.json"])
            _run(["git", "add", "docs/dashboard.json"])

        staged = _run(["git", "diff", "--cached", "--name-only"]).stdout.strip()
        step_cmd = ["git", "rebase", "--continue"] if staged else ["git", "rebase", "--skip"]
        step = _run(step_cmd, env=env, timeout=60)
        if step.returncode == 0:
            return True

    return False


def _sync_pull() -> bool:
    # Discard any stale unstaged derived dashboard JSON before rebasing onto origin/main
    _run(["git", "checkout", "--", "docs/dashboard.json"])
    res = _run(["git", "pull", "--rebase", "origin", "main"], timeout=60)
    if res.returncode == 0:
        return True

    if _resolve_state_rebase():
        return True

    _log(f"git pull --rebase failed: {res.stderr.strip()}")
    _run(["git", "rebase", "--abort"])
    return False


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


def _read_state_json() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_pause_flags(state_data: dict) -> tuple[bool, bool]:
    return bool(state_data.get("mac_runner_paused", False)), bool(
        state_data.get("bot_paused", False)
    )


def _should_run_daily_health(state_data: dict, now: datetime) -> bool:
    if not state_data:
        return False
    last_checked = _parse_iso(state_data.get("shadowban_checked_at"))
    if last_checked is None:
        return True
    age_hours = (now - last_checked).total_seconds() / 3600.0
    return age_hours >= HEALTH_INTERVAL_HOURS


def _dashboard_heartbeat_stale(now: datetime) -> bool:
    if not DASHBOARD_FILE.exists():
        return True
    try:
        data = json.loads(DASHBOARD_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    hb = _parse_iso((data.get("status") or {}).get("mac_heartbeat_utc"))
    if hb is None:
        return True
    age_minutes = (now - hb).total_seconds() / 60.0
    return age_minutes >= DASHBOARD_HEARTBEAT_REFRESH_MINUTES


def _commit_and_push_state(run_env: dict[str, str]) -> None:
    status = _run(["git", "status", "--porcelain", *STATE_FILES])
    if not status.stdout.strip():
        _log("No state/dashboard changes to push.")
        return

    _run(["git", "add", *STATE_FILES], check=True)
    commit_res = _run(
        ["git", "commit", "-m", "chore(mac-runner): update processed videos [skip ci]"]
    )
    if commit_res.returncode != 0:
        _log(f"Commit skipped/failed: {commit_res.stderr.strip()}")
        return

    for attempt in range(2):
        pull_res = _run(["git", "pull", "--rebase", "origin", "main"], timeout=60)
        if pull_res.returncode != 0 and not _resolve_state_rebase(run_env):
            _log(f"Rebase conflict could not be auto-resolved ({pull_res.stderr.strip()}); aborting rebase.")
            _run(["git", "rebase", "--abort"])
            return

        push_res = _run(["git", "push", "origin", "main"], timeout=60)
        if push_res.returncode == 0:
            _log("Pushed updated state and dashboard to origin/main.")
            return
        if attempt == 0:
            _log(f"git push raced/failed ({push_res.stderr.strip()}); rebasing and retrying once...")
        else:
            _log(f"git push failed: {push_res.stderr.strip()}")


def main() -> int:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0

        gh_bin = _find_gh()
        if not gh_bin:
            _log("gh CLI not found in PATH; cannot send heartbeat.")
            return 1

        dirty = _has_dirty_code_files()
        if dirty:
            _log(f"Skipping git sync/run because non-state files are dirty: {dirty}")
            return 0

        _wait_for_cloud_runs(gh_bin)

        if not _sync_pull():
            return 1

        state_data = _read_state_json()
        mac_paused, bot_paused = _read_pause_flags(state_data)
        if bot_paused or mac_paused:
            _log(
                f"Mac runner paused via state.json (mac_runner_paused={mac_paused}, "
                f"bot_paused={bot_paused}); skipping heartbeat and bot run."
            )
            return 0

        run_started = time.monotonic()
        now_iso = _ts()
        if not _send_heartbeat(gh_bin, now_iso):
            return 0

        run_env = _base_env()
        run_env["RUNNER_LABEL"] = "mac-local"
        run_env["MAC_HEARTBEAT_UTC"] = now_iso

        cli_bin = str(REPO_DIR / ".venv" / "bin" / "better-chapters")
        now_dt = datetime.now(UTC)

        if _should_run_daily_health(state_data, now_dt):
            _log("Running daily shadowban canary & likes refresh (`better-chapters health`)...")
            health_res = _run([cli_bin, "health"], env=run_env, timeout=120)
            if health_res.stdout.strip():
                for line in health_res.stdout.strip().splitlines()[-3:]:
                    _log(f"  {line}")
            if health_res.returncode != 0:
                _log(f"Daily health check failed (code {health_res.returncode}): {health_res.stderr[-300:]}")

        _log("Starting residential-IP bot run (`better-chapters run --live`)...")
        bot_res = _run([cli_bin, "run", "--live"], env=run_env, timeout=600)
        if bot_res.stdout.strip():
            for line in bot_res.stdout.strip().splitlines()[-5:]:
                _log(f"  {line}")
        if bot_res.returncode != 0:
            _log(f"Bot run exited with code {bot_res.returncode}: {bot_res.stderr[-500:]}")
            # Persist any partial state.json updates so subsequent git pull --rebase never wedges
            if _run(["git", "status", "--porcelain", "data/state.json"]).stdout.strip():
                _run([cli_bin, "export-dashboard"], env=run_env, timeout=60)
                _commit_and_push_state(run_env)
            return bot_res.returncode

        state_changed = bool(_run(["git", "status", "--porcelain", "data/state.json"]).stdout.strip())
        if state_changed or _dashboard_heartbeat_stale(datetime.now(UTC)):
            _run([cli_bin, "export-dashboard"], env=run_env, timeout=60)
            _commit_and_push_state(run_env)
        else:
            _log("No state changes and dashboard heartbeat is fresh; skipping commit.")

        # Refresh heartbeat at end of long runs only (>= 60s elapsed)
        if time.monotonic() - run_started >= 60.0:
            _send_heartbeat(gh_bin, _ts())
        return 0


if __name__ == "__main__":
    sys.exit(main())
