"""Streaming uploads to the Bot API with real progress (speed / ETA)."""
import asyncio
import logging
import os
import time

import httpx

import emojis
from progress import TransferRate

log = logging.getLogger("ytbot.uploader")

CONNECT_TIMEOUT = 60.0
OP_TIMEOUT = 600.0
CHUNK_SIZE = 1024 * 1024

_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()


class UploadFailed(Exception):
    """The Bot API refused the upload."""


async def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        async with _client_lock:
            if _client is None or _client.is_closed:
                _client = httpx.AsyncClient(
                    timeout=httpx.Timeout(OP_TIMEOUT, connect=CONNECT_TIMEOUT,
                                          pool=CONNECT_TIMEOUT),
                    limits=httpx.Limits(max_keepalive_connections=8,
                                        max_connections=16,
                                        keepalive_expiry=90.0),
                    http2=False,
                )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        try:
            await _client.aclose()
        except Exception:
            pass
    _client = None


class _ProgressTracker:
    def __init__(self, total: int, state: dict):
        self.total = total
        self.state = state
        self.sent = 0
        self._rate = TransferRate()
        state.update({"total": total, "done": 0, "percent": 0.0,
                      "speed": 0, "eta": None})

    def advance(self, n: int) -> None:
        self.sent += n
        speed = self._rate.update(self.sent)
        st = self.state
        st["done"] = self.sent
        st["percent"] = (self.sent / self.total * 100) if self.total else 0.0
        st["speed"] = speed or 0
        st["eta"] = max(0.0, (self.total - self.sent) / speed) if speed else None
        st["last_progress"] = time.monotonic()

    def reset(self) -> None:
        self.sent = 0
        self._rate.reset()
        self.state.update({"done": 0, "percent": 0.0, "speed": 0, "eta": None,
                           "last_progress": time.monotonic()})


def _field(boundary: str, name: str, value: str) -> bytes:
    return (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n").encode("utf-8")


def _file_header(boundary: str, name: str, filename: str, mime: str) -> bytes:
    safe = filename.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{safe}"\r\n'
            f"Content-Type: {mime}\r\n\r\n").encode("utf-8")


def _multipart_parts(boundary: str, data: dict[str, str], path: str,
                     media_field: str, filename: str, mime: str,
                     thumbnail: str | None) -> tuple[list, int]:
    parts: list = []
    for k, v in data.items():
        parts.append(_field(boundary, k, v))
    if thumbnail and os.path.exists(thumbnail):
        parts.append(_file_header(boundary, "thumbnail",
                                  os.path.basename(thumbnail), "image/jpeg"))
        parts.append(("file", thumbnail))
        parts.append(b"\r\n")
    parts.append(_file_header(boundary, media_field, filename, mime))
    parts.append(("file", path))
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))

    total = 0
    for p in parts:
        total += os.path.getsize(p[1]) if isinstance(p, tuple) else len(p)
    return parts, total


async def _stream_body(parts: list, tracker: "_ProgressTracker", media_path: str):
    for part in parts:
        if isinstance(part, tuple):
            file_path = part[1]
            is_media = os.path.abspath(file_path) == os.path.abspath(media_path)
            with open(file_path, "rb") as f:
                while True:
                    chunk = await asyncio.to_thread(f.read, CHUNK_SIZE)
                    if not chunk:
                        break
                    if is_media:
                        tracker.advance(len(chunk))
                    yield chunk
        else:
            yield part


def _stringify(value):
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


async def send_media_with_progress(bot, chat_id, method: str, media_field: str,
                                   path: str, filename: str, mime: str,
                                   state: dict, params: dict | None = None,
                                   thumbnail: str | None = None,
                                   caption: str | None = None,
                                   parse_mode: str | None = "HTML"):
    url = f"{bot.base_url}/{method}"

    data: dict[str, str] = {"chat_id": str(chat_id)}
    if caption:
        try:
            new, pm, changed = emojis.transform(caption, parse_mode)
            if changed:
                caption, parse_mode = new, pm
        except Exception:
            pass
        data["caption"] = caption
        if parse_mode:
            data["parse_mode"] = parse_mode if isinstance(parse_mode, str) else "HTML"
    for k, v in (params or {}).items():
        if v is None:
            continue
        data[k] = _stringify(v)

    tracker = _ProgressTracker(os.path.getsize(path), state)
    client = await _get_client()

    last_exc: Exception | None = None
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(2)
            tracker.reset()
        boundary = "----YTBot" + os.urandom(16).hex()
        parts, body_len = _multipart_parts(boundary, data, path, media_field,
                                           filename, mime, thumbnail)
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(body_len),
        }
        try:
            resp = await client.post(
                url, headers=headers,
                content=_stream_body(parts, tracker, path))
            try:
                payload = resp.json()
            except ValueError as e:
                raise UploadFailed(f"Bot API returned non-JSON (HTTP {resp.status_code})") from e
            if not payload.get("ok"):
                raise UploadFailed(
                    f"Telegram: {payload.get('description') or f'HTTP {resp.status_code}'}")
            state["percent"] = 100.0
            state["done"] = state.get("total", 0)
            try:
                from telegram import Message
                return Message.de_json(payload["result"], bot)
            except Exception:
                log.exception("upload succeeded but the response was unparseable")
                return None
        except httpx.ConnectError as e:
            log.warning("upload connection attempt %d failed: %s", attempt + 1, e)
            last_exc = e
        except (httpx.TransportError, httpx.TimeoutException) as e:
            raise UploadFailed(
                "Upload response is uncertain; media may already have been delivered. "
                "Check the Telegram chat before retrying.") from e

    raise UploadFailed(f"network error while uploading: {last_exc}") from last_exc
