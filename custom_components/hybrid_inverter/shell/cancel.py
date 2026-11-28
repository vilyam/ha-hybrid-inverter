"""The cancellation primitives of a write task (DEVELOPING §7.1): its ticket, the locks it holds, and the waits
that a cancel ends at once.

A lock granted in the same loop iteration as a cancel is given back at once, so a cancelled request never holds a lock
past its next step; the held locks are released, the last acquired first, whatever ends the task (INV18).
"""
from __future__ import annotations

import asyncio
from typing import Any

from ..core.effects import Clock
from ..core.state import WriteResult


class Ticket:
    """A write request's cancel flag, and the verdict that a task quiesce cancelled leaves for its caller."""

    __slots__ = ("result", "_cancel")

    def __init__(self) -> None:
        self.result: WriteResult | None = None
        self._cancel = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        """True once the request should stop before its commit."""
        return self._cancel.is_set()

    def cancel(self) -> None:
        """Stop the request before its commit; a wait racing the ticket ends at once."""
        self._cancel.set()

    async def wait(self) -> None:
        """Return when the ticket is cancelled."""
        await self._cancel.wait()


class HeldLocks:
    """The locks one write task holds, released in its `finally` whatever ended it (INV18)."""

    __slots__ = ("_locks",)

    def __init__(self) -> None:
        self._locks: list[asyncio.Lock] = []

    def __contains__(self, lock: object) -> bool:
        return any(lock is held for held in self._locks)

    def add(self, lock: asyncio.Lock) -> None:
        """Record a lock the task now holds."""
        self._locks.append(lock)

    def release(self, lock: asyncio.Lock) -> None:
        """Release one held lock."""
        self._locks.remove(lock)
        lock.release()

    def release_all(self) -> None:
        """Release every held lock, the last acquired first."""
        while self._locks:
            self._locks.pop().release()


async def _until_done_or_cancelled(future: asyncio.Future[Any], ticket: Ticket) -> None:
    """Return when `future` is done or the ticket is cancelled, whichever comes first."""
    stop = asyncio.ensure_future(ticket.wait())
    try:
        await asyncio.wait((future, stop), return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()


async def acquire_or_cancel(lock: asyncio.Lock, ticket: Ticket, held: HeldLocks) -> bool:
    """Acquire `lock` unless the ticket is cancelled first; True exactly when the lock is held (and in `held`).

    A lock granted in the same loop iteration as the cancel is given back at once (DEVELOPING §7.1).
    """
    if ticket.cancelled:
        return False
    acquire = asyncio.ensure_future(lock.acquire())
    try:
        await _until_done_or_cancelled(acquire, ticket)
    finally:
        if acquire.done() and not acquire.cancelled():
            held.add(lock)
        else:
            acquire.cancel()             # asyncio.Lock hands the lock on if it was granted meanwhile
    if ticket.cancelled and lock in held:
        held.release(lock)
    return lock in held


async def sleep_or_cancel(clock: Clock, mono: float, ticket: Ticket) -> bool:
    """Sleep until `mono` unless the ticket is cancelled first; True when the time came and no cancel did."""
    if ticket.cancelled:
        return False
    sleeper = asyncio.ensure_future(clock.sleep_until(mono))
    try:
        await _until_done_or_cancelled(sleeper, ticket)
    finally:
        sleeper.cancel()
    return not ticket.cancelled
