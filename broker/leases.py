"""Bridge leases that keep a spawned standalone broker alive.

Every stdio bridge renews a lease periodically. A broker started with a
positive ``idle_exit_seconds`` shuts itself down once no lease has been live
for that long, so the broker outlives any single IDE but not all of them.
Extension connections deliberately do not count: otherwise an open EDA window
would keep the broker running forever.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

Clock = Callable[[], float]


class LeaseTracker:
    def __init__(self, ttl_seconds: float = 30.0, *, clock: Clock = time.monotonic) -> None:
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._leases: dict[str, float] = {}
        # Time from which the broker counts as unused. Starts at creation so a
        # broker nobody ever leases still exits.
        self._idle_since: float | None = clock()

    def _expire(self) -> None:
        now = self._clock()
        expired = [
            holder for holder, renewed in self._leases.items()
            if now - renewed > self._ttl_seconds
        ]
        for holder in expired:
            renewed = self._leases.pop(holder)
            logger.info("bridge lease %s expired", holder)
            if not self._leases:
                # The broker became idle when the last lease ran out, not now.
                self._idle_since = renewed + self._ttl_seconds

    def renew(self, holder: str) -> None:
        self._expire()
        if holder not in self._leases:
            logger.info("bridge lease %s acquired", holder)
        self._leases[holder] = self._clock()
        self._idle_since = None

    def release(self, holder: str) -> bool:
        self._expire()
        if self._leases.pop(holder, None) is None:
            return False
        logger.info("bridge lease %s released", holder)
        if not self._leases:
            self._idle_since = self._clock()
        return True

    def active_count(self) -> int:
        self._expire()
        return len(self._leases)

    def idle_seconds(self) -> float:
        """Seconds since the last lease ended; 0 while any lease is live."""

        self._expire()
        if self._leases or self._idle_since is None:
            return 0.0
        return max(0.0, self._clock() - self._idle_since)

    async def monitor_idle(
        self,
        idle_exit_seconds: float,
        on_idle: Callable[[], Awaitable[None] | None],
        *,
        check_seconds: float = 1.0,
    ) -> None:
        """Call ``on_idle`` once when no lease has been live for the threshold."""

        while True:
            await asyncio.sleep(check_seconds)
            idle = self.idle_seconds()
            if idle >= idle_exit_seconds:
                logger.info(
                    "no bridge lease for %.0fs (limit %.0fs); shutting down broker",
                    idle,
                    idle_exit_seconds,
                )
                result = on_idle()
                if result is not None:
                    await result
                return
