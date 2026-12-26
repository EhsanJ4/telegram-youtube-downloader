![Telegram YouTube Downloader • self-hosted video, audio, subtitles and thumbnails](docs/images/summit.png)

[![Tests](https://github.com/EhsanJ4/telegram-youtube-downloader/actions/workflows/tests.yml/badge.svg)](https://github.com/EhsanJ4/telegram-youtube-downloader/actions/workflows/tests.yml)
[![Version 1.0](https://img.shields.io/badge/version-v1.0-167566)](VERSION)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20recommended-27648d)](requirements.txt)
[![MIT license](https://img.shields.io/badge/license-MIT-596575)](LICENSE)

# Telegram YouTube Downloader

Paste a YouTube link into Telegram. Choose a video with sound, a tagged MP3, a thumbnail or subtitles. The bot shows the estimated size **before** you download and sends the result to the same chat.

**[Install on Linux](#quick-start)** · [Features](#what-you-can-save) · [Large files](docs/SETUP.md#large-files) · [Admin panel](#admin-panel) · [Troubleshooting](docs/SETUP.md#troubleshooting)

![Illustrated example: select a format, follow the upload and play the result in Telegram](docs/images/walkthrough.png)

## Quick start

For a **fresh Ubuntu 24.04 or Debian 12 server**, use a non-root account with `sudo`. Start with Telegram's cloud API: **50 MB per upload**, no Docker, API hash or cookies needed for the first public video. For uploads up to **2000 MB**, [start with the local API](docs/SETUP.md#large-files) instead.

### 1. Create your bot

Open [@BotFather](https://t.me/BotFather), send `/newbot`, then choose a name and a username ending in `bot`. Keep the token private. You'll also need **your personal numeric Telegram ID**, not the bot ID or your `@username`. [Find your ID using your own bot](docs/SETUP.md#find-your-telegram-id) after step 2.

### 2. Install the dependencies

```bash
sudo apt update
sudo apt install -y git curl ca-certificates unzip nano python3 python3-venv python3-pip ffmpeg fontconfig
git clone https://github.com/EhsanJ4/telegram-youtube-downloader.git
cd telegram-youtube-downloader
./setup.sh --no-input
```

This creates `venv/` and `.env`, installs the Python packages and checks Deno. On a fresh install, the warning about an unset token is expected. **The bot is not running yet.**

### 3. Set your credentials

Run `nano .env`. Replace the values of these existing lines with your own. The first two values below are examples, not working credentials.

```dotenv
BOT_TOKEN=PASTE_YOUR_BOTFATHER_TOKEN_HERE
ADMIN_IDS=123456789
LOCAL_MODE=false
MAX_CONCURRENT_DOWNLOADS=1
```

Save with `Ctrl+O`, `Enter`, then `Ctrl+X`. For multiple admins, separate IDs with commas.

### 4. Start and verify

```bash
chmod 600 .env
venv/bin/python -m pip check
venv/bin/python bot.py
```

Keep the terminal open. After `Application started`, open **your own bot** in Telegram:

1. Send `/start`, then `/panel`. You should see **Admin Panel**. Set **Settings → Bot username** to your bot's handle.
2. Send a short public video you can save. Choose the smallest MP4. Check that the file plays with sound, then send `/history`.

> **Private use:** `ADMIN_IDS` grants admin rights. It does **not** make downloads private. In **Settings → Toggle bot on/off**, switch the bot **Off** to pause downloads for non-admins. Admins can still download.

### 5. Keep it running after SSH disconnects

Stop the foreground bot with `Ctrl+C` first. From the same directory, run:

```bash
./setup.sh --service
sudo systemctl is-active youtube-bot
sudo journalctl -u youtube-bot -n 30 --no-pager
```

Expect `active` and a successful startup in the logs. Send `/start` again. Never run two copies with the same token.

**[Full setup guide →](docs/SETUP.md)** Wizard answers, manual install, Docker, cookies, backups, updates and common errors.

## What you can save

| Choose | Result |
| :--- | :--- |
| **Videos & Shorts** | MP4 or WebM, estimated size and a ⭐ recommendation per resolution. FFmpeg merges separate audio and video tracks. |
| **Audio (MP3)** | A 192 kbps target, title and artist tags, plus cover art when available. |
| **Thumbnail** | A photo preview and a separate image file. No video download required. |
| **Clean subtitle (SRT)** | Manual or auto-generated tracks when available, with repeated text and overlapping cues cleaned up. Supports Persian and Arabic. |
| **Hardsub** | Pick the language and resolution. FFmpeg burns captions into the video using the bundled Vazirmatn font. |
| **Playlists** | Save one linked video or queue the list. Choose 360p, 480p, 720p, 1080p or MP3 once for the queue. |

**Live progress** follows download, processing and upload in one message. It shows bytes when the total is unknown, hides stale speed and ETA during stalls, and waits for Telegram to confirm delivery. Repeat requests can reuse Telegram's cached file.

Use `/help` for instructions, `/account` for your ID and remaining quota, and `/history` for your last 10 entries.

## Admin panel

Open `/panel` or `/admin` to set file, playlist and daily limits, manage users and bans, require channel membership, or configure an archive channel. Check CPU, RAM, disk space, uptime and usage statistics. Manage cookie health, hardsubs, button colors and custom emoji backups without editing the code.

[Configuration](.env.example) · [Security](SECURITY.md) · [Tests](tests/README.md) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

Only save content you have permission to download. Follow YouTube's and Telegram's terms.
