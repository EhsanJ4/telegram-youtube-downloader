"""SQLite data layer: users, download history, and settings."""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _TEHRAN = ZoneInfo("Asia/Tehran")
except Exception:  # pragma: no cover - missing tzdata
    _TEHRAN = None

import config

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def _now_tehran() -> datetime:
    return datetime.now(_TEHRAN) if _TEHRAN else datetime.now()


def today_tehran() -> str:
    """Today's date (ISO) in Tehran time. The daily quota resets at its midnight."""
    return _now_tehran().date().isoformat()


def seconds_until_tehran_midnight() -> int:
    """Seconds left until the next 00:00 Tehran (when the quota resets)."""
    now = _now_tehran()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0, int((tomorrow - now).total_seconds()))


def now_tehran_iso() -> str:
    """Current Tehran time as an ISO string (what new DB rows store)."""
    return _now_tehran().isoformat(timespec="seconds")


def now_tehran_str() -> str:
    """Current Tehran time as a display string: 'YYYY-MM-DD HH:MM:SS'."""
    return _now_tehran().strftime("%Y-%m-%d %H:%M:%S")


def to_local_display(ts: str | None) -> str:
    """Stored timestamp -> 'YYYY-MM-DD HH:MM' in Tehran time."""
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return ts[:16].replace("T", " ")
    if dt.tzinfo is None:  # legacy naive row -> assume UTC
        dt = dt.replace(tzinfo=timezone.utc)
    if _TEHRAN:
        dt = dt.astimezone(_TEHRAN)
    return dt.strftime("%Y-%m-%d %H:%M")


def _connection() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL;")
    return _conn


def init() -> None:
    """Create tables and seed default settings."""
    with _lock:
        conn = _connection()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id        INTEGER PRIMARY KEY,
                username       TEXT,
                first_name     TEXT,
                joined_at      TEXT,
                is_banned      INTEGER DEFAULT 0,
                download_count INTEGER DEFAULT 0,
                daily_count    INTEGER DEFAULT 0,
                last_dl_date   TEXT
            );

            CREATE TABLE IF NOT EXISTS downloads (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER,
                url        TEXT,
                title      TEXT,
                quality    TEXT,
                filesize   INTEGER,
                status     TEXT,
                file_id    TEXT,
                created_at TEXT
            );

            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS emoji_map (
                base            TEXT PRIMARY KEY,  -- default emoji (VS16-stripped)
                custom_emoji_id TEXT NOT NULL,     -- premium emoji id
                label           TEXT DEFAULT ''    -- emoji of the premium sticker (info)
            );
            """
        )
        try:
            conn.execute("ALTER TABLE users ADD COLUMN daily_bytes INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass

        try:
            conn.execute("ALTER TABLE downloads ADD COLUMN file_id TEXT")
        except sqlite3.OperationalError:
            pass

        for ddl in ("ALTER TABLE downloads ADD COLUMN archive_chat_id TEXT",
                    "ALTER TABLE downloads ADD COLUMN archive_msg_id INTEGER"):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_downloads_cache
                ON downloads(url, quality, status);
            CREATE INDEX IF NOT EXISTS idx_downloads_user
                ON downloads(user_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_downloads_created
                ON downloads(created_at);
            CREATE INDEX IF NOT EXISTS idx_users_last_dl
                ON users(last_dl_date);
            """
        )
        conn.commit()

    _set_default("max_filesize_mb", str(config.DEFAULT_MAX_FILESIZE_MB))
    _set_default("daily_limit_bytes", str(config.DEFAULT_DAILY_LIMIT_BYTES))
    _set_default("force_channel", config.DEFAULT_FORCE_CHANNEL)
    _migrate_force_channels()
    _set_default("bot_enabled", "1")
    _set_default("hardsub_enabled", "1")
    _set_default("archive_channel", "")
    _set_default("bot_username", "@StanYtDownloaderbot")
    _set_default("playlist_limit", str(config.DEFAULT_PLAYLIST_LIMIT))
    _set_default("cookies_file", "")
    _set_default("cookies_last_test", "")
    _set_default("premium_emoji_mode", "auto")
    _set_default("premium_emoji_capable", "")
    _set_default("emoji_buttons_enabled", "0")
    _set_default("button_styles_enabled", "1" if config.ENABLE_BUTTON_STYLES else "1")


def _set_default(key: str, value: str) -> None:
    with _lock:
        conn = _connection()
        conn.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value)
        )
        conn.commit()


def get_setting(key: str, default: str = "") -> str:
    with _lock:
        row = _connection().execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _lock:
        conn = _connection()
        conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        conn.commit()


def button_styles_enabled() -> bool:
    val = get_setting("button_styles_enabled", "1" if config.ENABLE_BUTTON_STYLES else "1")
    return str(val).lower() in ("1", "true", "yes", "on")


_FJ_KEY = "force_channels"
_MISSING = "\x00missing\x00"


def _migrate_force_channels() -> None:
    if get_setting(_FJ_KEY, _MISSING) != _MISSING:
        return
    old = (get_setting("force_channel", config.DEFAULT_FORCE_CHANNEL) or "").strip()
    migrated: list[dict] = []
    if old:
        if old.lstrip("-").isdigit():
            migrated.append({"chat": old, "username": "", "title": old, "url": ""})
        else:
            uname = old.lstrip("@")
            migrated.append({"chat": f"@{uname}", "username": uname,
                             "title": uname, "url": f"https://t.me/{uname}"})
    set_setting(_FJ_KEY, json.dumps(migrated, ensure_ascii=False))


def get_force_channels() -> list[dict]:
    raw = get_setting(_FJ_KEY, "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [ch for ch in data if isinstance(ch, dict) and str(ch.get("chat") or "").strip()]


def set_force_channels(channels: list[dict]) -> None:
    set_setting(_FJ_KEY, json.dumps(channels, ensure_ascii=False))


def add_force_channel(ch: dict) -> bool:
    channels = get_force_channels()
    if any(str(c.get("chat")) == str(ch.get("chat")) for c in channels):
        return False
    channels.append(ch)
    set_force_channels(channels)
    return True


def remove_force_channel(chat: str) -> bool:
    channels = get_force_channels()
    remaining = [c for c in channels if str(c.get("chat")) != str(chat)]
    if len(remaining) == len(channels):
        return False
    set_force_channels(remaining)
    return True


def get_emoji_map() -> dict[str, str]:
    with _lock:
        rows = _connection().execute(
            "SELECT base, custom_emoji_id FROM emoji_map"
        ).fetchall()
    return {r["base"]: r["custom_emoji_id"] for r in rows}


def get_emoji_map_full() -> dict[str, dict]:
    with _lock:
        rows = _connection().execute(
            "SELECT base, custom_emoji_id, label FROM emoji_map"
        ).fetchall()
    return {r["base"]: {"id": r["custom_emoji_id"], "label": r["label"] or ""}
            for r in rows}


def set_emoji(base: str, custom_emoji_id: str, label: str = "") -> None:
    with _lock:
        conn = _connection()
        conn.execute(
            "INSERT INTO emoji_map(base, custom_emoji_id, label) VALUES (?, ?, ?) "
            "ON CONFLICT(base) DO UPDATE SET custom_emoji_id = excluded.custom_emoji_id, "
            "label = excluded.label",
            (base, str(custom_emoji_id), label or ""),
        )
        conn.commit()


def clear_emoji(base: str) -> None:
    with _lock:
        conn = _connection()
        conn.execute("DELETE FROM emoji_map WHERE base = ?", (base,))
        conn.commit()


def clear_all_emojis() -> int:
    with _lock:
        conn = _connection()
        cur = conn.execute("DELETE FROM emoji_map")
        conn.commit()
    return cur.rowcount


def upsert_user(user_id: int, username: str | None, first_name: str | None) -> None:
    with _lock:
        conn = _connection()
        conn.execute(
            """
            INSERT INTO users(user_id, username, first_name, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
            """,
            (user_id, username, first_name, now_tehran_iso()),
        )
        conn.commit()


def get_user(user_id: int) -> sqlite3.Row | None:
    with _lock:
        return _connection().execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()


def is_banned(user_id: int) -> bool:
    user = get_user(user_id)
    return bool(user and user["is_banned"])


def set_banned(user_id: int, banned: bool) -> None:
    with _lock:
        conn = _connection()
        conn.execute(
            "UPDATE users SET is_banned = ? WHERE user_id = ?",
            (1 if banned else 0, user_id),
        )
        conn.commit()


def daily_limit_bytes() -> int:
    try:
        return int(get_setting("daily_limit_bytes", str(config.DEFAULT_DAILY_LIMIT_BYTES)))
    except ValueError:
        return config.DEFAULT_DAILY_LIMIT_BYTES


def daily_bytes_used(user_id: int) -> int:
    user = get_user(user_id)
    if not user or user["last_dl_date"] != today_tehran():
        return 0
    return int(user["daily_bytes"] or 0)


def remaining_bytes(user_id: int) -> int:
    limit = daily_limit_bytes()
    if limit <= 0:
        return -1
    return max(0, limit - daily_bytes_used(user_id))


def record_download(user_id: int, url: str, title: str, quality: str,
                    filesize: int, status: str, file_id: str | None = None,
                    archive_chat: str | None = None,
                    archive_msg: int | None = None) -> int:
    today = today_tehran()
    with _lock:
        conn = _connection()
        cur = conn.execute(
            """INSERT INTO downloads(user_id, url, title, quality, filesize, status, file_id,
                                     archive_chat_id, archive_msg_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, url, title, quality, filesize, status, file_id,
             str(archive_chat) if archive_chat else None,
             int(archive_msg) if archive_msg else None,
             now_tehran_iso()),
        )
        row_id = int(cur.lastrowid or 0)
        if status == "success":
            user = conn.execute(
                "SELECT daily_bytes, last_dl_date FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            same_day = bool(user and user["last_dl_date"] == today)
            new_bytes = (int(user["daily_bytes"] or 0) if same_day else 0) + int(filesize or 0)
            if user is None:
                conn.execute(
                    "INSERT OR IGNORE INTO users(user_id, joined_at) VALUES (?, ?)",
                    (user_id, now_tehran_iso()),
                )
            conn.execute(
                """UPDATE users
                   SET download_count = download_count + 1,
                       daily_count = daily_count + 1,
                       daily_bytes = ?, last_dl_date = ?
                   WHERE user_id = ?""",
                (new_bytes, today, user_id),
            )
        conn.commit()
    return row_id


def set_download_archive(row_id: int, chat_id: str, msg_id: int) -> None:
    if not row_id:
        return
    with _lock:
        conn = _connection()
        conn.execute(
            "UPDATE downloads SET archive_chat_id = ?, archive_msg_id = ? WHERE id = ?",
            (str(chat_id), int(msg_id), row_id),
        )
        conn.commit()


def get_history(user_id: int, limit: int = 10) -> list[sqlite3.Row]:
    with _lock:
        return _connection().execute(
            """SELECT * FROM downloads WHERE user_id = ?
               ORDER BY id DESC LIMIT ?""",
            (user_id, limit),
        ).fetchall()


def find_cached_file(url: str, quality: str) -> sqlite3.Row | None:
    with _lock:
        return _connection().execute(
            """SELECT * FROM downloads
               WHERE url = ? AND quality = ? AND status = 'success' AND file_id IS NOT NULL
               ORDER BY id DESC LIMIT 1""",
            (url, quality),
        ).fetchone()


def stats() -> dict:
    with _lock:
        conn = _connection()
        total_users = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        banned = conn.execute("SELECT COUNT(*) c FROM users WHERE is_banned = 1").fetchone()["c"]
        total_dl = conn.execute("SELECT COUNT(*) c FROM downloads WHERE status='success'").fetchone()["c"]
        today = today_tehran()
        today_dl = conn.execute(
            "SELECT COUNT(*) c FROM downloads WHERE status='success' AND created_at LIKE ?",
            (today + "%",),
        ).fetchone()["c"]
        active_today = conn.execute(
            "SELECT COUNT(*) c FROM users WHERE last_dl_date = ?", (today,)
        ).fetchone()["c"]
    return {
        "total_users": total_users,
        "banned": banned,
        "total_downloads": total_dl,
        "today_downloads": today_dl,
        "active_today": active_today,
    }


def all_user_ids() -> list[int]:
    with _lock:
        rows = _connection().execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()
    return [r["user_id"] for r in rows]


def count_users() -> int:
    with _lock:
        return _connection().execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


def list_users(limit: int = 10, offset: int = 0) -> list[sqlite3.Row]:
    with _lock:
        return _connection().execute(
            """SELECT * FROM users ORDER BY joined_at DESC LIMIT ? OFFSET ?""",
            (limit, offset),
        ).fetchall()


def users_active_on(date_iso: str) -> list[sqlite3.Row]:
    with _lock:
        return _connection().execute(
            """SELECT * FROM users WHERE last_dl_date = ?
               ORDER BY daily_bytes DESC""",
            (date_iso,),
        ).fetchall()


def user_links(user_id: int, limit: int = 30) -> list[sqlite3.Row]:
    with _lock:
        return _connection().execute(
            """SELECT url, title, quality, filesize, status, created_at,
                      archive_chat_id, archive_msg_id
               FROM downloads WHERE user_id = ?
               ORDER BY id DESC LIMIT ?""",
            (user_id, limit),
        ).fetchall()
