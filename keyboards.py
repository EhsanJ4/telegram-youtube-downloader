"""Inline and reply keyboards."""
import inspect
import re

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

import config
import database as db
import emojis
import subtitles

STYLE_PRIMARY = "primary"
STYLE_SUCCESS = "success"
STYLE_DANGER = "danger"

try:
    _BTN_PARAMS = inspect.signature(InlineKeyboardButton.__init__).parameters
    _STYLE_SUPPORTED = "style" in _BTN_PARAMS
    _ICON_SUPPORTED = "icon_custom_emoji_id" in _BTN_PARAMS
except (TypeError, ValueError):
    _STYLE_SUPPORTED = False
    _ICON_SUPPORTED = False

try:
    _KB_PARAMS = inspect.signature(KeyboardButton.__init__).parameters
    _KB_STYLE_SUPPORTED = "style" in _KB_PARAMS
    _KB_ICON_SUPPORTED = "icon_custom_emoji_id" in _KB_PARAMS
except (TypeError, ValueError):
    _KB_STYLE_SUPPORTED = False
    _KB_ICON_SUPPORTED = False


def button_styles_enabled() -> bool:
    try:
        return db.button_styles_enabled()
    except Exception:
        return True


def rkb(text: str, *, style: str | None = None) -> KeyboardButton:
    kwargs: dict = {}
    if style and button_styles_enabled() and _KB_STYLE_SUPPORTED:
        kwargs["style"] = style
    if _KB_ICON_SUPPORTED:
        icon_id, stripped = emojis.button_icon(text)
        if icon_id and stripped:
            kwargs["icon_custom_emoji_id"] = icon_id
            text = stripped
    return KeyboardButton(text, **kwargs)


_WORDish_RE = re.compile(r"[A-Za-z0-9؀-ۿ]")


def _menu_core(label: str) -> str:
    parts = (label or "").split()
    if parts and not _WORDish_RE.search(parts[0]):
        parts = parts[1:]
    if parts and not _WORDish_RE.search(parts[-1]):
        parts = parts[:-1]
    return " ".join(parts)


def menu_button_matches(text: str, button_label: str) -> bool:
    if text == button_label:
        return True
    core = _menu_core(button_label)
    return bool(core) and _menu_core(text) == core


def ikb(text: str, *, style: str | None = None, **kwargs) -> InlineKeyboardButton:
    if style and button_styles_enabled() and _STYLE_SUPPORTED:
        kwargs["style"] = style
    if _ICON_SUPPORTED:
        icon_id, stripped = emojis.button_icon(text)
        if icon_id and stripped:
            kwargs["icon_custom_emoji_id"] = icon_id
            text = stripped
    return InlineKeyboardButton(text, **kwargs)


BTN_DOWNLOAD = "📥 Download from YouTube"
BTN_HISTORY = "📜 History"
BTN_ACCOUNT = "👤 My Account"
BTN_HELP = "ℹ️ Help"
BTN_PANEL = "🛠 Admin Panel"


def main_menu(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [rkb(BTN_DOWNLOAD, style=STYLE_SUCCESS)],
        [rkb(BTN_ACCOUNT, style=STYLE_PRIMARY), rkb(BTN_HISTORY, style=STYLE_PRIMARY)],
        [rkb(BTN_HELP, style=STYLE_DANGER)],
    ]
    if is_admin:
        rows.append([rkb(BTN_PANEL, style=STYLE_SUCCESS)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def quality_keyboard(options: list[dict], prefix: str = "q",
                     has_subs: bool = False,
                     hardsub_enabled: bool = True) -> InlineKeyboardMarkup:
    video_groups: dict[int, list] = {}
    order: list[int] = []
    audio_btns = []
    for idx, opt in enumerate(options):
        is_audio = opt["key"].startswith("a:")
        if is_audio and prefix == "hq":
            continue
        label = opt.get("btn") or opt["label"]
        style = STYLE_SUCCESS if opt.get("recommended") else None
        if is_audio:
            style = STYLE_PRIMARY
        btn = ikb(label, callback_data=f"{prefix}:{idx}", style=style)
        if is_audio:
            audio_btns.append(btn)
            continue
        h = opt.get("height", 0)
        if h not in video_groups:
            video_groups[h] = []
            order.append(h)
        video_groups[h].append(btn)

    buttons = []
    for h in order:
        group = video_groups[h]
        for i in range(0, len(group), 2):
            buttons.append(group[i:i + 2])
    for b in audio_btns:
        buttons.append([b])

    if prefix == "q":
        buttons.append([ikb("🖼 Thumbnail", callback_data="q:thumb", style=STYLE_PRIMARY)])
        if has_subs:
            buttons.append([ikb("📝 Clean subtitle (SRT)", callback_data="sub:srt",
                                style=STYLE_PRIMARY)])
            if hardsub_enabled:
                buttons.append([ikb("🔥 Hardsub onto video", callback_data="sub:hard",
                                    style=STYLE_PRIMARY)])
    buttons.append([ikb("❌ Cancel", callback_data="q:cancel", style=STYLE_DANGER)])
    return InlineKeyboardMarkup(buttons)


def subtitle_lang_keyboard(sub_options: list[dict], mode: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for idx, o in enumerate(sub_options):
        style = STYLE_PRIMARY
        if o["code"] == "fa":
            style = STYLE_SUCCESS
        elif o["code"] == "en":
            style = STYLE_PRIMARY

        row.append(ikb(
            subtitles.lang_label(o["code"], o["auto"]),
            callback_data=f"sl:{mode}:{idx}",
            style=style,
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([ikb("❌ Cancel", callback_data="q:cancel", style=STYLE_DANGER)])
    return InlineKeyboardMarkup(rows)


def admin_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("⚙️ Settings", callback_data="adm:settings", style=STYLE_SUCCESS)],
        [ikb("🖥 Server", callback_data="adm:server", style=STYLE_PRIMARY),
         ikb("📊 Statistics", callback_data="adm:stats", style=STYLE_PRIMARY)],
        [ikb("👥 All users", callback_data="adm:allusers:0", style=STYLE_SUCCESS)],
        [ikb("👤 Manage user", callback_data="adm:users", style=STYLE_SUCCESS)],
        [ikb("📆 Today's users", callback_data="adm:today", style=STYLE_PRIMARY),
         ikb("📢 Force join", callback_data="fj:home", style=STYLE_PRIMARY)],
        [ikb("🍪 Cookies", callback_data="adm:cookies", style=STYLE_PRIMARY),
         ikb("🎨 Emojis", callback_data="emo:home", style=STYLE_PRIMARY)],
        [ikb("❌ Close", callback_data="adm:close", style=STYLE_DANGER)],
    ])


def cookies_keyboard(members: list[dict], healthy_names: set[str]) -> InlineKeyboardMarkup:
    rows = [
        [ikb("🧪 Test all accounts", callback_data="adm:cookies_test",
             style=STYLE_PRIMARY),
         ikb("🔬 Diagnose a link", callback_data="adm:cookies_diag",
             style=STYLE_PRIMARY)],
        [ikb("📤 Add cookies.txt", callback_data="adm:cookies_upload",
             style=STYLE_SUCCESS)],
    ]
    row: list = []
    for i, m in enumerate(members, 1):
        mark = "✅" if m["name"] in healthy_names else "⏸"
        row.append(ikb(f"🍪 {i} {mark}",
                       callback_data=f"adm:cookies_member:{m['name']}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([ikb("🔄 Refresh", callback_data="adm:cookies"),
                 ikb("⬅️ Back", callback_data="adm:home")])
    return InlineKeyboardMarkup(rows)


def cookie_member_keyboard(name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("🧪 Test this account", callback_data=f"adm:cookies_mtest:{name}",
             style=STYLE_PRIMARY)],
        [ikb("🗑 Delete this account", callback_data=f"adm:cookies_mdel:{name}",
             style=STYLE_DANGER)],
        [ikb("⬅️ Back", callback_data="adm:cookies")],
    ])


EMOJI_PAGE_SIZE = 30


def emoji_panel(mapped: dict[str, str], page: int = 0) -> InlineKeyboardMarkup:
    total = len(emojis.EMOJI_REGISTRY)
    start = max(0, page) * EMOJI_PAGE_SIZE
    entries = emojis.EMOJI_REGISTRY[start:start + EMOJI_PAGE_SIZE]

    rows, row = [], []
    for offset, (emoji, _label) in enumerate(entries):
        idx = start + offset
        mark = "✓" if emojis.strip_vs(emoji) in mapped else ""
        row.append(InlineKeyboardButton(f"{emoji}{mark}", callback_data=f"emo:pick:{idx}"))
        if len(row) == 6:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav = []
    if start > 0:
        nav.append(ikb("⬅️ Prev", callback_data=f"emo:page:{page - 1}"))
    if start + EMOJI_PAGE_SIZE < total:
        nav.append(ikb("Next ➡️", callback_data=f"emo:page:{page + 1}"))
    if nav:
        rows.append(nav)

    mode_on = emojis.mode() == "auto"
    rows.append([ikb(f"{'🟢' if mode_on else '🔴'} Premium emojis: "
                     f"{'Auto' if mode_on else 'Off'}", callback_data="emo:mode")])
    btn_on = emojis.buttons_enabled()
    rows.append([ikb(f"{'🟢' if btn_on else '🔴'} Button icons: "
                     f"{'On' if btn_on else 'Off'}", callback_data="emo:btnicons")])
    rows.append([ikb("🧪 Test capability", callback_data="emo:testcap",
                     style=STYLE_PRIMARY)])
    backup_row = [ikb("📥 Import backup", callback_data="emo:import")]
    if mapped:
        backup_row.insert(0, ikb("📤 Export backup", callback_data="emo:export"))
    rows.append(backup_row)
    if mapped:
        rows.append([ikb("♻️ Reset all", callback_data="emo:resetall", style=STYLE_DANGER)])
    rows.append([ikb("⬅️ Back", callback_data="adm:home")])
    return InlineKeyboardMarkup(rows)


def emoji_detail_keyboard(idx: int, is_mapped: bool, page: int) -> InlineKeyboardMarkup:
    rows = []
    if is_mapped:
        rows.append([ikb("🧪 Preview", callback_data=f"emo:preview:{idx}",
                         style=STYLE_PRIMARY),
                     ikb("🗑 Reset to default", callback_data=f"emo:reset:{idx}",
                         style=STYLE_DANGER)])
    rows.append([ikb("⬅️ Back to list", callback_data=f"emo:page:{page}")])
    return InlineKeyboardMarkup(rows)


def emoji_resetall_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("♻️ Yes, reset all", callback_data="emo:resetall_yes", style=STYLE_DANGER)],
        [ikb("⬅️ Back", callback_data="emo:home")],
    ])


def server_status_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("🔄 Refresh", callback_data="adm:server")],
        [ikb("⬅️ Back", callback_data="adm:home")],
    ])


def users_page_keyboard(offset: int, has_prev: bool, has_next: bool) -> InlineKeyboardMarkup:
    nav = []
    if has_prev:
        nav.append(ikb("⬅️ Prev", callback_data=f"adm:allusers:{max(0, offset - 10)}"))
    if has_next:
        nav.append(ikb("Next ➡️", callback_data=f"adm:allusers:{offset + 10}"))
    rows = [nav] if nav else []
    rows.append([ikb("⬅️ Back", callback_data="adm:home")])
    return InlineKeyboardMarkup(rows)


def back_to_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[ikb("⬅️ Back", callback_data="adm:home")]]
    )


def back_to(target: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[ikb("⬅️ Back", callback_data=target)]]
    )


def after_setting() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("⬅️ Back to settings", callback_data="adm:settings")],
        [ikb("🏠 Panel home", callback_data="adm:home")],
    ])


def settings_keyboard() -> InlineKeyboardMarkup:
    btn_styles_on = button_styles_enabled()
    return InlineKeyboardMarkup([
        [ikb("📦 Max file size", callback_data="set:max_filesize_mb")],
        [ikb("📅 Daily limit (GB)", callback_data="set:daily_limit_gb")],
        [ikb("🎞 Playlist limit", callback_data="set:playlist_limit")],
        [ikb("🗄 Archive channel", callback_data="set:archive_channel")],
        [ikb("🤖 Bot username", callback_data="set:bot_username")],
        [ikb("🔥 Toggle hardsub", callback_data="set:toggle_hardsub")],
        [ikb(f"{'🟢' if btn_styles_on else '🔴'} Toggle button styles", callback_data="set:toggle_button_styles")],
        [ikb("🔌 Toggle bot on/off", callback_data="set:toggle_bot")],
        [ikb("⬅️ Back", callback_data="adm:home")],
    ])


def playlist_choice_keyboard(count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("🎬 This video only", callback_data="pl:single")],
        [ikb(f"📃 Whole playlist ({count})", callback_data="pl:all", style=STYLE_SUCCESS)],
        [ikb("❌ Cancel", callback_data="q:cancel", style=STYLE_DANGER)],
    ])


def playlist_quality_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("1080p", callback_data="plq:1080"),
         ikb("720p", callback_data="plq:720")],
        [ikb("480p", callback_data="plq:480"),
         ikb("360p", callback_data="plq:360")],
        [ikb("🎵 Audio (MP3)", callback_data="plq:mp3", style=STYLE_PRIMARY)],
        [ikb("❌ Cancel", callback_data="q:cancel", style=STYLE_DANGER)],
    ])


def join_channels_keyboard(channels: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for ch in channels:
        title = ch.get("title") or ch.get("username") or str(ch.get("chat"))
        url = ch.get("url") or (
            f"https://t.me/{ch['username']}" if ch.get("username") else "")
        if url:
            rows.append([ikb(f"📢 {title}", url=url, style=STYLE_PRIMARY)])
        else:
            rows.append([ikb(f"📢 {title}", callback_data="checkjoin",
                             style=STYLE_PRIMARY)])
    rows.append([ikb("✅ Check membership", callback_data="checkjoin",
                     style=STYLE_SUCCESS)])
    return InlineKeyboardMarkup(rows)


def forcejoin_panel(channels: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for ch in channels:
        title = ch.get("title") or ch.get("username") or str(ch.get("chat"))
        rows.append([ikb(f"📢 {title}", callback_data=f"fj:view:{ch['chat']}",
                         style=STYLE_PRIMARY)])
    rows.append([ikb("➕ Add channel", callback_data="fj:add", style=STYLE_SUCCESS)])
    nav = []
    if channels:
        nav.append(ikb("🔄 Refresh info", callback_data="fj:refresh"))
    nav.append(ikb("⬅️ Back", callback_data="adm:home"))
    rows.append(nav)
    return InlineKeyboardMarkup(rows)


def forcejoin_detail(chat: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [ikb("🗑 Remove channel", callback_data=f"fj:del:{chat}", style=STYLE_DANGER)],
        [ikb("⬅️ Back", callback_data="fj:home")],
    ])
