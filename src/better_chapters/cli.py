"""Command-line interface for Better Chapters & El Chapo Boto."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from better_chapters.analytics import run_health_and_analytics
from better_chapters.config import (
    Settings,
    append_channel_to_config,
    load_channels_file,
    remove_channel_from_config,
    unblock_rejected_channel,
    update_channel_in_config,
)
from better_chapters.dashboard import export_dashboard_json, serve_dashboard
from better_chapters.discovery import ChannelDiscoverer
from better_chapters.models import (
    BOT_NAME,
    USER_OWNER,
    ChannelConfig,
    CommentMode,
)
from better_chapters.pipeline import ChapterPipeline
from better_chapters.state import StateStore
from better_chapters.watcher import resolve_channel_public
from better_chapters.youtube_client import YouTubeClient, run_interactive_oauth_flow


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _cmd_run(args: argparse.Namespace) -> int:
    settings = Settings()
    if args.dry_run is not None:
        settings = settings.model_copy(update={"dry_run": args.dry_run})
    _configure_logging(settings.log_level)

    mode = "DRY RUN" if settings.dry_run else "LIVE"
    logging.getLogger(__name__).info(
        "Starting Better Chapters run [%s] (comments_day=%d, chapters_day=%d, bot_pool=%d, run_cap=%d)",
        mode,
        settings.max_comments_per_day,
        settings.max_chapters_per_day,
        settings.max_bot_pool_comments_per_day,
        settings.max_comments_per_run,
    )

    pipeline = ChapterPipeline(settings)
    summary = pipeline.run_once()
    print(
        f"Run complete [{mode}] | "
        f"channels={summary.channels_checked} "
        f"evaluated={summary.candidates_evaluated} "
        f"posted={len(summary.posted)} "
        f"db_only={len(summary.db_only_published)} "
        f"shared={len(summary.shared_published)} "
        f"dry_run={len(summary.dry_run_generated)} "
        f"pending={len(summary.pending_retry)} "
        f"skipped={len(summary.skipped)} "
        f"failed={len(summary.failed)} "
        f"cap_reached={summary.cap_reached}"
    )
    return 0


def _cmd_seed(_args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    pipeline = ChapterPipeline(settings)
    seeded = pipeline.seed_channels()
    print(f"Seeded {seeded} existing videos into {settings.state_file_path}.")
    return 0


def _cmd_test_video(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    langs = [lang.strip() for lang in args.languages.split(",") if lang.strip()] or None
    pipeline = ChapterPipeline(settings)

    exit_code = 0
    for idx, video_ref in enumerate(args.videos):
        if idx > 0 and args.post and args.delay > 0:
            time.sleep(args.delay)
        try:
            video, comment_text, comment_id, shared_ok = pipeline.preview_single_video(
                video_ref,
                languages=langs,
                post=args.post,
                publish_shared=args.publish_shared,
                reuse_shared=args.reuse_shared,
            )
        except Exception as exc:
            logging.getLogger(__name__).exception("Failed processing %s", video_ref)
            print(f"\n=== FAILED: {video_ref} ({type(exc).__name__}: {exc}) ===")
            exit_code = 1
            continue

        print(f"\n=== {video.title} ({video.video_id}) ===")
        print(comment_text)
        print("=" * 40)
        if comment_id:
            print(f"Posted comment ID: {comment_id}")
        if shared_ok:
            print(
                f"Published shared chapters to {settings.shared_chapters_repo} "
                f"(chapters/{video.video_id}.json)"
            )
    return exit_code


def _resolve_channel_id_and_title(settings: Settings, channel_ref: str) -> tuple[str, str]:
    cleaned = channel_ref.strip()
    if settings.has_youtube_oauth or settings.has_youtube_api_key:
        if "watch?v=" in cleaned or "youtu.be/" in cleaned or "/shorts/" in cleaned:
            return resolve_channel_public(cleaned)
        client = YouTubeClient(settings)
        return client.resolve_channel(channel_ref)
    return resolve_channel_public(channel_ref)


def _cmd_resolve_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    channel_id, title = _resolve_channel_id_and_title(settings, args.channel)
    print(f"Channel: {title}\nchannel_id: {channel_id}")
    return 0


def _cmd_add_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    channel_id, title = _resolve_channel_id_and_title(settings, args.channel)
    langs = [lang.strip() for lang in args.languages.split(",") if lang.strip()] or ["en"]
    mode = CommentMode(args.mode)
    owner = BOT_NAME if args.bot else USER_OWNER

    added = append_channel_to_config(
        settings.channels_config_path,
        name=title,
        channel_id=channel_id,
        min_duration_minutes=args.min_duration,
        languages=langs,
        added_by=owner,
        comment_mode=mode,
        category=args.category or None,
    )
    if not added:
        print(f"Channel '{title}' ({channel_id}) is already in {settings.channels_config_path}.")
        return 0

    print(
        f"Added '{title}' ({channel_id}, added_by={owner}, mode={mode}, >= {args.min_duration} min) "
        f"to {settings.channels_config_path}."
    )
    if not args.no_seed:
        pipeline = ChapterPipeline(settings)
        seeded = pipeline.seed_channels(
            [
                ChannelConfig(
                    name=title,
                    channel_id=channel_id,
                    added_by=owner,
                    comment_mode=mode,
                    category=args.category or None,
                    min_duration_minutes=args.min_duration,
                    languages=langs,
                )
            ]
        )
        print(f"Seeded {seeded} existing videos for '{title}' into {settings.state_file_path}.")
    export_dashboard_json(settings)
    return 0


def _cmd_remove_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    channels_file = load_channels_file(settings.channels_config_path)
    target = args.channel.strip()

    matched_id: str | None = None
    for ch in channels_file.channels:
        if ch.channel_id == target or ch.name.lower() == target.lower():
            matched_id = ch.channel_id
            break

    if matched_id is None:
        print(f"Channel '{target}' not found in {settings.channels_config_path}.")
        return 1

    removed = remove_channel_from_config(
        settings.channels_config_path,
        matched_id,
        record_rejection=not args.no_reject,
    )
    if removed is None:
        return 1

    export_dashboard_json(settings)
    suffix = "" if args.no_reject else " (blocked from future El Chapo Boto discovery)"
    print(f"Removed '{removed.name}' ({removed.channel_id}){suffix}.")
    return 0


def _cmd_channels(args: argparse.Namespace) -> int:
    settings = Settings()
    channels_file = load_channels_file(settings.channels_config_path)
    state = StateStore(settings.state_file_path)

    rows = channels_file.channels
    if args.added_by == "user":
        rows = [ch for ch in rows if not ch.is_bot_channel]
    elif args.added_by in ("bot", BOT_NAME):
        rows = [ch for ch in rows if ch.is_bot_channel]
    if args.mode:
        rows = [ch for ch in rows if str(ch.comment_mode) == args.mode]

    print(f"Showing {len(rows)} / {len(channels_file.channels)} channels:")
    for ch in rows:
        stats = state.channel_engagement_stats(ch.channel_id)
        likes = f"avg_likes={stats.avg_likes:.1f}" if stats.checked_comments else "avg_likes=-"
        status = "active" if ch.enabled else "paused"
        print(
            f"  - {ch.name} ({ch.channel_id}) | by={ch.added_by} | mode={ch.comment_mode} "
            f"| {status} | cat={ch.category or '-'} | posted={stats.posted_count} "
            f"db_only={stats.db_only_count} | {likes}"
        )
    if channels_file.rejected_channels:
        print(f"Rejected channels: {len(channels_file.rejected_channels)}")
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    state = StateStore(settings.state_file_path)

    if args.pause_comments:
        state.set_shadowban_status(
            detected=True,
            note="Paused manually from dashboard/CLI (Shared DB publishing stays active).",
        )
        state.save()
        export_dashboard_json(settings)
        print("Commenting paused; Shared DB publishing stays active.")
        return 0

    if args.reset_shadowban:
        state.set_shadowban_status(detected=False, note="Manually reset via CLI.", resumed=True)
        state.save()
        export_dashboard_json(settings)
        print("Shadowban flag cleared; commenting resumed.")
        return 0

    if args.pause_mac:
        state.set_runner_pause_flags(mac_runner_paused=True)
        state.save()
        export_dashboard_json(settings)
        print("Mac runner paused (Cloud DB-only failover takes over once heartbeat expires).")
        return 0

    if args.resume_mac:
        state.set_runner_pause_flags(mac_runner_paused=False)
        state.save()
        export_dashboard_json(settings)
        print("Mac runner resumed (will take over on its next 15-min tick).")
        return 0

    if args.pause_all:
        state.set_runner_pause_flags(bot_paused=True)
        state.save()
        export_dashboard_json(settings)
        print("All bot processing paused (both Mac runner and Cloud Failover).")
        return 0

    if args.resume_all:
        state.set_runner_pause_flags(bot_paused=False)
        state.save()
        export_dashboard_json(settings)
        print("All bot processing resumed.")
        return 0

    report = run_health_and_analytics(
        settings,
        state_store=state,
        check_limit=args.check_limit,
        refresh_metrics=not args.no_metrics,
        min_age_minutes=args.min_age_minutes,
    )
    print(
        f"Health check complete | mode={report.mode} "
        f"canary={report.canary_visible}/{report.canary_checked} "
        f"shadowban_detected={report.shadowban_detected} "
        f"metrics_refreshed={report.metrics_refreshed} "
        f"total_likes={report.total_likes_observed}"
    )
    if report.note:
        print(f"Note: {report.note}")
    return 0


def _cmd_discover(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    discoverer = ChannelDiscoverer(settings)
    report = discoverer.discover_and_add(
        limit=args.limit,
        category_filter=args.category or None,
        dry_run=args.dry_run,
        use_gemini=not args.no_gemini,
    )
    if report.pool_cap_reached and not report.added:
        print(
            f"El Chapo Boto pool is full ({report.current_pool_size}/{report.max_pool_size}); "
            "weekly discovery auto-paused."
        )
        return 0
    print(
        f"El Chapo Boto discovery [{'DRY RUN' if args.dry_run else 'LIVE'}] | "
        f"pool={report.current_pool_size}/{report.max_pool_size} "
        f"niches={','.join(report.niches_checked)} "
        f"raw={report.raw_candidates} "
        f"vetted={len(report.vetted_candidates)} "
        f"added={len(report.added)} "
        f"seeded={report.seeded_videos}"
    )
    for cand in (report.selected_candidates if args.dry_run else report.added):
        print(
            f"  + {cand.name} ({cand.channel_id}) | cat={cand.category} | "
            f"subs={cand.subscriber_count:,} | avg={cand.avg_long_duration_minutes}m | "
            f"score={cand.score} | src={cand.source}"
        )
    if report.rejected_reasons:
        print(f"Filtered out: {report.rejected_reasons}")
    return 0


def _cmd_dashboard(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    serve_dashboard(
        settings,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
    )
    return 0


def _cmd_update_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    enabled_val: bool | None = None
    if args.enabled == "true":
        enabled_val = True
    elif args.enabled == "false":
        enabled_val = False
    mode_val = CommentMode(args.mode) if args.mode else None
    updated = update_channel_in_config(
        settings.channels_config_path,
        args.channel_id,
        enabled=enabled_val,
        comment_mode=mode_val,
        added_by=args.added_by or None,
        min_duration_minutes=args.min_duration,
        category=args.category,
    )
    if updated is None:
        print(f"Channel '{args.channel_id}' not found.")
        return 1
    export_dashboard_json(settings)
    print(f"Updated '{updated.name}' ({updated.channel_id}).")
    return 0


def _cmd_unblock_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    ok = unblock_rejected_channel(settings.channels_config_path, args.channel_id)
    if not ok:
        print(f"Channel '{args.channel_id}' was not in rejected_channels.")
        return 1
    export_dashboard_json(settings)
    print(f"Unblocked '{args.channel_id}'.")
    return 0


def _cmd_export_dashboard(_args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    export_dashboard_json(settings)
    print(f"Exported dashboard data to {settings.dashboard_json_path}.")
    return 0


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = dict(updates)
    new_lines: list[str] = []

    for line in lines:
        matched_key = None
        for key in list(remaining.keys()):
            if line.startswith(f"{key}="):
                matched_key = key
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key}={remaining.pop(matched_key)}")
        else:
            new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _cmd_auth(args: argparse.Namespace) -> int:
    creds = run_interactive_oauth_flow(Path(args.client_secrets))
    if args.write_env:
        env_path = Path(args.env_file)
        _upsert_env_file(env_path, creds)
        print(f"OAuth succeeded! Saved YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, and YOUTUBE_REFRESH_TOKEN to {env_path}.")
        return 0

    print("\nOAuth succeeded! Add these to your .env or GitHub Actions Secrets:\n")
    for key, value in creds.items():
        print(f"{key}={value}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="better-chapters",
        description="Automated YouTube chapter comment bot & El Chapo Boto discovery engine.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Check watched channels and process new videos.")
    dry_group = run_p.add_mutually_exclusive_group()
    dry_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=None,
        help="Force dry-run mode (generate chapters without posting).",
    )
    dry_group.add_argument(
        "--live",
        dest="dry_run",
        action="store_false",
        help="Force live mode (overrides DRY_RUN=true in env).",
    )
    run_p.set_defaults(func=_cmd_run)

    seed_p = sub.add_parser(
        "seed",
        help="Mark all currently visible RSS feed videos as already seen (no comments posted).",
    )
    seed_p.set_defaults(func=_cmd_seed)

    test_p = sub.add_parser(
        "test-video",
        help="Generate chapters for one or more YouTube video IDs or URLs.",
    )
    test_p.add_argument("videos", nargs="+", help="One or more YouTube video IDs or URLs.")
    test_p.add_argument(
        "--languages",
        default="",
        help="Optional comma-separated transcript language override.",
    )
    test_p.add_argument(
        "--post",
        action="store_true",
        help="Actually post the generated chapters comment to YouTube.",
    )
    test_p.add_argument(
        "--publish-shared",
        action="store_true",
        help="Publish the generated chapters JSON to YouTube-Shared-Chapters.",
    )
    test_p.add_argument(
        "--reuse-shared",
        action="store_true",
        help="Reuse existing chapters from YouTube-Shared-Chapters (0 transcript/Gemini cost).",
    )
    test_p.add_argument(
        "--delay",
        type=float,
        default=10.0,
        help="Seconds to pause between multiple YouTube comments (default: 10).",
    )
    test_p.set_defaults(func=_cmd_test_video)

    resolve_p = sub.add_parser(
        "resolve-channel",
        help="Resolve a YouTube @handle or channel URL to its UC... channel ID.",
    )
    resolve_p.add_argument("channel", help="YouTube @handle, channel URL, or UC... ID.")
    resolve_p.set_defaults(func=_cmd_resolve_channel)

    add_p = sub.add_parser(
        "add-channel",
        help="Resolve a YouTube channel, append it to config/channels.yaml, and seed its existing videos.",
    )
    add_p.add_argument("channel", help="YouTube @handle, channel URL, video URL, or UC... ID.")
    add_p.add_argument(
        "--min-duration",
        type=int,
        default=15,
        help="Minimum video duration in minutes (default: 15).",
    )
    add_p.add_argument(
        "--languages",
        default="en",
        help="Comma-separated fallback transcript languages (default: en).",
    )
    add_p.add_argument(
        "--category",
        default="",
        help="Optional category tag (e.g. tech-apple, mma, podcast).",
    )
    add_p.add_argument(
        "--mode",
        choices=["comment", "db_only"],
        default="comment",
        help="Comment mode (default: comment).",
    )
    add_p.add_argument(
        "--bot",
        action="store_true",
        help=f"Tag channel as added_by={BOT_NAME} (smart comment pool) instead of VIP user.",
    )
    add_p.add_argument(
        "--no-seed",
        action="store_true",
        help="Do not seed existing RSS videos after adding the channel.",
    )
    add_p.set_defaults(func=_cmd_add_channel)

    rem_p = sub.add_parser(
        "remove-channel",
        help="Remove a channel from config/channels.yaml and block El Chapo Boto from re-adding it.",
    )
    rem_p.add_argument("channel", help="Channel ID (UC...) or exact channel name.")
    rem_p.add_argument(
        "--no-reject",
        action="store_true",
        help="Remove without adding to rejected_channels blocklist.",
    )
    rem_p.set_defaults(func=_cmd_remove_channel)

    ch_p = sub.add_parser("channels", help="List and filter watched channels.")
    ch_p.add_argument(
        "--added-by",
        choices=["all", "user", "bot", BOT_NAME],
        default="all",
        help="Filter by who added the channel.",
    )
    ch_p.add_argument(
        "--mode",
        choices=["comment", "db_only"],
        default=None,
        help="Filter by comment mode.",
    )
    ch_p.set_defaults(func=_cmd_channels)

    health_p = sub.add_parser(
        "health",
        help="Run shadowban visibility canary and refresh comment likes/replies.",
    )
    health_p.add_argument("--check-limit", type=int, default=3, help="Recent comments to check.")
    health_p.add_argument(
        "--min-age-minutes",
        type=int,
        default=20,
        help="Minimum comment age before canary check (default: 20).",
    )
    health_p.add_argument(
        "--no-metrics",
        action="store_true",
        help="Skip refreshing like/reply counts for recent posted comments.",
    )
    health_p.add_argument(
        "--reset-shadowban",
        action="store_true",
        help="Clear shadowban pause flag and resume commenting.",
    )
    health_p.add_argument(
        "--pause-comments",
        action="store_true",
        help="Pause YouTube commenting (Shared DB publishing stays active).",
    )
    health_p.add_argument(
        "--pause-mac",
        action="store_true",
        help="Pause the Mac runner (0 home-IP requests; Cloud DB-only failover handles new videos).",
    )
    health_p.add_argument(
        "--resume-mac",
        action="store_true",
        help="Resume the Mac runner on its next 15-minute tick.",
    )
    health_p.add_argument(
        "--pause-all",
        action="store_true",
        help="Pause ALL processing (both Mac runner and Cloud Failover; 0 pings, 0 Supadata, 0 Gemini).",
    )
    health_p.add_argument(
        "--resume-all",
        action="store_true",
        help="Resume bot processing after --pause-all.",
    )
    health_p.set_defaults(func=_cmd_health)

    disc_p = sub.add_parser(
        "discover",
        help="Run El Chapo Boto automated channel discovery and add top vetted channels.",
    )
    disc_p.add_argument("--limit", type=int, default=3, help="Max channels to add (default: 3).")
    disc_p.add_argument("--category", default="", help="Optional specific niche from discovery.yaml.")
    disc_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Audit and display candidates without modifying channels.yaml.",
    )
    disc_p.add_argument(
        "--no-gemini",
        action="store_true",
        help="Skip Gemini Search suggestions and use YouTube long-form search only.",
    )
    disc_p.set_defaults(func=_cmd_discover)

    dash_p = sub.add_parser(
        "dashboard",
        help="Launch the local El Chapo Boto Channel Manager web dashboard.",
    )
    dash_p.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    dash_p.add_argument("--port", type=int, default=8765, help="Port (default: 8765).")
    dash_p.add_argument("--no-open", action="store_true", help="Do not auto-open browser.")
    dash_p.set_defaults(func=_cmd_dashboard)

    upd_p = sub.add_parser(
        "update-channel",
        help="Update a watched channel's mode, enabled status, owner, or category.",
    )
    upd_p.add_argument("channel_id", help="Channel UC... ID.")
    upd_p.add_argument("--mode", choices=["comment", "db_only"], default=None)
    upd_p.add_argument("--enabled", choices=["true", "false"], default=None)
    upd_p.add_argument("--added-by", choices=[USER_OWNER, BOT_NAME], default=None)
    upd_p.add_argument("--min-duration", type=int, default=None)
    upd_p.add_argument("--category", default=None)
    upd_p.set_defaults(func=_cmd_update_channel)

    unb_p = sub.add_parser(
        "unblock-channel",
        help="Remove a channel ID from rejected_channels.",
    )
    unb_p.add_argument("channel_id", help="Channel UC... ID.")
    unb_p.set_defaults(func=_cmd_unblock_channel)

    exp_p = sub.add_parser(
        "export-dashboard",
        help="Export static docs/dashboard.json for the hosted control panel.",
    )
    exp_p.set_defaults(func=_cmd_export_dashboard)

    auth_p = sub.add_parser(
        "auth",
        help="Run one-time OAuth browser flow to get YOUTUBE_REFRESH_TOKEN for CI.",
    )
    auth_p.add_argument(
        "--client-secrets",
        required=True,
        help="Path to downloaded Google Cloud OAuth Desktop client_secret.json file.",
    )
    auth_p.add_argument(
        "--write-env",
        action="store_true",
        help="Write credentials directly into .env without printing secrets to stdout.",
    )
    auth_p.add_argument(
        "--env-file",
        default=".env",
        help="Path to .env file when using --write-env (default: .env).",
    )
    auth_p.set_defaults(func=_cmd_auth)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
