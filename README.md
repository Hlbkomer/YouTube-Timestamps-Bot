# YouTube Timestamps Bot

Automated YouTube chapter comment bot powered by **Gemini** and the **YouTube Data API v3**, built to run on **GitHub Actions** and companion to [Timestamps & Summaries for YT](https://github.com/Hlbkomer/YouTube-Timestamps-and-Summaries).

Watches selected YouTube channels (e.g., long-form podcasts without chapters), waits for transcripts to appear after a new upload, generates verified clickable timestamps with Gemini, and posts clean chapter-only comments from your branded YouTube channel.

## How It Works

1. **Zero-quota channel discovery**: Polls each channel's public YouTube Atom RSS feed (`0` YouTube API quota).
2. **Smart filtering**: Batches new videos through `videos.list` (`1` quota unit per 50 videos) and automatically skips:
   - Shorts and short clips (below `min_duration_minutes`)
   - Active/upcoming livestreams (marked `pending_live` and re-checked automatically once finished)
   - Videos that already have chapters/timestamps in the description
   - Old videos outside `MAX_VIDEO_AGE_HOURS`
3. **Pluggable transcript fetcher**: Tries direct `youtube-transcript-api` first and automatically falls back to a configured proxy (`TRANSCRIPT_PROXY_URL` / Webshare) or **Supadata API** (`SUPADATA_API_KEY`) if GitHub Actions datacenter IPs get rate-limited. Retries new uploads until captions are ready (up to `MAX_TRANSCRIPT_WAIT_HOURS`).
4. **Gemini chapter generation + validation**: Uses `google-genai` (`gemini-2.5-flash`) with structured JSON outputs, then deterministically enforces `0:00` start, chronological ordering, duration bounds, and minimum chapter spacing.
5. **Safe commenting**: Defaults to `DRY_RUN=true`, enforces `MAX_COMMENTS_PER_DAY` and `MAX_COMMENTS_PER_RUN`, and saves `data/state.json` immediately after every post to guarantee no duplicate comments.

## Quick Local Setup & Test

Requires Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
cp .env.example .env
```

### 1. Test chapter generation on a single video (only needs `GEMINI_API_KEY`)

Add `GEMINI_API_KEY=...` to `.env`, then run:

```bash
uv run better-chapters test-video "https://www.youtube.com/watch?v=VIDEO_ID"
```

### 2. Set up YouTube Data API v3 + OAuth2 (one-time)

1. Create a Google Cloud project at [console.cloud.google.com](https://console.cloud.google.com/).
2. Enable **YouTube Data API v3**.
3. Configure the **OAuth consent screen** (External -> add your bot's YouTube Google account as a **Test User** while testing, or publish the app so refresh tokens don't expire after 7 days!).
   > **Important:** In Google Cloud "Testing" mode, OAuth refresh tokens expire after **7 days**. Publishing your OAuth consent screen to "In production" (even for a single account) prevents weekly token expiration.
4. Under **Credentials -> Create Credentials -> OAuth client ID**, choose **Desktop app**, and download `client_secret.json` into this folder (it is gitignored).
5. Run the local OAuth flow using your dedicated YouTube bot account:

```bash
uv run better-chapters auth --client-secrets client_secret.json
```

Copy the printed `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, and `YOUTUBE_REFRESH_TOKEN` into `.env` (for local use) and into GitHub Repository Secrets.

### 3. Configure watched channels

Look up any channel's `UC...` ID by handle or URL:

```bash
uv run better-chapters resolve-channel @joerogan
```

Add channels to [`config/channels.yaml`](config/channels.yaml).

Before enabling live runs on a new channel, seed existing videos so the bot only comments on **future** uploads:

```bash
uv run better-chapters seed
```

### 4. Dry-run the full pipeline locally

```bash
uv run better-chapters run --dry-run
```

## Deploying to GitHub Actions

1. Push this repository to GitHub (private or public).
2. In **Settings -> Secrets and variables -> Actions -> Secrets**, add:
   - `GEMINI_API_KEY`
   - `YOUTUBE_CLIENT_ID`
   - `YOUTUBE_CLIENT_SECRET`
   - `YOUTUBE_REFRESH_TOKEN`
   - *(Recommended for cloud reliability)* `SUPADATA_API_KEY` or `TRANSCRIPT_PROXY_URL` (or `WEBSHARE_PROXY_USERNAME` + `WEBSHARE_PROXY_PASSWORD`)
3. In **Settings -> Secrets and variables -> Actions -> Variables**, optionally add:
   - `DRY_RUN` = `true` (flip to `false` once you've verified dry-run logs!)
   - `MAX_COMMENTS_PER_DAY` = `5`
   - `MAX_COMMENTS_PER_RUN` = `2`
4. Run the **Better Chapters Bot** workflow manually via **Actions -> Run workflow** with `seed: true` once, then test a dry run before setting `DRY_RUN=false`.

## Running Tests

```bash
uv run pytest
```
