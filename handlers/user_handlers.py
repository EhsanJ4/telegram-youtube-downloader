"""User handlers: start, help, history, link intake, quality pick, download/upload, subtitles."""
import asyncio
import dataclasses
import html
import logging
import os
import re
import time
import uuid
import weakref

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

import config
import database as db
import downloader as dl
import keyboards as kb
import subtitles as subs
import uploader
from handlers.common import is_admin, missing_channels
from status import StatusBar

log = logging.getLogger("ytbot.user")

_user_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


def _user_lock(user_id: int) -> asyncio.Lock:
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[user_id] = lock
    return lock


@dataclasses.dataclass(frozen=True)
class Job:
    """Immutable snapshot of one download/delivery request."""
    url: str
    title: str
    opt: dict
    meta: dict
    hardsub_lang: str = ""
    sub_opt: dict | None = None

    @property
    def is_audio(self) -> bool:
        return str(self.opt.get("key", "")).startswith("a:")

    @property
    def uploader(self) -> str:
        return self.meta.get("uploader") or ""

    @property
    def webpage_url(self) -> str:
        return self.meta.get("webpage_url") or self.url

    @property
    def client_profile(self) -> str | None:
        return self.meta.get("client_profile")

    @property
    def cookie_member(self) -> str | None:
        return self.meta.get("cookie_member")

    @property
    def description(self) -> str:
        return self.meta.get("description") or ""

    @property
    def cache_key(self) -> str:
        return f"{self.opt.get('short')} ({self.opt.get('vcodec', 'mp3')})"


def _snapshot_job(context: ContextTypes.DEFAULT_TYPE, opt: dict,
                  hardsub_lang: str = "", sub_opt: dict | None = None) -> Job:
    import copy
    return Job(
        url=context.user_data.get("url", ""),
        title=context.user_data.get("title", "") or "",
        opt=copy.deepcopy(opt),
        meta=copy.deepcopy(context.user_data.get("meta", {}) or {}),
        hardsub_lang=hardsub_lang,
        sub_opt=copy.deepcopy(sub_opt) if sub_opt else None,
    )


async def edit_panel(target, text: str, **kwargs):
    kwargs.setdefault("disable_web_page_preview", True)
    editor = getattr(target, "edit_message_text", None) or target.edit_text
    return await editor(text, **kwargs)


async def reply_to(update: Update, text: str, **kwargs):
    kwargs.setdefault("disable_web_page_preview", True)
    message = update.effective_message
    if message is None:
        chat = update.effective_chat
        return await update.get_bot().send_message(chat.id, text, **kwargs)
    try:
        return await message.reply_text(text, do_quote=True, **kwargs)
    except Exception:
        return await message.reply_text(text, **kwargs)


_MENU_KEYS = ("url", "title", "options", "sub_options", "meta", "menu_text",
              "sub_choice", "sub_choice_url", "pl_entries", "pl_title",
              "menu_message_id")


def _clear_menu(context: ContextTypes.DEFAULT_TYPE, url: str = "") -> None:
    if url and context.user_data.get("url") not in ("", None, url):
        return
    for key in _MENU_KEYS:
        context.user_data.pop(key, None)


async def _menu_is_current(query, context) -> bool:
    """Reject callbacks from earlier menus before touching current user_data."""
    current_id = context.user_data.get("menu_message_id")
    if current_id is None or getattr(query.message, "message_id", None) != current_id:
        await query.answer("This menu has expired — send the link again.", show_alert=True)
        return False
    user = getattr(query, "from_user", None)
    if user is not None:
        if db.is_banned(user.id):
            await query.answer("You are blocked from using this bot.", show_alert=True)
            return False
        if db.get_setting("bot_enabled", "1") != "1" and not is_admin(user.id):
            await query.answer("The bot is temporarily unavailable.", show_alert=True)
            return False
        if await missing_channels(context, user.id):
            await query.answer("Join the required channel first.", show_alert=True)
            return False
    return True


WELCOME = (
    "👋 Hey <b>{name}</b>, welcome!\n\n"
    "I grab anything you want from YouTube and send it right here:\n\n"
    "🎬 Videos &amp; Shorts — every available quality\n"
    "🎵 Audio as MP3 — tagged, with cover art\n"
    "📃 Whole playlists in one go\n"
    "📝 Subtitles — clean SRT files, or burned into the video\n"
    "🖼 Full-size thumbnails\n\n"
    "🔗 Just send me a YouTube link to get started!"
)

HELP = (
    "ℹ️ <b>How to use the bot</b>\n\n"
    "1️⃣ Send a YouTube link — video, Shorts or playlist\n"
    "2️⃣ Pick the quality you want from the menu\n"
    "3️⃣ I download it, merge audio &amp; video, and send it right here\n\n"
    "<b>More things I can do:</b>\n"
    "🎵 <b>MP3</b> — pick \"Audio only (MP3)\" to get just the sound\n"
    "📃 <b>Playlists</b> — send a playlist link and grab it all at once\n"
    "📝 <b>Subtitles</b> — download a clean SRT, or hardsub it onto the video\n"
    "🖼 <b>Thumbnail</b> — get the video's cover image in full size\n"
    "📜 <b>History</b> — your recent downloads\n"
    "👤 <b>My Account</b> — your stats and daily quota\n\n"
    "💡 <b>Good to know</b>\n"
    "⭐ marks the best pick for each resolution.\n"
    "🎬 MP4 plays everywhere; 🎞️ WEBM is often smaller, but some players "
    "can't open it."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db.upsert_user(user.id, user.username, user.first_name)
    await update.message.reply_text(
        WELCOME.format(name=_html_escape(user.first_name or "friend")),
        parse_mode="HTML",
        reply_markup=kb.main_menu(is_admin(user.id)),
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_to(update, HELP, parse_mode="HTML")


async def history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = db.get_history(update.effective_user.id, limit=10)
    if not rows:
        await reply_to(update, "📭 Nothing here yet — send me a YouTube link and start your first download!")
        return
    entries = []
    icons = {"success": "✅", "failed": "❌"}
    for r in rows:
        icon = icons.get(r["status"], "•")
        title = _html_escape(((r["title"] or "").strip() or r["url"] or "Untitled")[:45])
        when = db.to_local_display(r["created_at"])
        url = r["url"] or ""
        title_line = f'<a href="{_html_escape(url)}">{title}</a>' if url else title
        quality = _strip_codec_suffix(r["quality"] or "")
        detail = " • ".join(x for x in (_html_escape(quality), when) if x)
        entries.append(f"{icon} <b>{title_line}</b>\n   {detail}")
    text = "📜 <b>Your recent downloads</b>\n\n" + "\n\n".join(entries)
    await reply_to(update, text, parse_mode="HTML",
                   disable_web_page_preview=True)


async def account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db.upsert_user(user.id, user.username, user.first_name)
    limit = db.daily_limit_bytes()
    used = db.daily_bytes_used(user.id)
    row = db.get_user(user.id)
    total_dl = (row["download_count"] or 0) if row else 0

    lines = [
        "👤 <b>My Account</b>\n",
        f"🆔 User id: <code>{user.id}</code>",
        f"📥 Total downloads: <b>{total_dl}</b>\n",
    ]
    if limit <= 0:
        lines.append("📊 Daily quota: <b>unlimited</b>")
        lines.append(f"📦 Used today: <b>{_size_or_zero(used)}</b>")
    else:
        left = max(0, limit - used)
        lines.append(f"📊 Daily quota: <b>{dl.human_size(limit)}</b>")
        lines.append(f"📦 Used today: <b>{_size_or_zero(used)}</b>")
        lines.append(f"✅ Remaining today: <b>{dl.human_size(left)}</b>")
        lines.append(f"{_reset_line()}")
    await reply_to(update, "\n".join(lines), parse_mode="HTML")


_CODEC_SUFFIX_RE = re.compile(r"\s*\((?:avc1|vp9|av01|h264|hevc|\?)\)$",
                              re.IGNORECASE)


def _strip_codec_suffix(quality: str) -> str:
    return _CODEC_SUFFIX_RE.sub("", quality or "")


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()

    if is_admin(update.effective_user.id):
        from handlers.admin_handlers import process_admin_input
        if await process_admin_input(update, context):
            return

    if kb.menu_button_matches(text, kb.BTN_HISTORY):
        return await history(update, context)
    if kb.menu_button_matches(text, kb.BTN_ACCOUNT):
        return await account(update, context)
    if kb.menu_button_matches(text, kb.BTN_HELP):
        return await help_cmd(update, context)
    if kb.menu_button_matches(text, kb.BTN_DOWNLOAD):
        return await reply_to(
            update,
            "🔗 Send me any YouTube link — a video, Shorts or playlist — "
            "and I'll handle the rest!")
    if kb.menu_button_matches(text, kb.BTN_PANEL) and is_admin(update.effective_user.id):
        from handlers.admin_handlers import open_panel
        return await open_panel(update, context)

    user = update.effective_user
    db.upsert_user(user.id, user.username, user.first_name)

    if db.get_setting("bot_enabled", "1") != "1" and not is_admin(user.id):
        return await reply_to(update, "🛠 The bot is temporarily unavailable — please try again a little later.")

    if db.is_banned(user.id):
        return await reply_to(update, "🚫 You've been blocked from using this bot.")

    missing = await missing_channels(context, user.id)
    if missing:
        channels = db.get_force_channels()
        many = len(channels) > 1
        return await reply_to(
            update,
            f"📢 To use the bot, please join our channel{'s' if many else ''} "
            "first — then come back and tap \"✅ Check membership\".",
            reply_markup=kb.join_channels_keyboard(channels),
        )

    if not dl.is_youtube_url(text):
        return await reply_to(
            update,
            "❗️ That doesn't look like a YouTube link.\n"
            "Send me a video, Shorts or playlist link, e.g.\n"
            "https://www.youtube.com/watch?v=… or https://youtu.be/…"
        )

    if db.remaining_bytes(user.id) == 0:
        return await reply_to(update, _quota_hit_text(user.id), parse_mode="HTML")

    _clear_menu(context)
    if dl.is_playlist_url(text):
        return await _handle_playlist_link(update, context, text)

    status = await reply_to(update, "⏳ Fetching video info…")
    info = await _safe_extract(context, text, status, user)
    if info is not None:
        await _present_video(update, context, text, info, status)


async def _handle_playlist_link(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                url: str) -> None:
    status = await reply_to(update, "⏳ Fetching playlist…")
    try:
        pl = await dl.aextract_playlist(url, _playlist_limit())
    except Exception as e:
        return await status.edit_text(
            f"❌ Failed to fetch the playlist:\n<code>{_html_escape(str(e)[:200])}</code>",
            parse_mode="HTML")

    if not pl["entries"]:
        info = await _safe_extract(context, url, status, update.effective_user)
        if info is not None:
            await _present_video(update, context, url, info, status)
        return

    _clear_menu(context)
    context.user_data["url"] = url
    context.user_data["pl_entries"] = pl["entries"]
    context.user_data["pl_title"] = pl["title"]
    context.user_data["menu_message_id"] = getattr(status, "message_id", None)

    if dl.has_single_video(url):
        await status.edit_text(
            f"🔢 This link belongs to the playlist <b>{_html_escape(pl['title'])}</b> "
            f"({pl['count']} videos).\nWhat would you like to download?",
            parse_mode="HTML",
            reply_markup=kb.playlist_choice_keyboard(pl["count"]),
        )
    else:
        await status.edit_text(
            f"📃 Playlist: <b>{_html_escape(pl['title'])}</b> ({pl['count']} videos)\n"
            "Choose the quality to download them all:",
            parse_mode="HTML",
            reply_markup=kb.playlist_quality_keyboard(),
        )


def _classify_extract_error(msg: str) -> str:
    if "metadata fetch exhausted its retry budget" in msg:
        return "fetch_timeout"
    if "signed-in cookies" in msg or "make sure a signed-in" in msg:
        return "auth"
    if any(k in msg for k in ("not a bot", "unusual traffic",
                              "too many requests", "http error 429")):
        return "ip_blocked"
    if any(k in msg for k in (
            "sign in", "confirm your age", "age-restricted", "age restricted",
            "age verification", "confirm you", "members-only",
            "login required", "private video",
            "cookies are no longer valid", "account cookies")):
        return "auth"
    if "netscape" in msg or ("cookie" in msg and "malformed" in msg):
        return "cookie_file"
    if "format is not available" in msg or "no downloadable formats" in msg:
        return "formats"
    return "other"


def _classify_download_error(msg: str) -> str:
    if any(k in msg for k in ("403", "forbidden", "fragment", "connection reset",
                              "timed out", "incomplete read", "content too short",
                              "did not get any data")):
        return "stream_cut"
    return _classify_extract_error(msg)


async def _alert_admins_restricted(context: ContextTypes.DEFAULT_TYPE,
                                   url: str, kind: str, raw: str,
                                   force: bool = False) -> None:
    if not force:
        try:
            last = float(db.get_setting("cookie_alert_ts", "") or 0)
        except ValueError:
            last = 0.0
        if time.time() - last < 3600:
            return
    db.set_setting("cookie_alert_ts", str(time.time()))

    import cookies as ck
    low = raw.lower()
    ip_blocked = kind == "ip_blocked" or dl._is_ip_blocked(raw)
    rotated = "cookies are no longer valid" in low

    if kind == "fetch_timeout":
        what = "metadata fetch exceeded the retry budget"
        fix = ("Check VPS network, JavaScript runtime, proxy and PO-token "
               "provider. Increase <code>FETCH_TIMEOUT_SECONDS</code> only "
               "after investigating the underlying failure.")
    elif ip_blocked:
        what = ("YouTube challenged the SERVER'S IP (\"confirm you're not a "
                "bot\") — this is not a cookie problem")
        fix = ("Route YouTube traffic through a cleaner exit: set "
               "<code>YTDLP_PROXY</code> to a residential/uncongested proxy, "
               "or move the bot to another host. Adding more cookie accounts "
               "will <b>not</b> help — the block is on the IP, and hammering "
               "it with more sessions only risks those accounts too.")
    elif rotated:
        what = "YouTube rotated/invalidated the cookie session"
        fix = ("Export a fresh cookies.txt from a <b>private/incognito "
               "window</b> and close that window <b>without logging out</b> "
               "(logging out kills the exported session too). Upload it via "
               "Admin Panel → 🍪 Cookies and run 🧪 Test.")
    elif kind == "stream_cut":
        what = ("the video stream was cut mid-download — HTTP 403 on Google's "
                "video servers (PO-token / session enforcement)")
        pot = ck.pot_provider_status(ping=False)
        if pot["plugin"]:
            fix = ("The PO-token plugin is installed — make sure its token "
                   "service is running (🍪 panel shows its status), verify "
                   "cookies with 🧪 Test, and keep yt-dlp updated "
                   "(<code>pip install -U yt-dlp[default]</code>).")
        else:
            fix = ("<b>Install the PO Token provider</b> — the definitive fix "
                   "for downloads that die midway (README → PO Token "
                   "Provider: one pip install + one docker container). Also "
                   "verify cookies with 🧪 Test.")
    elif kind == "cookie_file":
        what = "the cookie file looks malformed"
        fix = ("Open <b>Admin Panel → 🍪 Cookies</b> to check it, or upload a "
               "fresh cookies.txt right there.")
    elif kind == "formats":
        what = "YouTube returned no downloadable formats (every player client was tried)"
        fix = ("Usually temporary. If it persists: update yt-dlp "
               "(<code>pip install -U yt-dlp[default]</code>), start the PO-token "
               "provider, and run 🧪 Test in <b>Admin Panel → 🍪 Cookies</b>.")
    elif ck.has_usable_auth():
        what = "a sign-in / age-verification wall (a signed-in account IS active)"
        fix = ("The session is valid but YouTube still refused it. Most likely "
               "the account is not <b>age/ID-verified</b>, or this region "
               "enforces verification: try an age-verified account, or set "
               "<code>YTDLP_PROXY</code> to a friendlier region. Run 🧪 Test "
               "to confirm the account itself is still healthy.")
    elif ck.is_configured():
        what = ("a sign-in / age-verification wall (cookies exist, but none is "
                "a signed-in session)")
        fix = ("The configured cookies.txt has no usable login cookies — "
               "yt-dlp needs <code>LOGIN_INFO</code> plus a "
               "<code>SAPISID</code>-family cookie. Re-export <b>while logged "
               "into YouTube</b>, including all youtube.com cookies, then "
               "upload it via Admin Panel → 🍪 Cookies.")
    else:
        what = "a sign-in / age-verification wall (no cookies configured)"
        fix = ("Upload a YouTube cookies.txt from <b>Admin Panel → 🍪 Cookies</b> "
               "(export it from a private/incognito window of a throwaway "
               "account) to enable such videos.")
    text = (
        "⚠️ <b>Restricted-video failure</b>\n"
        f"A request just failed on {what}:\n"
        f'<a href="{_html_escape(url)}">video link</a>\n'
        f"<code>{_html_escape(raw[:300])}</code>\n\n"
        f"{fix}"
    )
    for admin_id in config.ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, text, parse_mode="HTML",
                                           disable_web_page_preview=True)
        except Exception:
            pass


async def _safe_extract(context: ContextTypes.DEFAULT_TYPE, url: str, status, user):
    try:
        return await dl.aextract_info(url)
    except Exception as e:
        raw = str(e)
        kind = _classify_extract_error(raw.lower())
        db.record_download(user.id, url, "", "", 0, "failed")

        if kind == "ip_blocked":
            await status.edit_text(
                "⏳ YouTube is currently rate-limiting this server, so it "
                "refused the request.\n"
                "Please try again in a few minutes — the video itself is fine.")
        elif kind == "auth":
            await status.edit_text(
                "🔒 This video needs sign-in / age verification, and YouTube "
                "refused the request right now.\n"
                "Please try again later — or send another video.")
        elif kind == "fetch_timeout":
            await status.edit_text(
                "⏳ Fetch took too long on this server. Please try again later.")
        elif kind == "cookie_file":
            await status.edit_text(
                "⚠️ This video couldn't be fetched right now. "
                "Please try again later — or send another video.")
        elif kind == "formats":
            await status.edit_text(
                "⚠️ YouTube didn't offer any downloadable formats for this "
                "video just now — this is usually temporary. "
                "Please send the link again in a moment.")
        else:
            await status.edit_text(
                f"❌ Failed to fetch video info:\n<code>{_html_escape(raw[:200])}</code>",
                parse_mode="HTML")

        if kind in ("ip_blocked", "auth", "cookie_file", "formats", "fetch_timeout"):
            if not is_admin(user.id):
                await _alert_admins_restricted(context, url, kind, raw, force=False)
        return None


def _format_caption() -> str:
    return (
        "⭐ = best pick for that resolution\n"
        "🎬 <b>MP4</b>: plays everywhere, best for phones (recommended)\n"
        "🎞️ <b>WEBM</b>: often smaller at the same quality, but some players "
        "can't open it\n"
        "💡 Higher resolution / bitrate ⇒ larger file.\n\n"
    )


def _quality_markup(context: ContextTypes.DEFAULT_TYPE):
    options = context.user_data.get("options") or []
    if not options:
        return None
    return kb.quality_keyboard(
        options,
        has_subs=bool(context.user_data.get("sub_options")),
        hardsub_enabled=db.get_setting("hardsub_enabled", "1") == "1",
    )


async def _reject_quality(query, context: ContextTypes.DEFAULT_TYPE,
                          reason: str) -> None:
    markup = _quality_markup(context)
    base = context.user_data.get("menu_text") or ""
    text = f"{reason}\n\n{base}" if base else reason
    try:
        await edit_panel(query, text[:4096], parse_mode="HTML",
                         reply_markup=markup)
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except Exception:
            pass


async def _present_video(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         url: str, info: dict, status) -> None:
    options = dl.build_quality_options(info)
    if not options:
        await status.edit_text("❌ No downloadable quality was found.")
        return

    sub_options = subs.build_subtitle_options(info)

    context.user_data.pop("sub_choice", None)
    context.user_data.pop("sub_choice_url", None)
    context.user_data["url"] = url
    context.user_data["title"] = info.get("title", "")
    context.user_data["options"] = options
    context.user_data["sub_options"] = sub_options
    context.user_data["meta"] = {
        "uploader": info.get("uploader") or info.get("channel") or "?",
        "uploader_url": info.get("uploader_url") or info.get("channel_url") or "",
        "upload_date": info.get("upload_date") or "",
        "duration": info.get("duration"),
        "webpage_url": info.get("webpage_url") or url,
        "thumbnail": dl.get_thumbnail_url(info),
        "description": info.get("description") or "",
        "client_profile": info.get("_ytbot_client"),
        "cookie_member": info.get("_ytbot_cookie"),
    }

    info_lines: list[str] = []

    stat_bits = []
    if info.get("view_count") is not None:
        stat_bits.append(f"👁 {_fmt_count(info.get('view_count'))}")
    if info.get("like_count") is not None:
        stat_bits.append(f"👍 {_fmt_count(info.get('like_count'))}")
    if stat_bits:
        info_lines.append(" ".join(stat_bits))

    info_lines.append(f"⏱ {dl.human_duration(info.get('duration'))}")
    info_lines.append(f"👤 {_html_escape(info.get('uploader') or '?')}")

    upload_date = _fmt_upload_date(info.get("upload_date") or "")
    if upload_date and upload_date != "?":
        info_lines.append(f"🕒 {upload_date}")

    if sub_options:
        info_lines.append("📝 Subtitles are also available for this video.")

    blocks = [
        f"🎬 <b>{_html_escape(info.get('title') or 'Untitled')}</b>",
        "\n".join(info_lines),
        _quota_line(update.effective_user.id),
        f"{_format_caption()}👇 <b>Pick a quality to start the download:</b>",
    ]
    caption = "\n\n".join(blocks)
    context.user_data["menu_text"] = caption
    context.user_data["menu_message_id"] = getattr(status, "message_id", None)
    await edit_panel(
        status, caption, parse_mode="HTML",
        reply_markup=_quality_markup(context),
    )


async def on_quality(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _menu_is_current(query, context):
        return
    await query.answer()
    data = query.data.split(":", 1)[1]

    if data == "cancel":
        _clear_menu(context)
        return await query.edit_message_text("❌ Cancelled — send me another link whenever you like.")

    if data == "thumb":
        return await _send_thumbnail(update, context)

    url = context.user_data.get("url")
    options = context.user_data.get("options")
    if not url or not options:
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")

    try:
        opt = options[int(data)]
    except (ValueError, IndexError):
        return await query.edit_message_text("⚠️ That button isn't valid anymore — please send the link again.")

    max_mb, api_capped = _effective_limit_mb()
    if opt["filesize"] and opt["filesize"] > max_mb * 1024 * 1024:
        return await _reject_quality(
            query, context,
            f"⛔️ <b>{_html_escape(opt.get('short') or opt['label'])}</b> is "
            f"~{dl.human_size_ceil(opt['filesize'])} — over the {max_mb} MB "
            f"limit{_cap_note(api_capped)}.\n"
            f"👇 Pick a smaller quality below.")

    remaining = db.remaining_bytes(update.effective_user.id)
    if remaining == 0:
        return await _reject_quality(
            query, context, _quota_hit_text(update.effective_user.id))
    if remaining > 0 and opt["filesize"] and opt["filesize"] > remaining:
        return await _reject_quality(
            query, context,
            f"⛔️ <b>{_html_escape(opt.get('short') or opt['label'])}</b> "
            f"(~{dl.human_size(opt['filesize'])}) is more than your remaining "
            f"daily quota ({dl.human_size(remaining)}).\n"
            f"{_reset_line()}\n"
            f"👇 Pick a smaller quality below.")

    job = _snapshot_job(context, opt)
    await _download_and_send(update, context, job, query.message)


async def _download_and_send(update: Update, context: ContextTypes.DEFAULT_TYPE,
                             job: Job, message) -> None:
    async with _user_lock(update.effective_user.id):
        query = getattr(update, "callback_query", None)
        if query is not None and not await _menu_is_current(query, context):
            return
        _clear_menu(context, job.url)
        await _download_and_send_locked(update, context, job, message)


async def _download_and_send_locked(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                    job: Job, message) -> None:
    user = update.effective_user
    url = job.url
    title = job.title
    opt = job.opt
    is_audio = job.is_audio

    cache_key = job.cache_key
    cached = db.find_cached_file(url, cache_key)
    if cached and cached["file_id"]:
        cached_size = int(cached["filesize"] or 0)
        remaining_cached = db.remaining_bytes(user.id)
        if remaining_cached >= 0 and cached_size > remaining_cached:
            await edit_panel(message, _quota_hit_text(user.id), parse_mode="HTML")
            return
        try:
            action = ChatAction.UPLOAD_VOICE if is_audio else ChatAction.UPLOAD_VIDEO
            await context.bot.send_chat_action(user.id, action)
            caption = _user_caption(job, cached["filesize"] or 0)
            if is_audio:
                sent = await context.bot.send_audio(
                    chat_id=user.id, audio=cached["file_id"], caption=caption, parse_mode="HTML"
                )
            else:
                sent = await context.bot.send_video(
                    chat_id=user.id, video=cached["file_id"], caption=caption, parse_mode="HTML"
                )
            await edit_panel(message, "✅ Done — enjoy! Send me another link whenever you like.")
            db.record_download(user.id, url, title, cache_key, cached["filesize"] or 0,
                               "success", file_id=cached["file_id"],
                               archive_chat=cached["archive_chat_id"],
                               archive_msg=cached["archive_msg_id"])
            await _send_description(context, user.id, job, sent.message_id)
            _clear_menu(context, url)
            return
        except Exception as e:
            log.warning("Failed to send cached file_id %s: %s", cached["file_id"], e)

    steps = (["Download audio", "Convert to MP3", "Upload"] if is_audio
             else ["Download video", "Merge audio & video", "Upload"])
    status = StatusBar(message, steps)

    try:
        filepath, cover = await _run_download(job, user.id, opt["key"], status, 0,
                                              merge_step=1, height=opt.get("height", 0))
    except Exception as e:
        db.record_download(user.id, url, title, opt["label"], 0, "failed")
        raw = str(e)
        kind = _classify_download_error(raw.lower())
        if kind == "stream_cut":
            await status.finish(
                "⚠️ YouTube cut the connection partway through this download — "
                "that can happen on restricted videos.\n"
                "Please try again in a moment.")
        elif kind == "ip_blocked":
            await status.finish(
                "⏳ YouTube is currently rate-limiting this server, so the "
                "download was refused.\nPlease try again in a few minutes — "
                "the video itself is fine.")
        elif kind == "auth":
            await status.finish(
                "🔒 This video needs sign-in / age verification, and YouTube "
                "refused the download.\nPlease try again later — or send "
                "another video.")
        else:
            await status.finish(f"❌ Download failed:\n<code>{_html_escape(raw[:200])}</code>")
        if kind in ("stream_cut", "ip_blocked", "auth", "formats", "cookie_file"):
            if not is_admin(user.id):
                await _alert_admins_restricted(context, url, kind, raw, force=False)
        return

    size = os.path.getsize(filepath) if filepath and os.path.exists(filepath) else 0
    max_mb, api_capped = _effective_limit_mb()
    if size > max_mb * 1024 * 1024:
        _cleanup(filepath)
        _cleanup(cover)
        db.record_download(user.id, url, title, opt["label"], size, "failed")
        await status.finish(f"⛔️ The final file came out at {dl.human_size(size)}, which is over the "
                            f"{max_mb} MB limit{_cap_note(api_capped)}. Please pick a smaller quality.")
        return

    remaining_now = db.remaining_bytes(user.id)
    if remaining_now >= 0 and size > remaining_now:
        _cleanup(filepath)
        _cleanup(cover)
        db.record_download(user.id, url, title, opt["label"], size, "failed")
        await status.finish(
            f"⛔️ That file is {dl.human_size(size)}, but only "
            f"{dl.human_size(remaining_now)} of your daily quota is left.\n"
            f"Pick a smaller quality, or wait for the reset.\n{_reset_line()}")
        return

    await status.step(2, "Uploading to Telegram…")
    uploader_name = job.uploader
    up_state: dict = {}
    try:
        action = ChatAction.UPLOAD_VOICE if is_audio else ChatAction.UPLOAD_VIDEO
        await context.bot.send_chat_action(user.id, action)
        caption = _user_caption(job, size)
        if is_audio:
            sent = await _run_with_progress(
                status, up_state, _upload_detail,
                _send_audio_file(context, user.id, filepath, cover, caption,
                                 _media_filename(title, uploader_name, "mp3"),
                                 title, uploader_name, up_state))
        else:
            sent = await _run_with_progress(
                status, up_state, _upload_detail,
                _send_video_file(context, user.id, filepath, cover, caption,
                                 _media_filename(title, uploader_name, "mp4"),
                                 up_state))
        media = (getattr(sent, "video", None) or getattr(sent, "audio", None)
                 or getattr(sent, "document", None)) if sent else None
        file_id = media.file_id if media else None
        row_id = db.record_download(user.id, url, title, cache_key, size, "success",
                                    file_id=file_id)
        await status.finish("✅ Done — enjoy! Send me another link whenever you like.")
        archive_ref = await _archive(context, user, sent, job, size)
        if archive_ref:
            db.set_download_archive(row_id, archive_ref[0], archive_ref[1])
        await _send_description(context, user.id, job,
                                sent.message_id if sent else None)
    except Exception as e:
        db.record_download(user.id, url, title, opt["label"], size, "failed")
        await status.finish(f"❌ Upload failed:\n<code>{_html_escape(str(e)[:200])}</code>")
    finally:
        _cleanup(filepath)
        _cleanup(cover)
        _clear_menu(context, url)


def _playlist_limit() -> int:
    try:
        return int(db.get_setting("playlist_limit", str(config.DEFAULT_PLAYLIST_LIMIT)))
    except ValueError:
        return config.DEFAULT_PLAYLIST_LIMIT


async def on_playlist_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _menu_is_current(query, context):
        return
    await query.answer()
    choice = query.data.split(":", 1)[1]
    url = context.user_data.get("url")
    if not url:
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")

    if choice == "single":
        await edit_panel(query, "⏳ Fetching video info…")
        info = await _safe_extract(context, url, query.message, update.effective_user)
        if info is not None:
            await _present_video(update, context, url, info, query.message)
        return

    if not context.user_data.get("pl_entries"):
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")
    await query.edit_message_text(
        f"📃 Playlist: <b>{_html_escape(context.user_data.get('pl_title', ''))}</b> "
        f"({len(context.user_data['pl_entries'])} videos)\n"
        "Choose the quality to download them all:",
        parse_mode="HTML",
        reply_markup=kb.playlist_quality_keyboard(),
    )


async def on_playlist_quality(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    async with _user_lock(update.effective_user.id):
        if not await _menu_is_current(update.callback_query, context):
            return
        await _on_playlist_quality_locked(update, context)


async def _on_playlist_quality_locked(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _menu_is_current(query, context):
        return
    await query.answer()
    res_key = query.data.split(":", 1)[1]
    entries = context.user_data.get("pl_entries")
    if not entries:
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")
    entries = list(entries)
    _clear_menu(context)

    user = update.effective_user
    label = dl.RES_LABELS.get(res_key, res_key)
    is_audio = res_key == "mp3"
    total = len(entries)
    max_mb, api_capped = _effective_limit_mb()

    await query.edit_message_text(
        f"📃 Downloading {total} videos at <b>{label}</b>.\n"
        "Each one is sent as soon as it's ready.", parse_mode="HTML")

    ok = failed = 0
    for i, entry in enumerate(entries, 1):
        if i > 1:
            await asyncio.sleep(5)
        title = entry.get("title") or "Untitled"

        if db.remaining_bytes(user.id) == 0:
            await context.bot.send_message(
                user.id,
                f"⏹ Stopped at {i - 1}/{total} — daily quota reached.\n{_reset_line()}",
                parse_mode="HTML")
            break

        anchor = await context.bot.send_message(
            user.id, f"[{i}/{total}] {title[:60]}")

        cached = db.find_cached_file(entry["url"], label)
        if cached and cached["file_id"]:
            remaining_cached = db.remaining_bytes(user.id)
            if remaining_cached >= 0 and (cached["filesize"] or 0) > remaining_cached:
                await anchor.edit_text(f"[{i}/{total}] ⛔️ Daily quota exceeded.")
                failed += 1
                continue
            try:
                await _send_playlist_cached(
                    context, user.id, cached["file_id"], title, label,
                    cached["filesize"] or 0, is_audio, i, total)
                db.record_download(user.id, entry["url"], title, label,
                                   cached["filesize"] or 0, "success",
                                   file_id=cached["file_id"])
                await anchor.edit_text(f"[{i}/{total}] ✅ {title[:50]}")
                ok += 1
                continue
            except Exception as e:
                log.warning("cached playlist send failed (%s); downloading fresh", e)

        steps = (["Download audio", "Convert to MP3", "Upload"] if is_audio
                 else ["Download video", "Merge audio & video", "Upload"])
        status = StatusBar(anchor, steps)

        filepath = cover = None
        try:
            filepath, cover = await _run_download(
                None, user.id, res_key, status, 0,
                merge_step=1, resolution=True, url=entry["url"])

            size = os.path.getsize(filepath) if filepath and os.path.exists(filepath) else 0
            if size > max_mb * 1024 * 1024:
                db.record_download(user.id, entry["url"], title, label, size, "failed")
                await status.finish(
                    f"[{i}/{total}] ⛔️ {_html_escape(title[:50])} — "
                    f"too large ({dl.human_size(size)}){_cap_note(api_capped)}.")
                failed += 1
                continue

            left = db.remaining_bytes(user.id)
            if left >= 0 and size > left:
                db.record_download(user.id, entry["url"], title, label, size, "failed")
                await status.finish(
                    f"[{i}/{total}] ⛔️ {_html_escape(title[:50])} — "
                    f"{dl.human_size(size)} exceeds the {dl.human_size(left)} "
                    f"left of your daily quota.")
                failed += 1
                continue

            await status.step(2, "Uploading to Telegram…")
            up_state: dict = {}
            sent = await _run_with_progress(
                status, up_state, _upload_detail,
                _send_playlist_file(context, user.id, filepath, cover,
                                    title, label, size, is_audio, i, total,
                                    up_state))
            media = (getattr(sent, "video", None) or getattr(sent, "audio", None)
                     or getattr(sent, "document", None))
            db.record_download(user.id, entry["url"], title, label, size, "success",
                               file_id=media.file_id if media else None)
            await status.finish(f"[{i}/{total}] ✅ {_html_escape(title[:50])}")
            ok += 1
        except Exception as e:
            db.record_download(user.id, entry["url"], title, label, 0, "failed")
            await status.finish(
                f"[{i}/{total}] ❌ {_html_escape(title[:50])}\n<code>{_html_escape(str(e)[:150])}</code>")
            failed += 1
        finally:
            _cleanup(filepath)
            _cleanup(cover)

    summary = f"🎉 Playlist finished — ✅ {ok} sent"
    if failed:
        summary += f", ❌ {failed} failed"
    await context.bot.send_message(user.id, summary + ".")
    if context.user_data.get("pl_entries") is entries:
        _clear_menu(context)


def _playlist_caption(title: str, label: str, size: int, is_audio: bool,
                      index: int = 0, total: int = 0) -> str:
    head = "🎵" if is_audio else "🎬"
    counter = f"🔢 <b>{index}/{total}</b>\n" if total else ""
    return (
        f"{counter}"
        f"{head} <b>{_html_escape(title)[:200]}</b>\n"
        "\n"
        f"🎚 Quality: {_html_escape(label)}\n"
        f"📦 Size: {dl.human_size(size)}\n"
        "\n"
        f"Received by {_bot_username()}"
    )


async def _send_playlist_file(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                               filepath: str, cover: str | None, title: str,
                               label: str, size: int, is_audio: bool,
                               index: int = 0, total: int = 0,
                               up_state: dict | None = None):
    action = ChatAction.UPLOAD_VOICE if is_audio else ChatAction.UPLOAD_VIDEO
    await context.bot.send_chat_action(chat_id, action)
    caption = _playlist_caption(title, label, size, is_audio, index, total)
    fname = _media_filename(title, "", "mp3" if is_audio else "mp4")
    if is_audio:
        return await _send_audio_file(context, chat_id, filepath, cover, caption,
                                      fname, title, "", up_state)
    return await _send_video_file(context, chat_id, filepath, cover, caption,
                                  fname, up_state)


async def _send_playlist_cached(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                                file_id: str, title: str, label: str, size: int,
                                is_audio: bool, index: int, total: int):
    action = ChatAction.UPLOAD_VOICE if is_audio else ChatAction.UPLOAD_VIDEO
    await context.bot.send_chat_action(chat_id, action)
    caption = _playlist_caption(title, label, size, is_audio, index, total)
    if is_audio:
        return await context.bot.send_audio(
            chat_id=chat_id, audio=file_id, caption=caption, parse_mode="HTML")
    return await context.bot.send_video(
        chat_id=chat_id, video=file_id, caption=caption, parse_mode="HTML")


def _fmt_upload_date(raw: str) -> str:
    if raw and len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return raw or "?"


def _fmt_count(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "?"
    for threshold, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= threshold:
            value = f"{n / threshold:.1f}".rstrip("0").rstrip(".")
            return f"{value}{suffix}"
    return str(n)


def _fmt_hms(seconds) -> str:
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _effective_limit_mb() -> tuple[int, bool]:
    try:
        configured = int(db.get_setting("max_filesize_mb", "2000"))
    except ValueError:
        configured = 2000
    if not config.LOCAL_MODE and configured > dl.TELEGRAM_CLOUD_UPLOAD_CAP_MB:
        return dl.TELEGRAM_CLOUD_UPLOAD_CAP_MB, True
    if config.LOCAL_MODE and configured > dl.TELEGRAM_LOCAL_UPLOAD_CAP_MB:
        return dl.TELEGRAM_LOCAL_UPLOAD_CAP_MB, True
    return configured, False


def _cap_note(api_capped: bool) -> str:
    if not api_capped:
        return ""
    if config.LOCAL_MODE:
        return " (Telegram's 2 GB hard limit for bots)"
    return (" (Telegram's 50 MB bot-upload cap — a Local Bot API server raises "
            "it to 2 GB)")


def _upload_detail(state: dict) -> str:
    total = state.get("total") or 0
    done = state.get("done") or 0
    if not total:
        return "📤 Preparing upload…"
    if done >= total:
        return "📤 Data sent — waiting for Telegram to finalize…"
    pct = min(99.9, max(0.0, done / total * 100))
    parts = [f"<code>[{_bar(pct)}] {pct:.1f}%</code>"]
    if state.get("last_progress") and time.monotonic() - state["last_progress"] < 3:
        if state.get("speed"):
            parts.append(f"🚀 <code>{dl.human_size(state['speed'])}/s</code>")
        if state.get("eta") is not None and state.get("speed"):
            parts.append(f"⏳ <code>~{_fmt_hms(state['eta'])} left</code>")
    parts.append(f"📤 <code>{dl.human_size(done)} / {dl.human_size(total)}</code>")
    return "\n".join(parts)


def _hardsub_detail(state: dict) -> str:
    pct = state.get("percent")
    parts = ([f"<code>[{_bar(pct)}] {pct:.1f}%</code>"] if pct is not None
             else ["🔥 Encoding subtitles…"])
    if state.get("encoded_seconds") and pct is None:
        parts.append(f"🎞 <code>{_fmt_hms(state['encoded_seconds'])} encoded</code>")
    if state.get("last_progress") and time.monotonic() - state["last_progress"] < 3:
        if state.get("speed_x"):
            parts.append(f"⚡ <code>{state['speed_x']:.1f}x</code>")
        if state.get("eta") is not None and pct is not None and pct < 100:
            parts.append(f"⏳ <code>~{_fmt_hms(state['eta'])} left</code>")
    return "\n".join(parts)


async def _run_with_progress(status: StatusBar, state: dict, formatter, coro):
    async def _updater():
        while True:
            await asyncio.sleep(1.0)
            try:
                await status.update_detail(formatter(state))
            except Exception:
                pass

    task = asyncio.create_task(_updater())
    try:
        return await coro
    finally:
        task.cancel()


def _upload_timeout(path: str) -> int:
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return max(600, int(size / (64 * 1024)))


async def _send_video_file(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                           filepath: str, cover: str | None, caption: str,
                           filename: str, up_state: dict | None = None):
    probe = await asyncio.to_thread(dl.probe_media, filepath)
    if up_state is not None:
        try:
            return await uploader.send_media_with_progress(
                context.bot, chat_id, "sendVideo", "video", filepath, filename,
                "video/mp4", up_state,
                params={
                    "duration": probe["duration"] or None,
                    "width": probe["width"] or None,
                    "height": probe["height"] or None,
                    "supports_streaming": True,
                },
                thumbnail=cover, caption=caption)
        except Exception:
            # The server might have received the media even when the reply was lost.
            # A second upload would duplicate the message; surface the error.
            raise
    timeout = _upload_timeout(filepath)
    cover_f = open(cover, "rb") if cover and os.path.exists(cover) else None
    try:
        with open(filepath, "rb") as f:
            return await context.bot.send_video(
                chat_id=chat_id, video=f, thumbnail=cover_f, filename=filename,
                duration=probe["duration"] or None,
                width=probe["width"] or None,
                height=probe["height"] or None,
                caption=caption, parse_mode="HTML", supports_streaming=True,
                read_timeout=timeout, write_timeout=timeout)
    finally:
        if cover_f:
            cover_f.close()


async def _send_audio_file(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                           filepath: str, cover: str | None, caption: str,
                           filename: str, title: str, performer: str,
                           up_state: dict | None = None):
    if up_state is not None:
        try:
            return await uploader.send_media_with_progress(
                context.bot, chat_id, "sendAudio", "audio", filepath, filename,
                "audio/mpeg", up_state,
                params={
                    "title": title[:60] or None,
                    "performer": performer or None,
                },
                thumbnail=cover, caption=caption)
        except Exception:
            # The server might have received the media even when the reply was lost.
            # A second upload would duplicate the message; surface the error.
            raise
    timeout = _upload_timeout(filepath)
    cover_f = open(cover, "rb") if cover and os.path.exists(cover) else None
    try:
        with open(filepath, "rb") as f:
            return await context.bot.send_audio(
                chat_id=chat_id, audio=f, filename=filename,
                title=title[:60] or None, performer=(performer or None),
                thumbnail=cover_f, caption=caption, parse_mode="HTML",
                read_timeout=timeout, write_timeout=timeout)
    finally:
        if cover_f:
            cover_f.close()


def _fmt_wait(seconds: int) -> str:
    h, rem = divmod(max(0, seconds), 3600)
    m = rem // 60
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


def _reset_line() -> str:
    return f"🕛 Resets in {_fmt_wait(db.seconds_until_tehran_midnight())} (00:00 Tehran)."


def _size_or_zero(n: int) -> str:
    return dl.human_size(n) if n else "0 B"


def _quota_line(user_id: int) -> str:
    used = db.daily_bytes_used(user_id)
    limit = db.daily_limit_bytes()
    if limit <= 0:
        return f"📊 <b>Today used: {_size_or_zero(used)}</b> (daily quota: unlimited)"
    left = max(0, limit - used)
    return (f"📊 <b>Today used: {_size_or_zero(used)}</b> "
            f"(left {dl.human_size(left)} of {dl.human_size(limit)})")


def _quota_hit_text(user_id: int) -> str:
    used = db.daily_bytes_used(user_id)
    limit = db.daily_limit_bytes()
    return (
        "📅 <b>Daily limit reached</b>\n"
        f"You've used {dl.human_size(used)} of {dl.human_size(limit)} today.\n"
        f"{_reset_line()}"
    )


def _bot_username() -> str:
    return db.get_setting("bot_username", "") or "@StanYtDownloaderbot"


def _archive_chat_id(channel: str) -> int | str | None:
    if not channel:
        return None
    if channel.lstrip("-").isdigit():
        return int(channel)
    return channel


def _html_escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_RLM = "\u200f"
_LRM = "\u200e"
_RTL_CHAR_RE = re.compile(
    r"[\u0590-\u05FF\u0600-\u06FF\u0700-\u074F\u0750-\u077F"
    r"\u08A0-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]"
)
_STRONG_LTR_RE = re.compile(r"[A-Za-z]")


def _bidi_mark_lines(text: str) -> str:
    out = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        rtl = _RTL_CHAR_RE.search(stripped)
        ltr = _STRONG_LTR_RE.search(stripped)
        if rtl and (not ltr or rtl.start() < ltr.start()):
            out.append(_RLM + line)
        else:
            out.append(_LRM + line)
    return "\n".join(out)


def _clean_description(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"#[^\s#]+", "", text)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _description_messages(desc: str) -> list[str]:
    body = _bidi_mark_lines(_html_escape(desc))
    header = "📄 <b>Description</b>\n"
    footer = f"\n\nReceived by {_html_escape(_bot_username())}"
    budget = 3500
    chunks, cur = [], ""
    for line in body.split("\n"):
        if len(cur) + len(line) + 1 > budget:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    out = []
    for i, ch in enumerate(chunks):
        head = header if i == 0 else ""
        foot = footer if i == len(chunks) - 1 else ""
        out.append(f"{head}<blockquote expandable>{ch.strip()}</blockquote>{foot}")
    return out


def _user_caption(job: Job, size: int) -> str:
    meta = job.meta
    opt = job.opt
    hardsub_lang = job.hardsub_lang
    title = _html_escape(job.title or "Untitled")[:200]
    quality = _html_escape(opt.get("short") or opt.get("label") or "?")
    uploader = _html_escape(meta.get("uploader") or "?")
    uploader_url = meta.get("uploader_url") or ""
    channel = (f'<a href="{uploader_url}">{uploader}</a>' if uploader_url else uploader)
    video_url = job.webpage_url
    head = "🎵" if job.is_audio else "🎬"

    lines = [f"{head} <b>{title}</b>", ""]
    if hardsub_lang:
        lines.append(f"🔥 Hardsub ({_html_escape(hardsub_lang)})")
    lines += [
        f"🎚 Quality: {quality}",
        f"📦 Size: {dl.human_size(size)}",
        f"📺 Channel: {channel}",
        f"🕒 Uploaded: {_fmt_upload_date(meta.get('upload_date', ''))}",
    ]
    if video_url:
        lines.append("")
        lines.append(f'🔗 <b><a href="{_html_escape(video_url)}">Watch on YouTube</a></b>')
    lines += ["", f"Received by {_bot_username()}"]
    return "\n".join(lines)


async def _send_description(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                            job: Job, reply_to_id: int | None = None) -> None:
    from telegram import ReplyParameters
    desc = _clean_description(job.description)
    if not desc:
        return
    reply_params = (ReplyParameters(message_id=reply_to_id,
                                    allow_sending_without_reply=True)
                    if reply_to_id else None)
    for msg in _description_messages(desc):
        try:
            await context.bot.send_message(
                chat_id=chat_id, text=msg, parse_mode="HTML",
                disable_web_page_preview=True,
                reply_parameters=reply_params)
        except Exception:
            log.exception("failed to send description message")
        reply_params = None


async def _archive(context: ContextTypes.DEFAULT_TYPE, user, sent, job: Job, size: int,
                   head: str = "") -> None:
    raw = db.get_setting("archive_channel", "").strip()
    channel = _archive_chat_id(raw)
    if not channel or sent is None:
        return None
    meta = job.meta
    opt = job.opt
    hardsub_lang = job.hardsub_lang
    head = head or ("🎵" if job.is_audio else "🎬")
    title = _html_escape((job.title or "Untitled")[:160])
    uname = _html_escape((user.username or "—")[:80])
    fname = _html_escape((user.first_name or "—")[:80])
    uploader = _html_escape((meta.get("uploader") or "?")[:80])
    uploader_url = html.escape((meta.get("uploader_url") or "")[:180], quote=True)
    channel_link = (f'<a href="{uploader_url}">{uploader}</a>' if uploader_url else uploader)
    webpage = html.escape((job.webpage_url or "")[:180], quote=True)
    lines = [f"{head} <b>{title}</b>", ""]
    if hardsub_lang:
        lines.append(f"🔥 Hardsub ({_html_escape(hardsub_lang[:30])})")
    lines += [
        f"📐 Quality: {_html_escape(str(opt.get('label') or '?')[:80])}",
        f"📦 Size: {dl.human_size(size)}",
        f"📺 YouTube channel: {channel_link}",
        f"🔗 <a href=\"{webpage}\">Source link</a>",
        "",
        "👤 <b>Requested by</b>",
        f"   Name: {fname}",
        f"   Username: @{uname}",
        f"   User id: <code>{user.id}</code>",
        f"🕒 At: {db.now_tehran_str()}",
    ]
    caption = "\n".join(lines)
    if len(caption) > 1000:
        lines[0] = f"{head} <b>{_html_escape((job.title or 'Untitled')[:60])}</b>"
        caption = "\n".join(lines)
    if len(caption) > 1024:
        # Optional metadata is removed, never a slice through an HTML tag.
        lines = [lines[0], f"📦 Size: {dl.human_size(size)}", lines[-1]]
        caption = "\n".join(lines)

    file_id = None
    media_kind = None
    if getattr(sent, "video", None):
        file_id, media_kind = sent.video.file_id, "video"
    elif getattr(sent, "audio", None):
        file_id, media_kind = sent.audio.file_id, "audio"
    elif getattr(sent, "document", None):
        file_id, media_kind = sent.document.file_id, "document"

    async def _send_by_file_id():
        if media_kind == "video":
            return await context.bot.send_video(chat_id=channel, video=file_id,
                                                caption=caption, parse_mode="HTML")
        if media_kind == "audio":
            return await context.bot.send_audio(chat_id=channel, audio=file_id,
                                                caption=caption, parse_mode="HTML")
        if media_kind == "document":
            return await context.bot.send_document(chat_id=channel, document=file_id,
                                                   caption=caption, parse_mode="HTML")
        raise RuntimeError("no file_id on the delivered message")

    posted = None
    posted_copy = None
    try:
        if file_id:
            posted = await _send_by_file_id()
        else:
            posted_copy = await context.bot.copy_message(
                chat_id=channel, from_chat_id=user.id, message_id=sent.message_id,
                caption=caption, parse_mode="HTML")
    except Exception as e:
        try:
            posted_copy = await context.bot.copy_message(
                chat_id=channel, from_chat_id=user.id, message_id=sent.message_id,
                caption=caption, parse_mode="HTML")
        except Exception as e2:
            log.exception("Failed to archive download to channel %s", channel)
            await _warn_admins_archive(context, raw, e2 or e)
            return None

    try:
        if posted is not None and getattr(posted, "chat", None):
            return str(posted.chat.id), int(posted.message_id)
        if posted_copy is not None:
            if isinstance(channel, int):
                return str(channel), int(posted_copy.message_id)
            chat = await context.bot.get_chat(channel)
            return str(chat.id), int(posted_copy.message_id)
    except Exception as e:
        log.info("archived, but couldn't resolve the copy's chat id: %s", e)
    return None


async def _warn_admins_archive(context: ContextTypes.DEFAULT_TYPE, channel: str,
                               error: Exception) -> None:
    msg = (
        "⚠️ <b>Archive failed</b>\n"
        f"Couldn't post to archive channel <code>{_html_escape(channel)}</code>.\n"
        f"<code>{_html_escape(str(error)[:200])}</code>\n\n"
        "Check that:\n"
        "• the bot is an <b>admin</b> in that channel with <b>Post messages</b>\n"
        "• the id is correct (channel ids start with <code>-100</code>)\n"
        "• for a private channel use its numeric id, not @username"
    )
    for admin_id in config.ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, msg, parse_mode="HTML",
                                           disable_web_page_preview=True)
        except Exception:
            pass


def _fetch_bytes(url: str) -> bytes | None:
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except Exception as e:
        log.warning("thumbnail fetch failed: %s", e)
        return None


async def _send_thumbnail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    import io
    chat_id = update.effective_user.id
    meta = dict(context.user_data.get("meta", {}) or {})
    url = meta.get("thumbnail")
    if not url:
        return await context.bot.send_message(chat_id, "❌ No thumbnail available for this video.")

    title = context.user_data.get("title", "") or ""
    uploader = meta.get("uploader", "")
    video_url = meta.get("webpage_url") or context.user_data.get("url", "")

    data = await asyncio.to_thread(_fetch_bytes, url)
    if not data:
        return await context.bot.send_message(
            chat_id, "❌ Couldn't fetch the thumbnail. Please try again.")

    link = f'\n🔗 <a href="{_html_escape(video_url)}">Watch on YouTube</a>' if video_url else ""
    caption = f"🖼 <b>Thumbnail</b>\n🎬 {_html_escape(title)[:180]}{link}"
    try:
        await context.bot.send_photo(
            chat_id=chat_id, photo=io.BytesIO(data),
            caption=caption, parse_mode="HTML")
        await context.bot.send_document(
            chat_id=chat_id, document=io.BytesIO(data),
            filename=_media_filename(title, uploader, "jpg"))
    except Exception as e:
        log.warning("thumbnail send failed: %s", e)
        await context.bot.send_message(
            chat_id, f"❌ Failed to send the thumbnail:\n<code>{_html_escape(str(e)[:200])}</code>",
            parse_mode="HTML")


async def _run_download(job: "Job | None", user_id: int,
                        quality_key: str, status: StatusBar, dl_step: int,
                        merge_step: int | None = None,
                        resolution: bool = False,
                        height: int = 0,
                        url: str = "") -> tuple[str, str | None]:
    os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
    outtmpl = os.path.join(config.DOWNLOAD_DIR, f"{user_id}_{uuid.uuid4().hex[:8]}.%(ext)s")
    state = {"percent": None, "speed": 0, "eta": None, "stage": "starting"}
    stop = {"done": False}
    url = (job.url if job else "") or url
    client = job.client_profile if job else None
    cookie_member = job.cookie_member if job else None

    if dl.slot_busy():
        await status.update_detail(
            f"⏳ All slots are busy — you're in the queue (position {dl.queue_position()}).\n"
            "Your download will start automatically.")

    async with dl.download_slot():
        await status.step(dl_step, _progress_detail(state))

        async def updater():
            advanced = False
            while not stop["done"]:
                if merge_step is not None and state.get("stage") == "processing" and not advanced:
                    advanced = True
                    await status.step(merge_step, "Processing / merging…")
                elif state.get("stage") == "downloading":
                    if advanced:
                        advanced = False
                        await status.step(dl_step, _progress_detail(state))
                    else:
                        await status.update_detail(_progress_detail(state))
                elif not advanced:
                    await status.update_detail(_progress_detail(state))
                await asyncio.sleep(1.0)

        task = asyncio.create_task(updater())
        try:
            if resolution:
                return await dl.adownload_resolution(url, quality_key, outtmpl, state)
            return await dl.adownload(url, quality_key, outtmpl, state,
                                      client=client, height=height,
                                      cookie_member=cookie_member)
        except BaseException:
            import glob as _glob
            base = outtmpl.replace(".%(ext)s", "")
            for leftover in _glob.glob(_glob.escape(base) + ".*"):
                _cleanup(leftover)
            raise
        finally:
            stop["done"] = True
            task.cancel()


def _progress_detail(state: dict) -> str:
    stage = state.get("stage")
    if stage == "retrying":
        return "↻ Retrying another source…"
    if stage == "preparing":
        return "⏳ Preparing the next stream…"
    if stage == "processing":
        return "⚙️ Processing media…"
    pct = state.get("percent")
    if pct is None:
        parts = ["⬇️ Downloading…" if stage == "downloading" else "⏳ Connecting to YouTube…"]
    else:
        pct = min(99.9, max(0.0, pct))
        parts = [f"<code>[{_bar(pct)}] {pct:.1f}%</code>"]
    if state.get("last_progress") and time.monotonic() - state["last_progress"] < 3:
        if state.get("speed"):
            parts.append(f"🚀 <code>{dl.human_size(state['speed'])}/s</code>")
        if state.get("eta") is not None and state.get("speed"):
            parts.append(f"⏳ <code>~{_fmt_hms(state['eta'])} left</code>")
    if state.get("done"):
        size = dl.human_size(state["done"])
        parts.append(f"⬇️ <code>{size}" +
                     (f" / {dl.human_size(state['total'])}" if state.get("total") else "") + "</code>")
    return "\n".join(parts)


def _bar(percent: float, width: int = 12) -> str:
    filled = max(0, min(width, int(width * percent / 100)))
    return "█" * filled + "░" * (width - filled)


def _cleanup(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


async def on_check_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    missing = await missing_channels(context, update.effective_user.id)
    if not missing:
        await query.answer("✅ Membership confirmed — welcome!", show_alert=True)
        await query.edit_message_text("✅ Welcome aboard! Now send me a YouTube link. 🔗")
    else:
        note = ""
        if len(missing) > 1:
            note = f" ({len(missing)} channels left)"
        elif missing[0].get("title"):
            note = f" ({missing[0]['title'][:40]})"
        await query.answer(
            f"❗️ You are not a member of the channel yet. Please join.{note}",
            show_alert=True)


async def on_subtitle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _menu_is_current(query, context):
        return
    mode = query.data.split(":", 1)[1]
    if mode == "hard" and db.get_setting("hardsub_enabled", "1") != "1":
        return await query.answer(
            "🔥 Hardsub is currently turned off by the admin.", show_alert=True)
    await query.answer()
    sub_options = context.user_data.get("sub_options")
    if not sub_options:
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")
    title = ("📝 Choose the subtitle language:" if mode == "srt"
             else "🔥 Choose the subtitle language for hardsub:")
    await edit_panel(query, title, reply_markup=kb.subtitle_lang_keyboard(sub_options, mode))


async def on_subtitle_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _menu_is_current(query, context):
        return
    await query.answer()
    _, mode, idx = query.data.split(":")
    sub_options = context.user_data.get("sub_options")
    if not sub_options:
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")
    try:
        sub_opt = sub_options[int(idx)]
    except (ValueError, IndexError):
        return await query.edit_message_text("⚠️ That button isn't valid anymore — please send the link again.")

    if mode == "srt":
        await _send_srt(update, context, sub_opt, query.message)
    else:
        context.user_data["sub_choice"] = sub_opt
        context.user_data["sub_choice_url"] = context.user_data.get("url")
        options = context.user_data.get("options", [])
        await edit_panel(
            query,
            f"{_format_caption()}"
            "🎬 Now choose the video quality for hardsub:",
            reply_markup=kb.quality_keyboard(options, prefix="hq"),
            parse_mode="HTML"
        )


async def _send_srt(update: Update, context: ContextTypes.DEFAULT_TYPE,
                    sub_opt: dict, message) -> None:
    user = update.effective_user
    if not context.user_data.get("url"):
        return await message.edit_text("⚠️ This menu has expired — just send the link again. 🔗")
    job = _snapshot_job(context, {"key": "s:srt", "label": f"Subtitle SRT ({sub_opt['code']})",
                                  "short": f"SRT {sub_opt['code']}", "vcodec": "srt"},
                        sub_opt=sub_opt)
    url = job.url
    title = job.title

    quality_label = f"Subtitle SRT ({sub_opt['code']})"

    cached = db.find_cached_file(url, quality_label)
    if cached and cached["file_id"]:
        try:
            await context.bot.send_chat_action(user.id, ChatAction.UPLOAD_DOCUMENT)
            fname = _safe_name(title) + f".{sub_opt['code']}.srt"
            video_url = job.webpage_url
            link = f'\n🔗 <a href="{_html_escape(video_url)}">Watch on YouTube</a>' if video_url else ""
            srt_caption = f"📝 <b>Cleaned subtitle</b>\n🎬 {_html_escape(title[:180])}{link}"

            await context.bot.send_document(
                chat_id=user.id, document=cached["file_id"], filename=fname,
                caption=srt_caption, parse_mode="HTML")
            await message.edit_text("✅ Subtitle sent!")
            db.record_download(user.id, url, title, quality_label, 0, "success",
                               file_id=cached["file_id"],
                               archive_chat=cached["archive_chat_id"],
                               archive_msg=cached["archive_msg_id"])
            _clear_menu(context, url)
            return
        except Exception as e:
            log.warning("Failed to send cached SRT %s: %s", cached["file_id"], e)

    status = StatusBar(message, ["Fetch subtitle", "Clean subtitle", "Send file"])
    os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
    uid = f"{user.id}_{uuid.uuid4().hex[:8]}"

    srv3_path = srt_path = None
    try:
        await status.step(0, "Fetching… retries automatically if YouTube throttles.")
        srv3_path = await subs.adownload_subtitle(
            url, sub_opt["code"], sub_opt["auto"], config.DOWNLOAD_DIR, uid,
            member=job.cookie_member)
        if not srv3_path:
            return await status.finish("❌ No subtitle found for this language.")
        await status.step(1)
        srt_path = os.path.join(config.DOWNLOAD_DIR, uid + ".srt")
        await asyncio.to_thread(subs.srv3_file_to_srt, srv3_path, srt_path)
    except subs.SubtitleError as e:
        _cleanup(srv3_path)
        _cleanup(srt_path)
        return await status.finish(f"⚠️ {_html_escape(str(e))}\n\n"
                                   "💡 Send the link again and retry — this is "
                                   "usually temporary.")
    except Exception as e:
        _cleanup(srv3_path)
        _cleanup(srt_path)
        return await status.finish(f"❌ Subtitle processing failed:\n<code>{_html_escape(str(e)[:200])}</code>")

    await status.step(2)
    fname = _safe_name(title) + f".{sub_opt['code']}.srt"
    video_url = job.webpage_url
    link = f'\n🔗 <a href="{_html_escape(video_url)}">Watch on YouTube</a>' if video_url else ""
    srt_caption = f"📝 <b>Cleaned subtitle</b>\n🎬 {_html_escape(title[:180])}{link}"
    try:
        with open(srt_path, "rb") as f:
            sent = await context.bot.send_document(
                chat_id=user.id, document=f, filename=fname,
                caption=srt_caption, parse_mode="HTML")
        await status.finish("✅ Subtitle sent!")

        file_id = None
        if getattr(sent, "document", None):
            file_id = sent.document.file_id

        row_id = db.record_download(user.id, url, title, quality_label, 0, "success",
                                    file_id=file_id)
        try:
            srt_size = os.path.getsize(srt_path)
        except OSError:
            srt_size = 0
        archive_ref = await _archive(context, user, sent, job, srt_size, head="📝")
        if archive_ref:
            db.set_download_archive(row_id, archive_ref[0], archive_ref[1])
    except Exception as e:
        await status.finish(f"❌ Sending failed:\n<code>{_html_escape(str(e)[:200])}</code>")
    finally:
        _cleanup(srv3_path)
        _cleanup(srt_path)
        _clear_menu(context, url)


async def on_hardsub_quality(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    async with _user_lock(update.effective_user.id):
        if not await _menu_is_current(update.callback_query, context):
            return
        await _on_hardsub_quality_locked(update, context)


async def _on_hardsub_quality_locked(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _menu_is_current(query, context):
        return
    await query.answer()
    data = query.data.split(":", 1)[1]
    if data == "cancel":
        _clear_menu(context)
        return await query.edit_message_text("❌ Cancelled — send me another link whenever you like.")

    if db.get_setting("hardsub_enabled", "1") != "1":
        _clear_menu(context)
        return await query.edit_message_text("🔥 Hardsub is currently turned off by the admin.")

    url = context.user_data.get("url")
    options = context.user_data.get("options")
    sub_opt = context.user_data.get("sub_choice")
    if not url or not options or not sub_opt:
        return await query.edit_message_text("⚠️ This menu has expired — just send the link again. 🔗")
    if context.user_data.get("sub_choice_url") != url:
        context.user_data.pop("sub_choice", None)
        context.user_data.pop("sub_choice_url", None)
        return await query.edit_message_text(
            "⚠️ That subtitle language belonged to the previous link.\n"
            "Please choose 🔥 Hardsub again for this video.")
    try:
        video_opt = options[int(data)]
    except (ValueError, IndexError):
        return await query.edit_message_text("⚠️ That button isn't valid anymore — please send the link again.")

    user = update.effective_user
    job = _snapshot_job(context, video_opt, hardsub_lang=sub_opt["code"],
                        sub_opt=sub_opt)
    title = job.title
    video_short = video_opt.get("short", "").replace(" ", "")
    quality_label = f"Hardsub ({sub_opt['code']}) - {video_short}"
    remaining = db.remaining_bytes(user.id)
    if remaining == 0 or (remaining > 0 and video_opt.get("filesize")
                           and video_opt["filesize"] > remaining):
        return await query.message.edit_text(_quota_hit_text(user.id), parse_mode="HTML")
    _clear_menu(context, url)

    cached = db.find_cached_file(url, quality_label)
    if cached and cached["file_id"]:
        cached_size = int(cached["filesize"] or 0)
        remaining_cached = db.remaining_bytes(user.id)
        if remaining_cached >= 0 and cached_size > remaining_cached:
            await query.message.edit_text(_quota_hit_text(user.id), parse_mode="HTML")
            return
        try:
            await context.bot.send_chat_action(user.id, ChatAction.UPLOAD_VIDEO)
            caption = _user_caption(job, cached["filesize"] or 0)
            sent = await context.bot.send_video(
                chat_id=user.id, video=cached["file_id"], caption=caption, parse_mode="HTML"
            )
            await query.message.edit_text("✅ Done — enjoy!")
            db.record_download(user.id, url, title, quality_label, cached["filesize"] or 0,
                               "success", file_id=cached["file_id"],
                               archive_chat=cached["archive_chat_id"],
                               archive_msg=cached["archive_msg_id"])
            await _send_description(context, user.id, job, sent.message_id)
            _clear_menu(context, url)
            return
        except Exception as e:
            log.warning("Failed to send cached hardsub %s: %s", cached["file_id"], e)

    status = StatusBar(query.message,
                       ["Fetch subtitle", "Download video", "Burn subtitle (hardsub)", "Upload"])

    video_path = srv3_path = srt_path = out_path = cover = None
    try:
        await status.step(0, "Fetching… retries automatically if YouTube throttles.")
        uid = f"{user.id}_{uuid.uuid4().hex[:8]}"
        srv3_path = await subs.adownload_subtitle(
            url, sub_opt["code"], sub_opt["auto"], config.DOWNLOAD_DIR, uid,
            member=job.cookie_member)
        if not srv3_path:
            return await status.finish("❌ No subtitle found for this language.")
        srt_path = os.path.join(config.DOWNLOAD_DIR, uid + ".srt")
        await asyncio.to_thread(subs.srv3_file_to_srt, srv3_path, srt_path, False)

        video_path, cover = await _run_download(job, user.id, video_opt["key"],
                                                status, 1, height=video_opt.get("height", 0))

        await status.step(2, "Encoding… calculating time left ⏳")
        out_path = os.path.join(config.DOWNLOAD_DIR, uid + "_hardsub.mp4")
        hs_state: dict = {}
        await _run_with_progress(status, hs_state, _hardsub_detail,
                                 subs.hardsub(video_path, srt_path, out_path, hs_state))
    except subs.SubtitleError as e:
        db.record_download(user.id, url, title, quality_label, 0, "failed")
        for p in (video_path, srv3_path, srt_path, out_path, cover):
            _cleanup(p)
        _clear_menu(context, url)
        return await status.finish(f"⚠️ {_html_escape(str(e))}\n\n"
                                   "💡 Send the link again and retry — this is "
                                   "usually temporary.")
    except Exception as e:
        db.record_download(user.id, url, title, quality_label, 0, "failed")
        for p in (video_path, srv3_path, srt_path, out_path, cover):
            _cleanup(p)
        _clear_menu(context, url)
        return await status.finish(f"❌ Hardsub failed:\n<code>{_html_escape(str(e)[:250])}</code>")

    size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    max_mb, api_capped = _effective_limit_mb()
    if size > max_mb * 1024 * 1024:
        for p in (video_path, srv3_path, srt_path, out_path, cover):
            _cleanup(p)
        _clear_menu(context, url)
        return await status.finish(
            f"⛔️ The hardsubbed file came out at {dl.human_size(size)}, which is over "
            f"the {max_mb} MB limit{_cap_note(api_capped)}. Please pick a smaller quality.")

    remaining = db.remaining_bytes(user.id)
    if remaining >= 0 and size > remaining:
        for p in (video_path, srv3_path, srt_path, out_path, cover):
            _cleanup(p)
        return await status.finish(
            f"⛔️ Hardsubbed video exceeds your remaining daily quota "
            f"({dl.human_size(remaining)}). { _reset_line() }")

    await status.step(3, "Uploading the hardsubbed video…")
    try:
        await context.bot.send_chat_action(user.id, ChatAction.UPLOAD_VIDEO)
        caption = _user_caption(job, size)
        fname = _media_filename(title, job.uploader, "mp4")
        up_state: dict = {}
        sent = await _run_with_progress(
            status, up_state, _upload_detail,
            _send_video_file(context, user.id, out_path, cover, caption, fname, up_state))
        file_id = None
        if sent and getattr(sent, "video", None):
            file_id = sent.video.file_id
        elif sent and getattr(sent, "document", None):
            file_id = sent.document.file_id

        row_id = db.record_download(user.id, url, title, quality_label, size, "success",
                                    file_id=file_id)
        await status.finish("✅ Hardsubbed video sent!")
        archive_ref = await _archive(context, user, sent, job, size)
        if archive_ref:
            db.set_download_archive(row_id, archive_ref[0], archive_ref[1])
        await _send_description(context, user.id, job,
                                sent.message_id if sent else None)
    except Exception as e:
        db.record_download(user.id, url, title, quality_label, size, "failed")
        await status.finish(f"❌ Upload failed:\n<code>{_html_escape(str(e)[:200])}</code>")
    finally:
        for p in (video_path, srv3_path, srt_path, out_path, cover):
            _cleanup(p)
        _clear_menu(context, url)


def _safe_name(name: str, default: str = "video") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:80] or default


def _media_filename(title: str, uploader: str, ext: str) -> str:
    base = _safe_name(title, "video")
    up = (uploader or "").strip()
    if up and up != "?":
        base = f"{base} - {_safe_name(up, '')}".strip(" -")
    return f"{base[:90]}.{ext}"
