"""Per-domain pacing for cookie-bearing requests so agent loops can't get the user's account flagged."""

import asyncio
import random
import time

MIN_INTERVAL_S = 2.0
JITTER_S = (0.15, 0.65)


class RateLimiter:
    def __init__(self, interval: float = MIN_INTERVAL_S, jitter=JITTER_S, clock=None, sleep=None):
        self.interval = interval
        self.jitter = jitter
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._next: dict[str, float] = {}

    async def wait(self, domain: str) -> None:
        now = self._clock()
        slot = max(now, self._next.get(domain, 0.0))  # booked before sleeping, so nobody shares it
        self._next[domain] = slot + self.interval + random.uniform(*self.jitter)
        if slot > now:
            await self._sleep(slot - now)
