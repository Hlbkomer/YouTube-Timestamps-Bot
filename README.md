# YouTube Timestamps Bot (**El Chapo Boto**)

Automated YouTube chapter generator and comment bot powered by **Gemini Helium** (with Google Search grounding and 50%-off Flex inference) and the **YouTube Data API v3**. Companion to:

- **[Timestamps & Summaries for YT](https://github.com/Hlbkomer/YouTube-Timestamps-and-Summaries)** — open-source macOS Safari extension
- **[YouTube-Shared-Chapters](https://github.com/Hlbkomer/YouTube-Shared-Chapters)** — public shared chapter library read instantly by the Safari extension
- **[Live Control Panel](https://hlbkomer.github.io/YouTube-Timestamps-Bot/)** — GitHub Pages dashboard for watched channels, stats, likes, Supadata credits, shadowban canary, and recent activity

Watches selected YouTube channels (long-form podcasts, interviews, tech, gaming, sports, and commentary), fetches transcripts in each video's native language, generates verified clickable chapters, posts clean chapter-only YouTube comments, and publishes validated `schemaVersion: 1` JSON records to `YouTube-Shared-Chapters`.

## How It Works

1. **Zero-quota channel discovery**: Polls each watched channel's public YouTube Atom RSS feed (`0` YouTube API quota).
2. **Smart filtering**: Batches new videos through `videos.list` (`part="snippet,contentDetails,liveStreamingDetails"`, `1` quota unit per 50 videos) and automatically skips:
   - Shorts and short clips (below `min_duration_minutes`)
   - Active/upcoming livestreams (marked `pending_live` and re-checked automatically once finished) — or immediately skips active, upcoming, and finished livestream VODs as `skipped_livestream` on channels configured with `skip_livestreams: true`
   - Heavily geo-locked uploads (`contentDetails.regionRestriction` allowlisted to `< 100` countries or blocked in `≥ 50` countries → `skipped_region_restricted`)
   - Old videos outside `MAX_VIDEO_AGE_HOURS`
   - *(Videos that already have creator-written chapters in their description are **not** skipped — chapters are always generated for the shared library.)*
3. **VIP vs. Smart Pool prioritization**:
   - **VIP channels** (`added_by: user`) are always processed first and are never blocked by automated pool limits.
   - **El Chapo Boto pool** (`added_by: el-chapo-boto`) rotates fairly across channels (preferring channels with fewer posts today, penalizing zero-engagement channels, and capping to `1` comment per channel per day) with independent daily chapter/comment budgets.
   - When commenting is throttled, paused by the canary, or running in DB-only failover mode, videos still get chapters published to `YouTube-Shared-Chapters` (`published_db_only`).
4. **Shared-library check first**: Checks `chapters/<videoId>.json` in `Hlbkomer/YouTube-Shared-Chapters` via the GitHub Contents API before fetching transcripts or calling Gemini, reusing existing chapters whenever available.
5. **Native-language pluggable transcript fetcher**:
   - Prioritizes each video's `default_audio_language` / `default_language` (e.g. Czech, Slovak, English, etc.).
   - Tries direct `youtube-transcript-api` first so runs on a home/residential IP use **0** fallback credits. When direct confirms a video simply doesn't have captions yet, it stops immediately instead of burning paid fallback credits.
   - Automatically falls back to a configured proxy (`TRANSCRIPT_PROXY_URL` / Webshare) or **[Supadata](https://supadata.ai/r/G6YGRPZ2)** (via the official `supadata` Python SDK and `SUPADATA_API_KEY`) only when the direct IP is blocked or rate-limited (e.g. cloud/GitHub Actions IPs).
   - **Automatic 48-hour direct IP cooldown** (`DIRECT_TRANSCRIPT_COOLDOWN_HOURS`, stored locally in gitignored `data/direct_transcript_cooldown.json`): if direct fetching triggers `IpBlocked` and a fallback provider is configured, subsequent runs skip `/api/timedtext` on the local IP for 48 hours so the IP/IPv6 prefix cools down cleanly without retries extending the ban, then auto-resume direct fetches.
   - Optional **private LZMA transcript cache** (`TRANSCRIPT_CACHE_TOKEN` + `TRANSCRIPT_CACHE_REPO`): checks a private GitHub repository (`transcripts/<bucket>/<videoId>.json.xz`) before hitting YouTube or Supadata, and automatically saves newly fetched transcripts (~7–28 KB compressed, preserving language metadata and 0.1s segment timing for future summaries or chapter regeneration).
   - Retries brand-new uploads as `pending_transcript` until captions appear (up to `MAX_TRANSCRIPT_WAIT_HOURS`), and caps hard `failed` retries at 3 attempts.
6. **Gemini Helium + Google Search grounding (50%-off Flex tier)**: Groups transcripts into 10-second timestamp blocks, passes title & description context, and calls `gemini-helium` (`google-genai`, `thinking_level=low`, `service_tier=flex` with automatic fallback to `standard` on transient `503`/timeout) with structured JSON outputs and Google Search grounding enabled (fixing mangled auto-caption spellings of proper nouns, fighters, games, and recent events, while preserving full native UTF-8 orthography/diacritics for Czech, Slovak, German, and other non-English channels). Deterministically enforces YouTube's technical chapter requirements (`00:00` start, strictly ascending timestamps ≥ 10s apart, within video duration) with no artificial chapter count cap.
7. **Dual publishing, analytics & anti-ban safeguards**:
   - Posts clean chapter-only comments via YouTube Data API v3 (`commentThreads.insert`) with configurable hourly caps (`MAX_COMMENTS_PER_HOUR`) and randomized jitter (`COMMENT_JITTER_SECONDS`).
   - Publishes validated `schemaVersion: 1` JSON to `Hlbkomer/YouTube-Shared-Chapters` (even if YouTube comments are disabled on a video), retrying temporary GitHub failures as `pending_publish` without re-calling Gemini.
   - Updates `data/state.json` (omitting null fields and auto-pruning counters >30d daily / >3d hourly) and exports `docs/dashboard.json` (feeding the hosted Live Control Panel — no static markdown logs).
   - **Daily Shadowban Canary & Likes Analytics** (`.github/workflows/el-chapo-maintenance.yml` at `06:12 UTC`, and automatically every ~20h inside `scripts/mac_runner.py`): checks recent comments anonymously via `YOUTUBE_API_KEY` (catching silent shadowbans where comments appear visible only to the OAuth account) and refreshes comment likes/replies (gracefully handling deleted/hidden comment 404s). Automatically pauses commenting if the newest 2 comments are hidden, stays paused until manually resumed, and after resuming only evaluates newly posted comments.
   - **Weekly Automated Channel Discovery** (Mondays `06:12 UTC`): discovers up to `+3` active long-form channels per week across niches defined in [`config/discovery.yaml`](config/discovery.yaml) (1 Targeted Sweet-Spot `100k–2M`, 1 Wildcard Sweet-Spot `100k–2M`, 1 Mega-Channel `2M+`), enforces strict quality gates and user rejection lists, and auto-pauses when the pool reaches `MAX_BOT_POOL_CHANNELS` (default `30`).

## Live Control Panel

Hosted via GitHub Pages at **[hlbkomer.github.io/YouTube-Timestamps-Bot](https://hlbkomer.github.io/YouTube-Timestamps-Bot/)** (built from `docs/index.html` + `docs/dashboard.json`, backed by [`.github/workflows/dashboard-action.yml`](.github/workflows/dashboard-action.yml)):

- **Unified Operations & Canary Health cockpit**: see live runner mode (`Mac Online`, `Mac Paused · Cloud DB-Only`, or `ALL PAUSED`), canary health status, queue status, one-click toggle pills (**Pause Comments**, **Pause Mac**, **Pause All**), and manual triggers (**Check Canary & Likes**, **Run Cloud Cycle**, **Discover Channels**) all in one place.
- **4 Core KPI Cards**: **Shared Library** (with archived LZMA transcript count and today's chapters), **Comment Likes** (with daily/hourly comment pace), **Transcripts & Supadata** (live `/v1/me` balance + `% free` savings across Mac/Supadata/Cached fetches), and **LLM Spend** (total/today/avg cost + token counts).
- **Insights, Quick Actions & Management Tables**: 14-day stacked activity chart, Top Channels leaderboard, focused **Add VIP Channel** & **Process Any Video Now** forms (`test-video --publish-shared --reuse-shared` — 0 Supadata credits if already in Shared DB or private cache, else 1 credit on cloud IP), plus full **Channels** (with El Chapo Pool capacity meter & unblock list) and clickable **sortable Recent Activity & Likes** tables (`When`, `Channel`, `Video`, `Status`, `Source`, `Model`, `Cost`, `Likes`) with an inline **Chapters viewer modal** (clickable YouTube `&t=` jump timestamps + 1-click **Copy Timestamps**).

## Quick Local Setup & Usage

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
cp .env.example .env
```

### 1. Generate chapters for any video locally (0 Supadata credits on home IP)

Preview only (only requires `GEMINI_API_KEY` in `.env`):

```bash
uv run better-chapters test-video "https://www.youtube.com/watch?v=VIDEO_ID"
```

Generate, post the YouTube comment, **and** publish to `YouTube-Shared-Chapters` (supports multiple video IDs/URLs with a polite delay between posts):

```bash
uv run better-chapters test-video VIDEO_ID_1 VIDEO_ID_2 --post --publish-shared
```

Post a YouTube comment by reusing chapters already in `YouTube-Shared-Chapters` (**0 Supadata credits, 0 Gemini calls**):

```bash
uv run better-chapters test-video VIDEO_ID --post --reuse-shared
```

### 2. Set up YouTube Data API v3 + OAuth2 (one-time)

1. Create or reuse a Google Cloud project at [console.cloud.google.com](https://console.cloud.google.com/) and enable **YouTube Data API v3**.
2. Create an **API key** (`YOUTUBE_API_KEY`) for anonymous shadowban canary checks.
3. Configure the **OAuth consent screen** (External). Publishing to **In production** prevents Google's 7-day refresh-token expiry for Testing apps.
4. Under **Clients / Credentials -> Create OAuth client ID**, choose **Desktop**, and save the downloaded JSON as `client_secret.json` in this folder (gitignored).
5. Run the one-time OAuth flow (writes credentials directly into `.env` without printing secrets):

```bash
uv run better-chapters auth --client-secrets client_secret.json --write-env
```

### 3. Manage watched channels & maintenance locally

```bash
# Add a VIP channel by @handle, URL, or UC... ID (and seed existing videos)
uv run better-chapters add-channel @joerogan --min-duration 30

# Preview or run weekly El Chapo Boto discovery
uv run better-chapters discover --limit 3 --dry-run

# Run anonymous shadowban canary + likes/replies refresh
uv run better-chapters health

# Export docs/dashboard.json
uv run better-chapters export-dashboard
```

*(You can also look up an ID without modifying config via `uv run better-chapters resolve-channel @joerogan`, or re-seed all channels via `uv run better-chapters seed`.)*

### 4. Run the full pipeline locally

```bash
uv run better-chapters run --dry-run
```

## Hybrid Runner (Local Residential Primary + Cloud DB-Only Failover)

To avoid YouTube comment shadowbans from datacenter IPs and keep Supadata usage near `$0`, you can run [`scripts/mac_runner.py`](scripts/mac_runner.py) every 15 minutes on a home Mac (`launchd`, see template [`scripts/com.hlbkomer.better-chapters.plist`](scripts/com.hlbkomer.better-chapters.plist)) or Linux mini-PC (`systemd` timer):

- **While your home machine is awake**: `scripts/mac_runner.py` updates the GitHub repository variable `MAC_HEARTBEAT_UTC` (0 git commits), pulls `main` (with lossless semantic `data/state.json` & derived `docs/dashboard.json` rebase auto-merge plus push-race retry so Mac ↔ Cloud Failover never deadlocks or loses posted comment IDs), runs the daily anonymous `better-chapters health` canary/likes check every ~20 hours, runs `better-chapters run --live` on your residential IP (`0` Supadata credits, full commenting + Shared DB), and exports/pushes `docs/dashboard.json` whenever state changes (or every ~22–30 min while idle to keep the `Mac Online` badge fresh).
- **Residential IP batching guardrail**: YouTube enforces dynamic `/api/timedtext` velocity and IPv6 `/64` prefix reputation limits — a clean residential IP tolerates low-frequency live channels indefinitely, while rapid sequential bursts (even 10–15 fetches after a recent penalty) can trigger a ~24–48h `IpBlocked` cooldown. Keep home IPs reserved for live channel monitoring, and offload large backlogs to **[Supadata](https://supadata.ai/r/G6YGRPZ2)** or rotating residential proxies (`WEBSHARE_PROXY_USERNAME` / `WEBSHARE_PROXY_PASSWORD`). For automated multi-day backlogs at 50% off LLM cost, see [`scripts/backlog_batch_runner.py`](scripts/backlog_batch_runner.py) + [`scripts/com.hlbkomer.better-chapters-backlog.plist`](scripts/com.hlbkomer.better-chapters-backlog.plist) (randomized jitter, `paused_until_utc` + automatic 48h `IpBlocked` circuit breaker, 50%-off **OpenAI Batch API** jobs, and 1 single git commit per repo).
- **Automatic cloud failover**: [`.github/workflows/chapter-bot.yml`](.github/workflows/chapter-bot.yml) checks `MAC_HEARTBEAT_UTC` first. If it is fresher than `MAC_FAILOVER_MINUTES` (default `35`), the cloud run exits in ~2 seconds. When the home machine sleeps, GitHub Actions takes over automatically in `FORCE_DB_ONLY=true` mode (`CLOUD_FORCE_DB_ONLY`) so `YouTube-Shared-Chapters` keeps updating 24/7 without posting comments from Azure IPs (and skips committing when `data/state.json` has no changes). Non-posting workflows (`dashboard-action.yml`, `el-chapo-maintenance.yml`) only receive read-only `YOUTUBE_API_KEY`, never YouTube OAuth write tokens.

## Deploying to GitHub Actions

The workflow at [`.github/workflows/chapter-bot.yml`](.github/workflows/chapter-bot.yml) supports both a built-in fallback `schedule` (`7,22,37,52 * * * *`) and `workflow_dispatch`.

### Reliable 15-Minute Trigger via cron-job.org (Recommended)
GitHub Actions' native `schedule` is best-effort and frequently throttles sub-hourly crons to run hours apart. For reliable every-15-minute execution at $0:

1. Create a fine-grained GitHub PAT scoped **only** to `Hlbkomer/YouTube-Timestamps-Bot` with **Actions: Read and write** (no other permissions).
2. On [cron-job.org](https://console.cron-job.org/), create a job running **Every 15 minutes**:
   - **URL:** `https://api.github.com/repos/Hlbkomer/YouTube-Timestamps-Bot/actions/workflows/chapter-bot.yml/dispatches`
   - **Method:** `POST`
   - **Headers:**
     - `Accept: application/vnd.github+json`
     - `Authorization: Bearer <TOKEN>`
     - `X-GitHub-Api-Version: 2022-11-28`
     - `Content-Type: application/json`
   - **Body:** `{"ref":"main"}`
   - Expected response: `204 No Content`.

### Required & Recommended Repository Secrets
Add these under **Settings -> Secrets and variables -> Actions -> Secrets**:
- `GEMINI_API_KEY`
- `YOUTUBE_API_KEY` *(strongly recommended — enables true anonymous shadowban canary checks)*
- `YOUTUBE_CLIENT_ID`
- `YOUTUBE_CLIENT_SECRET`
- `YOUTUBE_REFRESH_TOKEN`
- `SUPADATA_API_KEY` *(or `TRANSCRIPT_PROXY_URL` / `WEBSHARE_PROXY_USERNAME` + `WEBSHARE_PROXY_PASSWORD` — needed on GitHub Actions since YouTube blocks Azure datacenter IPs)*
- `SHARED_CHAPTERS_TOKEN` *(fine-grained GitHub PAT scoped only to `Hlbkomer/YouTube-Shared-Chapters` with **Contents: Read and write**)*
- `TRANSCRIPT_CACHE_TOKEN` *(optional — fine-grained GitHub PAT scoped only to a **private** transcript cache repo with **Contents: Read and write**)*

### Optional Repository Variables
Configure under **Settings -> Secrets and variables -> Actions -> Variables**:
- `DRY_RUN` (`true` by default; set `false` for live posting)
- `CLOUD_FORCE_DB_ONLY` (`true` by default — keeps GitHub Actions failover DB-only so comments only post from residential IP)
- `MAC_FAILOVER_MINUTES` (default `35` — minutes after `MAC_HEARTBEAT_UTC` before cloud failover activates)
- `MAC_HEARTBEAT_UTC` *(updated automatically by `scripts/mac_runner.py`)*
- `MAX_COMMENTS_PER_DAY` (default `60` — global daily comment fuse)
- `MAX_CHAPTERS_PER_DAY` (default `60` — global daily chapter fuse)
- `MAX_COMMENTS_PER_RUN` (default `2`)
- `MAX_CHAPTERS_PER_RUN` (default `4`)
- `MAX_COMMENTS_PER_HOUR` (default `6`)
- `COMMENT_JITTER_SECONDS` (default `15`)
- `MAX_BOT_POOL_CHANNELS` (default `30` — auto-pauses weekly discovery once reached)
- `MAX_BOT_POOL_CHAPTERS_PER_DAY` (default `20`)
- `MAX_BOT_POOL_COMMENTS_PER_DAY` (default `20`)
- `MAX_BOT_CHANNEL_COMMENTS_PER_DAY` (default `1`)
- `DISCOVERY_MAX_PER_WEEK` (default `3`)
- `GEMINI_MODEL` (default `gemini-helium`)
- `GEMINI_ENABLE_SEARCH` (default `true`)
- `GEMINI_THINKING_LEVEL` (default `low` — supports `minimal`, `low`, `medium`, `high`, `xhigh`, or empty for model default)
- `GEMINI_SERVICE_TIER` (default `flex` — 50% off synchronous Flex inference with automatic fallback to `standard` on transient `503`/timeout)
- `DIRECT_TRANSCRIPT_COOLDOWN_HOURS` (default `48` — hours to skip direct `/api/timedtext` locally after `IpBlocked` when a fallback provider is configured; `0` disables)
- `SHARED_CHAPTERS_REPO` (default `Hlbkomer/YouTube-Shared-Chapters`)
- `TRANSCRIPT_CACHE_REPO` *(optional — `owner/private-repo` for private LZMA `.json.xz` transcript caching alongside `TRANSCRIPT_CACHE_TOKEN`)*

## Running Tests & Linting

```bash
uv run pytest
uv run ruff check src tests scripts
```

---

<a href="https://supadata.ai/r/G6YGRPZ2" rel="sponsored" target="_blank"><img src="https://supadata.ai/badge/powered-by-supadata-light.svg" alt="Powered by Supadata" width="232" height="54" /></a>
