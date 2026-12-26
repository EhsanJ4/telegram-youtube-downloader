"""Admin panel: multi-channel force-join management (📢 Force join)."""
import logging
import re

from telegram import Update
from telegram.ext import ContextTypes

import database as db
import keyboards as kb
from handlers.common import is_admin, member_chat_ref

log = logging.getLogger("ytbot.forcejoin")

AWAIT = "admin_await"
PENDING = "fj_pending"


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _home_text(channels: list[dict]) -> str:
    if not channels:
        return (
            "📢 <b>Force-join channels</b>\n\n"
            "No channels configured — everyone can use the bot freely.\n\n"
            "Add a channel and users will have to join it before using the "
            "bot. Add as many as you like — users must join <b>all</b> of "
            "them, and they see one blue button per channel plus a green "
            "\"✅ Check membership\" button.\n\n"
            "⚠️ The bot must be an <b>admin</b> in every channel here, "
            "otherwise it can't check who joined."
        )
    lines = [
        "📢 <b>Force-join channels</b>\n",
        f"Users must join <b>all {len(channels)}</b> channel(s) below before "
        "they can use the bot:\n",
    ]
    for i, ch in enumerate(channels, 1):
        title = _esc(ch.get("title") or "?")
        handle = f"@{ch['username']}" if ch.get("username") else str(ch.get("chat"))
        lines.append(f"{i}. <b>{title}</b> — <code>{_esc(handle)}</code>")
    lines.append("\nTap a channel for details, or add another one.")
    return "\n".join(lines)


async def _show_home(query) -> None:
    channels = db.get_force_channels()
    await query.edit_message_text(_home_text(channels), parse_mode="HTML",
                                  reply_markup=kb.forcejoin_panel(channels))


async def _show_detail(query, context: ContextTypes.DEFAULT_TYPE, chat_key: str) -> None:
    channels = db.get_force_channels()
    ch = next((c for c in channels if str(c.get("chat")) == chat_key), None)
    if not ch:
        return await _show_home(query)

    ref = member_chat_ref(ch)
    try:
        me = await context.bot.get_chat_member(ref, context.bot.id)
        if me.status in ("administrator", "creator"):
            bot_state = "✅ the bot is an admin — membership checks work"
        else:
            bot_state = ("⚠️ the bot is <b>not an admin</b> — membership "
                         "checks are skipped for this channel!")
    except Exception as e:
        bot_state = f"❌ can't access this channel: {_esc(str(e)[:100])}"

    lines = [
        f"📢 <b>{_esc(ch.get('title') or '?')}</b>\n",
        f"Chat id: <code>{_esc(str(ch.get('chat')))}</code>",
    ]
    if ch.get("username"):
        lines.append(f"Username: @{_esc(ch['username'])}")
    if ch.get("url"):
        lines.append(f"Join link: {_esc(ch['url'])}")
    lines.append(f"\nBot access: {bot_state}")
    await query.edit_message_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=kb.forcejoin_detail(chat_key),
        disable_web_page_preview=True)


async def on_forcejoin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        return await query.answer("⛔️ Access denied.", show_alert=True)
    parts = query.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else "home"
    arg = parts[2] if len(parts) > 2 else ""

    if action == "home":
        await query.answer()
        context.user_data.pop(AWAIT, None)
        context.user_data.pop(PENDING, None)
        return await _show_home(query)

    if action == "add":
        await query.answer()
        context.user_data[AWAIT] = "fj_add"
        return await query.edit_message_text(
            "➕ <b>Add a force-join channel</b>\n\n"
            "1️⃣ Add this bot to the channel as an <b>admin</b> first "
            "(it needs that to check memberships).\n"
            "2️⃣ Then send me the channel — any of these works:\n"
            "   • <code>@username</code>\n"
            "   • <code>t.me/username</code>\n"
            "   • the numeric id (<code>-100…</code>) for private channels",
            parse_mode="HTML", reply_markup=kb.back_to("fj:home"))

    if action == "view":
        await query.answer()
        return await _show_detail(query, context, arg)

    if action == "del":
        removed = db.remove_force_channel(arg)
        await query.answer("🗑 Channel removed ✅" if removed else "Already removed.")
        return await _show_home(query)

    if action == "refresh":
        await query.answer("Refreshing channel info…")
        channels = db.get_force_channels()
        for ch in channels:
            try:
                chat = await context.bot.get_chat(member_chat_ref(ch))
                ch["title"] = chat.title or ch.get("title") or ""
                ch["username"] = chat.username or ""
                if chat.username:
                    ch["url"] = f"https://t.me/{chat.username}"
                elif getattr(chat, "invite_link", None):
                    ch["url"] = chat.invite_link
            except Exception as e:
                log.info("force-join refresh failed for %s: %s", ch.get("chat"), e)
        db.set_force_channels(channels)
        return await _show_home(query)


_TME_RE = re.compile(r"^(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?$",
                     re.IGNORECASE)


def _parse_channel_ref(text: str) -> int | str | None:
    text = (text or "").strip()
    m = _TME_RE.match(text)
    if m:
        return "@" + m.group(1)
    if text.startswith("@") and len(text) >= 5:
        return text
    if text.lstrip("-").isdigit():
        return int(text)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", text):
        return "@" + text
    return None


async def _bot_admin_warning(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> str:
    try:
        me = await context.bot.get_chat_member(chat_id, context.bot.id)
        if me.status in ("administrator", "creator"):
            return ""
        return ("\n\n⚠️ The bot is <b>not an admin</b> in this channel yet — "
                "membership checks will be <b>skipped</b> until you promote it.")
    except Exception:
        return ("\n\n⚠️ Couldn't verify the bot's rights in this channel — "
                "make sure it's an admin there, or membership checks will be "
                "skipped.")


async def handle_add_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    text = (update.message.text or "").strip()
    ref = _parse_channel_ref(text)
    if ref is None:
        context.user_data[AWAIT] = "fj_add"
        await update.message.reply_text(
            "❗️ That doesn't look like a channel. Send <code>@username</code>, "
            "a <code>t.me/…</code> link, or the numeric <code>-100…</code> id.",
            parse_mode="HTML", reply_markup=kb.back_to("fj:home"))
        return True

    try:
        chat = await context.bot.get_chat(ref)
    except Exception as e:
        context.user_data[AWAIT] = "fj_add"
        await update.message.reply_text(
            "❌ I can't see that channel:\n"
            f"<code>{_esc(str(e)[:200])}</code>\n\n"
            "Add the bot to the channel (as an <b>admin</b>) and send it again.",
            parse_mode="HTML", reply_markup=kb.back_to("fj:home"))
        return True

    ch = {
        "chat": str(chat.id),
        "username": chat.username or "",
        "title": chat.title or chat.username or str(chat.id),
        "url": (f"https://t.me/{chat.username}" if chat.username
                else (getattr(chat, "invite_link", None) or "")),
    }
    warn = await _bot_admin_warning(context, chat.id)

    if not ch["url"]:
        context.user_data[PENDING] = ch
        context.user_data[AWAIT] = "fj_add_link"
        await update.message.reply_text(
            f"🔗 <b>{_esc(ch['title'])}</b> is private and I couldn't read an "
            "invite link for it. Send the invite link users should use "
            "(looks like <code>https://t.me/+…</code>):" + warn,
            parse_mode="HTML", reply_markup=kb.back_to("fj:home"))
        return True

    added = db.add_force_channel(ch)
    await update.message.reply_text(
        ((f"✅ <b>{_esc(ch['title'])}</b> added to the force-join list."
          if added else
          f"ℹ️ <b>{_esc(ch['title'])}</b> is already on the list.") + warn),
        parse_mode="HTML", reply_markup=kb.back_to("fj:home"))
    return True


_INVITE_RE = re.compile(r"^https://t\.me/\+?[A-Za-z0-9_\-]+/?$")


async def handle_add_link_input(update: Update,
                                context: ContextTypes.DEFAULT_TYPE) -> bool:
    ch = context.user_data.get(PENDING)
    if not ch:
        return False
    text = (update.message.text or "").strip()
    if not _INVITE_RE.match(text):
        context.user_data[AWAIT] = "fj_add_link"
        await update.message.reply_text(
            "❗️ Send a valid invite link (it looks like "
            "<code>https://t.me/+AbCdEf…</code>).",
            parse_mode="HTML", reply_markup=kb.back_to("fj:home"))
        return True
    ch["url"] = text
    context.user_data.pop(PENDING, None)
    added = db.add_force_channel(ch)
    await update.message.reply_text(
        (f"✅ <b>{_esc(ch['title'])}</b> added to the force-join list."
         if added else
         f"ℹ️ <b>{_esc(ch['title'])}</b> is already on the list."),
        parse_mode="HTML", reply_markup=kb.back_to("fj:home"))
    return True
