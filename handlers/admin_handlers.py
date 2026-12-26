"""Admin panel: statistics, user management, cookies, bot settings."""
import asyncio
import logging

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import cookies as ck
import database as db
import downloader as dl
import emojis
import keyboards as kb
import server_status as srv
from handlers import emoji_admin
from handlers.common import download_small_document, is_admin

log = logging.getLogger("ytbot.admin")

AWAIT = "admin_await"
_MAX_DAILY_LIMIT_GB = 1_000_000


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def open_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text("🛠 <b>Admin Panel</b>", parse_mode="HTML",
                                    reply_markup=kb.admin_panel())


async def panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await open_panel(update, context)


async def on_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        return await query.answer("⛔️ Access denied.", show_alert=True)
    await query.answer()
    action = query.data.split(":", 1)[1]

    if action == "home":
        return await query.edit_message_text("🛠 <b>Admin Panel</b>", parse_mode="HTML",
                                             reply_markup=kb.admin_panel())
    if action == "close":
        context.user_data.pop(AWAIT, None)
        return await query.edit_message_text("✅ Panel closed.")

    if action == "stats":
        s = db.stats()
        text = (
            "📊 <b>Bot statistics</b>\n\n"
            f"👥 Total users: <b>{s['total_users']}</b>\n"
            f"🚫 Banned users: <b>{s['banned']}</b>\n"
            f"📥 Successful downloads: <b>{s['total_downloads']}</b>\n"
            f"📆 Downloads today: <b>{s['today_downloads']}</b>\n"
            f"🟢 Active users today: <b>{s['active_today']}</b>"
        )
        return await query.edit_message_text(text, parse_mode="HTML",
                                             reply_markup=kb.back_to_panel())

    if action == "users":
        context.user_data[AWAIT] = "user_lookup"
        return await query.edit_message_text(
            "👤 <b>Manage user</b>\n\nSend the numeric user id:",
            parse_mode="HTML", reply_markup=kb.back_to_panel(),
        )

    if action == "settings":
        return await _show_settings(query)

    if action == "cookies":
        return await _show_cookies(query)

    if action == "cookies_test":
        await query.edit_message_text("🧪 Testing every account against "
                                      "YouTube… this can take a while.")
        await asyncio.to_thread(ck.live_test_all)
        return await _show_cookies(query)

    if action.startswith("cookies_member:"):
        return await _show_cookie_member(query, action.split(":", 1)[1])

    if action.startswith("cookies_mtest:"):
        name = action.split(":", 1)[1]
        await query.edit_message_text("🧪 Testing this account against YouTube…")
        await asyncio.to_thread(ck.live_test_member, name)
        return await _show_cookie_member(query, name)

    if action.startswith("cookies_mdel:"):
        name = action.split(":", 1)[1]
        ok, msg = ck.pool_delete(name)
        await query.answer(("✅ " if ok else "⚠️ ") + msg[:180], show_alert=not ok)
        return await _show_cookies(query)

    if action == "cookies_diag":
        context.user_data[AWAIT] = "cookies_diag"
        return await query.edit_message_text(
            "🔬 <b>Diagnose a link</b>\n\n"
            "Send me a YouTube link (ideally one that fails — e.g. an "
            "age-restricted video). I'll try it with <b>every player client</b> "
            "using the real cookie/proxy/PO-token setup and report exactly "
            "what each one returns.",
            parse_mode="HTML", reply_markup=kb.back_to("adm:cookies"))

    if action == "cookies_upload":
        context.user_data[AWAIT] = "cookies_upload"
        return await query.edit_message_text(
            "📤 <b>Add a cookies.txt to the pool</b>\n\n"
            "Send the <code>cookies.txt</code> file here <b>as a document</b> "
            "(exported in Netscape format from a private/incognito window "
            "logged into YouTube — one throwaway account per file).\n\n"
            "You can add several accounts: requests rotate across them, "
            "spreading YouTube's rate limits, and a failing account is "
            "sidelined automatically while the rest keep working.\n\n"
            "Alternatively, send the full <b>path</b> of a cookie file that "
            "already exists on the server as text.\n\n"
            "Windows line endings / BOM / a missing header are fixed "
            "automatically.",
            parse_mode="HTML", reply_markup=kb.back_to("adm:cookies"))

    if action == "server":
        text = await asyncio.to_thread(srv.snapshot)
        try:
            return await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=kb.server_status_keyboard())
        except Exception:
            return

    if action.startswith("allusers"):
        raw = action.split(":", 1)[1] if ":" in action else "0"
        try:
            offset = max(0, int(raw))
        except ValueError:
            offset = 0
        return await _show_all_users(query, offset)

    if action == "today":
        return await _show_today_users(query)


async def _show_cookies(query) -> None:
    text = await asyncio.to_thread(ck.status_html)
    members = ck.pool_members()
    healthy = {m["name"] for m in ck._eligible(members)}
    try:
        await query.edit_message_text(text, parse_mode="HTML",
                                       reply_markup=kb.cookies_keyboard(members, healthy))
    except Exception:
        pass


async def _show_cookie_member(query, name: str) -> None:
    member = next((m for m in ck.pool_members() if m["name"] == name), None)
    if not member:
        return await _show_cookies(query)
    rep = await asyncio.to_thread(ck.analyze_file, member["path"])
    st = ck.member_state(name)
    import time as _t
    lines = [f"🍪 <b>Account: {_esc('legacy file' if member['legacy'] else name)}</b>\n",
             f"File: <code>{_esc(member['path'])}</code>"]
    if rep.get("exists"):
        lines.append(f"Cookies: <b>{rep['cookies']}</b> ({rep['youtube']} for YouTube/Google)")
        if rep.get("auth_cookie_ok"):
            exp = rep.get("login_expiry")
            when = f" · earliest expiry {ck._fmt_ts(exp)}" if exp else " · session cookies"
            lines.append(f"Signed in: ✅ yes{when}")
        elif rep.get("expired_login"):
            lines.append("Signed in: ❌ no — the login cookies have EXPIRED")
        else:
            missing = ", ".join(rep.get("missing_auth", [])) or "login cookies"
            lines.append(f"Signed in: ❌ no — missing {_esc(missing)}")
            lines.append("  <i>Age-restricted videos cannot work with this jar.</i>")
    else:
        lines.append("Status: ❌ the file does not exist!")
    for issue in rep.get("issues", [])[:4]:
        lines.append(f"  ⚠️ {_esc(issue)}")
    if st["cooldown_until"] > _t.time():
        left = int((st["cooldown_until"] - _t.time()) / 60) + 1
        lines.append(f"Health: ⏸ cooling down — {left} min left "
                     f"(after {st['fails']} auth failures)")
    elif st["fails"]:
        lines.append(f"Health: ⚠️ {st['fails']} recent auth failure(s)")
    else:
        lines.append("Health: ✅ no recent failures")
    if st["last_ok"]:
        from datetime import datetime as _dt
        lines.append("Last success: "
                     + db.to_local_display(_dt.fromtimestamp(st["last_ok"]).isoformat()))
    if st["last_test"]:
        lines.append(f"Last test: {_esc(st['last_test'][:200])}")
    await query.edit_message_text("\n".join(lines), parse_mode="HTML",
                                  reply_markup=kb.cookie_member_keyboard(name))


def _fmt_user_row(u) -> str:
    name = _esc((u["first_name"] or "—")[:20])
    uname = f"@{u['username']}" if u["username"] else "—"
    return f"• <code>{u['user_id']}</code> {name} ({uname}) — {u['download_count']} dl"


async def _show_all_users(query, offset: int) -> None:
    page = 10
    total = db.count_users()
    rows = db.list_users(limit=page, offset=offset)
    if not rows:
        return await query.edit_message_text("📭 No users yet.",
                                             reply_markup=kb.back_to_panel())
    lines = [f"👥 <b>All users</b> ({total} total) — {offset + 1}…{offset + len(rows)}\n"]
    lines += [_fmt_user_row(u) for u in rows]
    has_prev = offset > 0
    has_next = offset + page < total
    await query.edit_message_text("\n".join(lines), parse_mode="HTML",
                                  reply_markup=kb.users_page_keyboard(offset, has_prev, has_next))


async def _show_today_users(query) -> None:
    today = db.today_tehran()
    rows = db.users_active_on(today)
    if not rows:
        return await query.edit_message_text(
            f"📆 <b>Today's users</b> ({today})\n\nNobody has downloaded today yet.",
            parse_mode="HTML", reply_markup=kb.back_to_panel())
    lines = [f"📆 <b>Today's users</b> ({today}) — {len(rows)}\n"]
    for u in rows:
        name = _esc((u["first_name"] or "—")[:20])
        uname = f"@{u['username']}" if u["username"] else "—"
        lines.append(f"• <code>{u['user_id']}</code> {name} ({uname}) — "
                     f"used {dl.human_size(u['daily_bytes'] or 0)}")
    await query.edit_message_text("\n".join(lines), parse_mode="HTML",
                                  reply_markup=kb.back_to_panel())


async def _show_settings(query) -> None:
    enabled = "🟢 On" if db.get_setting("bot_enabled", "1") == "1" else "🔴 Off"
    hardsub = "🟢 On" if db.get_setting("hardsub_enabled", "1") == "1" else "🔴 Off"
    btn_styles = "🟢 On" if db.button_styles_enabled() else "🔴 Off"
    n_fj = len(db.get_force_channels())
    fj_state = f"🟢 {n_fj} channel(s)" if n_fj else "— off"
    archive = db.get_setting("archive_channel", "") or "—"
    username = db.get_setting("bot_username", "") or "—"
    limit_bytes = db.daily_limit_bytes()
    daily = f"{limit_bytes / 1024 ** 3:g} GB" if limit_bytes > 0 else "Off (unlimited)"
    n_emoji = len(emojis.get_map())
    emoji_state = (f"🟢 {n_emoji} customized" if n_emoji and emojis.mode() == "auto"
                   else ("🔴 off" if emojis.mode() == "off" else "— none yet"))
    text = (
        "⚙️ <b>Bot settings</b>\n\n"
        f"📦 Max file size: <b>{db.get_setting('max_filesize_mb')}</b> MB\n"
        f"📅 Daily quota: <b>{daily}</b>\n"
        f"🎞 Playlist limit: <b>{db.get_setting('playlist_limit')}</b> videos\n"
        f"📢 Force-join: <b>{fj_state}</b> — managed in 📢 Force join\n"
        f"🗄 Archive channel: <b>{_esc(archive)}</b>\n"
        f"🤖 Bot username: <b>{_esc(username)}</b>\n"
        f"🔥 Hardsub: <b>{hardsub}</b>\n"
        f"🎨 Button styles: <b>{btn_styles}</b>\n"
        f"🍪 Cookies: <b>{ck.short_status()}</b>\n"
        f"🎨 Premium emojis: <b>{emoji_state}</b>\n"
        f"🔌 Bot status: <b>{enabled}</b>\n\n"
        "Tap a button to change a value:"
    )
    await query.edit_message_text(text, parse_mode="HTML",
                                  reply_markup=kb.settings_keyboard())


async def on_setting_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        return await query.answer("⛔️", show_alert=True)
    await query.answer()
    key = query.data.split(":", 1)[1]

    if key == "toggle_bot":
        new = "0" if db.get_setting("bot_enabled", "1") == "1" else "1"
        db.set_setting("bot_enabled", new)
        return await _show_settings(query)

    if key == "toggle_hardsub":
        new = "0" if db.get_setting("hardsub_enabled", "1") == "1" else "1"
        db.set_setting("hardsub_enabled", new)
        return await _show_settings(query)

    if key == "toggle_button_styles":
        new = "0" if db.button_styles_enabled() else "1"
        db.set_setting("button_styles_enabled", new)
        return await _show_settings(query)

    prompts = {
        "max_filesize_mb": "📦 Send the max allowed size in MB (e.g. 2000):",
        "daily_limit_gb": ("📅 Send the daily per-user quota in GB (e.g. 5).\n"
                           "Send <b>0</b> to turn the quota off (unlimited)."),
        "playlist_limit": "🎞 Send the max number of videos to take from one playlist (e.g. 20):",
        "archive_channel": ("🗄 Send the archive channel id (e.g. <code>-1001234567890</code>) "
                            "or @username, or \"remove\" to disable.\n\n"
                            "⚠️ The bot must be an <b>admin</b> in that channel."),
        "bot_username": "🤖 Send the bot username (e.g. @StanYtDownloaderbot):",
    }
    if key in prompts:
        context.user_data[AWAIT] = f"set_{key}"
        await query.edit_message_text(prompts[key], parse_mode="HTML",
                                      reply_markup=kb.back_to("adm:settings"))


async def process_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not is_admin(update.effective_user.id):
        return False
    await_state = context.user_data.get(AWAIT)
    if not await_state:
        return False

    text = (update.message.text or "").strip()
    context.user_data.pop(AWAIT, None)

    if any(kb.menu_button_matches(text, b) for b in
           (kb.BTN_DOWNLOAD, kb.BTN_HISTORY, kb.BTN_ACCOUNT, kb.BTN_HELP,
            kb.BTN_PANEL)):
        return False

    if await_state == "user_lookup":
        if not text.lstrip("-").isdigit():
            await update.message.reply_text("❗️ The id must be numeric.")
            return True
        await _show_user_card(update, int(text))
        return True

    if await_state == "emoji_set":
        return await emoji_admin.handle_emoji_input(update, context)

    if await_state == "emoji_import":
        return await emoji_admin.handle_import_text(update, context)

    if await_state == "fj_add":
        from handlers import forcejoin_admin
        return await forcejoin_admin.handle_add_input(update, context)
    if await_state == "fj_add_link":
        from handlers import forcejoin_admin
        return await forcejoin_admin.handle_add_link_input(update, context)

    if await_state == "cookies_diag":
        import downloader as dlm
        if not dlm.is_youtube_url(text):
            context.user_data[AWAIT] = "cookies_diag"
            await update.message.reply_text("❗️ Send a YouTube link to diagnose.")
            return True
        status = await update.message.reply_text(
            "🔬 Running the link through every client profile… this takes a while.")
        try:
            report = await dlm.adiagnose(text)
        except Exception as e:
            await status.edit_text(f"❌ Diagnose crashed: {_esc(str(e)[:200])}")
            return True
        if report["pot_ready"]:
            pot_line = "✅ plugin + service ready"
        elif report["pot_plugin"]:
            pot_line = f"⚠️ {_esc(report['pot_error'] or 'service down')}"
        else:
            pot_line = "❌ not installed"
        lines = ["🔬 <b>Diagnosis</b>",
                 f'<a href="{_esc(report["url"])}">video link</a>\n',
                 f"Cookie account: <code>{_esc(str(report['cookie_member']))}</code>"
                 + ("  (signed in ✅)" if report.get("authenticated")
                    else "  (⚠️ not a signed-in session)"),
                 f"Video age limit: {report.get('age_limit') or 0}+",
                 f"Proxy: <code>{_esc(report['proxy'])}</code> · "
                 f"IPv4: {'on' if report['ipv4'] else 'off'}",
                 f"PO-token: {pot_line}\n"]
        if report.get("session_rotated"):
            lines.insert(-1, "⚠️ <b>YouTube rotated this session mid-test</b> — "
                             "re-export the cookies.\n")
        for r in report["results"]:
            if r["ok"]:
                lines.append(f"✅ <b>{r['profile']}</b> — {r['formats']} video formats")
            else:
                lines.append(f"❌ <b>{r['profile']}</b> — {_esc(r['error'] or 'no formats')}")
        blob = " ".join(str(r.get("error") or "") for r in report["results"]).lower()
        if "ip flagged" in blob or "not a bot" in blob:
            lines.append("\n💡 <b>The server's IP is being challenged</b>, not "
                         "your cookies. Set <code>YTDLP_PROXY</code> to a "
                         "residential/clean exit, or move the bot to another "
                         "host. Adding more cookie accounts will not help.")
        elif not report.get("authenticated"):
            lines.append("\n💡 <b>No signed-in session is being sent.</b> Upload "
                         "a cookies.txt exported while logged into YouTube "
                         "(Netscape format) — age-restricted videos need it.")
        elif report.get("age_limit", 0) >= 18 and not any(r["ok"] for r in report["results"]):
            lines.append("\n💡 The account is signed in but still refused for "
                         "this 18+ video: YouTube wants an <b>age/ID-verified</b> "
                         "account (or the region enforces it). Try a verified "
                         "account, or a proxy in a friendlier region.")
        elif not report["pot_ready"]:
            lines.append("\n💡 Start the <b>PO Token provider</b> "
                         "(README → PO Token Provider) — most format/403 "
                         "failures on signed-in sessions come from that.")
        else:
            lines.append("\n💡 If every row fails, re-export fresh cookies from "
                         "a private window and run 🧪 Test.")
        await status.edit_text("\n".join(lines), parse_mode="HTML",
                               disable_web_page_preview=True)
        return True

    if await_state == "cookies_upload":
        ok, report = await asyncio.to_thread(ck.set_path, text)
        if ok:
            await update.message.reply_text(
                f"✅ Cookie file set to <code>{_esc(text)}</code> — "
                f"{report['cookies']} cookies ({report['youtube']} for YouTube).",
                parse_mode="HTML", reply_markup=kb.back_to("adm:cookies"))
        else:
            issues = "\n".join(f"• {_esc(i)}" for i in report.get("issues", [])) or "• unknown error"
            await update.message.reply_text(
                "❌ That path couldn't be used:\n" + issues +
                "\n\nSend another path, or send the cookies.txt as a document.",
                reply_markup=kb.back_to("adm:cookies"))
            context.user_data[AWAIT] = "cookies_upload"
        return True

    if await_state == "set_max_filesize_mb":
        if not text.isdigit() or int(text) <= 0:
            await update.message.reply_text("❗️ Send a positive number.")
            return True
        db.set_setting("max_filesize_mb", text)
        await update.message.reply_text(f"✅ Max file size set to {text} MB.",
                                        reply_markup=kb.after_setting())
        return True

    if await_state == "set_daily_limit_gb":
        import math
        try:
            gb = float(text.replace(",", "."))
        except ValueError:
            await update.message.reply_text("❗️ Send a number in GB (0 = unlimited).")
            return True
        if not math.isfinite(gb):
            await update.message.reply_text("❗️ Send a real number in GB (0 = unlimited).")
            return True
        if gb < 0:
            await update.message.reply_text("❗️ The quota can't be negative.")
            return True
        if gb > _MAX_DAILY_LIMIT_GB:
            await update.message.reply_text(
                f"❗️ That's unrealistically large. Use at most "
                f"{_MAX_DAILY_LIMIT_GB:g} GB, or 0 for unlimited.")
            return True
        db.set_setting("daily_limit_bytes", str(int(gb * 1024 ** 3)))
        msg = ("✅ Daily quota turned off (unlimited)." if gb == 0
               else f"✅ Daily quota set to {gb:g} GB per user.")
        await update.message.reply_text(msg, reply_markup=kb.after_setting())
        return True

    if await_state == "set_playlist_limit":
        if not text.isdigit() or int(text) <= 0:
            await update.message.reply_text("❗️ Send a positive number.")
            return True
        db.set_setting("playlist_limit", text)
        await update.message.reply_text(f"✅ Playlist limit set to {text} videos.",
                                        reply_markup=kb.after_setting())
        return True

    if await_state == "set_archive_channel":
        value = "" if text.lower() in ("remove", "-", "none") else text
        if not value:
            db.set_setting("archive_channel", "")
            db.set_setting("archive_channel_id", "")
            db.set_setting("archive_channel_id_for", "")
            await update.message.reply_text("✅ Archive channel removed.",
                                            reply_markup=kb.after_setting())
            return True
        from handlers.user_handlers import _archive_chat_id, _html_escape
        chat_id = _archive_chat_id(value)
        try:
            probe = await context.bot.send_message(
                chat_id, "✅ Archive channel connected — files will be backed up here.")
            db.set_setting("archive_channel", value)
            db.set_setting("archive_channel_id", str(probe.chat.id))
            db.set_setting("archive_channel_id_for", value)
            await update.message.reply_text(
                f"✅ Archive channel set to <code>{_html_escape(value)}</code> and "
                "<b>verified</b> — a test message was just posted there.",
                parse_mode="HTML", reply_markup=kb.after_setting())
        except Exception as e:
            await update.message.reply_text(
                "❌ <b>Couldn't post to that channel</b>, so it was <b>not</b> saved:\n"
                f"<code>{_html_escape(str(e)[:200])}</code>\n\n"
                "Checklist:\n"
                "• Add this bot to the channel as an <b>admin</b> with <b>Post Messages</b>.\n"
                "• Use the numeric id starting with <code>-100</code> "
                "(not @username for a private channel).\n"
                "• Get the id by forwarding any channel post to "
                "<code>@userinfobot</code>, then send it here again.",
                parse_mode="HTML", reply_markup=kb.after_setting())
        return True

    if await_state == "set_bot_username":
        value = text if text.startswith("@") else f"@{text}"
        db.set_setting("bot_username", value)
        await update.message.reply_text(f"✅ Bot username set to {value}.",
                                        reply_markup=kb.after_setting())
        return True

    return False


async def _show_user_card(update: Update, user_id: int) -> None:
    user = db.get_user(user_id)
    if not user:
        return await update.message.reply_text("❌ No such user found.")
    banned = bool(user["is_banned"])
    used = db.daily_bytes_used(user_id)
    limit = db.daily_limit_bytes()
    quota = (f"{dl.human_size(used)} / {dl.human_size(limit)}"
             if limit > 0 else f"{dl.human_size(used)} (unlimited)")
    text = (
        f"👤 <b>User</b> <code>{user_id}</code>\n\n"
        f"Name: {_esc(user['first_name'] or '—')}\n"
        f"Username: @{user['username'] or '—'}\n"
        f"Joined: {db.to_local_display(user['joined_at'])}\n"
        f"Total downloads: {user['download_count']}\n"
        f"Today's usage: {quota}\n"
        f"Status: {'🚫 Banned' if banned else '🟢 Active'}"
    )
    btn = (kb.ikb("✅ Unban", callback_data=f"ban:unban:{user_id}", style=kb.STYLE_SUCCESS)
           if banned else
           kb.ikb("🚫 Ban", callback_data=f"ban:ban:{user_id}", style=kb.STYLE_DANGER))
    await update.message.reply_text(
        text, parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [btn],
            [kb.ikb("🔗 Sent links", callback_data=f"usrlinks:{user_id}")],
            [kb.ikb("⬅️ Back", callback_data="adm:home")],
        ]),
    )


def _archive_msg_link(chat_id: str, msg_id) -> str | None:
    chat_id = str(chat_id or "")
    if not msg_id or not chat_id.startswith("-100"):
        return None
    internal = chat_id[4:]
    if not internal.isdigit():
        return None
    return f"https://t.me/c/{internal}/{int(msg_id)}"


async def _current_archive_chat_id(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    raw = db.get_setting("archive_channel", "").strip()
    if not raw:
        return None
    if raw.lstrip("-").isdigit():
        return raw
    cached_id = db.get_setting("archive_channel_id", "")
    if cached_id and db.get_setting("archive_channel_id_for", "") == raw:
        return cached_id
    try:
        chat = await context.bot.get_chat(raw)
    except Exception as e:
        log.info("couldn't resolve archive channel %s: %s", raw, e)
        return None
    db.set_setting("archive_channel_id", str(chat.id))
    db.set_setting("archive_channel_id_for", raw)
    return str(chat.id)


async def on_user_links_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        return await query.answer("⛔️", show_alert=True)
    await query.answer()
    raw_uid = query.data.split(":", 1)[1] if ":" in query.data else ""
    if not raw_uid.lstrip("-").isdigit():
        return await query.edit_message_text(
            "⚠️ That button is no longer valid.", reply_markup=kb.back_to_panel())
    user_id = int(raw_uid)
    rows = db.user_links(user_id, limit=30)
    if not rows:
        return await query.edit_message_text(
            f"🔗 No links from user <code>{user_id}</code> yet.",
            parse_mode="HTML", reply_markup=kb.back_to_panel())

    current_archive = await _current_archive_chat_id(context)

    icons = {"success": "✅", "failed": "❌"}
    entries = []
    for r in rows:
        icon = icons.get(r["status"], "•")
        title = _esc(((r["title"] or "").strip() or r["url"] or "Untitled")[:40])
        when = db.to_local_display(r["created_at"])
        link = r["url"] or ""
        if (current_archive and r["archive_chat_id"]
                and str(r["archive_chat_id"]) == current_archive):
            link = _archive_msg_link(current_archive, r["archive_msg_id"]) or link
        detail = " · ".join(x for x in (_esc(r["quality"] or ""), when) if x)
        title_html = (f"<a href=\"{_esc(link)}\">{title}</a>" if link else title)
        entries.append(f"{icon} {title_html}\n   {detail}")
    text = (f"🔗 <b>Links from</b> <code>{user_id}</code> (last {len(rows)}):\n\n"
            + "\n\n".join(entries))
    await query.edit_message_text(
        text, parse_mode="HTML",
        reply_markup=kb.back_to_panel(), disable_web_page_preview=True)


async def on_ban_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        return await query.answer("⛔️", show_alert=True)
    parts = query.data.split(":")
    if len(parts) != 3 or not parts[2].lstrip("-").isdigit():
        return await query.answer("⚠️ That button is no longer valid.",
                                  show_alert=True)
    _, action, uid = parts
    user_id = int(uid)
    db.set_banned(user_id, action == "ban")
    await query.answer("Done ✅")
    state = "🚫 banned" if action == "ban" else "🟢 unbanned"
    await query.edit_message_text(f"User <code>{user_id}</code> {state}.",
                                  parse_mode="HTML", reply_markup=kb.back_to_panel())


_MAX_COOKIE_FILE_BYTES = 5 * 1024 * 1024


def _looks_like_cookie_file(doc) -> bool:
    name = (getattr(doc, "file_name", "") or "").lower()
    return name.endswith(".txt") and "cookie" in name


def _looks_like_emoji_backup(doc) -> bool:
    name = (getattr(doc, "file_name", "") or "").lower()
    return name.endswith(".json") and "emoji" in name


async def on_admin_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.document:
        return
    if not is_admin(update.effective_user.id):
        return

    doc = update.message.document

    if (context.user_data.get(AWAIT) == "emoji_import"
            or _looks_like_emoji_backup(doc)):
        context.user_data.pop(AWAIT, None)
        return await emoji_admin.handle_import_document(update, context)

    awaiting = context.user_data.get(AWAIT) == "cookies_upload"
    if not awaiting and not _looks_like_cookie_file(doc):
        return

    context.user_data.pop(AWAIT, None)
    if doc.file_size and doc.file_size > _MAX_COOKIE_FILE_BYTES:
        return await update.message.reply_text(
            "❌ That file is too large to be a cookies.txt export.")

    status = await update.message.reply_text("⏳ Checking the cookie file…")
    try:
        data = await download_small_document(context.bot, doc, _MAX_COOKIE_FILE_BYTES)
    except Exception as e:
        log.exception("cookie file download failed")
        return await status.edit_text(
            f"❌ Couldn't download the file from Telegram:\n{str(e)[:200]}")

    ok, report, member = await asyncio.to_thread(ck.pool_add, data)
    if not ok:
        issues = "\n".join(f"• {_esc(i)}" for i in report.get("issues", [])) or "• unknown error"
        return await status.edit_text(
            "❌ <b>This file can't be used:</b>\n" + issues +
            "\n\nExport again with a \"Netscape / cookies.txt\" option and "
            "resend it.", parse_mode="HTML")

    if report.get("auth_cookie_ok"):
        login = "✅ signed-in session (age-restricted videos can work)"
    elif report.get("expired_login"):
        login = "⚠️ login cookies EXPIRED — re-export them"
    else:
        missing = ", ".join(report.get("missing_auth", [])) or "login cookies"
        login = (f"⚠️ NOT a signed-in session (missing {_esc(missing)}) — "
                 f"age-restricted videos will still fail")
    n_members = len(ck.pool_members())
    await status.edit_text(
        f"✅ <b>Account added to the pool as <code>{_esc(member)}</code>!</b>\n\n"
        f"• {report['cookies']} cookies ({report['youtube']} for YouTube/Google)\n"
        f"• {login}\n"
        f"• pool size: <b>{n_members}</b> account(s)\n\n"
        "Running a live test on it now…", parse_mode="HTML")
    result = await asyncio.to_thread(ck.live_test_member, member)
    icon = "✅" if result["ok"] else "❌"
    await update.message.reply_text(
        f"🧪 Live test ({_esc(member)}): {icon} {_esc(result['detail'])}",
        parse_mode="HTML", reply_markup=kb.back_to("adm:cookies"))


async def on_admin_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not is_admin(update.effective_user.id):
        return
    if context.user_data.get(AWAIT) != "emoji_set":
        return
    context.user_data.pop(AWAIT, None)
    await emoji_admin.handle_emoji_input(update, context)
