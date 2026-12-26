"""Admin panel: premium (custom) emoji customization."""
import io
import json
import logging

from telegram import Update
from telegram.ext import ContextTypes

import database as db
import emojis
import keyboards as kb
from handlers.common import download_small_document, is_admin

log = logging.getLogger("ytbot.emoji_admin")

AWAIT = "admin_await"
TARGET = "emoji_target_idx"


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _home_text(mapping: dict[str, str]) -> str:
    capable = emojis.capability()
    cap_line = {
        "1": "🟢 Confirmed: this bot CAN display premium emojis.",
        "0": ("🔴 Last check: Telegram did not render them — the bot owner "
              "needs an active <b>Telegram Premium</b> subscription (or the "
              "bot needs a Fragment collectible username). Mappings stay "
              "saved; tap \"Test capability\" again after upgrading."),
    }.get(capable, "⚪️ Capability not tested yet — tap \"🧪 Test capability\".")
    return (
        "🎨 <b>Emoji customization</b>\n\n"
        "Every emoji the bot uses is listed below — tap one to replace it "
        "with a <b>premium (animated) emoji</b> everywhere in the bot's "
        "messages. Customized emojis carry a ✓.\n\n"
        f"Customized: <b>{len(mapping)}</b> / {len(emojis.EMOJI_REGISTRY)}\n"
        f"{cap_line}\n\n"
        "ℹ️ Telegram rule: bots can send premium emojis when the <b>bot owner "
        "has Telegram Premium</b> (private/group chats) or the bot owns a "
        "Fragment username. Otherwise the normal emojis are shown — nothing "
        "breaks."
    )


async def _show_home(query, page: int = 0) -> None:
    mapping = emojis.get_map()
    await query.edit_message_text(
        _home_text(mapping), parse_mode="HTML",
        reply_markup=kb.emoji_panel(mapping, page=page))


def _page_of(idx: int) -> int:
    return idx // kb.EMOJI_PAGE_SIZE


async def _show_detail(query_or_message, context: ContextTypes.DEFAULT_TYPE,
                       idx: int, edit: bool = True) -> None:
    try:
        emoji, label = emojis.EMOJI_REGISTRY[idx]
    except IndexError:
        return
    base = emojis.strip_vs(emoji)
    mapping = emojis.get_map()
    current = mapping.get(base)

    lines = [
        f"🎨 <b>Customize emoji</b>  {emoji}",
        f"Used for: <i>{_esc(label)}</i>\n",
    ]
    if current:
        lines.append(f"Current premium id: <code>{_esc(current)}</code>")
    else:
        lines.append("Currently: default (not customized)")
    lines += [
        "",
        "Send me the <b>premium emoji</b> you want to use instead — in any "
        "of these ways:",
        "• send a message containing that emoji (Premium account needed to send it)",
        "• forward any message that contains it",
        "• send it as a custom-emoji sticker",
        "• or paste its numeric <b>custom_emoji_id</b>",
        "",
        "💡 Tip: forward a message with the emoji to @JsonDumpBot to see its id.",
    ]
    context.user_data[AWAIT] = "emoji_set"
    context.user_data[TARGET] = idx
    markup = kb.emoji_detail_keyboard(idx, bool(current), _page_of(idx))
    text = "\n".join(lines)
    if edit:
        await query_or_message.edit_message_text(text, parse_mode="HTML",
                                                 reply_markup=markup)
    else:
        await query_or_message.reply_text(text, parse_mode="HTML",
                                          reply_markup=markup)


def _registry_index(parts: list[str]) -> int | None:
    if len(parts) < 3:
        return None
    try:
        idx = int(parts[2])
    except (TypeError, ValueError):
        return None
    return idx if 0 <= idx < len(emojis.EMOJI_REGISTRY) else None


def _page_number(parts: list[str]) -> int:
    if len(parts) < 3:
        return 0
    try:
        return max(0, int(parts[2]))
    except (TypeError, ValueError):
        return 0


async def on_emoji_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        return await query.answer("⛔️ Access denied.", show_alert=True)
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else "home"

    if action in ("home", "page"):
        await query.answer()
        context.user_data.pop(AWAIT, None)
        context.user_data.pop(TARGET, None)
        page = _page_number(parts) if action == "page" else 0
        return await _show_home(query, page)

    if action in ("pick", "reset", "preview"):
        idx = _registry_index(parts)
        if idx is None:
            await query.answer("⚠️ That button is out of date — reopening the list.",
                               show_alert=True)
            return await _show_home(query)

        if action == "pick":
            await query.answer()
            return await _show_detail(query, context, idx)

        emoji, label = emojis.EMOJI_REGISTRY[idx]
        if action == "reset":
            db.clear_emoji(emojis.strip_vs(emoji))
            emojis.invalidate()
            await query.answer(f"{emoji} reset to default ✅")
            return await _show_detail(query, context, idx)

        await query.answer()
        await _send_preview(context, update.effective_chat.id, emoji, label)
        return

    if action == "mode":
        emojis.set_mode("off" if emojis.mode() == "auto" else "auto")
        await query.answer("Mode updated ✅")
        return await _show_home(query)

    if action == "btnicons":
        emojis.set_buttons_enabled(not emojis.buttons_enabled())
        await query.answer(
            "Button icons toggled. Note: in LOCAL_MODE this needs a Bot API "
            "server on 9.4+.", show_alert=not emojis.buttons_enabled())
        return await _show_home(query)

    if action == "testcap":
        await query.answer("Sending a test message…")
        capable, result = await emojis.probe_capability(context.bot,
                                                        update.effective_chat.id)
        if capable is True:
            note = "🟢 <b>It works!</b> Premium emojis will be used everywhere."
        elif capable is False:
            note = ("🔴 Telegram did not render the premium emoji (see the test "
                    "message above). The bot owner needs <b>Telegram Premium</b> "
                    "(or the bot a Fragment username). Your mappings stay saved "
                    "and activate automatically once that's in place — just run "
                    "this test again then.")
        else:
            note = f"⚠️ Couldn't run the test: {_esc(str(result))}"
        await context.bot.send_message(update.effective_chat.id, note,
                                       parse_mode="HTML")
        return await _show_home(query)

    if action == "resetall":
        await query.answer()
        return await query.edit_message_text(
            "♻️ Remove <b>all</b> emoji customizations and go back to the "
            "default emojis?", parse_mode="HTML",
            reply_markup=kb.emoji_resetall_confirm())

    if action == "resetall_yes":
        n = db.clear_all_emojis()
        emojis.invalidate()
        await query.answer(f"Removed {n} mapping(s) ✅")
        return await _show_home(query)

    if action == "export":
        await query.answer("Preparing the backup…")
        return await _send_backup(context, update.effective_chat.id)

    if action == "import":
        await query.answer()
        context.user_data[AWAIT] = "emoji_import"
        return await query.edit_message_text(
            "📥 <b>Import emoji backup</b>\n\n"
            "Send the <code>emoji_backup.json</code> here as a document — or "
            "<b>paste its JSON as text</b> (the export includes a tap-to-copy "
            "code block; pasting works on every server setup).\n\n"
            "🖥 <b>Server fallback:</b> drop the file into the bot folder on "
            "the server — it's detected automatically within a minute, "
            "imported, and you get a report here.\n\n"
            "Mappings are <b>merged</b>: an emoji present in the backup "
            "overwrites its current mapping, everything else is kept. Ids are "
            "verified with Telegram before being saved.",
            parse_mode="HTML", reply_markup=kb.back_to("emo:home"))


def _extract_custom_emoji_id(message) -> str | None:
    for ents in (message.entities or (), message.caption_entities or ()):
        for ent in ents:
            if getattr(ent, "type", "") == "custom_emoji" and ent.custom_emoji_id:
                return str(ent.custom_emoji_id)
    sticker = getattr(message, "sticker", None)
    if sticker is not None and getattr(sticker, "custom_emoji_id", None):
        return str(sticker.custom_emoji_id)
    text = (message.text or message.caption or "").strip()
    if text.isdigit() and 5 <= len(text) <= 32:
        return text
    return None


async def handle_emoji_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    idx = context.user_data.get(TARGET)
    if idx is None or not (0 <= idx < len(emojis.EMOJI_REGISTRY)):
        return False
    emoji, label = emojis.EMOJI_REGISTRY[idx]
    base = emojis.strip_vs(emoji)

    cid = _extract_custom_emoji_id(update.message)
    if not cid:
        context.user_data[AWAIT] = "emoji_set"
        await update.message.reply_text(
            "❗️ I couldn't find a premium emoji in that message.\n"
            "Send a message containing the custom emoji, its numeric id, or "
            "the emoji as a sticker — or tap Back.",
        )
        return True

    sticker = await emojis.validate_custom_emoji(context.bot, cid)
    if sticker is None:
        context.user_data[AWAIT] = "emoji_set"
        await update.message.reply_text(
            f"❌ Telegram doesn't recognise <code>{_esc(cid)}</code> as a "
            "custom emoji id. Double-check it and try again.",
            parse_mode="HTML",
        )
        return True

    db.set_emoji(base, cid, getattr(sticker, "emoji", "") or "")
    emojis.invalidate()
    context.user_data.pop(TARGET, None)

    await update.message.reply_text(
        f"✅ Saved! {emoji} is now mapped to premium emoji "
        f"<code>{_esc(cid)}</code>.", parse_mode="HTML")
    await _send_preview(context, update.effective_user.id, emoji, label)

    capable: bool | None = True if emojis.capability() == "1" else None
    if capable is None:
        capable, _ = await emojis.probe_capability(context.bot, update.effective_user.id)
    if capable is False:
        await context.bot.send_message(
            update.effective_user.id,
            "⚠️ Right now Telegram shows the <b>default</b> emoji instead of "
            "the premium one, because the bot owner doesn't have Telegram "
            "Premium (and the bot has no Fragment username). The mapping is "
            "saved — once the owner has Premium, run \"🧪 Test capability\" "
            "in the emoji panel and it activates everywhere automatically.",
            parse_mode="HTML")
    mapping = emojis.get_map()
    await context.bot.send_message(
        update.effective_user.id, _home_text(mapping), parse_mode="HTML",
        reply_markup=kb.emoji_panel(mapping, page=_page_of(idx)))
    return True


_MAX_BACKUP_BYTES = 1024 * 1024


async def _send_backup(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    payload = emojis.export_backup()
    n = len(payload.get("mappings") or {})
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        await context.bot.send_document(
            chat_id=chat_id, document=io.BytesIO(data),
            filename="emoji_backup.json",
            caption=(f"🎨 Emoji backup — <b>{n}</b> mapping(s), "
                     f"mode: {payload.get('mode')}, "
                     f"button icons: {'on' if payload.get('buttons_enabled') else 'off'}.\n\n"
                     "To restore (on this or any other server): Admin Panel → "
                     "🎨 Emojis → 📥 Import backup, then send this file — or "
                     "simply copy the JSON from the next message and paste it "
                     "there."),
            parse_mode="HTML")
    except Exception as e:
        log.exception("emoji backup export failed")
        await context.bot.send_message(
            chat_id, f"❌ Couldn't send the backup: {_esc(str(e)[:150])}")
        return
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(compact) <= 3500:
        try:
            from telegram.ext import ExtBot
            await ExtBot.send_message(
                context.bot, chat_id=chat_id,
                text=f"<pre>{_esc(compact)}</pre>", parse_mode="HTML")
        except Exception as e:
            log.info("copyable backup message failed: %s", e)


async def handle_import_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    return await _apply_import(update, context, update.message.text or "")


async def handle_import_document(update: Update,
                                 context: ContextTypes.DEFAULT_TYPE) -> bool:
    doc = update.message.document
    if doc.file_size and doc.file_size > _MAX_BACKUP_BYTES:
        await update.message.reply_text(
            "❌ That file is too large to be an emoji backup.")
        return True
    status = await update.message.reply_text("⏳ Reading the backup…")
    try:
        data = await download_small_document(context.bot, doc, _MAX_BACKUP_BYTES)
    except Exception as e:
        log.exception("emoji backup download failed")
        await status.edit_text(
            f"❌ Couldn't read that file from Telegram:\n{str(e)[:200]}\n\n"
            "Tip: you can also open the file and paste its JSON here as text.")
        return True
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else data.decode("latin-1")
    await status.delete()
    return await _apply_import(update, context, text)


async def _apply_import(update: Update, context: ContextTypes.DEFAULT_TYPE,
                        text: str) -> bool:
    try:
        payload = json.loads(text)
    except ValueError:
        context.user_data[AWAIT] = "emoji_import"
        await update.message.reply_text(
            "❌ That isn't valid JSON. Send the <code>emoji_backup.json</code> "
            "exported from the 🎨 panel (as a document or pasted text).",
            parse_mode="HTML", reply_markup=kb.back_to("emo:home"))
        return True

    result = await emojis.import_backup(context.bot, payload)
    if not result["ok"]:
        context.user_data[AWAIT] = "emoji_import"
        await update.message.reply_text(
            f"❌ Import failed: {_esc(result.get('error') or 'unknown error')}",
            reply_markup=kb.back_to("emo:home"))
        return True

    lines = ["✅ <b>Backup imported!</b>",
             f"• {result['imported']} mapping(s) restored"]
    if result["skipped"]:
        lines.append(f"• {result['skipped']} skipped — Telegram no longer "
                     "recognises those emoji ids")
    if result["invalid"]:
        lines.append(f"• {result['invalid']} invalid entrie(s) ignored")
    lines.append("\nRun 🧪 Test capability to confirm they render on this bot.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")

    mapping = emojis.get_map()
    await context.bot.send_message(
        update.effective_user.id, _home_text(mapping), parse_mode="HTML",
        reply_markup=kb.emoji_panel(mapping))
    return True


async def _send_preview(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                        emoji: str, label: str) -> None:
    sample = (f"{emoji} Preview — <b>{_esc(label)}</b>\n"
              f"{emoji} This is how your messages will look. {emoji}")
    html, _n = emojis.emojify(sample)
    try:
        from telegram.ext import ExtBot
        await ExtBot.send_message(context.bot, chat_id=chat_id, text=html,
                                  parse_mode="HTML")
    except Exception as e:
        log.warning("emoji preview failed: %s", e)
        await context.bot.send_message(
            chat_id,
            f"⚠️ Preview couldn't be sent: {str(e)[:150]}")
