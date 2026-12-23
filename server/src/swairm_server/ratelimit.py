"""In-memory rate limiting (docs/internals/authentication.md#rate-limiting).

The alpha runs a single server worker, so counters live in the process. Each
limiter counts events per key (a client address, an account) in a sliding window.
"""

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

# Keys tracked per limiter: beyond this, the oldest key is dropped, so a flood of
# distinct keys cannot exhaust memory.
MAX_KEYS = 100_000


@dataclass
class SlidingWindowLimiter:
    limit: int
    window_seconds: float
    clock: Callable[[], float] = time.monotonic
    _events: dict[str, deque[float]] = field(default_factory=dict)
    # Sync routes run in a thread pool: every read-modify-write holds this lock.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _recent(self, key: str) -> deque[float]:
        events = self._events.pop(key, None) or deque()
        cutoff = self.clock() - self.window_seconds
        while events and events[0] <= cutoff:
            events.popleft()
        # Re-inserted last: dict order then runs from least to most recently used.
        self._events[key] = events
        if len(self._events) > MAX_KEYS:
            del self._events[next(iter(self._events))]
        return events

    def blocked(self, key: str) -> bool:
        """True if the key has reached its limit in the current window."""
        with self._lock:
            return len(self._recent(key)) >= self.limit

    def hit(self, key: str) -> bool:
        """Count one event; True if it is allowed, False if the key is over its limit."""
        with self._lock:
            events = self._recent(key)
            if len(events) >= self.limit:
                return False
            events.append(self.clock())
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)
