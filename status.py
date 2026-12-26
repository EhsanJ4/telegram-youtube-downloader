"""Multi-step status bar shown to the user during long operations."""
import asyncio
import contextlib
import logging
import time

from telegram.error import RetryAfter, TelegramError

DONE = "✅"
RUNNING = "\U0001F504"
PENDING = "▫️"

TICK_SECONDS = 1.0
EDIT_INTERVAL_SECONDS = 2.5
log = logging.getLogger("ytbot.status")


class StatusBar:
    def __init__(self, message, steps: list[str]):
        self.message = message
        self.steps = list(steps)
        self.current = -1
        self.detail = ""
        self._last_text = ""
        self.start_time = time.monotonic()
        self._next_edit = 0.0
        self._finished = False
        self._lock = asyncio.Lock()
        self._task = asyncio.create_task(self._ticker())
        owner = asyncio.current_task()
        if owner is not None:
            owner.add_done_callback(lambda _: self._task.cancel())

    async def _ticker(self):
        try:
            while not self._finished:
                await asyncio.sleep(TICK_SECONDS)
                if not self._finished:
                    await self._flush()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _render(self) -> str:
        lines = []
        for i, name in enumerate(self.steps):
            if i < self.current:
                icon = DONE
            elif i == self.current:
                icon = RUNNING
            else:
                icon = PENDING
            lines.append(f"{icon} {name}")

        text = "\n".join(lines)
        if self.detail:
            text += f"\n\n{self.detail}"

        if not self._finished:
            elapsed = int(time.monotonic() - self.start_time)
            mins, secs = divmod(elapsed, 60)
            hours, mins = divmod(mins, 60)
            if hours:
                time_str = f"{hours}h {mins}m {secs}s"
            elif mins:
                time_str = f"{mins}m {secs}s"
            else:
                time_str = f"{secs}s"
            text += f"\n\n⏱ Total elapsed: <code>{time_str}</code>"

        return text

    async def _flush(self) -> None:
        async with self._lock:
            if self._finished:
                return
            text = self._render()
            if text == self._last_text or time.monotonic() < self._next_edit:
                return
            try:
                await self.message.edit_text(
                    text, parse_mode="HTML", disable_web_page_preview=True)
                self._last_text = text
                self._next_edit = time.monotonic() + EDIT_INTERVAL_SECONDS
            except RetryAfter as e:
                delay = e.retry_after
                seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                self._next_edit = time.monotonic() + seconds + 0.1
            except TelegramError as e:
                if "not modified" in str(e).lower():
                    self._last_text = text
                else:
                    log.debug("status edit failed: %s", e)
                self._next_edit = time.monotonic() + EDIT_INTERVAL_SECONDS

    async def step(self, index: int, detail: str = "") -> None:
        self.current = index
        self.detail = detail
        await self._flush()

    async def update_detail(self, detail: str) -> None:
        self.detail = detail
        await self._flush()

    async def finish(self, text: str) -> None:
        self._finished = True
        task = getattr(self, "_task", None)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

        self.current = len(self.steps)
        async with self._lock:
            try:
                await self.message.edit_text(
                    text, parse_mode="HTML", disable_web_page_preview=True)
                self._last_text = text
            except RetryAfter as e:
                delay = e.retry_after
                seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                await asyncio.sleep(seconds + 0.1)
                try:
                    await self.message.edit_text(text, parse_mode="HTML", disable_web_page_preview=True)
                    self._last_text = text
                except TelegramError as retry_error:
                    log.warning("final status edit failed after retry: %s", retry_error)
            except TelegramError as e:
                log.debug("final status edit failed: %s", e)
