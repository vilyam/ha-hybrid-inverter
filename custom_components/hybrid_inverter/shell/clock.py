"""The runtime's one clock: the monotonic clock for durations, the wall clock for stamps, local days in a time zone."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, tzinfo

from ..core.types import Instant, LocalDay


class SystemClock:
    """Implements core.effects.Clock over time.monotonic() and time.time(); days are local to `tz`."""

    def __init__(self, tz: tzinfo) -> None:
        """Keep the time zone of the local days (the glue passes Home Assistant's)."""
        self._tz = tz

    def now(self) -> Instant:
        """Read the monotonic and the wall clock together."""
        return Instant(time.monotonic(), time.time())

    def local_day(self, wall: float) -> LocalDay:
        """Return the local day of `wall`."""
        return LocalDay(datetime.fromtimestamp(wall, self._tz).date().isoformat())

    async def sleep_until(self, mono: float) -> None:
        """Sleep until the monotonic clock reaches `mono` (at once when it already has)."""
        while (delay := mono - time.monotonic()) > 0:
            await asyncio.sleep(delay)
