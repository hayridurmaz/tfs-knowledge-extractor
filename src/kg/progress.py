"""Progress for long steps: percentage, counts and a rough time left, in the log."""
from __future__ import annotations

import logging
import time


def duration(seconds: float) -> str:
    s = int(seconds)
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


class Progress:
    """Counts work done out of `total` (None = unknown).

    Loops that log every item use `tick()` and put the returned "[37/100 37%, ~2m10s left]" in their line.
    Loops over many small items call `add(n)`, which logs "<what>: 37% (370/1,000), 1m05s, ~1m50s left" at most
    every `every` seconds; `finish()` logs the final line if any was logged before.
    """

    def __init__(self, log: logging.Logger, what: str, total: int | None = None, every: float = 30.0) -> None:
        self.log, self.what, self.total, self.every = log, what, total, every
        self.done = 0
        self.t0 = self.last = time.monotonic()
        self.logged = False

    def _left(self, now: float) -> str:
        if not self.total or not self.done or self.done >= self.total:
            return ""
        return f"~{duration((now - self.t0) / self.done * (self.total - self.done))} left"

    def tick(self) -> str:
        self.done += 1
        if not self.total:
            return f"[{self.done}]"
        left = self._left(time.monotonic())
        return f"[{self.done}/{self.total} {100 * self.done // self.total}%{', ' + left if left else ''}]"

    def line(self, extra: str = "") -> str:
        now = time.monotonic()
        if self.total:
            head = f"{self.what}: {min(100, 100 * self.done // self.total)}% ({self.done:,}/{self.total:,})"
        else:
            head = f"{self.what}: {self.done:,}"
        parts = [head, extra, duration(now - self.t0), self._left(now)]
        return ", ".join(p for p in parts if p)

    def add(self, n: int = 1, extra: str = "") -> None:
        self.done += n
        now = time.monotonic()
        if now - self.last >= self.every:
            self.last = now
            self.logged = True
            self.log.info("%s", self.line(extra))

    def finish(self, extra: str = "") -> None:
        if self.logged:
            self.log.info("%s", self.line(extra))
