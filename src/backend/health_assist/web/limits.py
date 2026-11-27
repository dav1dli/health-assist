"""Per-identity sliding-window rate limits.

Each identity (``google:<email>`` or ``local:<name>``) has its own window, so one busy
client never throttles another. Limits are per process and reset on restart, which is
acceptable for a single-worker household app. There is deliberately no global
concurrency semaphore: bursts wait for a pooled connection instead of being rejected.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class RateLimiter:
    """At most ``maximum`` calls per ``window`` seconds per key."""

    # Forget idle keys once this many are tracked (bounds memory).
    MAX_KEYS = 1024

    def __init__(self, maximum: int, window: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.maximum = maximum
        self.window = window
        self.clock = clock
        self._calls: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """Record a call for ``key``; False when the key is over its limit."""
        with self._lock:
            now = self.clock()
            calls = self._calls.setdefault(key, deque())
            while calls and calls[0] <= now - self.window:
                calls.popleft()
            if len(calls) >= self.maximum:
                return False
            calls.append(now)
            if len(self._calls) > self.MAX_KEYS:
                self._forget_idle(now)
            return True

    def _forget_idle(self, now: float) -> None:
        for key in [k for k, calls in self._calls.items() if not calls or calls[-1] <= now - self.window]:
            del self._calls[key]
