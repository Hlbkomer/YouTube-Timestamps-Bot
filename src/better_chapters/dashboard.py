"""Lightweight local web dashboard for reviewing and managing El Chapo Boto channels."""

from __future__ import annotations

import json
import logging
import re
import threading
import webbrowser
from datetime import UTC, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from better_chapters.config import (
    Settings,
    append_channel_to_config,
    load_channels_file,
    remove_channel_from_config,
    unblock_rejected_channel,
    update_channel_in_config,
)
from better_chapters.models import BOT_NAME, USER_OWNER, ChannelConfig, CommentMode
from better_chapters.pipeline import ChapterPipeline
from better_chapters.state import StateStore, atomic_write_text, utc_now
from better_chapters.transcript_cache import TranscriptCacheClient
from better_chapters.watcher import resolve_channel_public
from better_chapters.youtube_client import YouTubeClient

logger = logging.getLogger(__name__)
_CHAPTERS_COUNT_RE = re.compile(r"(\d+)\s+chapters?", re.IGNORECASE)
_MAX_REQUEST_BODY_BYTES = 65_536


def resolve_channel_reference(settings: Settings, ref: str) -> tuple[str, str]:
    cleaned = ref.strip()
    if settings.has_youtube_oauth or settings.has_youtube_api_key:
        if "watch?v=" in cleaned or "youtu.be/" in cleaned or "/shorts/" in cleaned:
            return resolve_channel_public(cleaned)
        try:
            return YouTubeClient(settings).resolve_channel(cleaned)
        except Exception as exc:  # noqa: BLE001
            logger.debug("API channel resolution failed for %s (%s); falling back to public", cleaned, exc)
    return resolve_channel_public(cleaned)


def _fetch_supadata_usage(settings: Settings) -> dict[str, Any] | None:
    """Fetch live Supadata credit balance via free GET /v1/me (0 credits)."""
    api_key = settings.supadata_api_key.strip()
    if not api_key or api_key.startswith("your-"):
        return None
    try:
        resp = httpx.get(
            "https://api.supadata.ai/v1/me",
            headers={"x-api-key": api_key},
            timeout=5.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        max_credits = int(data.get("maxCredits", 0) or 0)
        used_credits = int(data.get("usedCredits", 0) or 0)
        return {
            "plan": str(data.get("plan", "")),
            "used_credits": used_credits,
            "max_credits": max_credits,
            "remaining_credits": max(0, max_credits - used_credits),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping Supadata /v1/me check: %s", exc)
        return None


def _fetch_archived_transcripts_count(settings: Settings) -> int | None:
    """Count archived .json.xz transcripts in the private cache repo (returns count only)."""
    if not settings.has_transcript_cache:
        return None
    try:
        client = TranscriptCacheClient(
            token=settings.transcript_cache_token.strip(),
            repo=settings.transcript_cache_repo.strip(),
            branch=settings.transcript_cache_branch,
            timeout=5.0,
        )
        return client.count_archived()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping archived transcripts count check: %s", exc)
        return None


def build_dashboard_payload(
    settings: Settings,
    *,
    include_live_supadata: bool = False,
) -> dict[str, Any]:
    """Assemble full JSON payload of status, channels, stats, and rejected IDs."""
    channels_file = load_channels_file(settings.channels_config_path)
    state = StateStore(settings.state_file_path)
    now = utc_now()

    channel_rows: list[dict[str, Any]] = []
    for ch in channels_file.channels:
        stats = state.channel_engagement_stats(ch.channel_id)
        channel_rows.append(
            {
                "name": ch.name,
                "channel_id": ch.channel_id,
                "url": f"https://www.youtube.com/channel/{ch.channel_id}",
                "enabled": ch.enabled,
                "added_by": ch.added_by,
                "is_bot_channel": ch.is_bot_channel,
                "added_at": ch.added_at,
                "comment_mode": str(ch.comment_mode),
                "category": ch.category or "",
                "min_duration_minutes": ch.min_duration_minutes or settings.min_duration_minutes,
                "languages": ch.languages,
                "comments_today": state.channel_comments_today(ch.channel_id, now=now),
                "posted_count": stats.posted_count,
                "db_only_count": stats.db_only_count,
                "total_likes": stats.total_likes,
                "avg_likes": stats.avg_likes,
                "checked_comments": stats.checked_comments,
                "last_posted_at": stats.last_posted_at.isoformat() if stats.last_posted_at else None,
            }
        )

    def _extract_chapters_count(note: str | None) -> int | None:
        if not note:
            return None
        m = _CHAPTERS_COUNT_RE.search(note)
        return int(m.group(1)) if m else None

    recent_posted = [
        rec
        for rec in state.state.videos.values()
        if rec.status.value in ("posted", "published_db_only")
    ]
    recent_posted.sort(key=lambda r: r.updated_at, reverse=True)
    recent_rows = [
        {
            "video_id": rec.video_id,
            "channel_id": rec.channel_id,
            "channel_name": rec.channel_name,
            "title": rec.title,
            "status": rec.status.value,
            "updated_at": rec.updated_at.isoformat(),
            "comment_id": rec.comment_id,
            "like_count": rec.like_count,
            "reply_count": rec.reply_count,
            "publicly_visible": rec.publicly_visible,
            "transcript_provider": rec.transcript_provider or "",
            "chapters_count": _extract_chapters_count(rec.note),
            "shared_published": rec.shared_published,
            "model": rec.model or "",
            "input_tokens": rec.input_tokens,
            "output_tokens": rec.output_tokens,
            "estimated_cost_usd": rec.estimated_cost_usd,
            "note": rec.note or "",
        }
        for rec in recent_posted[:100]
    ]

    all_videos = list(state.state.videos.values())
    total_posted = sum(1 for r in all_videos if r.status.value == "posted")
    total_db_only = sum(1 for r in all_videos if r.status.value == "published_db_only")
    total_shared_library = sum(1 for r in all_videos if r.shared_published)
    total_likes = sum(r.like_count for r in all_videos if r.like_count is not None)
    total_replies = sum(r.reply_count for r in all_videos if r.reply_count is not None)
    avg_likes_overall = (
        round(
            total_likes
            / max(1, sum(1 for r in all_videos if r.status.value == "posted" and r.like_count is not None)),
            2,
        )
        if total_likes
        else 0.0
    )

    provider_counts = {
        "direct": sum(
            1
            for r in all_videos
            if r.transcript_provider
            in (
                "youtube-transcript-api-direct",
                "youtube-transcript-api-webshare",
                "youtube-transcript-api-proxy",
            )
        ),
        "supadata": sum(1 for r in all_videos if r.transcript_provider == "supadata"),
        "shared": sum(1 for r in all_videos if r.transcript_provider == "shared-chapters"),
        "cached": sum(1 for r in all_videos if r.transcript_provider == "transcript-cache"),
    }

    pending_statuses = ("pending_live", "pending_transcript", "pending_publish", "failed")
    queue_counts = {
        st: sum(1 for r in all_videos if r.status.value == st) for st in pending_statuses
    }
    queue_items = [
        {
            "video_id": r.video_id,
            "channel_name": r.channel_name,
            "title": r.title,
            "status": r.status.value,
            "retry_count": r.retry_count,
            "updated_at": r.updated_at.isoformat(),
            "note": r.note or "",
        }
        for r in sorted(
            (v for v in all_videos if v.status.value in pending_statuses),
            key=lambda x: x.updated_at,
            reverse=True,
        )[:15]
    ]

    # Build 14-day daily activity series (comments vs db-only vs total shared chapters)
    day_posted: dict[str, int] = {}
    day_db_only: dict[str, int] = {}
    for rec in all_videos:
        if rec.status.value not in ("posted", "published_db_only"):
            continue
        ts = rec.updated_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        day_key = ts.astimezone(UTC).strftime("%Y-%m-%d")
        if rec.status.value == "posted":
            day_posted[day_key] = day_posted.get(day_key, 0) + 1
        else:
            day_db_only[day_key] = day_db_only.get(day_key, 0) + 1

    daily_history: list[dict[str, Any]] = []
    for offset in range(13, -1, -1):
        d_key = (now - timedelta(days=offset)).astimezone(UTC).strftime("%Y-%m-%d")
        c_posted = day_posted.get(d_key, 0)
        c_db = day_db_only.get(d_key, 0)
        daily_history.append(
            {
                "date": d_key,
                "comments": c_posted,
                "db_only": c_db,
                "total": c_posted + c_db,
            }
        )

    vip_channels_count = sum(1 for ch in channels_file.channels if not ch.is_bot_channel)
    bot_pool_channels_count = sum(1 for ch in channels_file.channels if ch.is_bot_channel)

    state_names_by_cid: dict[str, str] = {}
    for rec in all_videos:
        if rec.channel_id and rec.channel_name and rec.channel_id not in state_names_by_cid:
            state_names_by_cid[rec.channel_id] = rec.channel_name

    rejected_channel_items = [
        {
            "channel_id": cid,
            "name": (
                channels_file.rejected_channel_names.get(cid)
                or state_names_by_cid.get(cid)
                or cid
            ),
        }
        for cid in channels_file.rejected_channels
    ]

    tracked_usage = [r for r in all_videos if r.estimated_cost_usd is not None]
    today_key = now.astimezone(UTC).strftime("%Y-%m-%d")
    today_cost_usd = sum(
        r.estimated_cost_usd or 0.0
        for r in tracked_usage
        if (
            (r.updated_at.replace(tzinfo=UTC) if r.updated_at.tzinfo is None else r.updated_at)
            .astimezone(UTC)
            .strftime("%Y-%m-%d")
            == today_key
        )
    )
    total_cost_usd = sum(r.estimated_cost_usd or 0.0 for r in tracked_usage)
    gemini_usage = {
        "tracked_videos": len(tracked_usage),
        "total_input_tokens": sum(r.input_tokens or 0 for r in tracked_usage),
        "total_output_tokens": sum(r.output_tokens or 0 for r in tracked_usage),
        "total_thoughts_tokens": sum(r.thoughts_tokens or 0 for r in tracked_usage),
        "total_cost_usd": round(total_cost_usd, 4),
        "today_cost_usd": round(today_cost_usd, 4),
        "avg_cost_per_video": round(total_cost_usd / len(tracked_usage), 4)
        if tracked_usage
        else 0.0,
    }

    supadata_info = _fetch_supadata_usage(settings) if include_live_supadata else None
    archived_transcripts_count = (
        _fetch_archived_transcripts_count(settings) if include_live_supadata else None
    )

    resolved_heartbeat = settings.mac_heartbeat_utc or None
    if (
        resolved_heartbeat is None
        or supadata_info is None
        or archived_transcripts_count is None
    ) and settings.dashboard_json_path.exists():
        try:
            prev_status = json.loads(settings.dashboard_json_path.read_text(encoding="utf-8")).get(
                "status", {}
            )
            if resolved_heartbeat is None:
                resolved_heartbeat = prev_status.get("mac_heartbeat_utc") or None
            if supadata_info is None:
                supadata_info = prev_status.get("supadata") or None
            if archived_transcripts_count is None:
                prev_archived = prev_status.get("archived_transcripts_count")
                if isinstance(prev_archived, int):
                    archived_transcripts_count = prev_archived
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not read prior status from dashboard.json: %s", exc)

    return {
        "generated_at": now.isoformat(),
        "bot_name": BOT_NAME,
        "user_owner": USER_OWNER,
        "repo": "Hlbkomer/YouTube-Timestamps-Bot",
        "shared_repo": settings.shared_chapters_repo,
        "status": {
            "runner_label": settings.runner_label,
            "mac_heartbeat_utc": resolved_heartbeat,
            "supadata": supadata_info,
            "gemini_usage": gemini_usage,
            "vip_channels_count": vip_channels_count,
            "bot_pool_channels_count": bot_pool_channels_count,
            "max_bot_pool_channels": settings.max_bot_pool_channels,
            "comments_today": state.comments_posted_today(now),
            "max_comments_per_day": settings.max_comments_per_day,
            "chapters_today": state.chapters_generated_today(now),
            "max_chapters_per_day": settings.max_chapters_per_day,
            "bot_pool_today": state.bot_pool_comments_today(now),
            "max_bot_pool_comments_per_day": settings.max_bot_pool_comments_per_day,
            "bot_pool_chapters_today": state.bot_pool_chapters_today(now),
            "max_bot_pool_chapters_per_day": settings.max_bot_pool_chapters_per_day,
            "comments_this_hour": state.comments_posted_this_hour(now),
            "max_comments_per_hour": settings.max_comments_per_hour,
            "total_posted": total_posted,
            "total_db_only": total_db_only,
            "total_shared_library": total_shared_library,
            "archived_transcripts_count": archived_transcripts_count,
            "total_likes": total_likes,
            "total_replies": total_replies,
            "avg_likes_overall": avg_likes_overall,
            "provider_counts": provider_counts,
            "queue_counts": queue_counts,
            "shadowban_detected": state.state.shadowban_detected,
            "shadowban_note": state.state.shadowban_note or "Not checked yet",
            "shadowban_checked_at": (
                state.state.shadowban_checked_at.isoformat()
                if state.state.shadowban_checked_at
                else None
            ),
            "mac_runner_paused": state.state.mac_runner_paused,
            "bot_paused": state.state.bot_paused,
            "last_discovery_at": (
                state.state.last_discovery_at.isoformat()
                if state.state.last_discovery_at
                else None
            ),
        },
        "daily_history": daily_history,
        "queue_items": queue_items,
        "channels": channel_rows,
        "recent_videos": recent_rows,
        "rejected_channel_items": rejected_channel_items,
    }


def export_dashboard_json(settings: Settings) -> dict[str, Any]:
    """Export static docs/dashboard.json for the hosted GitHub Pages dashboard."""
    payload = build_dashboard_payload(settings, include_live_supadata=True)
    atomic_write_text(
        settings.dashboard_json_path,
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
    )
    return payload


_DASHBOARD_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="referrer" content="no-referrer" />
<title>El Chapo Boto — Channel Manager</title>
<style>
  :root {
    --bg: #0f1117; --surface: #171a23; --surface2: #1f2430;
    --border: #2a3040; --text: #e8ecf4; --muted: #94a0b8;
    --accent: #f59e0b; --green: #22c55e; --blue: #3b82f6;
    --red: #ef4444; --purple: #a855f7;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); padding: 24px; line-height: 1.45;
  }
  .wrap { max-width: 1180px; margin: 0 auto; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 16px; margin-bottom: 20px; }
  h1 { margin: 0; font-size: 24px; display: flex; align-items: center; gap: 10px; }
  .subtitle { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 12px; margin-bottom: 20px; }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
  .card .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
  .card .val { font-size: 22px; font-weight: 700; margin-top: 4px; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .b-user { background: rgba(59,130,246,.18); color: #93c5fd; border: 1px solid rgba(59,130,246,.35); }
  .b-bot { background: rgba(245,158,11,.18); color: #fcd34d; border: 1px solid rgba(245,158,11,.35); }
  .b-comment { background: rgba(34,197,94,.16); color: #86efac; }
  .b-db { background: rgba(168,85,247,.18); color: #d8b4fe; }
  .b-paused { background: rgba(148,160,184,.16); color: var(--muted); }
  .b-alert { background: rgba(239,68,68,.2); color: #fca5a5; border: 1px solid rgba(239,68,68,.4); }
  .toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; margin-bottom: 16px; }
  .filters { display: flex; flex-wrap: wrap; gap: 8px; }
  button {
    cursor: pointer; border-radius: 8px; border: 1px solid var(--border);
    background: var(--surface2); color: var(--text); padding: 7px 12px; font-size: 13px; font-weight: 500;
  }
  button:hover { border-color: #46506a; }
  button.active { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 700; }
  button.primary { background: var(--blue); border-color: var(--blue); color: #fff; font-weight: 600; }
  button.danger { background: rgba(239,68,68,.12); border-color: rgba(239,68,68,.35); color: #fca5a5; }
  button.sm { padding: 4px 8px; font-size: 12px; }
  input, select {
    background: var(--surface); border: 1px solid var(--border); color: var(--text);
    border-radius: 8px; padding: 8px 10px; font-size: 13px;
  }
  .add-form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 20px; }
  .add-form input[name="channel"] { flex: 1 1 280px; }
  table { width: 100%; border-collapse: collapse; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  th, td { padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--border); font-size: 13px; }
  th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .04em; background: var(--surface2); }
  tr:last-child td { border-bottom: none; }
  a { color: #93c5fd; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .actions { display: flex; flex-wrap: wrap; gap: 6px; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: var(--surface2); border: 1px solid var(--accent); color: var(--text); padding: 10px 14px; border-radius: 8px; display: none; z-index: 99; }
  .rejected { margin-top: 22px; }
  .rej-list { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .rej-chip { background: var(--surface2); border: 1px solid var(--border); border-radius: 8px; padding: 5px 10px; font-size: 12px; display: flex; align-items: center; gap: 8px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>El Chapo Boto <span class="badge b-bot">Channel Manager</span></h1>
      <div class="subtitle">VIP channels (added by you) always get comments. El Chapo Boto channels share the smart comment pool.</div>
    </div>
    <div>
      <button onclick="loadData()">Refresh</button>
    </div>
  </header>

  <section class="stats" id="stats"></section>

  <section class="card" style="margin-bottom: 18px;">
    <form class="add-form" id="addForm" onsubmit="addChannel(event)">
      <input name="channel" placeholder="Add channel: @handle, channel URL, video URL, or UC... ID" required />
      <input name="category" placeholder="Category (optional)" style="width:140px" />
      <input name="min_duration" type="number" min="1" value="15" style="width:85px" title="Min duration (min)" />
      <input name="languages" value="en" style="width:95px" title="Languages (comma separated)" />
      <button type="submit" class="primary">+ Add as VIP</button>
    </form>
  </section>

  <div class="toolbar">
    <div class="filters" id="filterBar">
      <button class="active" data-filter="all" onclick="setFilter('all')">All</button>
      <button data-filter="user" onclick="setFilter('user')">Added by Me (VIP)</button>
      <button data-filter="bot" onclick="setFilter('bot')">Added by El Chapo Boto</button>
      <button data-filter="comment" onclick="setFilter('comment')">Comment Mode</button>
      <button data-filter="db_only" onclick="setFilter('db_only')">DB Only</button>
      <button data-filter="paused" onclick="setFilter('paused')">Paused</button>
    </div>
    <input id="searchBox" placeholder="Search channels..." oninput="render()" style="width:220px" />
  </div>

  <table>
    <thead>
      <tr>
        <th>Channel</th>
        <th>Source</th>
        <th>Mode</th>
        <th>Category</th>
        <th>Posted / DB</th>
        <th>Avg Likes</th>
        <th>Actions</th>
      </tr>
    </thead>
    <tbody id="tbody"></tbody>
  </table>

  <section class="card rejected" id="rejectedSection" style="display:none;">
    <div style="font-weight:600; font-size:14px;">Blocked / Rejected Channels (El Chapo Boto will never re-add these)</div>
    <div class="rej-list" id="rejectedList"></div>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
let DATA = null;
let FILTER = 'all';

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 3500);
}

function setFilter(f) {
  FILTER = f;
  document.querySelectorAll('#filterBar button').forEach(b => b.classList.toggle('active', b.dataset.filter === f));
  render();
}

async function api(path, method='GET', body=null) {
  const opts = { method, headers: {} };
  if (body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || 'Request failed');
  return data;
}

async function loadData() {
  DATA = await api('/api/state');
  render();
}

function render() {
  if (!DATA) return;
  const s = DATA.status;
  const canaryBadge = s.shadowban_detected
    ? `<span class="badge b-alert">PAUSED (Shadowban Alert)</span> <button class="sm" onclick="resetCanary()">Resume</button>`
    : `<span class="badge b-comment">Healthy</span>`;
  document.getElementById('stats').innerHTML = `
    <div class="card"><div class="label">Comments Today</div><div class="val">${s.comments_today} / ${s.max_comments_per_day}</div></div>
    <div class="card"><div class="label">Chapters Today</div><div class="val">${s.chapters_today} / ${s.max_chapters_per_day}</div></div>
    <div class="card"><div class="label">El Chapo Pool Today</div><div class="val">${s.bot_pool_today} / ${s.max_bot_pool_comments_per_day}</div></div>
    <div class="card"><div class="label">Canary Status</div><div style="margin-top:8px;">${canaryBadge}</div></div>
  `;

  const q = document.getElementById('searchBox').value.trim().toLowerCase();
  const rows = DATA.channels.filter(ch => {
    if (FILTER === 'user' && ch.is_bot_channel) return false;
    if (FILTER === 'bot' && !ch.is_bot_channel) return false;
    if (FILTER === 'comment' && ch.comment_mode !== 'comment') return false;
    if (FILTER === 'db_only' && ch.comment_mode !== 'db_only') return false;
    if (FILTER === 'paused' && ch.enabled) return false;
    if (q && !(ch.name.toLowerCase().includes(q) || ch.category.toLowerCase().includes(q) || ch.channel_id.toLowerCase().includes(q))) return false;
    return true;
  });

  const tbody = document.getElementById('tbody');
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--muted);text-align:center;padding:24px;">No channels match this filter.</td></tr>`;
  } else {
    tbody.innerHTML = rows.map(ch => `
      <tr>
        <td>
          <a href="${safeHttpsUrl(ch.url)}" target="_blank" rel="noopener"><strong>${escapeHtml(ch.name)}</strong></a>
          ${ch.enabled ? '' : ' <span class="badge b-paused">Paused</span>'}
          <div style="font-size:11px;color:var(--muted);">${escapeHtml(ch.channel_id)} · >=${Number(ch.min_duration_minutes) || 0}m · ${escapeHtml((ch.languages || []).join(', '))}</div>
        </td>
        <td>${ch.is_bot_channel ? '<span class="badge b-bot">El Chapo Boto</span>' : '<span class="badge b-user">Added by Me</span>'}</td>
        <td>${ch.comment_mode === 'comment' ? '<span class="badge b-comment">comment</span>' : '<span class="badge b-db">db_only</span>'}</td>
        <td>${escapeHtml(ch.category || '—')}</td>
        <td>${ch.posted_count} / ${ch.db_only_count}</td>
        <td>${ch.checked_comments ? ch.avg_likes.toFixed(1) + ' (' + ch.total_likes + ')' : '—'}</td>
        <td>
          <div class="actions">
            <button class="sm" data-op="mode" data-cid="${escapeHtml(ch.channel_id)}" data-val="${ch.comment_mode === 'comment' ? 'db_only' : 'comment'}">
              ${ch.comment_mode === 'comment' ? 'Switch DB-Only' : 'Enable Comments'}
            </button>
            <button class="sm" data-op="enabled" data-cid="${escapeHtml(ch.channel_id)}" data-val="${!ch.enabled}">
              ${ch.enabled ? 'Pause' : 'Resume'}
            </button>
            ${ch.is_bot_channel
              ? `<button class="sm" data-op="owner" data-cid="${escapeHtml(ch.channel_id)}" data-val="${escapeHtml(DATA.user_owner)}">Promote VIP</button>`
              : `<button class="sm" data-op="owner" data-cid="${escapeHtml(ch.channel_id)}" data-val="${escapeHtml(DATA.bot_name)}">Move to Pool</button>`
            }
            <button class="sm danger" data-op="remove" data-cid="${escapeHtml(ch.channel_id)}" data-name="${escapeHtml(ch.name)}">Remove</button>
          </div>
        </td>
      </tr>
    `).join('');
  }

  const rejSec = document.getElementById('rejectedSection');
  const rejItems = DATA.rejected_channel_items || [];
  if (rejItems.length) {
    rejSec.style.display = 'block';
    document.getElementById('rejectedList').innerHTML = rejItems.map(item => `
      <span class="rej-chip">
        <a href="https://www.youtube.com/channel/${encodeURIComponent(item.channel_id)}" target="_blank" rel="noopener" title="${escapeHtml(item.channel_id)}">${escapeHtml(item.name)}</a>
        <button class="sm" data-op="unblock" data-cid="${escapeHtml(item.channel_id)}">Unblock</button>
      </span>
    `).join('');
  } else {
    rejSec.style.display = 'none';
  }
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}
function safeHttpsUrl(raw) {
  try {
    const u = new URL(String(raw || ''));
    return u.protocol === 'https:' ? escapeHtml(u.href) : '#';
  } catch (_) { return '#'; }
}

document.getElementById('tbody').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-op]');
  if (!btn) return;
  const { op, cid, val, name } = btn.dataset;
  if (op === 'mode') patchChannel(cid, { comment_mode: val });
  else if (op === 'enabled') patchChannel(cid, { enabled: val === 'true' });
  else if (op === 'owner') patchChannel(cid, { added_by: val });
  else if (op === 'remove') removeChannel(cid, name || cid);
});
document.getElementById('rejectedList').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-op="unblock"]');
  if (btn) unblockChannel(btn.dataset.cid);
});

async function addChannel(e) {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    showToast('Resolving & seeding channel...');
    const res = await api('/api/channels', 'POST', {
      channel: fd.get('channel'),
      category: fd.get('category') || null,
      min_duration: Number(fd.get('min_duration') || 15),
      languages: String(fd.get('languages') || 'en').split(',').map(x => x.trim()).filter(Boolean),
    });
    e.target.reset();
    showToast(`Added ${res.name} (seeded ${res.seeded} videos)`);
    await loadData();
  } catch (err) { showToast('Error: ' + err.message); }
}

async function patchChannel(cid, patch) {
  try {
    await api('/api/channels/' + encodeURIComponent(cid), 'PATCH', patch);
    showToast('Channel updated');
    await loadData();
  } catch (err) { showToast('Error: ' + err.message); }
}

async function removeChannel(cid, name) {
  if (!confirm(`Remove "${name}" and block El Chapo Boto from re-adding it?`)) return;
  try {
    await api('/api/channels/' + encodeURIComponent(cid), 'DELETE');
    showToast(`Removed & blocked ${name}`);
    await loadData();
  } catch (err) { showToast('Error: ' + err.message); }
}

async function unblockChannel(cid) {
  try {
    await api('/api/rejected/' + encodeURIComponent(cid), 'DELETE');
    showToast(`Unblocked ${cid}`);
    await loadData();
  } catch (err) { showToast('Error: ' + err.message); }
}

async function resetCanary() {
  try {
    await api('/api/canary/reset', 'POST', {});
    showToast('Shadowban pause cleared');
    await loadData();
  } catch (err) { showToast('Error: ' + err.message); }
}

loadData();
</script>
</body>
</html>
"""


def create_dashboard_server(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create the local HTTP dashboard server without starting its loop."""
    state_lock = threading.Lock()

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            logger.debug(format, *args)

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_csrf(self, *, require_json: bool = True) -> bool:
            bound_port = self.server.server_address[1]
            allowed_origins = {
                f"http://{host}:{bound_port}",
                f"http://127.0.0.1:{bound_port}",
                f"http://localhost:{bound_port}",
            }
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if origin and origin not in allowed_origins:
                self._send_json({"error": "Cross-origin request forbidden"}, status=HTTPStatus.FORBIDDEN)
                return False
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if fetch_site and fetch_site not in ("same-origin", "none"):
                self._send_json({"error": "Cross-site request forbidden"}, status=HTTPStatus.FORBIDDEN)
                return False
            if require_json:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    self._send_json(
                        {"error": "Content-Type must be application/json"},
                        status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    )
                    return False
            return True

        def _read_json(self) -> dict[str, Any]:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length < 0:
                raise ValueError("Invalid Content-Length header")
            if length > _MAX_REQUEST_BODY_BYTES:
                raise ValueError("Request body too large")
            if length == 0:
                return {}
            body = self.rfile.read(length).decode("utf-8")
            parsed = json.loads(body) if body.strip() else {}
            if not isinstance(parsed, dict):
                raise TypeError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                raw = _DASHBOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if parsed.path == "/api/state":
                try:
                    with state_lock:
                        payload = build_dashboard_payload(settings)
                    self._send_json(payload)
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._check_csrf(require_json=True):
                return
            parsed = urlparse(self.path)
            if parsed.path == "/api/channels":
                try:
                    body = self._read_json()
                    ref = str(body.get("channel", "")).strip()
                    if not ref:
                        self._send_json({"error": "Channel reference is required"}, status=400)
                        return
                    channel_id, title = resolve_channel_reference(settings, ref)
                    min_dur = int(body.get("min_duration", settings.min_duration_minutes))
                    langs = body.get("languages") or ["en"]
                    category = body.get("category") or None
                    with state_lock:
                        added = append_channel_to_config(
                            settings.channels_config_path,
                            name=title,
                            channel_id=channel_id,
                            min_duration_minutes=min_dur,
                            languages=langs,
                            added_by=USER_OWNER,
                            comment_mode=CommentMode.COMMENT,
                            category=category,
                        )
                        seeded = 0
                        if added:
                            pipeline = ChapterPipeline(settings)
                            seeded = pipeline.seed_channels(
                                [
                                    ChannelConfig(
                                        name=title,
                                        channel_id=channel_id,
                                        added_by=USER_OWNER,
                                        min_duration_minutes=min_dur,
                                        languages=langs,
                                        category=category,
                                    )
                                ]
                            )
                        export_dashboard_json(settings)
                    self._send_json(
                        {"added": added, "channel_id": channel_id, "name": title, "seeded": seeded}
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if parsed.path == "/api/canary/reset":
                try:
                    with state_lock:
                        state = StateStore(settings.state_file_path)
                        state.set_shadowban_status(
                            detected=False,
                            note="Manually resumed from dashboard.",
                            resumed=True,
                        )
                        state.save()
                        export_dashboard_json(settings)
                    self._send_json({"ok": True})
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_PATCH(self) -> None:
            if not self._check_csrf(require_json=True):
                return
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/channels/"):
                channel_id = unquote(parsed.path.split("/api/channels/", 1)[1])
                try:
                    body = self._read_json()
                    mode_raw = body.get("comment_mode")
                    mode = CommentMode(mode_raw) if mode_raw else None
                    with state_lock:
                        updated = update_channel_in_config(
                            settings.channels_config_path,
                            channel_id,
                            enabled=body.get("enabled"),
                            comment_mode=mode,
                            added_by=body.get("added_by"),
                            min_duration_minutes=body.get("min_duration_minutes"),
                            category=body.get("category"),
                        )
                        if updated is None:
                            self._send_json({"error": "Channel not found"}, status=404)
                            return
                        export_dashboard_json(settings)
                    self._send_json({"ok": True, "channel_id": updated.channel_id})
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:
            if not self._check_csrf(require_json=False):
                return
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/channels/"):
                channel_id = unquote(parsed.path.split("/api/channels/", 1)[1])
                try:
                    with state_lock:
                        removed = remove_channel_from_config(
                            settings.channels_config_path, channel_id, record_rejection=True
                        )
                        if removed is None:
                            self._send_json({"error": "Channel not found"}, status=404)
                            return
                        export_dashboard_json(settings)
                    self._send_json({"ok": True, "removed": removed.name})
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if parsed.path.startswith("/api/rejected/"):
                channel_id = unquote(parsed.path.split("/api/rejected/", 1)[1])
                try:
                    with state_lock:
                        ok = unblock_rejected_channel(settings.channels_config_path, channel_id)
                        if not ok:
                            self._send_json({"error": "Channel ID not in rejected list"}, status=404)
                            return
                        export_dashboard_json(settings)
                    self._send_json({"ok": True})
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return ThreadingHTTPServer((host, port), DashboardHandler)


def serve_dashboard(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    """Start the local El Chapo Boto dashboard web server until Ctrl+C."""
    server = create_dashboard_server(settings, host=host, port=port)
    url = f"http://{host}:{port}"
    print(f"El Chapo Boto Dashboard running at {url} (Press Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()
