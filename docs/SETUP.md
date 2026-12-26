# Install and run the bot

[Quick start](../README.md#quick-start) · [Telegram ID](#find-your-telegram-id) · [Large files](#large-files) · [Operations](#operations) · [Troubleshooting](#troubleshooting)

Use a normal Linux user with `sudo`, a private terminal and a project path without spaces. Run commands from the directory containing `bot.py`. Do not run `sudo ./setup.sh`: the service installer uses your login as its service account and refuses root.

## Choose an installation path

| Goal | Run after cloning | What happens |
| --- | --- | --- |
| First run, cloud uploads up to 50 MB | `./setup.sh --no-input` | Creates `venv/` and `.env`. No Docker or bot service. Fill in `.env` yourself. |
| Interactive install | `./setup.sh` | Asks about three optional features. **Enter means yes** for each. |
| Uploads up to 2000 MB | `./setup.sh --bot-api` | Starts a local Bot API container. Follow [Large files](#large-files) first. |
| Start on reboot | `./setup.sh --service` | Installs and starts `youtube-bot.service`. Configure `.env` and stop the foreground process first. |
| Optional PO token provider | `./setup.sh --pot` | Starts a separate Docker service on loopback. Not required for the basic install. |

**If you use the wizard**, answer `n`, `n`, `n` for a first cloud test. In order, the questions are: local Telegram Bot API, PO token provider, systemd. The wizard asks for `BOT_TOKEN` and `ADMIN_IDS` only when creating `.env`. Input is visible on screen. For an existing file, run `nano .env` instead. `--no-input` skips the bot prompts, not a Linux sudo password prompt.

## Find your Telegram ID

If you already know your personal numeric ID, skip this section. For an existing deployment, send `/account` and read **User id**. Do not copy the numeric prefix of the bot token.

For a **new, unused cloud bot**, complete [step 2](../README.md#2-install-the-dependencies), run `nano .env`, fill in `BOT_TOKEN` and save. Then send `/start` to your new bot in a private chat. A reply is not expected yet. Before starting `bot.py`, run:

```bash
venv/bin/python - <<'PY'
import asyncio, logging
from telegram import Bot
from telegram.error import TelegramError
from config import BOT_TOKEN

async def lookup():
    async with Bot(BOT_TOKEN) as bot:
        if (await bot.get_webhook_info()).url:
            raise SystemExit('Webhook active. Use a fresh bot instead.')
        updates = await bot.get_updates(timeout=0)
        ids = {u.message.from_user.id for u in updates if u.message
               and u.message.chat.type == 'private' and u.message.from_user
               and u.message.text == '/start'}
        if len(ids) != 1:
            raise SystemExit('Expected one private sender. Check the bot and /start message.')
        print('Sender ID:', ids.pop())

logging.disable(logging.CRITICAL)
try:
    asyncio.run(lookup())
except (TelegramError, ValueError):
    raise SystemExit('Check the token, network and whether another bot process is running.')
PY
```

Only use that result if you were the sole sender. Set `ADMIN_IDS` to that number, then [continue at step 3](../README.md#3-set-your-credentials). Never share a token, cookie file or unredacted logs in a GitHub issue.

## Manual installation

Skip this section if you used `setup.sh`. Install the OS packages from the quick start, then install [Deno](https://docs.deno.com/runtime/getting_started/installation/) 2.3+ or Node.js 22+. Use Python 3.11 or newer for this walkthrough. From the repository root:

```bash
umask 077
python3 -m venv venv
venv/bin/python -m pip install --upgrade pip
venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env
chmod 600 .env
nano .env
```

Fill in `BOT_TOKEN` and `ADMIN_IDS`. For Node, set `YTDLP_JS_RUNTIME=node`. Set `YTDLP_JS_RUNTIME_PATH` to the absolute path from `command -v deno` or `command -v node`, especially if you run under systemd. Check `ffmpeg -version` and `ffprobe -version`, then [start and verify](../README.md#4-start-and-verify).

## Large files

**Choose this path before the first launch** if you expect uploads over 50 MB. The local API needs Docker, an application API ID and hash from [my.telegram.org → API development tools](https://my.telegram.org), and the usual BotFather token. The API ID and hash are not your admin ID and bot token.

1. Complete [steps 1–3](../README.md#quick-start). If you need the sender lookup, do that first. Do not start a second poller.
2. If this token has used Telegram's cloud API, stop the old poller and follow [Telegram's migration instructions](https://core.telegram.org/bots/api#logout) before connecting locally. The installer does **not** call `logOut`. This also applies if you used the cloud lookup above. After a successful logout, Telegram imposes a 10-minute wait before returning to the cloud API.
3. Run the following in a private terminal. Provide the API ID and hash when prompted. Docker administrators can inspect container credentials.

```bash
./setup.sh --bot-api
sudo docker ps --filter name=telegram-bot-api
sudo docker port telegram-bot-api 8081/tcp
```

A **new** container should publish `127.0.0.1:8081`. The installer reuses a container named `telegram-bot-api` if present. Check its bindings, local mode and data mount yourself before reusing it. Do not expose port `8081` to the internet.

4. Confirm these lines in `.env` for the installer's default local container:

```dotenv
LOCAL_MODE=true
BASE_URL=http://localhost:8081/bot
BASE_FILE_URL=http://localhost:8081/file/bot
BOT_API_DATA_DIR=/opt/telegram-bot-api-data
MAX_FILESIZE_MB=2000
```

5. [Start and verify](../README.md#4-start-and-verify). Check **Settings → Max file size** in `/panel` too. Raising `MAX_FILESIZE_MB` alone cannot raise the cloud limit. Leave free space for the source tracks, merged file and any hardsub output.

## Optional settings

| Setting | When to change it |
| --- | --- |
| `MAX_CONCURRENT_DOWNLOADS=1` | Limit simultaneous jobs on a small VPS. `CONCURRENT_FRAGMENTS` controls parallel fragments within a download. |
| `DAILY_LIMIT_GB=0` | No daily quota. Set a positive limit before opening downloads to others. |
| `PLAYLIST_LIMIT=20` | Set the initial maximum number of playlist entries. |
| `COOKIES_FILE=cookies.txt` | Use a private, YouTube-only Netscape cookie file for media your account may access. Run `chmod 600 cookies.txt` and restrict bot access first. |
| `POT_PROVIDER_REQUIRED=false` | Allow startup without the optional provider. Leave its URL at the default, not an empty string. |

File size, daily quota and playlist length are **initial database defaults**. Once `bot.db` exists, change those values in `/panel → Settings`. Restart after changing environment settings. Relative file paths resolve from the project directory.

**Cookies:** `/panel → Cookies → Test all accounts` checks the pool. Use **Diagnose a link** for one video. Never use a full browser export. A signed-in session does not replace YouTube's age or identity checks.

**PO token provider:** If installed, `curl -fsS http://127.0.0.1:4416/ping` should return a version. Keep `4416` private. A missing optional provider is not by itself a failed install.

## Operations

For the service installed by `setup.sh`, run these from your checkout:

```bash
sudo systemctl status youtube-bot --no-pager
sudo journalctl -u youtube-bot -n 50 --no-pager
sudo systemctl restart youtube-bot
```

**Update safely:** let active jobs finish. The example uses the default database path. If you changed `DB_PATH`, adjust it before running. Keep backups private and outside the checkout. The SQLite backup API includes committed changes still in the WAL.

```bash
set -e
umask 077
sudo systemctl stop youtube-bot
backup="$HOME/youtube-bot-backups/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$backup"
cp .env "$backup/"
venv/bin/python - "$backup/bot.db" <<'PY'
import sqlite3, sys
with sqlite3.connect('file:bot.db?mode=ro', uri=True) as src, sqlite3.connect(sys.argv[1]) as dst:
    src.backup(dst)
    assert dst.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
PY
git pull --ff-only
./setup.sh --no-input
venv/bin/python -m pip check
sudo systemctl start youtube-bot
sudo systemctl is-active youtube-bot
```

If a step fails, the service stays stopped. Fix the failure before starting it. Keep any cookie files separately protected. Do not restore an old database alongside a different `-wal` or `-shm` file.

## Troubleshooting

| Symptom | Check first |
| --- | --- |
| No reply to `/start` | Confirm the BotFather username and token, then look for `Application started` in the logs. The installer alone may not start a process. |
| `409 Conflict` | Stop duplicate polling processes. Check any previous deployment or webhook before switching to polling. |
| `/panel` denied | Compare `/account` with `ADMIN_IDS`. Edit `.env` and restart. |
| Still limited to 50 MB | Check `LOCAL_MODE`, the local API container, the panel limit and whether the service restarted. |
| Missing format, login error or no subtitles | Run the probe below with an accessible URL. Check source captions, runtime and account access. |
| Progress stops at the last byte | Check the chat and logs before retrying. Telegram may still be confirming the upload. Check `df -h .` for disk space. |
| Hardsub fails | Run `ffmpeg -hide_banner -h filter=subtitles`. Check that your build has the subtitles filter and that `fonts/` exists. |

```bash
venv/bin/python doctor.py 'https://www.youtube.com/watch?v=jNQXAC9IVRw'
```

`Overall status: OK` means at least one extraction profile returned formats. It does **not** prove that Telegram can accept an upload. Check delivery in chat too.

[Back to README](../README.md) · [All environment variables](../.env.example) · [Offline tests](../tests/README.md) · [Security](../SECURITY.md)
