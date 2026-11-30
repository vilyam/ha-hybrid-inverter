"""The write budget (DEVELOPING §8.2 rows 13-14, §6.8): the writes sent in the last 24 h, per setting, and the spacing.

Stamps are wall times, so the budget survives a reload through the Store; the write spacing is monotonic. A
window of 24 h rolls: a send counts until exactly 24 h after its stamp. Options come as `options.effective`
gives them (a daily limit of at least 1).
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType

from .state import Budget, EffectiveOptions, Refusal
from .types import Instant, RefusalReason

DAY_S = 86_400.0


def _recent(stamp: float, now: Instant) -> bool:
    return now.wall - stamp < DAY_S


def budget_prune(b: Budget, now: Instant) -> Budget:
    """The budget of the last 24 h: older stamps dropped, future ones (a wall clock set back) clamped to now."""
    stamps = tuple(min(stamp, now.wall) for stamp in b.stamps if _recent(stamp, now))
    last: Mapping[str, float] = MappingProxyType(
        {key: min(stamp, now.wall) for key, stamp in b.last_by_key.items() if _recent(stamp, now)})
    return Budget(stamps, last, b.last_send_mono)


def writes_today(b: Budget, now: Instant) -> int:
    """How many write requests the last 24 h hold."""
    return len(budget_prune(b, now).stamps)


def budget_check(b: Budget, key: str, now: Instant, opts: EffectiveOptions) -> Refusal | None:
    """Rows 13 and 14: the setting's minimum interval, then the daily limit; the guard adds the local `retry_at`."""
    pruned = budget_prune(b, now)
    last = pruned.last_by_key.get(key)
    if last is not None and now.wall < last + opts.write_min_interval_s:
        return Refusal(RefusalReason.RATE_SETTING)
    if len(pruned.stamps) >= opts.write_daily_limit:
        return Refusal(RefusalReason.RATE_DAILY, placeholders=MappingProxyType({"limit": str(opts.write_daily_limit)}))
    return None


def next_allowed_wall(b: Budget, key: str, now: Instant, opts: EffectiveOptions) -> float | None:
    """The wall time from which a write of `key` passes both budget rows, or None when it passes now."""
    pruned = budget_prune(b, now)
    times = [] if (last := pruned.last_by_key.get(key)) is None else [last + opts.write_min_interval_s]
    stamps = sorted(pruned.stamps)
    excess = len(stamps) - opts.write_daily_limit
    if excess >= 0:                       # the limit frees up once the oldest `excess + 1` sends leave the window
        times.append(stamps[excess] + DAY_S)
    later = max(times, default=now.wall)
    return later if later > now.wall else None


def spacing_until(b: Budget, spacing_s: float) -> float:
    """The monotonic time from which the next write may start: the last send plus the spacing (-inf: none sent)."""
    return -math.inf if b.last_send_mono is None else b.last_send_mono + spacing_s


def budget_consume(b: Budget, key: str, sent: Instant) -> Budget:
    """The budget after one write request sent at `sent` (once per committed request that was not cancelled)."""
    return Budget((*b.stamps, sent.wall), MappingProxyType({**b.last_by_key, key: sent.wall}), sent.mono)
