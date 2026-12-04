"""In-memory sliding-window rate limit, keyed by client."""

import math
import time
from collections import deque
from collections.abc import Callable

_MAX_KEYS = 10_000


class SlidingWindowLimiter:
    """Single-process limiter for the event loop thread. Restarting the server
    resets it; it is a cost guard, not an abuse-proof quota."""

    def __init__(
        self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - self._window:
            hits.popleft()
        return hits

    def acquire(self, key: str) -> float | None:
        """Record a hit and return None, or return seconds until one is allowed."""
        now = self._clock()
        if len(self._hits) >= _MAX_KEYS and key not in self._hits:
            for stale in [k for k, v in self._hits.items() if not v or v[-1] <= now - self._window]:
                del self._hits[stale]
            if len(self._hits) >= _MAX_KEYS:
                return self._window  # Too many active clients; refuse instead of growing.
        hits = self._prune(key, now)
        if len(hits) >= self._limit:
            return max(0.0, hits[0] + self._window - now)
        hits.append(now)
        return None

    def refund(self, key: str) -> None:
        """Undo the latest hit for a request that did not start a review."""
        hits = self._hits.get(key)
        if hits:
            hits.pop()


def retry_after(seconds: float) -> str:
    return str(max(1, math.ceil(seconds)))
