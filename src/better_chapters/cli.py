"""Command-line interface for Better Chapters."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from better_chapters.config import Settings, append_channel_to_config
from better_chapters.models import ChannelConfig
from better_chapters.pipeline import ChapterPipeline
from better_chapters.youtube_client import YouTubeClient, run_interactive_oauth_flow


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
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
        "Starting Better Chapters run [%s] (daily cap=%d, run cap=%d)",
        mode,
        settings.max_comments_per_day,
        settings.max_comments_per_run,
    )

    pipeline = ChapterPipeline(settings)
    summary = pipeline.run_once()
    print(
        f"Run complete [{mode}] | channels={summary.channels_checked} "
        f"evaluated={summary.candidates_evaluated} posted={len(summary.posted)} "
        f"shared={len(summary.shared_published)} "
        f"dry_run={len(summary.dry_run_generated)} pending={len(summary.pending_retry)} "
        f"skipped={len(summary.skipped)} failed={len(summary.failed)} "
        f"cap_reached={summary.cap_reached}"
    )
    return 0


def _cmd_seed(_args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    pipeline = ChapterPipeline(settings)
    count = pipeline.seed_channels()
    print(f"Seeded {count} existing videos into {settings.state_file_path}.")
    return 0


def _cmd_test_video(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    pipeline = ChapterPipeline(settings)
    langs = [lang.strip() for lang in args.languages.split(",") if lang.strip()] if args.languages else None
    failed = 0
    for idx, video_ref in enumerate(args.videos):
        if idx > 0 and args.post and args.delay > 0:
            time.sleep(args.delay)
        try:
            video, comment_text, comment_id, shared_ok = pipeline.preview_single_video(
                video_ref,
                languages=langs,
                post=args.post,
                publish_shared=args.publish_shared,
            )
        except Exception as exc:
            logging.getLogger(__name__).exception("Failed processing %s", video_ref)
            print(f"\n=== FAILED: {video_ref} ({type(exc).__name__}: {exc}) ===")
            failed += 1
            continue

        print(f"\n=== {video.title} ({video.video_id}) ===")
        print(comment_text)
        print("=" * 40)
        if args.post and comment_id:
            print(f"Posted comment ID: {comment_id}")
        if shared_ok:
            print(
                f"Published shared chapters to {settings.shared_chapters_repo} "
                f"(chapters/{video.video_id}.json)"
            )
        if not args.post and not shared_ok:
            print("(Dry-run preview only; pass --post and/or --publish-shared to publish)")
    return 1 if failed == len(args.videos) else 0


def _resolve_channel_id_and_title(settings: Settings, channel_ref: str) -> tuple[str, str]:
    if settings.has_youtube_oauth or settings.youtube_api_key:
        client = YouTubeClient(settings)
        return client.resolve_channel(channel_ref)
    from better_chapters.watcher import resolve_channel_public

    return resolve_channel_public(channel_ref)


def _cmd_resolve_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    channel_id, title = _resolve_channel_id_and_title(settings, args.channel)
    print(f"Channel: {title}")
    print(f"Channel ID: {channel_id}")
    print("\nPaste into config/channels.yaml:")
    print(f"  - name: {title}")
    print(f"    channel_id: {channel_id}")
    print("    enabled: true")
    return 0


def _cmd_add_channel(args: argparse.Namespace) -> int:
    settings = Settings()
    _configure_logging(settings.log_level)
    channel_id, title = _resolve_channel_id_and_title(settings, args.channel)
    langs = [lang.strip() for lang in args.languages.split(",") if lang.strip()] or ["en"]

    added = append_channel_to_config(
        settings.channels_config_path,
        name=title,
        channel_id=channel_id,
        min_duration_minutes=args.min_duration,
        languages=langs,
    )
    if not added:
        print(f"Channel '{title}' ({channel_id}) is already in {settings.channels_config_path}.")
        return 0

    print(
        f"Added '{title}' ({channel_id}, >= {args.min_duration} min) to "
        f"{settings.channels_config_path}."
    )
    if not args.no_seed:
        pipeline = ChapterPipeline(settings)
        seeded = pipeline.seed_channels(
            [
                ChannelConfig(
                    name=title,
                    channel_id=channel_id,
                    min_duration_minutes=args.min_duration,
                    languages=langs,
                )
            ]
        )
        print(f"Seeded {seeded} existing videos for '{title}' into {settings.state_file_path}.")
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
        description="Automated YouTube chapter comment bot powered by Gemini.",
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
        help="Optional comma-separated transcript language override (defaults to video's native audio language).",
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
        "--no-seed",
        action="store_true",
        help="Do not seed existing RSS videos after adding the channel.",
    )
    add_p.set_defaults(func=_cmd_add_channel)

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
