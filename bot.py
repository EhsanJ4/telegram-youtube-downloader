"""Entry point for the YouTube downloader bot."""
import asyncio
import logging
import os

from telegram import Update
from telegram import BotCommand
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

import config
import cookies
import database as db
import emojis
import yt_runtime
from emojis import EmojiBot
from handlers import admin_handlers as adm
from handlers import emoji_admin
from handlers import forcejoin_admin
from handlers import user_handlers as usr

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("ytbot")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Last-resort handler for anything a handler didn't catch."""
    err = context.error
    log.error("Unhandled exception", exc_info=err)

    import telegram.error
    if isinstance(err, (asyncio.CancelledError,
                        telegram.error.Conflict,
                        telegram.error.TimedOut,
                        telegram.error.NetworkError,
                        telegram.error.RetryAfter)):
        return

    chat_id = None
    if isinstance(update, Update):
        if update.callback_query is not None:
            try:
                await update.callback_query.answer(
                    "⚠️ Something went wrong — please try again.", show_alert=True)
            except Exception:
                pass
        if update.effective_chat is not None:
            chat_id = update.effective_chat.id

    if chat_id is not None:
        try:
            await context.bot.send_message(
                chat_id,
                "⚠️ Something went wrong while handling that.\n"
                "Please try again — if it keeps happening, send the link again "
                "in a minute.")
        except Exception:
            pass

    try:
        import traceback
        tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        await _notify_admins(
            context.bot,
            "🐞 <b>Unhandled exception</b>\n"
            f"<code>{_esc(tb[-1200:])}</code>")
    except Exception:
        pass


_disk_backup_watcher: asyncio.Task | None = None


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def _notify_admins(bot, text: str) -> None:
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception:
            pass


async def _watch_disk_emoji_backups(app: Application) -> None:
    """Background watcher: auto-import emoji_backup*.json dropped into the bot folder."""
    while True:
        try:
            res = await emojis.import_backup_from_disk(app.bot)
            if res and res["ok"]:
                extras = []
                if res["skipped"]:
                    extras.append(f"{res['skipped']} skipped (unknown ids)")
                if res["invalid"]:
                    extras.append(f"{res['invalid']} invalid entries")
                extra_txt = f" ({', '.join(extras)})" if extras else ""
                await _notify_admins(
                    app.bot,
                    "🎨 <b>Emoji backup auto-imported</b> from the bot folder: "
                    f"<code>{_esc(res['file'])}</code> — "
                    f"<b>{res['imported']}</b> mapping(s) restored{extra_txt}.\n"
                    f"File renamed to <code>{_esc(res['renamed_to'])}</code>.")
            elif res:
                await _notify_admins(
                    app.bot,
                    f"⚠️ Found <code>{_esc(res['file'])}</code> in the bot "
                    "folder but couldn't import it: "
                    f"{_esc(res['error'] or 'unknown error')}\n"
                    f"Renamed to <code>{_esc(res['renamed_to'])}</code> — fix "
                    "the file and drop it in again.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("disk emoji-backup watcher iteration failed")
        await asyncio.sleep(60)


async def post_init(app: Application) -> None:
    commands = [
        BotCommand("start", "Start the bot"),
        BotCommand("help", "How to use the bot"),
        BotCommand("history", "View your latest downloads"),
        BotCommand("account", "Check your daily quota and info"),
    ]
    await app.bot.set_my_commands(commands)

    global _disk_backup_watcher
    _disk_backup_watcher = asyncio.create_task(_watch_disk_emoji_backups(app))


async def post_shutdown(app: Application) -> None:
    global _disk_backup_watcher
    task = _disk_backup_watcher
    _disk_backup_watcher = None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    try:
        import uploader
        await uploader.aclose()
    except Exception:
        pass


def _build_bot() -> EmojiBot:
    request = HTTPXRequest(
        connection_pool_size=256,
        connect_timeout=60,
        read_timeout=600,
        write_timeout=600,
        media_write_timeout=600,
    )
    kwargs: dict = {"token": config.BOT_TOKEN, "request": request}
    if config.LOCAL_MODE:
        kwargs.update(
            base_url=config.BASE_URL,
            base_file_url=config.BASE_FILE_URL,
            local_mode=True,
        )
        log.info("Local Bot API mode is enabled: %s", config.BASE_URL)
    return EmojiBot(**kwargs)


def build_application() -> Application:
    builder = (ApplicationBuilder().bot(_build_bot())
               .post_init(post_init).post_shutdown(post_shutdown))

    builder = builder.concurrent_updates(True)

    app = builder.build()

    # -- commands --
    app.add_handler(CommandHandler("start", usr.start))
    app.add_handler(CommandHandler("help", usr.help_cmd))
    app.add_handler(CommandHandler("history", usr.history))
    app.add_handler(CommandHandler("account", usr.account))
    app.add_handler(CommandHandler(["panel", "admin"], adm.panel_cmd))

    # -- callbacks --
    app.add_handler(CallbackQueryHandler(usr.on_quality, pattern=r"^q:"))
    app.add_handler(CallbackQueryHandler(usr.on_playlist_choice, pattern=r"^pl:"))
    app.add_handler(CallbackQueryHandler(usr.on_playlist_quality, pattern=r"^plq:"))
    app.add_handler(CallbackQueryHandler(usr.on_subtitle_menu, pattern=r"^sub:"))
    app.add_handler(CallbackQueryHandler(usr.on_subtitle_lang, pattern=r"^sl:"))
    app.add_handler(CallbackQueryHandler(usr.on_hardsub_quality, pattern=r"^hq:"))
    app.add_handler(CallbackQueryHandler(usr.on_check_join, pattern=r"^checkjoin$"))
    app.add_handler(CallbackQueryHandler(adm.on_admin_callback, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(adm.on_setting_callback, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(adm.on_ban_callback, pattern=r"^ban:"))
    app.add_handler(CallbackQueryHandler(adm.on_user_links_callback, pattern=r"^usrlinks:"))
    app.add_handler(CallbackQueryHandler(emoji_admin.on_emoji_callback, pattern=r"^emo:"))
    app.add_handler(CallbackQueryHandler(forcejoin_admin.on_forcejoin_callback, pattern=r"^fj:"))

    # -- text messages (links, menu buttons, admin input) --
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, usr.handle_link))

    # -- admin-only rich input: cookies.txt uploads, custom-emoji stickers --
    app.add_handler(MessageHandler(filters.Document.ALL, adm.on_admin_document))
    app.add_handler(MessageHandler(filters.Sticker.ALL, adm.on_admin_sticker))

    app.add_error_handler(on_error)
    return app


def main() -> None:
    os.umask(0o077)
    config.validate()
    db.init()
    log.info(yt_runtime.startup_report())
    log.info(cookies.startup_report())
    if getattr(config, "POT_PROVIDER_REQUIRED", False):
        pot = cookies.pot_provider_status()
        if not pot["ready"]:
            raise SystemExit(
                "PO Token provider is required but not ready: "
                + (pot["error"] or "unknown provider error")
            )
    app = build_application()
    log.info("Bot started. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
