"""Premium (custom / animated) emoji support for everything the bot sends."""
import glob
import json
import logging
import os
import re
from datetime import datetime, timezone

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.error import BadRequest
from telegram.ext import ExtBot

import database as db

log = logging.getLogger("ytbot.emojis")

VS16 = "️"
ZWJ = "‍"
SKIN_TONES = "\U0001F3FB-\U0001F3FF"
DOCS_SAMPLE_ID = "5368324170671202286"
MAX_PER_MESSAGE = 40

EMOJI_REGISTRY: list[tuple[str, str]] = [
    ("✅", "Done / success"),
    ("❌", "Error / cancel"),
    ("⏳", "Waiting / in progress"),
    ("🔄", "Working / refresh"),
    ("▫️", "Pending step"),
    ("📥", "Download"),
    ("🎬", "Video"),
    ("🎵", "Audio / MP3"),
    ("🎞️", "Film / WEBM"),
    ("📃", "Playlist"),
    ("🖼", "Thumbnail"),
    ("📝", "Subtitle"),
    ("🔥", "Hardsub"),
    ("⭐", "Best pick"),
    ("💡", "Tip"),
    ("🎚", "Quality"),
    ("📦", "File size"),
    ("📺", "Channel (YouTube)"),
    ("🔗", "Link"),
    ("👋", "Welcome"),
    ("ℹ️", "Help / info"),
    ("📜", "History"),
    ("👤", "Account / user"),
    ("🆔", "User id"),
    ("📊", "Stats / quota"),
    ("📅", "Daily limit"),
    ("🕛", "Quota reset time"),
    ("🕒", "Time / uploaded"),
    ("⏱", "Duration"),
    ("🔢", "Counter"),
    ("🚀", "Speed"),
    ("⏹", "Stopped"),
    ("🎉", "Finished / party"),
    ("📭", "Empty"),
    ("⚠️", "Warning"),
    ("❗️", "Attention"),
    ("⛔️", "Limit exceeded"),
    ("🚫", "Banned / blocked"),
    ("🔒", "Login-restricted"),
    ("📢", "Force-join channel"),
    ("🗄", "Archive channel"),
    ("🛠", "Admin panel"),
    ("⚙️", "Settings"),
    ("🤖", "Bot"),
    ("🔌", "Power on/off"),
    ("🟢", "On / active"),
    ("🔴", "Off"),
    ("📆", "Today"),
    ("👥", "Users"),
    ("🖥", "Server"),
    ("🧠", "RAM"),
    ("💾", "Swap"),
    ("📀", "Disk"),
    ("🍪", "Cookies"),
    ("🧪", "Test"),
    ("🎨", "Emoji customization"),
    ("🗑", "Delete"),
    ("♻️", "Reset"),
    ("🏠", "Panel home"),
    ("⬅️", "Back"),
    ("➡️", "Next"),
    ("1️⃣", "Step 1"),
    ("2️⃣", "Step 2"),
    ("3️⃣", "Step 3"),
    ("👇", "Pick below"),
    ("👁", "Views"),
    ("👍", "Likes"),
    ("📄", "Description"),
    ("⚡", "Encode speed"),
    ("📤", "Upload / export"),
    ("➕", "Add"),
    ("📐", "Archive quality"),
    ("🌐", "Browser cookies"),
    ("⚪️", "Not tested yet"),
]


def strip_vs(s: str) -> str:
    return (s or "").replace(VS16, "")


def registry_index(base: str) -> int | None:
    base = strip_vs(base)
    for i, (emoji, _label) in enumerate(EMOJI_REGISTRY):
        if strip_vs(emoji) == base:
            return i
    return None


_cache: dict = {"map": None, "pattern": None, "settings": None}


def invalidate() -> None:
    _cache["map"] = None
    _cache["pattern"] = None
    _cache["settings"] = None


def get_map() -> dict[str, str]:
    if _cache["map"] is None:
        try:
            _cache["map"] = db.get_emoji_map()
        except Exception:
            return {}
    return _cache["map"]


def _settings() -> dict:
    if _cache["settings"] is None:
        try:
            _cache["settings"] = {
                "mode": db.get_setting("premium_emoji_mode", "auto"),
                "capable": db.get_setting("premium_emoji_capable", ""),
                "buttons": db.get_setting("emoji_buttons_enabled", "0"),
            }
        except Exception:
            return {"mode": "auto", "capable": "", "buttons": "0"}
    return _cache["settings"]


def mode() -> str:
    return _settings()["mode"]


def capability() -> str:
    return _settings()["capable"]


def set_mode(value: str) -> None:
    db.set_setting("premium_emoji_mode", "off" if value == "off" else "auto")
    invalidate()


def set_capability(value: str) -> None:
    db.set_setting("premium_emoji_capable", value)
    invalidate()


def buttons_enabled() -> bool:
    return _settings()["buttons"] == "1"


def set_buttons_enabled(on: bool) -> None:
    db.set_setting("emoji_buttons_enabled", "1" if on else "0")
    invalidate()


def active() -> bool:
    return mode() == "auto" and capability() != "0" and bool(get_map())


def escape_html(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_SKIP_RE = re.compile(
    r"(<tg-emoji\b.*?</tg-emoji>|<pre\b.*?</pre>|<code\b.*?</code>|<[^<>]*>)",
    re.IGNORECASE | re.DOTALL,
)


def _pattern() -> re.Pattern | None:
    if _cache["pattern"] is None:
        keys = sorted(get_map().keys(), key=len, reverse=True)
        if not keys:
            return None
        alt = "|".join(
            "".join(re.escape(ch) + f"{VS16}?" for ch in k) for k in keys
        )
        tail = f"(?![{SKIN_TONES}{ZWJ}])"
        head = f"(?<!{ZWJ})"
        _cache["pattern"] = re.compile(f"{head}({alt}){tail}")
    return _cache["pattern"]


def emojify(html_text: str, max_repl: int = MAX_PER_MESSAGE) -> tuple[str, int]:
    if not html_text:
        return html_text, 0
    mapping = get_map()
    pat = _pattern()
    if not mapping or pat is None:
        return html_text, 0

    count = 0

    def _repl(m: re.Match) -> str:
        nonlocal count
        if count >= max_repl:
            return m.group(0)
        cid = mapping.get(strip_vs(m.group(1)))
        if not cid:
            return m.group(0)
        count += 1
        return f'<tg-emoji emoji-id="{cid}">{m.group(0)}</tg-emoji>'

    parts = _SKIP_RE.split(html_text)
    for i in range(0, len(parts), 2):
        parts[i] = pat.sub(_repl, parts[i])
    return "".join(parts), count


def _parse_mode_value(pm):
    if pm is not None and type(pm).__name__ == "DefaultValue":
        return pm.value
    return pm


def transform(text, parse_mode) -> tuple[str, object, bool]:
    if not text or not isinstance(text, str) or not active():
        return text, parse_mode, False
    pm = _parse_mode_value(parse_mode)
    if pm is None:
        new, n = emojify(escape_html(text))
        if n:
            return new, "HTML", True
        return text, parse_mode, False
    if isinstance(pm, str) and pm.lower() == "html":
        new, n = emojify(text)
        if n:
            return new, parse_mode, True
    return text, parse_mode, False


def button_icon(label: str) -> tuple[str | None, str]:
    if not label or not buttons_enabled() or not active():
        return None, label
    pat = _pattern()
    if pat is None:
        return None, label
    m = pat.match(label)
    if not m:
        return None, label
    cid = get_map().get(strip_vs(m.group(1)))
    if not cid:
        return None, label
    return cid, label[m.end():].lstrip()


def strip_button_icons(markup):
    try:
        if isinstance(markup, InlineKeyboardMarkup):
            rows = []
            changed = False
            for row in markup.inline_keyboard:
                new_row = []
                for btn in row:
                    d = btn.to_dict()
                    if "icon_custom_emoji_id" in d or "style" in d:
                        d.pop("icon_custom_emoji_id", None)
                        d.pop("style", None)
                        changed = True
                        new_row.append(InlineKeyboardButton.de_json(d, None))
                    else:
                        new_row.append(btn)
                rows.append(new_row)
            return InlineKeyboardMarkup(rows) if changed else markup
        if isinstance(markup, ReplyKeyboardMarkup):
            rows = []
            changed = False
            for row in markup.keyboard:
                new_row = []
                for btn in row:
                    d = btn.to_dict() if hasattr(btn, "to_dict") else {"text": str(btn)}
                    if "icon_custom_emoji_id" in d or "style" in d:
                        d.pop("icon_custom_emoji_id", None)
                        d.pop("style", None)
                        changed = True
                        new_row.append(KeyboardButton.de_json(d, None))
                    else:
                        new_row.append(btn)
                rows.append(new_row)
            if not changed:
                return markup
            return ReplyKeyboardMarkup(
                rows,
                resize_keyboard=markup.resize_keyboard,
                one_time_keyboard=markup.one_time_keyboard,
                selective=markup.selective,
                input_field_placeholder=markup.input_field_placeholder,
                is_persistent=markup.is_persistent,
            )
        return markup
    except Exception:
        return markup


BACKUP_TYPE = "ytbot-emoji-backup"


def export_backup() -> dict:
    return {
        "type": BACKUP_TYPE,
        "version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": mode(),
        "buttons_enabled": buttons_enabled(),
        "mappings": db.get_emoji_map_full(),
    }


async def import_backup(bot, payload) -> dict:
    if not isinstance(payload, dict):
        return {"ok": False, "error": "the backup must be a JSON object",
                "imported": 0, "skipped": 0, "invalid": 0}
    raw = payload.get("mappings")
    if not isinstance(raw, dict):
        if payload.get("type") is None and payload and all(
                isinstance(v, (str, int)) for v in payload.values()):
            raw = {k: {"id": str(v)} for k, v in payload.items()}
        else:
            return {"ok": False, "error": "no \"mappings\" object found in the file",
                    "imported": 0, "skipped": 0, "invalid": 0}

    entries: dict[str, tuple[str, str]] = {}
    invalid = 0
    for base, val in raw.items():
        if isinstance(val, dict):
            cid = str(val.get("id") or "").strip()
            label = str(val.get("label") or "")
        else:
            cid = str(val or "").strip()
            label = ""
        base = strip_vs(str(base)).strip()
        if base and cid.isdigit() and 5 <= len(cid) <= 32:
            entries[base] = (cid, label)
        else:
            invalid += 1
    if not entries:
        return {"ok": False, "error": "no valid mappings in the file",
                "imported": 0, "skipped": 0, "invalid": invalid}

    known: set[str] | None = None
    try:
        ids = sorted({cid for cid, _ in entries.values()})
        known = set()
        for i in range(0, len(ids), 200):
            stickers = await bot.get_custom_emoji_stickers(ids[i:i + 200])
            known.update(str(s.custom_emoji_id) for s in stickers)
    except Exception as e:
        log.warning("bulk emoji validation failed (%s); importing without it", e)
        known = None

    imported = skipped = 0
    for base, (cid, label) in entries.items():
        if known is not None and cid not in known:
            skipped += 1
            continue
        db.set_emoji(base, cid, label)
        imported += 1

    if payload.get("mode") in ("auto", "off"):
        set_mode(payload["mode"])
    if isinstance(payload.get("buttons_enabled"), bool):
        set_buttons_enabled(payload["buttons_enabled"])
    set_capability("")
    invalidate()
    return {"ok": True, "imported": imported, "skipped": skipped,
            "invalid": invalid, "error": None}


DISK_BACKUP_GLOB = "emoji_backup*.json"
_DISK_BACKUP_MAX = 1024 * 1024


def find_disk_backup() -> str | None:
    import config
    for path in sorted(glob.glob(os.path.join(config.BASE_DIR, DISK_BACKUP_GLOB))):
        try:
            if os.path.isfile(path) and 0 < os.path.getsize(path) <= _DISK_BACKUP_MAX:
                return path
        except OSError:
            continue
    return None


def _archive_disk_backup(path: str, ok: bool) -> str:
    suffix = ".imported" if ok else ".invalid"
    target = path + suffix
    if os.path.exists(target):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = f"{path}{suffix}-{stamp}"
    try:
        os.replace(path, target)
    except OSError:
        try:
            os.remove(path)
        except OSError:
            pass
    return target


async def import_backup_from_disk(bot) -> dict | None:
    path = find_disk_backup()
    if not path:
        return None
    out = {"file": os.path.basename(path), "ok": False, "imported": 0,
           "skipped": 0, "invalid": 0, "error": None, "renamed_to": ""}
    try:
        with open(path, "rb") as f:
            raw = f.read(_DISK_BACKUP_MAX + 1)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = (raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
                    else raw.decode("latin-1"))
        payload = json.loads(text)
        result = await import_backup(bot, payload)
        out.update({k: result.get(k, out[k]) for k in
                    ("ok", "imported", "skipped", "invalid", "error")})
    except Exception as e:
        out["error"] = str(e)[:200]
    out["renamed_to"] = os.path.basename(_archive_disk_backup(path, out["ok"]))
    log.info("disk emoji backup %s: ok=%s imported=%s (renamed to %s)",
             out["file"], out["ok"], out["imported"], out["renamed_to"])
    return out


async def validate_custom_emoji(bot, custom_emoji_id: str):
    try:
        stickers = await bot.get_custom_emoji_stickers([str(custom_emoji_id)])
        return stickers[0] if stickers else None
    except Exception as e:
        log.info("get_custom_emoji_stickers(%s) failed: %s", custom_emoji_id, e)
        return None


# -- the bot subclass --------------------------------------
_EMOJI_ERR_HINTS = ("custom emoji", "custom_emoji", "emoji", "entit", "button", "style")


def _emoji_rejected(err: BadRequest) -> bool:
    low = str(err).lower()
    return any(h in low for h in _EMOJI_ERR_HINTS)


def _note_incapable(err: BadRequest) -> None:
    """Remember that this server rejects custom emojis, to stop retrying."""
    low = str(err).lower()
    if "emoji" in low:
        log.warning("Server rejected custom emojis (%s) — disabling them. "
                    "Re-test from Admin Panel -> Emojis.", err)
        try:
            set_capability("0")
        except Exception:
            pass


class EmojiBot(ExtBot):
    """ExtBot that injects premium-emoji entities into every outgoing text.

    All Message/CallbackQuery shortcuts (reply_text, edit_message_text, ...)
    funnel through these methods, so the whole bot is covered from one place.
    If Telegram rejects a transformed message because of the custom emojis,
    it is retried once exactly as originally written.
    """

    __slots__ = ()

    async def _with_text(self, parent, prefix, key, value, kwargs):
        new, pm, changed = transform(value, kwargs.get("parse_mode"))
        if not changed:
            return await parent(self, *prefix, **{key: value}, **kwargs)
        kw = dict(kwargs)
        kw["parse_mode"] = pm
        try:
            return await parent(self, *prefix, **{key: new}, **kw)
        except BadRequest as e:
            if _emoji_rejected(e):
                _note_incapable(e)
                kw2 = dict(kwargs)
                if kw2.get("reply_markup") is not None:
                    kw2["reply_markup"] = strip_button_icons(kw2["reply_markup"])
                return await parent(self, *prefix, **{key: value}, **kw2)
            raise

    # --- text methods ---
    async def send_message(self, chat_id=None, text=None, *args, **kwargs):
        if args or kwargs.get("entities"):
            return await ExtBot.send_message(self, chat_id, text, *args, **kwargs)
        return await self._with_text(ExtBot.send_message, (chat_id,), "text", text, kwargs)

    async def edit_message_text(self, text=None, *args, **kwargs):
        if args or kwargs.get("entities"):
            return await ExtBot.edit_message_text(self, text, *args, **kwargs)
        return await self._with_text(ExtBot.edit_message_text, (), "text", text, kwargs)

    # --- caption methods ---
    async def _with_caption(self, parent, prefix, kwargs):
        kw = dict(kwargs)
        caption = kw.pop("caption")
        return await self._with_text(parent, prefix, "caption", caption, kw)

    async def send_photo(self, chat_id=None, photo=None, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.send_photo(self, chat_id, photo, *args, **kwargs)
        return await self._with_caption(ExtBot.send_photo, (chat_id, photo), kwargs)

    async def send_video(self, chat_id=None, video=None, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.send_video(self, chat_id, video, *args, **kwargs)
        return await self._with_caption(ExtBot.send_video, (chat_id, video), kwargs)

    async def send_audio(self, chat_id=None, audio=None, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.send_audio(self, chat_id, audio, *args, **kwargs)
        return await self._with_caption(ExtBot.send_audio, (chat_id, audio), kwargs)

    async def send_document(self, chat_id=None, document=None, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.send_document(self, chat_id, document, *args, **kwargs)
        return await self._with_caption(ExtBot.send_document, (chat_id, document), kwargs)

    async def send_animation(self, chat_id=None, animation=None, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.send_animation(self, chat_id, animation, *args, **kwargs)
        return await self._with_caption(ExtBot.send_animation, (chat_id, animation), kwargs)

    async def send_voice(self, chat_id=None, voice=None, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.send_voice(self, chat_id, voice, *args, **kwargs)
        return await self._with_caption(ExtBot.send_voice, (chat_id, voice), kwargs)

    async def copy_message(self, chat_id=None, from_chat_id=None, message_id=None,
                           *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.copy_message(self, chat_id, from_chat_id, message_id,
                                             *args, **kwargs)
        return await self._with_caption(ExtBot.copy_message,
                                        (chat_id, from_chat_id, message_id), kwargs)

    async def edit_message_caption(self, *args, **kwargs):
        if args or kwargs.get("caption_entities") or not kwargs.get("caption"):
            return await ExtBot.edit_message_caption(self, *args, **kwargs)
        return await self._with_caption(ExtBot.edit_message_caption, (), kwargs)


# -- disk auto-import ----------------------------------------
DISK_BACKUP_GLOB = "emoji_backup*.json"
_DISK_BACKUP_MAX = 1024 * 1024


def find_disk_backup() -> str | None:
    """First pending emoji_backup*.json in the bot folder, or None."""
    import config
    for path in sorted(glob.glob(os.path.join(config.BASE_DIR, DISK_BACKUP_GLOB))):
        try:
            if os.path.isfile(path) and 0 < os.path.getsize(path) <= _DISK_BACKUP_MAX:
                return path
        except OSError:
            continue
    return None


def _archive_disk_backup(path: str, ok: bool) -> str:
    """Rename a processed backup so the watcher never re-imports it."""
    suffix = ".imported" if ok else ".invalid"
    target = path + suffix
    if os.path.exists(target):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = f"{path}{suffix}-{stamp}"
    try:
        os.replace(path, target)
    except OSError:
        try:
            os.remove(path)
        except OSError:
            pass
    return target


async def import_backup_from_disk(bot) -> dict | None:
    path = find_disk_backup()
    if not path:
        return None
    out = {"file": os.path.basename(path), "ok": False, "imported": 0,
           "skipped": 0, "invalid": 0, "error": None, "renamed_to": ""}
    try:
        with open(path, "rb") as f:
            raw = f.read(_DISK_BACKUP_MAX + 1)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = (raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
                    else raw.decode("latin-1"))
        payload = json.loads(text)
        result = await import_backup(bot, payload)
        out.update({k: result.get(k, out[k]) for k in
                    ("ok", "imported", "skipped", "invalid", "error")})
    except Exception as e:
        out["error"] = str(e)[:200]
    out["renamed_to"] = os.path.basename(_archive_disk_backup(path, out["ok"]))
    log.info("disk emoji backup %s: ok=%s imported=%s (renamed to %s)",
             out["file"], out["ok"], out["imported"], out["renamed_to"])
    return out


# -- capability probe --------------------------------------
async def validate_custom_emoji(bot, custom_emoji_id: str):
    try:
        stickers = await bot.get_custom_emoji_stickers([str(custom_emoji_id)])
        return stickers[0] if stickers else None
    except Exception as e:
        log.info("get_custom_emoji_stickers(%s) failed: %s", custom_emoji_id, e)
        return None


async def probe_capability(bot, chat_id: int) -> tuple[bool | None, object]:
    mapping = get_map()
    test_id = next(iter(mapping.values()), None) or DOCS_SAMPLE_ID
    sticker = await validate_custom_emoji(bot, test_id)
    fallback = (getattr(sticker, "emoji", None) or "🙂") if sticker else "🙂"
    if sticker is None and test_id == DOCS_SAMPLE_ID:
        return None, "Couldn't validate a test emoji id — try again after mapping one emoji."

    html = (f'Premium emoji test: <tg-emoji emoji-id="{test_id}">{fallback}</tg-emoji>\n'
            "If you see an animated/premium emoji above, your bot can use them!")
    try:
        msg = await ExtBot.send_message(bot, chat_id=chat_id, text=html, parse_mode="HTML")
    except BadRequest as e:
        set_capability("0")
        return False, str(e)

    has_custom = any(
        getattr(ent, "type", "") == "custom_emoji" for ent in (msg.entities or ())
    )
    set_capability("1" if has_custom else "0")
    return has_custom, msg
