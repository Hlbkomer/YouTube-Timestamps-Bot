"""Shadowban canary check and comment engagement (likes/replies) analytics."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from better_chapters.config import Settings
from better_chapters.models import VideoStatus
from better_chapters.state import StateStore, utc_now
from better_chapters.youtube_client import YouTubeClient

logger = logging.getLogger(__name__)


@dataclass
class HealthCheckReport:
    """Result of running shadowban visibility canary and engagement metrics refresh."""

    mode: str = "none"
    canary_checked: int = 0
    canary_visible: int = 0
    missing_video_ids: list[str] = field(default_factory=list)
    shadowban_detected: bool = False
    metrics_refreshed: int = 0
    total_likes_observed: int = 0
    note: str = ""


def run_health_and_analytics(
    settings: Settings,
    *,
    state_store: StateStore | None = None,
    youtube_client: YouTubeClient | None = None,
    check_limit: int = 3,
    refresh_metrics: bool = True,
    metrics_limit: int = 50,
    min_age_minutes: int = 20,
    now: datetime | None = None,
) -> HealthCheckReport:
    """Verify recent comments are still publicly visible and refresh like/reply counts."""
    current_time = now or utc_now()
    state = state_store or StateStore(settings.state_file_path)
    youtube = youtube_client or YouTubeClient(settings)
    report = HealthCheckReport()

    def _utc_ts(dt: datetime) -> datetime:
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    posted = [
        rec
        for rec in state.state.videos.values()
        if rec.status == VideoStatus.POSTED and rec.comment_id
    ]
    posted.sort(key=lambda r: _utc_ts(r.updated_at), reverse=True)

    # 1. Shadowban Canary on recent comments older than min_age_minutes
    # When commenting was manually resumed, only inspect comments posted after the resume
    # timestamp so pre-resume hidden comments don't immediately re-trigger a pause.
    age_cutoff = _utc_ts(current_time) - timedelta(minutes=min_age_minutes)
    resumed_at = (
        _utc_ts(state.state.shadowban_resumed_at)
        if state.state.shadowban_resumed_at is not None and not state.state.shadowban_detected
        else None
    )
    canary_records = []
    for rec in posted:
        ts = _utc_ts(rec.updated_at)
        if resumed_at is not None and ts < resumed_at:
            continue
        if ts <= age_cutoff:
            canary_records.append(rec)
        if len(canary_records) >= check_limit:
            break

    if canary_records:
        canary_ids = [rec.comment_id for rec in canary_records if rec.comment_id]
        found_map, mode = youtube.get_comment_threads_metrics(canary_ids, public_only=True)
        report.mode = mode
        report.canary_checked = len(canary_records)

        for rec in canary_records:
            assert rec.comment_id is not None
            metrics = found_map.get(rec.comment_id)
            if metrics is not None:
                report.canary_visible += 1
                state.update_comment_metrics(
                    rec.video_id,
                    like_count=metrics["like_count"],
                    reply_count=metrics["reply_count"],
                    publicly_visible=True,
                    now=current_time,
                )
            else:
                report.missing_video_ids.append(rec.video_id)
                state.update_comment_metrics(
                    rec.video_id,
                    publicly_visible=False,
                    now=current_time,
                )

        newest_two_hidden = (
            report.canary_checked >= 2
            and canary_records[0].video_id in report.missing_video_ids
            and canary_records[1].video_id in report.missing_video_ids
        )
        already_paused = state.state.shadowban_detected

        if newest_two_hidden:
            report.shadowban_detected = True
            report.note = (
                f"ALERT ({mode}): {report.canary_visible}/{report.canary_checked} recent comments "
                "publicly visible (newest 2 hidden). Commenting paused; Shared DB stays active."
            )
            logger.error(report.note)
        elif already_paused:
            # Never silently unpause once paused; require explicit Resume in dashboard or CLI
            report.shadowban_detected = True
            report.note = (
                f"Paused ({mode}): {report.canary_visible}/{report.canary_checked} recent comments "
                "visible. Click Resume on dashboard when ready."
            )
            logger.info(report.note)
        else:
            report.shadowban_detected = False
            report.note = (
                f"Healthy ({mode}): {report.canary_visible}/{report.canary_checked} "
                "recent comments visible."
            )
            logger.info(report.note)

        state.set_shadowban_status(
            detected=report.shadowban_detected,
            note=report.note,
            now=current_time,
        )
    else:
        report.shadowban_detected = state.state.shadowban_detected
        if resumed_at is not None:
            report.note = "Healthy: waiting for new comments posted since resume before next canary check."
        else:
            report.note = "No posted comments old enough for canary check yet."
        state.set_shadowban_status(
            detected=report.shadowban_detected,
            note=report.note,
            now=current_time,
        )
        logger.info(report.note)

    # 2. Refresh likes & replies for up to 50 recent posted comments (1 quota unit)
    if refresh_metrics and posted:
        batch_recs = posted[:metrics_limit]
        batch_ids = [rec.comment_id for rec in batch_recs if rec.comment_id]
        metrics_map, _ = youtube.get_comment_threads_metrics(batch_ids, public_only=False)
        for rec in batch_recs:
            assert rec.comment_id is not None
            metrics = metrics_map.get(rec.comment_id)
            if metrics is None:
                continue
            state.update_comment_metrics(
                rec.video_id,
                like_count=metrics["like_count"],
                reply_count=metrics["reply_count"],
                now=current_time,
            )
            report.metrics_refreshed += 1
            report.total_likes_observed += metrics["like_count"]

    state.save()

    return report
