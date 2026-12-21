"""Politeness and resilience: token-bucket rate limiting, retry, TTL cache.

sleep/clock are injectable so unit tests run on fake time (no real waiting).
"""
from __future__ import annotations

import asyncio
import random
from collections.abc import Callable, Hashable


class RateLimiter:
    def __init__(self, interval_s: float, *, sleep=asyncio.sleep,
                 clock: Callable[[], float] | None = None, jitter: float = 0.3):
        self.interval_s = interval_s
        self.jitter = jitter
        self._sleep = sleep
        import time
        self._clock = clock or time.monotonic
        self._last: float | None = None
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = self._clock()
            wait = (self._last + self.interval_s - now) if self._last is not None else 0
            if wait > 0:
                await self._sleep(wait + random.uniform(0, self.jitter))
            self._last = self._clock()


class RetryTransport:
    """Wrap an async callable doing HTTP; retry on marked-transient exceptions."""
    def __init__(self, max_attempts: int = 4, base_delay_s: float = 1.5, *,
                 sleep=asyncio.sleep, is_transient: Callable[[Exception], bool]):
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self._sleep = sleep
        self._is_transient = is_transient

    async def run(self, fn, *args, **kwargs):
        last: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:
                if not self._is_transient(exc) or attempt == self.max_attempts:
                    raise
                last = exc
                await self._sleep(self.base_delay_s * (2 ** (attempt - 1)))
        raise last  # pragma: no cover


class TTLCache:
    def __init__(self, ttl_s: float, clock: Callable[[], float] | None = None):
        self.ttl_s = ttl_s
        import time
        self._clock = clock or time.monotonic
        self._store: dict[Hashable, tuple[float, object]] = {}

    def get(self, key: Hashable):
        item = self._store.get(key)
        if not item:
            return None
        exp, value = item
        if self._clock() >= exp:
            del self._store[key]
            return None
        return value

    def set(self, key: Hashable, value) -> None:
        self._store[key] = (self._clock() + self.ttl_s, value)
