# Yukla Bot — Telegram Media Downloader + Shazam

A fully asynchronous Telegram bot that downloads media (Instagram, TikTok,
YouTube, Snapchat, Likee, Pinterest) and recognizes music with Shazam.
Trilingual interface (**Uzbek / Russian / English**), admin panel, download
history and anti-spam protection.

## Features

- **Media downloader** — Instagram (posts, Reels, IGTV + audio), TikTok
  (no watermark + audio), YouTube / Shorts (video + audio), Snapchat,
  Likee, Pinterest (videos & images).
- **Shazam** — recognizes songs from a voice message, audio file, video,
  video note, song title / artist text or **lyrics**.
- **Result** — title, artist, album cover, Spotify / YouTube / Shazam links,
  lyrics.
- **Languages** — `🇺🇿 O'zbekcha`, `🇷🇺 Русский`, `🇬🇧 English`, inline buttons
  on `/start`, changeable in `/settings`. Default: Uzbek.
- **Groups** — works in private chats and groups/supergroups.
- **History** — per-user download and recognition history (SQLite default,
  PostgreSQL supported).
- **Admin panel** — statistics, user list, broadcast, ban / unban.
- **Safety** — rate limiting, ban check, error handling, the 49 MB Telegram
  limit (bigger files are rejected, not split), temporary file cleanup.
- **Ops** — rotating logs, graceful shutdown.

## Project structure

```
project/
├── bot.py                      # Main entry point (polling loop)
├── config.py                   # Settings loaded from .env
├── requirements.txt            # Dependencies
├── .env.example                # Environment template
├── Dockerfile                  # Container image (worker, no port)
├── README.md
├── handlers/
│   ├── __init__.py             # Router + middleware registration (order matters)
│   ├── start.py                # /start, /help, language selection
│   ├── download.py             # Media download from a URL (+ audio effects buttons)
│   ├── search.py               # Free-text music search → audio
│   ├── effects.py              # Audio / video effects menu (Slowed, 8D, ...)
│   ├── shazam.py               # Music recognition
│   ├── menu_commands.py        # /my, /playlist, /round, /top, /new
│   ├── settings.py             # /settings, history, language menu
│   └── admin.py                # Admin panel (FSM broadcast / ban / stats)
├── services/
│   ├── __init__.py
│   ├── downloader.py           # yt-dlp logic + asyncio task queue
│   ├── fast_stream.py          # Direct audio via Piped / Invidious (fast path)
│   ├── cobalt.py               # Direct audio via cobalt.tools (fast path)
│   ├── recognizer.py           # ShazamIO logic + lyrics API
│   ├── youtube_search.py       # Fast music search (YouTube Data API v3)
│   ├── task_manager.py         # Background tasks + per-user gates/rate limit
│   ├── cache.py                # Redis / in-memory TTL cache (one-shot tokens)
│   ├── cleanup.py              # Periodic cleanup of ./downloads (+ FileLease)
│   ├── shortener.py            # Short links via is.gd / v.gd
│   ├── signature.py            # Caption signature helper
│   ├── warmup.py               # One-time startup warmup (yt-dlp/shazamio)
│   └── audio_utils.py          # ffmpeg helpers (extract / duration / effects)
├── keyboards/
│   ├── __init__.py
│   ├── main_menu.py            # Reply + inline menus
│   └── language.py             # Language selection keyboards
├── database/
│   ├── __init__.py             # Engine + session factory + migrations
│   ├── models.py               # User, Download, History, SavedSong, MediaCache
│   └── crud.py                 # DB operations
├── middlewares/
│   ├── __init__.py
│   ├── throttling.py           # Anti-spam
│   ├── user_check.py           # Register user / ban check / new-user notice
│   └── i18n.py                 # Language middleware + translator
├── locales/
│   ├── uz.json
│   ├── ru.json
│   └── en.json
├── scripts/
│   ├── deploy_vps.sh           # VPS install (systemd)
│   ├── deploy_shared.sh        # Shared hosting install (writes run_bot.sh)
│   ├── verify_latency.py       # Offline latency check (no Telegram API)
│   ├── test_db.py              # Database smoke test
│   └── test_a5.py              # Admin handlers vs channel posts (bug A5)
└── utils/
    ├── __init__.py
    ├── telegram.py             # Safe message edit / delete helpers
    ├── url_utils.py            # URL helpers (YouTube video id)
    └── logger.py               # Logging setup
```

## Requirements

1. **Python 3.10+** (3.11 / 3.12 recommended).
2. **ffmpeg** — needed to merge video+audio and extract audio.
   - Ubuntu/Debian: `sudo apt install ffmpeg`
   - macOS: `brew install ffmpeg`
   - Windows: download from <https://ffmpeg.org/download.html>, add to `PATH`
3. **Bot token from [@BotFather](https://t.me/BotFather)**:
   open Telegram → chat with **@BotFather** → send `/newbot` → pick a name and
   username → copy the token (`123456789:AAF...`) into `.env` → `BOT_TOKEN`.
4. **Your numeric Telegram id** (admin panel) — ask
   [@userinfobot](https://t.me/userinfobot) and set `ADMIN_ID` in `.env`.

## Local installation

```bash
cd project
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # Windows: copy .env.example .env
# edit .env -> BOT_TOKEN and ADMIN_ID
python bot.py
```

Expected output:

```
INFO | Logging started (level=INFO)
INFO | Loaded locale uz (59 keys)
INFO | Database ready: sqlite+aiosqlite:///data/bot.db
INFO | Bot started as @YourBot (id=...)
INFO | Starting polling...
```

## Database

**Default: SQLite** (`data/bot.db`) — zero configuration, works immediately.
Everything is stored locally in a single file.

**Production: PostgreSQL (Supabase)** — recommended once the bot has real
users. Data lives in the cloud and survives restarts/redeploys, so a Windows
dev box and a VPS can share one database.

Steps (Supabase free tier):

1. Create a project at <https://supabase.com>.
2. **Settings → Database → Connection string → URI**, and choose the
   **Pooler / IPv4** option. Use port **6543**. The direct connection on port
   5432 is **IPv6-only** on the free tier and will not work from most Windows
   machines.
3. In the URI, replace the `postgresql://` prefix with `postgresql+asyncpg://`
   — SQLAlchemy needs the async driver.
4. Put the result in `.env`:

   ```env
   DATABASE_URL=postgresql+asyncpg://postgres.[PROJECT_REF]:[PASSWORD]@aws-0-eu-central-1.pooler.supabase.com:6543/postgres
   ```

5. Install the driver: `pip install asyncpg` (also pinned in
   `requirements.txt`).
6. Restart the bot. On startup it runs `create_all`, which creates every table
   automatically. Confirm in **Table Editor** in the Supabase dashboard.

Local PostgreSQL works the same way:

```env
DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/botdb
```

The startup log prints the driver and a **redacted** URL (the password is
never written to the logs):

```
INFO | Database driver: postgresql+asyncpg
INFO | Database ready: postgresql+asyncpg://***@aws-0-eu-central-1.pooler.supabase.com:6543/postgres
```

### Migrations

There is no Alembic. Tables are created with SQLAlchemy's `create_all`, which
is idempotent. Two one-time migrations also run at startup:

* `users.is_active` / `users.is_blocked` are added to pre-existing tables.
  This is dialect-aware: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` on
  PostgreSQL, try/except on SQLite.
* Stale `media_cache` rows from the old truncated-`hash_url` bug are purged
  once, tracked in the `migrations` table so it never runs twice.

Adding a **new** column to an existing model is therefore not automatic — add
the model field *and* a small branch in `database/__init__.py:init_db()`, or
apply it by hand in the Supabase SQL editor.

Verify the connection without starting the bot:

```bash
python scripts/test_db.py
```

## Environment variables (`.env`)

| Variable | Required | Description |
|---|---|---|
| `BOT_TOKEN` | yes | Token from @BotFather |
| `ADMIN_ID` | yes | Your Telegram user id (admin panel) |
| `DATABASE_URL` | — | `sqlite+aiosqlite:///data/bot.db` or `postgresql+asyncpg://user:pass@host/db` |
| `COOKIES_FILE` | recommended | Path to `cookies.txt` for Instagram / YouTube / TikTok |
| `FFMPEG_LOCATION` | — | Path to the ffmpeg binary/folder (leave empty to use `PATH`) |
| `DOWNLOAD_DIR` | — | Temporary downloads (default `./downloads`) |
| `MAX_CONCURRENT_DOWNLOADS` | — | Task queue size (default `3`) |
| `THROTTLE_SECONDS` | — | Anti-spam delay (default `0.3`) |
| `MAX_FILE_SIZE_MB` | — | Split files above this size (default `49`; up to `2000` with a local Bot API server) |
| `REDIS_URL` | optional | e.g. `redis://localhost:6379/0` |
| `YOUTUBE_API_KEY` | optional | YouTube Data API v3 key — search in <1s instead of 3-8s |
| `BOT_API_URL` | optional | Local `telegram-bot-api` server URL (e.g. `http://localhost:8081`) — raises the upload limit to 2 GB |
| `LOG_LEVEL` | — | `DEBUG` / `INFO` / `WARNING` / `ERROR` |

## Performance & reliability

All heavy work (yt-dlp download, ffmpeg effects, Shazam recognition) runs in
**background tasks**, not inside the update handler. Every callback is
acknowledged immediately and a `⏳ Processing...` status message is edited /
deleted when the result is ready, so one slow download no longer blocks the
bot for other users.

- **Per-user limits** — a single user may run up to **2** parallel downloads
  (`MAX_PER_USER` in `services/task_manager.py`), and at most **10 downloads
  per 5 minutes**. Exceeding the rate limit answers with a localized notice.
- **Safe message handling** — edits/deletes that race with the user (already
  deleted, "message is not modified", blocked bot) are swallowed by
  `utils/telegram.py` instead of crashing the handler.
- **Blocked users** — when Telegram returns `TelegramForbiddenError` the user
  is flagged (`users.is_blocked`) and their future updates are skipped.
- **Instagram** — Stories and **Highlights** (an index of stories) are
  downloaded; multi-image posts are sent as a single album.
- **TikTok slideshows** — photo posts are detected and sent as one image
  album instead of failing as a "video".
- **YouTube bulk download** — a playlist or channel URL lists its first
  **10 videos** and offers "🎬 Video / 🎵 Audio" for bulk downloading.
- **Shazam search results** — a text / lyrics search offers an inline picker
  when the query matches several songs, plus Spotify / YouTube links.
- **Startup warmup** — yt-dlp / shazamio / pydub / ffmpeg are initialised at
  startup, so the first request is as fast as the rest.

## Fast music search (optional YouTube API key)

By default a text search uses yt-dlp (`ytsearchN:`), which fetches the full
YouTube HTML page and takes **3-8 s**. If you set `YOUTUBE_API_KEY`, the bot
uses the official **YouTube Data API v3** instead and returns results in
**200-500 ms** (cached queries stay under 50 ms). If the API key is missing,
the quota is exhausted, or a request fails, the bot **automatically falls
back to yt-dlp** — nothing breaks.

### How to get a YouTube API key

1. Go to <https://console.cloud.google.com/>.
2. Create a new project (or use an existing one).
3. **APIs & Services → Library** → search **"YouTube Data API v3"** → **Enable**.
4. **APIs & Services → Credentials → Create credentials → API key**.
5. Copy the key into `.env` as `YOUTUBE_API_KEY=...`.

Free tier: **10,000 quota units/day**. Each search costs **100 units** (plus
1 per video-details call), so roughly **100 searches/day**. Request a quota
increase in the Cloud Console if you need more.

## Local Bot API Server (optional)

By default the bot talks to the **official** Telegram Bot API, which caps bot
uploads at **50 MB**. Running a local
[telegram-bot-api](https://github.com/tdlib/telegram-bot-api) server lifts that
limit to **2 GB** and speeds up large sends, because the bot and the server
exchange files over `localhost` instead of re-uploading them to Telegram.

**Why use it**
- Upload files up to **2 GB** (official limit: 50 MB).
- Faster large-file sends — files are streamed locally.
- No 50 MB split for big videos/audio.

**Prerequisites**
- `api_id` / `api_hash` from <https://my.telegram.org/apps>.
- The `telegram-bot-api` binary (build on Linux/macOS, or use a prebuilt
  Windows `.exe`).
- Free disk space — the local server stores every file it handles.

**Quickstart** (example, port `8081`)

```bash
telegram-bot-api --api-id=<API_ID> --api-hash=<API_HASH> \
  --local --http-port=8081 --dir=./tg-bot-api-data
```

```powershell
telegram-bot-api.exe --api-id=<API_ID> --api-hash=<API_HASH> --local --http-port=8081 --dir=.\tg-bot-api-data
```

Then set in `.env`:

```
BOT_API_URL=http://localhost:8081
MAX_FILE_SIZE_MB=2000
```

When `BOT_API_URL` is empty the bot uses the official API as before. On
startup the log prints `Using local Bot API server: <url>`.

**Disk usage**

The local server keeps a copy of every file under `--dir`. `services/cleanup.py`
already deletes old downloads; also clean the server's data directory
periodically to avoid filling the disk.

## Platform support

| Platform | Content | Status | Cookies |
|---|---|---|---|
| **Instagram** | posts, Reels, IGTV, Stories, **Highlights** | Supported | **Required** for Stories / Highlights / private / age-restricted |
| **TikTok** | video (no watermark), **photo slideshows** | Supported | Optional |
| **YouTube / Shorts / playlists / channels** | video (≤50 MB), MP3 | Supported | Recommended (age-restricted) |
| **Snapchat** | video, no watermark | Supported | Optional |
| **Likee** | video, no watermark | Experimental | Optional |
| **Pinterest** | video & images | Supported | Optional |

Cookies (one shared `cookies.txt`) are read automatically by yt-dlp when the
file exists — see below.

## Cookies file

Private posts, Stories, age-restricted videos and some TikTok content need an
authenticated session. The bot uses a single `cookies.txt` (Netscape format)
in the project root and passes it to yt-dlp automatically when present.

1. Install a browser extension: **Get cookies.txt LOCALLY** (Chrome / Edge) or
   **cookies.txt** (Firefox).
2. Log in on each site you need and export cookies:
   - `https://www.instagram.com`
   - `https://www.youtube.com`
   - `https://www.tiktok.com` (optional)
   Use the extension's **“Export All Cookies”** button and save each export.
3. Append the exports into a single `cookies.txt` in the project root
   (Netscape format — what yt-dlp expects).
4. Refresh the file every **2–4 weeks**: cookies expire and the bot will start
   replying **“🔒 This content requires login”** (`login_required`).
5. `cookies.txt` (and `cookies_fixed.txt`) are listed in `.gitignore` — never
   commit or share them.

Error mapping you may see:

| yt-dlp message | Shown to the user |
|---|---|
| `login required` / `You need to log in` | `login_required` |
| `unavailable` / `not available` / `private` | `video_unavailable` |
| `unsupported url` | `unsupported_url` |
| URL is not on a supported platform | `platform_not_supported` |


## Deploy on Oracle Cloud (Always Free)

Oracle Cloud's **Always Free** tier gives a genuinely free, non-expiring VM —
a good fit for this bot.

**Always Free compute (2026):**

| Shape | Resources | Notes |
|---|---|---|
| Ampere **A1** (Arm) | **2 OCPU + 12 GB RAM** total | Recommended. Was 4 OCPU / 24 GB before 2026-06-15 |
| AMD micro | 2× 1/8 OCPU + 1 GB RAM | Too weak for yt-dlp + ffmpeg |

Plus **200 GB** block storage and **10 TB/month** of outbound traffic.

### 1. Create the account

1. Sign up at <https://www.oracle.com/cloud/free/>.
2. **Pick your home region carefully — it cannot be changed later.** Closest
   to Uzbekistan: **Germany (Frankfurt)**, Netherlands (Amsterdam),
   Israel (Tel Aviv), UAE (Dubai).
3. A credit/debit card is required for identity verification. Oracle may place
   a temporary authorization hold (removed by your bank in 3–5 days);
   **Always Free resources are never charged.**

### 2. Create the instance

1. **Compute → Instances → Create Instance**.
2. **Image:** Ubuntu 24.04 (Arm build).
3. **Shape:** *Ampere* → `VM.Standard.A1.Flex`.
   - **1 OCPU + 6 GB RAM** is plenty for this bot; you may use the full
     **2 OCPU + 12 GB** since it is free.
   - If you see **"Out of host capacity"**, try another availability domain or
     retry later — this is the one common annoyance.
4. Add your **SSH public key** and create the instance. Note its public IP.

> Oracle reclaims *idle* instances (CPU, network and memory all under 20% for
> 7 days). A polling Telegram bot keeps the network busy, but if you want extra
> safety add a tiny cron job that hits the CPU periodically.

### 3. Copy the project

From the project folder on your PC (Windows PowerShell):

```powershell
tar -czf yukla-bot.tar.gz --exclude=.venv --exclude=downloads --exclude=data --exclude=__pycache__ --exclude=.git .
scp yukla-bot.tar.gz ubuntu@<VM_IP>:/tmp/
ssh ubuntu@<VM_IP>
```

On the server:

```bash
sudo mkdir -p /opt/yukla-bot
sudo tar -xzf /tmp/yukla-bot.tar.gz -C /opt/yukla-bot
cd /opt/yukla-bot
sudo nano .env            # verify BOT_TOKEN, ADMIN_ID, ... (.env came with the archive)
```

> `.env` is included in the archive, so it is **already there**. Only if it is
> missing (or you excluded it), create it: `sudo cp .env.example .env`.
>
> **If your `.env` has `BOT_API_URL` set** (e.g. `http://localhost:8081` from a
> Windows setup), remove it on the server unless you also install a local
> `telegram-bot-api` there — otherwise the bot cannot connect. The deploy
> script warns you if the address does not answer.

### 4. One-command setup

```bash
cd /opt/yukla-bot
sudo bash scripts/deploy_vps.sh
```

The script installs PostgreSQL, ffmpeg and Python, creates a loopback-only
database, generates the password, writes `DATABASE_URL` into `.env`, sets up a
venv, verifies the DB with `scripts/test_db.py`, and installs + starts the
`yukla-bot` systemd service. It is idempotent — re-run it after updates.

```bash
journalctl -u yukla-bot -f     # follow the log
systemctl restart yukla-bot    # after a code update
```

If you prefer to set up PostgreSQL by hand, see the manual
[VPS deployment](#vps-deployment-systemd) section below.

## Deploy on shared hosting (xuss.us / non-root SSH)

Some providers (for example **xuss.us**) sell jailed shared hosting — not a
root VPS — where you get SSH and can run a long-lived Python process, but
there is no `apt`, `systemd` or `sudo`. `scripts/deploy_shared.sh` handles
that case.

```bash
# upload the project (PowerShell, from the project folder)
tar -czf yukla-bot.tar.gz --exclude=.venv --exclude=downloads --exclude=data --exclude=__pycache__ --exclude=.git .
scp yukla-bot.tar.gz user@your-host:~
# on the host
tar -xzf yukla-bot.tar.gz -C ~/yukla-bot --one-top-level=yukla-bot 2>/dev/null || (mkdir -p ~/yukla-bot && tar -xzf yukla-bot.tar.gz -C ~/yukla-bot)
cd ~/yukla-bot
nano .env            # BOT_TOKEN, ADMIN_ID, and DATABASE_URL from your panel
bash scripts/deploy_shared.sh
bash scripts/run_bot.sh
```

The script creates `.venv`, installs dependencies, uses system `ffmpeg` if
present (otherwise downloads a **static ffmpeg + ffprobe** into `./bin`),
fixes a stale `FFMPEG_LOCATION` (a Windows path left in `.env` would otherwise
break the bot on Linux), verifies the database, and writes
`scripts/run_bot.sh`.

**24/7:** put `bash scripts/run_bot.sh` into your panel's "run" / "startup"
field so the host restarts it automatically. A shared host is fine for a
**small bot**; yt-dlp + ffmpeg need RAM, so pick a plan with **≥ 1 GB** (2 GB
comfortable).

## Deploy on Northflank (containers, free sandbox)

Northflank is a **container platform, not a VPS** — there is no `apt` or
`systemd`, so the bot is built from the included **`Dockerfile`** (Python 3.12
+ ffmpeg) and run as a background **worker** (no port).

1. Create the project on **Northflank Cloud**; pick region **Europe - West -
   Netherlands** (closest to Uzbekistan — London also works).
2. Connect **GitHub/GitLab** and push this repo (or build the image locally
   and push it to a registry). Version control is optional but recommended.
3. **Deploy database → PostgreSQL** (1 database is free). Northflank hands you
   a `postgresql://...` URL — rewrite it for the bot as
   `postgresql+asyncpg://USER:PASS@HOST:PORT/DB`.
4. **Deploy repository** → builder = **Dockerfile**, service type = **worker**
   (do not expose a port). Set these environment variables:

   | Variable | Value |
   |---|---|
   | `BOT_TOKEN` | from @BotFather |
   | `ADMIN_ID` | your numeric id |
   | `DATABASE_URL` | `postgresql+asyncpg://...` (step 3) |
   | `MAX_FILE_SIZE_MB` | `49` (no local Bot API server) |
   | `BOT_API_URL` | leave **empty** |
   | `FFMPEG_LOCATION` | leave **empty** (ffmpeg is inside the image) |

5. Deploy. The container filesystem is **ephemeral**, so all state lives in
   **PostgreSQL** — never rely on the SQLite file (`data/bot.db`) here.
   For yt-dlp cookies, mount `cookies.txt` as a secret file.

> The free **Developer Sandbox** gives always-on compute (2 services, 1
> database, 2 cron jobs). Its RAM is limited: fine for a small bot; use a paid
> plan, Oracle Always Free, or a VPS for heavy traffic.

## VPS deployment (systemd)

```bash
sudo apt update && sudo apt install -y python3-venv ffmpeg git
# copy the project to /opt/yukla-bot, create .env
cd /opt/yukla-bot && python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`/etc/systemd/system/yukla-bot.service`:

```ini
[Unit]
Description=Yukla Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=botuser
WorkingDirectory=/opt/yukla-bot
EnvironmentFile=/opt/yukla-bot/.env
ExecStart=/opt/yukla-bot/.venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo useradd -r -s /usr/sbin/nologin botuser
sudo chown -R botuser:botuser /opt/yukla-bot
sudo systemctl daemon-reload
sudo systemctl enable --now yukla-bot
journalctl -u yukla-bot -f
```

## User flow

1. `/start` → the bot asks to choose a language with inline buttons.
2. After choosing, the welcome message appears in the selected language.
3. A link is sent → platform detected → `📥 Downloading...` → file sent →
   the record is stored in history.
4. A voice message / audio / video / video note (or a title, artist or
   lyrics) → cover, title, artist, Spotify/YouTube links and lyrics.
5. `/settings` → change language, view history, help.
6. `/admin` (owner only) → statistics, users, broadcast, ban / unban.

## Admin panel

| Command / button | Action |
|---|---|
| `/admin` | Open the panel |
| `/stats` | Statistics shortcut |
| `📊 Statistics` | Users, new users (24 h), downloads, recognitions, bans |
| `👥 Users` | Last 30 registered users |
| `📢 Broadcast` | Message to every user (small delay avoids FloodWait) |
| `🚫 Ban` / `✅ Unban` | Asks for the numeric user id |
| `/cancel` | Cancel the current admin action |

Banned users cannot use the bot: their updates are answered with a
"restricted" notice and then ignored.

## Adding / editing translations

- All visible text lives in `locales/uz.json`, `locales/ru.json`,
  `locales/en.json`.
- In handlers call `_("key_name", placeholder=value)` — the `_` function is
  injected by `middlewares/i18n.py`.
- Never hardcode text in handlers; add every new key to all three files.
- The user's language is stored in `users.language` (default `uz`), cached in
  memory and invalidated instantly on change.

## Error handling & limits

| Situation | Behaviour |
|---|---|
| Not a link / unsupported URL | `❌ Invalid link...` |
| Download failure | `❌ Download failed. Check the link.` |
| File bigger than `MAX_FILE_SIZE_MB` | Split into parts, sent as documents |
| Shazam finds nothing | `❌ Could not recognize the song.` |
| ffmpeg missing | Clear error in `logs/bot.log` |
| Unexpected exception | Logged, user gets a generic error message |

## Troubleshooting

- **`BOT_TOKEN is not set`** → copy `.env.example` to `.env` and fill values.
- **`ffmpeg is not installed`** → install ffmpeg.
- **Instagram "login required"** → provide a fresh `cookies.txt`.
- **TikTok/YouTube extractor errors** → `pip install -U yt-dlp`.
- **`shazamio-core` problems on Python 3.13** → `pip install audioop-lts`
  (already in `requirements.txt`).
- **PostgreSQL** → `pip install asyncpg` and set `DATABASE_URL`.
- **Bot silent in groups** → `/setprivacy` → *Disable* in @BotFather, restart.

## Development notes

- All blocking work (yt-dlp, ffmpeg, file IO) runs in worker threads via
  `asyncio.to_thread` — the bot stays responsive for many users.
- Concurrency is limited by an `asyncio.Semaphore` task queue
  (`MAX_CONCURRENT_DOWNLOADS`).
- Middlewares run in this order: throttling → user registration / ban check →
  i18n (injects `_` and `lang` into every handler).
