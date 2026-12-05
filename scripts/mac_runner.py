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
        # Keep the newest half of the log
        tail = LOG_FILE.read_bytes()[-MAX_LOG_BYTES // 2 :]
        LOG_FILE.write_bytes(tail)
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
    return subprocess.run(
        cmd,
        cwd=REPO_DIR,
        env=env or _base_env(),
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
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
        res = _run(
            [
                gh_bin,
                "run",
                "list",
                "--workflow",
                "chapter-bot.yml",
                "--status",
                "in_progress",
                "--json",
                "databaseId",
            ],
            timeout=20,
        )
        if res.returncode != 0:
            return
        try:
            runs = json.loads(res.stdout or "[]")
        except json.JSONDecodeError:
            return
        if not runs:
            return
        _log(f"Waiting for {len(runs)} in-progress GitHub Actions run(s) to finish...")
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


def _sync_pull() -> bool:
    # Discard any stale unstaged derived dashboard JSON before rebasing onto origin/main
    _run(["git", "checkout", "--", "docs/dashboard.json"])
    res = _run(["git", "pull", "--rebase", "origin", "main"], timeout=60)
    if res.returncode == 0:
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


def _read_pause_flags() -> tuple[bool, bool]:
    if not STATE_FILE.exists():
        return False, False
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, False
    return bool(data.get("mac_runner_paused", False)), bool(data.get("bot_paused", False))


def _should_run_daily_health(now: datetime) -> bool:
    if not STATE_FILE.exists():
        return False
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    last_checked = _parse_iso(data.get("shadowban_checked_at"))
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

    pull_res = _run(["git", "pull", "--rebase", "origin", "main"], timeout=60)
    if pull_res.returncode != 0:
        # Auto-regenerate derived dashboard JSON if it conflicted
        _log("Rebase conflict during push; regenerating docs/dashboard.json...")
        _run([str(REPO_DIR / ".venv" / "bin" / "better-chapters"), "export-dashboard"], env=run_env)
        _run(["git", "add", "docs/dashboard.json"])
        _run(["git", "commit", "--no-edit"])
        cont = _run(["git", "rebase", "--continue"])
        if cont.returncode != 0:
            _log(f"Could not auto-resolve rebase ({cont.stderr.strip()}); aborting rebase.")
            _run(["git", "rebase", "--abort"])
            return

    push_res = _run(["git", "push", "origin", "main"], timeout=60)
    if push_res.returncode == 0:
        _log("Pushed updated state and dashboard to origin/main.")
    else:
        _log(f"git push failed: {push_res.stderr.strip()}")


def main() -> int:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _log("Another mac_runner instance is already running; exiting.")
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

        mac_paused, bot_paused = _read_pause_flags()
        if bot_paused or mac_paused:
            _log(
                f"Mac runner paused via state.json (mac_runner_paused={mac_paused}, "
                f"bot_paused={bot_paused}); skipping heartbeat and bot run."
            )
            return 0

        now_iso = _ts()
        if not _send_heartbeat(gh_bin, now_iso):
            return 0

        run_env = _base_env()
        run_env["RUNNER_LABEL"] = "mac-local"
        run_env["MAC_HEARTBEAT_UTC"] = now_iso

        cli_bin = str(REPO_DIR / ".venv" / "bin" / "better-chapters")
        now_dt = datetime.now(UTC)

        if _should_run_daily_health(now_dt):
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
            return bot_res.returncode

        state_changed = bool(_run(["git", "status", "--porcelain", "data/state.json"]).stdout.strip())
        if state_changed or _dashboard_heartbeat_stale(datetime.now(UTC)):
            _run([cli_bin, "export-dashboard"], env=run_env, timeout=60)
            _commit_and_push_state(run_env)
        else:
            _log("No state changes and dashboard heartbeat is fresh; skipping commit.")

        # Refresh heartbeat at end of long runs too
        _send_heartbeat(gh_bin, _ts())
        return 0


if __name__ == "__main__":
    sys.exit(main())
