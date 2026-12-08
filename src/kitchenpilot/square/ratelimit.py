"""Client-side token bucket.

Square publishes no QPS figure and returns no leaky-bucket headers — their
documented model is reactive (you get a 429 and back off). This bucket is
therefore conservative insurance to keep a long backfill from tripping the
limit in the first place, not an implementation of a documented quota.
"""

from __future__ import annotations

import threading
import time


class TokenBucket:
    """Simple thread-safe token bucket limiter.

    Refills at `rate` tokens per second up to `capacity`. `acquire()` blocks
    until a token is available.
    """

    def __init__(self, rate: float, capacity: float | None = None, *, sleep=time.sleep,
                 monotonic=time.monotonic) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self.rate = rate
        self.capacity = capacity if capacity is not None else max(1.0, rate)
        self._tokens = self.capacity
        self._sleep = sleep
        self._monotonic = monotonic
        self._updated = monotonic()
        self._lock = threading.Lock()

    def _refill_locked(self) -> None:
        now = self._monotonic()
        elapsed = now - self._updated
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._updated = now

    def acquire(self, tokens: float = 1.0) -> float:
        """Block until `tokens` are available. Returns seconds spent waiting."""
        if tokens > self.capacity:
            raise ValueError("requested more tokens than bucket capacity")
        waited = 0.0
        while True:
            with self._lock:
                self._refill_locked()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                delay = deficit / self.rate
            self._sleep(delay)
            waited += delay
