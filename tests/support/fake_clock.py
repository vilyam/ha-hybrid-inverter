"""A virtual clock for the tests: time moves only when the test advances it."""
from __future__ import annotations

import asyncio
import heapq
import itertools
from datetime import datetime, timezone, tzinfo

from custom_components.hybrid_inverter.core.types import Instant, LocalDay

DEFAULT_WALL = 1_795_773_600.0  # 2026-11-27 10:00:00 UTC


class FakeClock:
    """Implements core.effects.Clock with a virtual monotonic and wall clock and a fixed time zone."""

    def __init__(self, *, mono: float = 1_000.0, wall: float = DEFAULT_WALL, tz: tzinfo = timezone.utc) -> None:
        """Start at `mono` / `wall`; `local_day` uses `tz`."""
        self.mono = mono
        self.wall = wall
        self.tz = tz
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def now(self) -> Instant:
        """Return the current virtual instant."""
        return Instant(self.mono, self.wall)

    def local_day(self, wall: float) -> LocalDay:
        """Return the local day of `wall` in the clock's time zone."""
        return LocalDay(datetime.fromtimestamp(wall, self.tz).date().isoformat())

    async def sleep_until(self, mono: float) -> None:
        """Wait until advance() moves the monotonic clock to `mono` or past it."""
        if mono <= self.mono:
            await asyncio.sleep(0)
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (mono, next(self._order), waiter))
        await waiter

    @property
    def sleepers(self) -> int:
        """Return how many sleepers are still waiting."""
        return sum(1 for _, _, waiter in self._sleepers if not waiter.done())

    def next_wakeup(self) -> float | None:
        """Return the earliest monotonic target of a waiting sleeper, or None."""
        self._drop_done()
        return self._sleepers[0][0] if self._sleepers else None

    def advance(self, seconds: float) -> None:
        """Move both clocks forward by `seconds` and wake every sleeper whose target is reached."""
        if seconds < 0:
            raise ValueError("the monotonic clock never goes back; use set_wall() for wall jumps")
        self.mono += seconds
        self.wall += seconds
        while self._sleepers and self._sleepers[0][0] <= self.mono:
            _, _, waiter = heapq.heappop(self._sleepers)
            if not waiter.done():
                waiter.set_result(None)

    def set_wall(self, wall: float) -> None:
        """Jump the wall clock alone (a clock correction); the monotonic clock does not move."""
        self.wall = wall

    async def run_for(self, seconds: float, *, settle: int = 20) -> None:
        """Advance by `seconds` in steps to each wakeup on the way, letting woken tasks run after every step."""
        target = self.mono + seconds
        while True:
            await _settle(settle)
            wakeup = self.next_wakeup()
            if wakeup is None or wakeup > target:
                break
            self.advance(max(0.0, wakeup - self.mono))
        self.advance(target - self.mono)
        await _settle(settle)

    def _drop_done(self) -> None:
        while self._sleepers and self._sleepers[0][2].done():
            heapq.heappop(self._sleepers)


async def _settle(rounds: int) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)
