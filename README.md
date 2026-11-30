# YouTube Timestamps Bot

Automated YouTube chapter generator and comment bot powered by **Gemini 3.8 Flash** (with Google Search grounding) and the **YouTube Data API v3**. Companion to:

- **[Timestamps & Summaries for YT](https://github.com/Hlbkomer/YouTube-Timestamps-and-Summaries)** — open-source macOS Safari extension
- **[YouTube-Shared-Chapters](https://github.com/Hlbkomer/YouTube-Shared-Chapters)** — public shared chapter library read instantly by the Safari extension
- **[POSTED_COMMENTS.md](POSTED_COMMENTS.md)** — auto-updated log of every comment posted by the bot

Watches selected YouTube channels (long-form podcasts, interviews, and commentary without chapters), fetches transcripts in each video's native language, generates verified clickable chapters, posts clean chapter-only YouTube comments, and publishes validated `schemaVersion: 1` JSON records to `YouTube-Shared-Chapters`.

## How It Works

1. **Zero-quota channel discovery**: Polls each watched channel's public YouTube Atom RSS feed (`0` YouTube API quota).
2. **Smart filtering**: Batches new videos through `videos.list` (`1` quota unit per 50 videos) and automatically skips:
   - Shorts and short clips (below `min_duration_minutes`)
   - Active/upcoming livestreams (marked `pending_live` and re-checked automatically once finished)
   - Videos that already have chapters/timestamps in the description
   - Old videos outside `MAX_VIDEO_AGE_HOURS`
3. **Shared-library check first**: Checks `chapters/<videoId>.json` in `Hlbkomer/YouTube-Shared-Chapters` via the GitHub Contents API before fetching transcripts or calling Gemini, reusing existing chapters whenever available.
4. **Native-language pluggable transcript fetcher**:
   - Automatically prioritizes each video's `default_audio_language` / `default_language` (e.g. Czech, Slovak, English, etc.).
   - Tries direct `youtube-transcript-api` first (picking available local tracks before falling back, so local runs on a residential IP use **0** fallback credits).
   - Automatically falls back to a configured proxy (`TRANSCRIPT_PROXY_URL` / Webshare) or **Supadata API** (`SUPADATA_API_KEY`) when running from cloud/GitHub Actions IPs.
   - Retries brand-new uploads as `pending_transcript` until captions appear (up to `MAX_TRANSCRIPT_WAIT_HOURS`).
5. **Gemini 3.8 Flash + Google Search grounding**: Groups transcripts into 10-second timestamp blocks, passes title & description context, and calls `gemini-3.8-flash` (`google-genai`) with structured JSON outputs and Google Search grounding enabled (fixing mangled auto-caption spellings of proper nouns, fighters, games, and recent events). Deterministically enforces YouTube's technical chapter requirements (`00:00` start, strictly ascending timestamps ≥ 10s apart, within video duration) with no artificial chapter count cap.
6. **Dual publishing & resilient retries**:
   - Posts clean chapter-only comments via YouTube Data API v3 (`commentThreads.insert`), updating `POSTED_COMMENTS.md` and `data/state.json` immediately after each post.
   - Publishes validated `schemaVersion: 1` JSON to `Hlbkomer/YouTube-Shared-Chapters` (even if YouTube comments are disabled on a video). If GitHub publishing fails temporarily, saves the generated payload as `pending_publish` and retries on the next run without re-calling Gemini.
   - Guardrails: defaults to `DRY_RUN=true`, enforces `MAX_COMMENTS_PER_DAY` and `MAX_COMMENTS_PER_RUN`.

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

### 2. Set up YouTube Data API v3 + OAuth2 (one-time)

1. Create or reuse a Google Cloud project at [console.cloud.google.com](https://console.cloud.google.com/) and enable **YouTube Data API v3**.
2. Configure the **OAuth consent screen** (External). Publishing to **In production** prevents Google's 7-day refresh-token expiry for Testing apps.
3. Under **Clients / Credentials -> Create OAuth client ID**, choose **Desktop**, and save the downloaded JSON as `client_secret.json` in this folder (gitignored).
4. Run the one-time OAuth flow (writes credentials directly into `.env` without printing secrets):

```bash
uv run better-chapters auth --client-secrets client_secret.json --write-env
```

### 3. Add watched channels

Add any channel by `@handle`, channel URL, video URL, or `UC...` ID — resolves the ID, appends it to [`config/channels.yaml`](config/channels.yaml), and seeds **only** that channel's existing videos so the bot only comments on future uploads:

```bash
uv run better-chapters add-channel @joerogan --min-duration 30
```

*(You can also look up an ID without modifying config via `uv run better-chapters resolve-channel @joerogan`, or re-seed all channels via `uv run better-chapters seed`.)*

### 4. Run the full pipeline locally

```bash
uv run better-chapters run --dry-run
```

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

### Required Repository Secrets
Add these under **Settings -> Secrets and variables -> Actions -> Secrets**:
- `GEMINI_API_KEY`
- `YOUTUBE_CLIENT_ID`
- `YOUTUBE_CLIENT_SECRET`
- `YOUTUBE_REFRESH_TOKEN`
- `SUPADATA_API_KEY` *(or `TRANSCRIPT_PROXY_URL` / `WEBSHARE_PROXY_USERNAME` + `WEBSHARE_PROXY_PASSWORD` — needed on GitHub Actions since YouTube blocks Azure datacenter IPs)*
- `SHARED_CHAPTERS_TOKEN` *(fine-grained GitHub PAT scoped only to `Hlbkomer/YouTube-Shared-Chapters` with **Contents: Read and write**)*

### Optional Repository Variables
Configure under **Settings -> Secrets and variables -> Actions -> Variables**:
- `DRY_RUN` (`true` by default; set `false` for live posting)
- `MAX_COMMENTS_PER_DAY` (default `5`)
- `MAX_COMMENTS_PER_RUN` (default `2`)
- `GEMINI_MODEL` (default `gemini-3.8-flash`)
- `GEMINI_ENABLE_SEARCH` (default `true`)
- `SHARED_CHAPTERS_REPO` (default `Hlbkomer/YouTube-Shared-Chapters`)

## Running Tests & Linting

```bash
uv run pytest
uv run ruff check src tests
```
