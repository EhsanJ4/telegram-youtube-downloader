"""Monotonic, recent-window transfer-rate samples for status displays."""
from collections import deque
import time


class TransferRate:
    def __init__(self, window: float = 8.0):
        self.window = window
        self.reset()

    def reset(self):
        self.samples = deque()
        self.started = time.monotonic()
        self.last = self.started
        self.done = 0

    def update(self, done: int) -> float | None:
        now = time.monotonic()
        if done < self.done:
            self.reset()
        self.done = done
        self.last = now
        self.samples.append((now, done))
        while len(self.samples) > 1 and now - self.samples[1][0] > self.window:
            self.samples.popleft()
        start, bytes_at_start = self.samples[0]
        if now - start < 0.5 or done <= bytes_at_start:
            return None
        return (done - bytes_at_start) / (now - start)
