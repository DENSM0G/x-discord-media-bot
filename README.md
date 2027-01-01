[English](README.md) | [Русский](README.ru.md)

# x-discord-media-bot

Self-hosted Discord bot, lightweight web archive gallery, and isolated Admin Web Panel for automatically archiving and relaying media from **X (formerly Twitter)** posts.

## About the Project

I created this project as a self-hosted replacement for public bots like *SaucyBot*, which truncate carousel posts at 4 attachments even though X supports up to 20 images and videos per post. My goal was an autonomous tool for a home server (Proxmox LXC) with zero reliance on third-party public APIs, webhook-based sender relay, a fast local web archive for viewing and downloading, and a secure browser-based control panel.

**How it was built:** all architecture, user flows, resource safeguards, and technical specifications were designed by me, while the code was written in collaboration with AI (**Google Gemini**).

---

## Key Features

* **100% Local & Optimized Media Extraction:**
  * Performs a **single** `gallery-dl -j` API request per post (with `ratelimit=abort`) to collect metadata, stats, Quote Tweet context, and direct CDN links, then streams media directly to disk via `aiohttp` with minimal RAM overhead (automatic fallback to `yt-dlp` for HLS/streaming URLs or CDN failures).
  * **Multi-account cookie pool (`config/cookies/*.txt`):** distributes load via Round-Robin rotation across all readable Netscape cookie files, supports hot-reload without restarting the service, places rate-limited accounts (HTTP 429) on per-account cooldown, marks expired/locked sessions (HTTP 401) as `EXPIRED`, and cross-checks HTTP 403 across active accounts so private/protected posts never invalidate the pool.
  * Supports up to 20 attachments in original order and quality, including age-restricted posts.
  * **Smart Quote Tweet handling:** downloads only the main tweet's media if present; if the main post has no media of its own, automatically pulls media from the quoted post with clear attribution (`↪ Quoted media from @author`) without making a second API call.
* **Clean Discord Relay via Webhooks:**
  * Publishes messages using the sender's **local server nickname and avatar** via channel webhooks (supports both regular text channels and Threads; gracefully falls back to regular bot messages if `Manage Webhooks` is missing).
  * **Smart comment filtering:** ignores messages whose text exceeds `MAX_COMMENT_LENGTH` (default: 50 characters). All URLs are excluded from the length count, while **non-X external links** (e.g., store or YouTube links) are preserved in the relayed message.
  * Displays multi-link counters (`1/3`), X author & post text (safely truncated under Discord's 2000-character limit with reserved space for future cleanup edits), post stats (likes, reposts, replies, views) with dynamic Discord `<t:...:f>` timestamps, and direct links to both the local archive and the original X post.
  * Suppresses duplicate embeds inside the bot's own message via `<...>` angle brackets while keeping OpenGraph tags on the web page so bare gallery URLs still generate rich previews if shared elsewhere.
  * Automatically adds **`❌`** (author or moderator deletion) and **`🩶`** (quick like) reactions.
* **Autoplaying GIFs & Modern Compression:**
  * Automatically converts X's muted MP4-GIFs into real looping **`.gif`** files (via `ffmpeg` palette generation) for Discord attachments so they autoplay inline, while keeping the smooth original `.mp4` on disk for the web gallery. Falls back to MP4/video compression if a GIF cannot fit under the server limit.
  * Compresses oversized videos in a disk-backed temporary directory (`TEMP_DIR`) using modern codecs (**AV1 `libsvtav1`**, **VP9 `libvpx-vp9`**, or **HEVC `libx265`**) with configurable speed/quality presets (`VIDEO_PRESET`).
  * Runs Pillow preview/image compression inside an isolated short-lived subprocess (`app.image_worker`) so decoded rasters and heap arenas are returned to the OS immediately, preventing RAM bloat on low-memory LXC containers.
  * Performs a final byte-size verification before upload, automatically splits batches on HTTP 413, and skips attaching ultra-long videos that would become unwatchable under Discord's file size limit (pointing users to the uncompressed original in the gallery instead).
* **4-Mode Public Web Gallery (`FastAPI` + Vanilla JS):**
  * Displays the **full, untruncated** X post text with clickable links, post stats, and a one-click **`Download all (.zip)`** streaming archive (constant RAM, no extra archive stored on disk).
  * **Four display modes:** `Carousel`, `Comic`, `Smart Tiles` (balanced Masonry), and `Grid` (square grid with videos opening in fullscreen Lightbox).
  * Loads lightweight **WebP previews** immediately while preloading originals in the background.
  * **Strict media whitelist:** only files explicitly declared in `meta["files"]` (originals and previews) can be served via `/media/`; internal metadata (`meta.json`, Discord IDs, folder names) is never exposed to public users.
  * **Live storage footer:** dynamically displays free disk space, cleanup reserve, and the post's exact position in the FIFO deletion queue (auto-refreshes via `/status`).
* **Isolated Admin Web Panel (`v1.2.0`):**
  * Runs as a **second independent `FastAPI` + `uvicorn` server** on `ADMIN_PORT` (default `8081`) with zero administrative endpoints exposed on the public gallery port (`8080`).
  * **Defense-in-Depth Security:** built to sit behind Nginx Proxy Manager + Authelia (TOTP 2FA); validates TCP peer IP against `ADMIN_TRUSTED_PROXIES`, verifies `ADMIN_AUTH_HEADER` (`Remote-User`) and optional `ADMIN_ALLOWED_USERS`, enforces CSRF checks (`X-Requested-With` + `Origin`/`Referer`), applies strict CSP/security headers, and treats secrets (`DISCORD_TOKEN`, cookie contents) as strictly write-only.
  * **Multilingual SPA (`RU` / `EN`, zero external CDNs):**
    * **Dashboard & 4 Bot Modes (`BotController`):** switch between `Running`, `Pause Queue` (Idle — reacts `⏳` and stores links in `queue.json` without processing), `Ignore` (DND — replies with author mention about pause and auto-deletes after 10s), and `Stop` (disconnects Discord client while gallery & admin panel remain online). Mode persists across restarts in `data/admin_state.json`.
    * **Cookies Pool & Interactive Tester:** upload `.txt` (Drag & Drop) or paste Netscape cookies, delete files, manually reset `COOLDOWN`/`EXPIRED` statuses, inspect safe Netscape metadata (`auth_token`/`ct0` presence & expiration), track session stats, and test individual cookie files via isolated `gallery-dl -j` probes (zero media downloaded to disk).
    * **Queue & Post Archive:** monitor live active jobs with stages (`extracting` / `probing` / `encoding` / `uploading`), remove or clear pending jobs in `queue.json`, and browse/search/sort archived posts with WebP thumbnails, FIFO badges, and two deletion modes (`Disk only` with Discord marker or `Full retract` deleting webhook messages).
    * **Monitoring & Telemetry (`SQLite WAL` + `/proc`):** collects container CPU, bot process CPU, RAM/`VmRSS`, disk/archive usage, and queue/ffmpeg activity every 30s (automatic 24h → 10-min rollup, 30-day retention) with interactive HiDPI Canvas charts (`1h / 6h / 24h / 7d`), extractor ratio (`gallery-dl` vs `yt-dlp`), and cookie load breakdown.
    * **Users (Clients):** cumulative Discord sender statistics (persists across FIFO cleanup) joined with live on-disk storage, filterable by server (`guild_id`), with database groundwork for future queue priorities.
    * **Settings & Discord Token:** write-only `DISCORD_TOKEN` update with pre-flight Discord API (`/users/@me`) verification and live bot reconnect; full grouped `.env` editor with validation, comment-preserving writes, hot-reload (including dynamic `ResizableSemaphore` concurrency limits), restart-required tracking, and one-click graceful service restart via `systemd`.
    * **Live Logs (SSE) & Audit Log:** real-time Server-Sent Events log streaming from an in-memory circular buffer (2000 entries) with level/module/text filters, auto-scroll pause, and `.log` export, alongside a persistent administrator audit trail.
* **Queues, Stability & Resource Safeguards:**
  * Strict per-channel/thread sequential locking (`asyncio.Lock`) prevents message scrambling during rapid submissions, while different channels process in parallel up to `MAX_CONCURRENT_JOBS`.
  * Persistent disk queue (`data/queue.json`) resumes unfinished requests after service restarts and waits gracefully if all cookies enter cooldown simultaneously.
  * Monitors free RAM via `/proc/meminfo` + cgroup v2 (`MIN_FREE_RAM_MB`), limits heavy encodes (`MAX_CONCURRENT_ENCODES`), runs `ffmpeg` at low CPU priority (`nice -n 10`), and reclaims heap arenas (`malloc_trim`) to prevent OOM Killer crashes.
  * Automatically purges oldest posts (FIFO) when free disk space drops below `MIN_FREE_SPACE_GB` and edits the corresponding Discord webhook message with `` `deleted from bot server:` <t:...:f> ``.
* **Optional Outbound Proxy:** routes outbound Discord, X API, and CDN media traffic through a SOCKS5/HTTP proxy (with remote DNS resolution `rdns=True` / `socks5h://`) without affecting incoming web gallery or admin panel traffic.

---

## Tech Stack

* **Backend & Bot:** Python 3.11+, `discord.py`, `FastAPI`, `uvicorn`, `Jinja2`, `aiohttp`, `aiohttp-socks`, built-in `sqlite3` (WAL)
* **Extraction & Media Processing:** `gallery-dl`, `yt-dlp`, `ffmpeg` / `ffprobe`, `Pillow`
* **Frontend:** Native HTML5 / CSS3 / Vanilla JS + HiDPI Canvas charts (zero external CDNs or frameworks)

---

## Quick Deployment (Debian / Ubuntu / Proxmox LXC)

### 1. Discord Bot Setup
1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) and copy the token from the **Bot** tab.
2. Under **Privileged Gateway Intents**, enable **Message Content Intent**.
3. Invite the bot to your server with the following permissions:
   `View Channels`, `Send Messages`, `Send Messages in Threads`, `Manage Messages`, `Manage Webhooks`, `Embed Links`, `Attach Files`, `Read Message History`, `Add Reactions`.

### 2. Install in LXC Container
Clone the repository and run the installer (installs Python venv, `ffmpeg`, configures `en_US.UTF-8` locale, disables Git fileMode tracking, prepares `data/`, `tmp/`, `config/cookies/`, and registers the `systemd` service):

```bash
apt update && apt install -y git
git clone https://github.com/DENSM0G/x-discord-media-bot.git /opt/x-discord-media-bot
cd /opt/x-discord-media-bot
bash scripts/install.sh
```

### 3. Configuration
Edit `/opt/x-discord-media-bot/.env`:

```bash
nano /opt/x-discord-media-bot/.env
```

Key parameters (see `.env.example` for the full list):

```env
DISCORD_TOKEN=your_discord_bot_token_here
PUBLIC_BASE_URL=https://sub.domain.duckdns.org
WEB_HOST=0.0.0.0
WEB_PORT=8080
PROXY_URL=socks5://127.0.0.1:1080

DATA_DIR=./data
TEMP_DIR=./tmp
COOKIES_DIR=./config/cookies
COOKIE_COOLDOWN_SEC=900
ALLOW_ANONYMOUS_FALLBACK=0
COOKIE_TEST_URL=

MIN_FREE_SPACE_GB=5.0
MIN_FREE_RAM_MB=256
MAX_CONCURRENT_JOBS=2
MAX_CONCURRENT_ENCODES=1
MAX_COMMENT_LENGTH=50

DEFAULT_VIEW_MODE=carousel
VIDEO_CODEC=libsvtav1
VIDEO_PRESET=4
PREVIEW_QUALITY=90

BOT_IGNORE_NOTICE_TEXT="⚠️ Бот временно приостановлен. Ваше сообщение проигнорировано."

# Isolated Admin Web Panel (behind Nginx Proxy Manager + Authelia TOTP)
ADMIN_ENABLED=1
ADMIN_HOST=0.0.0.0
ADMIN_PORT=8081
ADMIN_TRUSTED_PROXIES=192.168.50.2,127.0.0.1
ADMIN_AUTH_HEADER=Remote-User
ADMIN_ALLOWED_USERS=
```

#### Cookies Pool (`config/cookies/`)
Export cookies from one or more logged-in X accounts in **Netscape** format and place them as `*.txt` files inside `/opt/x-discord-media-bot/config/cookies/` (or upload/paste them directly via the Admin Web Panel).

* The bot rotates across all readable, non-empty `*.txt` files via Round-Robin with automatic hot-reload.
* By default (`ALLOW_ANONYMOUS_FALLBACK=0`), unauthenticated fallback is disabled.
* If running under an isolated system user (e.g., `xbot`), `scripts/update.sh` automatically sets the required permissions:
  ```bash
  sudo chown -R xbot:xbot /opt/x-discord-media-bot/config/cookies /opt/x-discord-media-bot/data /opt/x-discord-media-bot/tmp
  sudo chmod 750 /opt/x-discord-media-bot/config/cookies /opt/x-discord-media-bot/data /opt/x-discord-media-bot/tmp
  sudo chmod 640 /opt/x-discord-media-bot/config/cookies/*.txt
  sudo chown xbot:xbot /opt/x-discord-media-bot/.env && sudo chmod 600 /opt/x-discord-media-bot/.env
  ```

#### Admin Panel Reverse Proxy (Nginx Proxy Manager + Authelia)
Create a **separate** Proxy Host for your admin subdomain pointing to `http://<LXC_IP>:8081` with SSL enabled and Authelia `auth_request`. Pass the authenticated user and host headers, and disable proxy buffering so live SSE logs stream without delay:

```nginx
proxy_set_header Remote-User $user;
proxy_set_header X-Forwarded-Host $http_host;
proxy_buffering off;
proxy_read_timeout 3600s;
```

Make sure the reverse proxy's LAN IP is listed in `ADMIN_TRUSTED_PROXIES` inside `.env`. Direct connections to port `8081` from untrusted IPs or without `Remote-User` are rejected with `403 Forbidden`.

### 4. Start & Update
Start the service and follow logs:

```bash
systemctl start x-discord-bot
journalctl -u x-discord-bot -f
```

Update the bot, sync permissions for `xbot`, and upgrade extractors (`gallery-dl` / `yt-dlp`):

```bash
cd /opt/x-discord-media-bot
bash scripts/update.sh
```

---

## Project Structure

```text
x-discord-media-bot/
├── app/
│   ├── main.py              # Entry point: temp cleanup, disk audit, Telemetry, public & admin uvicorn, BotController
│   ├── config.py            # Typed configuration loader & validation from .env
│   ├── config_manager.py    # Thread-safe .env manager (atomic updates, hot-reload) & ResizableSemaphore
│   ├── controller.py        # Independent Discord client lifecycle (4 modes, admin_state.json, live reload)
│   ├── cookies.py           # Multi-account cookie pool: Round-Robin, hot-reload, Netscape inspection, CRUD
│   ├── bot.py               # Discord client: webhook relay, per-channel locks, reactions, FIFO edits, retract
│   ├── extractor.py         # Message filter, gallery-dl -j + aiohttp CDN streaming, yt-dlp fallback, cookie probe
│   ├── media_processor.py   # RAM guard, ffprobe, WebP previews, GIF conversion, AV1/VP9/HEVC encoding
│   ├── image_worker.py      # Isolated Pillow subprocess for WebP previews & image compression
│   ├── storage.py           # Post directories, strict media whitelist, queue.json, index.json, audit & FIFO
│   ├── telemetry.py         # SQLite WAL store (metrics, post history, users, audit), /proc sampler & SSE log buffer
│   ├── web.py               # Public FastAPI gallery: sanitized OpenGraph/templates, /status, streaming ZIP
│   ├── admin_web.py         # Isolated Admin FastAPI: TrustedProxy/Authelia/CSRF middleware, status & mode API
│   ├── admin_stage2.py      # Admin API: Cookies CRUD/tester & write-only Discord token pre-flight update
│   ├── admin_stage3.py      # Admin API: Settings hot-reload, live queue management & post archive/thumbnails
│   └── admin_stage4.py      # Admin API: Monitoring metrics, users statistics, live SSE logs & audit log
├── web/
│   ├── templates/           # Public gallery Jinja2 templates (gallery.html, gone.html)
│   ├── static/              # Public gallery CSS & Vanilla JS (4 view modes, Lightbox, live storage footer)
│   └── admin/               # Admin Web Panel SPA (index.html, admin.css, admin.js, charts.js, views/, i18n/)
├── scripts/
│   ├── install.sh           # System dependencies, UTF-8 locale, glibc tuning & systemd setup
│   └── update.sh            # Git pull, legacy cookies migration, xbot permissions & extractor updates
├── config/
│   └── cookies/             # Directory for Netscape *.txt cookie files (pool)
├── .env.example             # Configuration template
├── README.md                # English documentation
└── README.ru.md             # Russian documentation
```

## System Requirements

Tested in a minimal Debian/Ubuntu LXC container:

* **Minimum:** 1 vCPU, 1 GB RAM, 3 GB disk space (~2.2 GB for OS/environment + ~800 MB for cached media when setting `MIN_FREE_SPACE_GB=0.5`; the bot + public gallery + admin panel + telemetry collector run at ~80 MB RSS when idle).
* **Recommended:** 2+ vCPU, 2 GB RAM, 20+ GB disk space (for faster AV1/HEVC video encoding and larger local media retention).
* **OS:** Debian 12+, Ubuntu 22.04+, or another compatible Linux distribution with Python 3.11+ and `ffmpeg`.

> **Tip for 1 vCPU / 1 GB RAM / 3 GB disk setups:** Set `MIN_FREE_SPACE_GB=0.5`, `MAX_CONCURRENT_JOBS=1`, `MAX_CONCURRENT_ENCODES=1`, and `MIN_FREE_RAM_MB=256` in `.env`, and consider `VIDEO_PRESET=6` (or `VIDEO_CODEC=libx265` with `VIDEO_PRESET=medium`) for faster encoding on a single core.
