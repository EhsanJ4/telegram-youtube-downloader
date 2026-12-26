"""Shared helpers used across handlers."""
import asyncio
import logging
import os

from telegram import Update
from telegram.ext import ContextTypes

import config
import database as db

log = logging.getLogger("ytbot.common")


def is_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


_CONTAINER_DATA_DIR = "/var/lib/telegram-bot-api"


def _remap_container_path(raw: str) -> str:
    if (config.BOT_API_DATA_DIR and raw.startswith(_CONTAINER_DATA_DIR + "/")):
        return config.BOT_API_DATA_DIR + raw[len(_CONTAINER_DATA_DIR):]
    return ""


def _raw_file_path(fp: str, base: str) -> str:
    if not fp.startswith("http"):
        return fp
    if base and fp.startswith(base):
        raw = fp[len(base):]
        while raw.startswith("//"):
            raw = raw[1:]
        return raw
    return ""


async def download_small_document(bot, document, max_bytes: int) -> bytes:
    import urllib.parse
    import httpx

    tg_file = await document.get_file()
    fp = tg_file.file_path or ""
    base = (getattr(bot, "base_file_url", "") or "").rstrip("/")
    raw = _raw_file_path(fp, base)

    def _cap(data: bytes) -> bytes:
        return data[:max_bytes + 1]

    for candidate_path in (raw, _remap_container_path(raw)):
        if candidate_path and os.path.isfile(candidate_path):
            with open(candidate_path, "rb") as f:
                return f.read(max_bytes + 1)

    try:
        return _cap(bytes(await tg_file.download_as_bytearray()))
    except Exception as first_err:
        candidates: list[str] = []
        if fp.startswith("http"):
            candidates.append(fp)
        if base and raw:
            candidates += [
                f"{base}/{raw.lstrip('/')}",
                f"{base}{raw}" if raw.startswith("/") else f"{base}/{raw}",
                f"{base}/{urllib.parse.quote(raw.lstrip('/'))}",
            ]
        seen: set[str] = set()
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                for url in candidates:
                    if url in seen:
                        continue
                    seen.add(url)
                    try:
                        resp = await client.get(url)
                        if resp.status_code == 200 and resp.content:
                            log.info("document fetched via HTTP fallback: %s", url)
                            return _cap(resp.content)
                    except httpx.HTTPError:
                        continue
        except Exception:
            pass

        try:
            data = await _public_api_download(bot, document.file_id)
            if data:
                log.info("document fetched via the public Bot API fallback")
                return _cap(data)
        except Exception as e:
            log.info("public-API document fallback failed: %s", e)

        log.error("all document download strategies failed (file_path=%r)", fp)
        raise first_err


async def _public_api_download(bot, file_id: str) -> bytes | None:
    import httpx
    token = getattr(bot, "token", "") or ""
    if not token:
        return None
    base = f"https://api.telegram.org/bot{token}"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(f"{base}/getFile", params={"file_id": file_id})
        payload = resp.json()
        if not payload.get("ok"):
            log.info("public getFile refused: %s", payload.get("description"))
            return None
        fp = (payload.get("result") or {}).get("file_path") or ""
        if not fp:
            return None
        file_resp = await client.get(
            f"https://api.telegram.org/file/bot{token}/{fp}")
        if file_resp.status_code == 200 and file_resp.content:
            return file_resp.content
    return None


def member_chat_ref(ch: dict) -> int | str | None:
    chat = str(ch.get("chat") or "").strip()
    if not chat:
        return None
    if chat.lstrip("-").isdigit():
        return int(chat)
    return chat if chat.startswith("@") else f"@{chat}"


def _is_joined(member) -> bool:
    status = getattr(member, "status", "")
    if status in ("creator", "administrator", "member"):
        return True
    return status == "restricted" and bool(getattr(member, "is_member", False))


async def missing_channels(context: ContextTypes.DEFAULT_TYPE,
                            user_id: int) -> list[dict]:
    if is_admin(user_id):
        return []
    channels = db.get_force_channels()
    if not channels:
        return []

    checkable = [(ch, member_chat_ref(ch)) for ch in channels]
    checkable = [(ch, ref) for ch, ref in checkable if ref is not None]
    if not checkable:
        return []

    async def _check(ch: dict, ref):
        try:
            return ch, await context.bot.get_chat_member(ref, user_id)
        except Exception as e:
            log.info("membership check skipped for %s (bot admin there?): %s", ref, e)
            return ch, None

    results = await asyncio.gather(*(_check(ch, ref) for ch, ref in checkable))

    missing: list[dict] = []
    for ch, member in results:
        if member is None:
            continue
        if not _is_joined(member):
            missing.append(ch)
    return missing


async def check_membership(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    return not await missing_channels(context, update.effective_user.id)
