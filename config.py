"""Load configuration from the .env file."""
import logging
import os
import sys

from dotenv import load_dotenv

# The folder this project lives in. All relative paths in .env are resolved
# against it, NOT against the process working directory — so the bot behaves
# the same whether it's started manually or by systemd (whose default
# WorkingDirectory is often not the project folder).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

load_dotenv(os.path.join(BASE_DIR, ".env"))


def _int_list(raw: str) -> list[int]:
    return [int(x) for x in raw.replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()]


def _abs(path: str) -> str:
    """Resolve a (possibly relative) path against the project folder."""
    path = (path or "").strip()
    if not path:
        return ""
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


# -- Telegram --------------------------------------------
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS: list[int] = _int_list(os.getenv("ADMIN_IDS", ""))

# -- Local Bot API Server --------------------------------
LOCAL_MODE: bool = os.getenv("LOCAL_MODE", "false").lower() in ("1", "true", "yes")
BASE_URL: str = os.getenv("BASE_URL", "https://api.telegram.org/bot").rstrip("/")
BASE_FILE_URL: str = os.getenv("BASE_FILE_URL", "https://api.telegram.org/file/bot").rstrip("/")

# -- Paths -----------------------------------------------
DOWNLOAD_DIR: str = _abs(os.getenv("DOWNLOAD_DIR", "downloads"))
DB_PATH: str = _abs(os.getenv("DB_PATH", "bot.db"))

# -- Network hardening -----------------------------------
# Force IPv4 for all YouTube traffic. Datacenter IPv6 ranges are aggressively
# flagged by YouTube ("confirm you're not a bot", 403s), so this is ON by
# default. Set to false only if the server is IPv6-only.
FORCE_IPV4: bool = os.getenv("FORCE_IPV4", "true").lower() in ("1", "true", "yes")

# Keep the exported master cookie jar immutable by default.
COOKIE_WRITEBACK: bool = os.getenv("COOKIE_WRITEBACK", "false").lower() in ("1", "true", "yes")

# PO Token provider (bgutil) HTTP endpoint. Only change this if you run the
# provider on a non-default host/port; the plugin's default is used otherwise.
POT_PROVIDER_URL: str = os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416").rstrip("/")
POT_PROVIDER_DEFAULT = "http://127.0.0.1:4416"
FETCH_TIMEOUT_SECONDS: int = int(os.getenv("FETCH_TIMEOUT_SECONDS", "90"))

POT_PROVIDER_REQUIRED: bool = os.getenv("POT_PROVIDER_REQUIRED", "false").lower() in (
    "1", "true", "yes"
)

# Current yt-dlp YouTube extraction requires a real JavaScript runtime plus
# yt-dlp-ejs. Deno is preferred and enabled explicitly for every Python-API call.
YTDLP_JS_RUNTIME: str = os.getenv("YTDLP_JS_RUNTIME", "deno").strip().lower()
_deno_sys = "/usr/local/bin/deno" if os.path.exists("/usr/local/bin/deno") else ""
_runtime_path_default = _deno_sys or (".tools/deno" if os.path.isfile(os.path.join(BASE_DIR, ".tools/deno")) and YTDLP_JS_RUNTIME == "deno" else "")
YTDLP_JS_RUNTIME_PATH: str = _abs(
    os.getenv("YTDLP_JS_RUNTIME_PATH", _runtime_path_default))
YTDLP_REMOTE_COMPONENTS: tuple[str, ...] = tuple(
    x.strip() for x in os.getenv("YTDLP_REMOTE_COMPONENTS", "").split(",") if x.strip()
)

# Host path where the Local Bot API container's /var/lib/telegram-bot-api is
# volume-mounted (setup.sh --bot-api configures this). Lets the bot read
# uploaded files directly from disk — the local API server has no HTTP file
# endpoint. Leave empty if not mounted; a public-API fallback covers small
# files either way.
BOT_API_DATA_DIR: str = _abs(os.getenv("BOT_API_DATA_DIR", ""))

# Optional authorized proxy for ALL YouTube traffic (http/https/socks5).
YTDLP_PROXY: str = os.getenv("YTDLP_PROXY", "").strip()

# -- Cookies (for age-restricted / login-required videos) --
COOKIES_FILE: str = _abs(os.getenv("COOKIES_FILE", ""))
COOKIES_FROM_BROWSER: str = os.getenv("COOKIES_FROM_BROWSER", "").strip()
COOKIE_TEST_URL: str = os.getenv(
    "COOKIE_TEST_URL", "https://www.youtube.com/watch?v=Cr381pDsSsA"
).strip()

# -- Defaults (overridable from the admin panel, stored in DB) --
DEFAULT_MAX_FILESIZE_MB: int = int(os.getenv("MAX_FILESIZE_MB", "2000"))
DEFAULT_DAILY_LIMIT_GB: float = float(os.getenv("DAILY_LIMIT_GB", "0"))
DEFAULT_DAILY_LIMIT_BYTES: int = int(DEFAULT_DAILY_LIMIT_GB * 1024 ** 3)
MAX_CONCURRENT_DOWNLOADS: int = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
CONCURRENT_FRAGMENTS: int = max(1, int(os.getenv("CONCURRENT_FRAGMENTS", "8")))
ALLOW_MISSING_POT: bool = os.getenv("ALLOW_MISSING_POT", "true").lower() in ("1", "true", "yes")
ENABLE_BUTTON_STYLES: bool = os.getenv("ENABLE_BUTTON_STYLES", "true").lower() in ("1", "true", "yes")
DEFAULT_PLAYLIST_LIMIT: int = int(os.getenv("PLAYLIST_LIMIT", "20"))
DEFAULT_FORCE_CHANNEL: str = os.getenv("FORCE_CHANNEL", "").strip()


def cookie_opts() -> dict:
    """yt-dlp options for cookies. Delegates to cookies.py."""
    import cookies as _cookies
    return _cookies.cookie_opts()


def validate() -> None:
    """Check the minimum required settings before startup."""
    problems = []
    if sys.version_info < (3, 10):
        problems.append(
            f"Python {sys.version_info.major}.{sys.version_info.minor} is unsupported; "
            "current yt-dlp requires CPython 3.10+."
        )
    if not BOT_TOKEN:
        problems.append("BOT_TOKEN is not set.")
    if not ADMIN_IDS:
        problems.append("ADMIN_IDS is not set (at least one admin id is required).")

    from urllib.parse import urlparse
    pot_url = urlparse(POT_PROVIDER_URL)
    if pot_url.scheme not in ("http", "https") or not pot_url.hostname:
        problems.append("POT_PROVIDER_URL must be a valid http(s) URL.")
    elif pot_url.username or pot_url.password:
        problems.append("POT_PROVIDER_URL must not contain credentials.")
    elif pot_url.scheme == "http" and pot_url.hostname not in (
            "127.0.0.1", "localhost", "::1"):
        problems.append(
            "A non-loopback POT_PROVIDER_URL must use HTTPS; never expose the "
            "token service over plaintext HTTP."
        )
    unsupported_components = set(YTDLP_REMOTE_COMPONENTS) - {"ejs:github", "ejs:npm"}
    if unsupported_components:
        problems.append(
            "Unsupported YTDLP_REMOTE_COMPONENTS: "
            + ", ".join(sorted(unsupported_components))
        )

    try:
        import yt_runtime
        runtime = yt_runtime.status()
        packages = yt_runtime.package_status()
        if not runtime["ok"]:
            logging.getLogger("ytbot").warning("JavaScript runtime notice: %s.", runtime["detail"])
        if not packages["stack_ok"]:
            logging.getLogger("ytbot").warning(
                "yt-dlp is not installed or version check failed."
            )
    except Exception as exc:
        logging.getLogger("ytbot").warning("Could not validate the yt-dlp runtime: %s", exc)

    if problems:
        raise SystemExit("Configuration error:\n- " + "\n- ".join(problems))

    if COOKIES_FILE and not os.path.isfile(COOKIES_FILE):
        logging.getLogger("ytbot").warning(
            "COOKIES_FILE is set but the file does not exist: %s "
            "(fix it in .env, or upload a new one from Admin Panel -> Cookies)",
            COOKIES_FILE,
        )
