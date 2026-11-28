"""LOCK (DEVELOPING §6.9): one per writable setting; a failed or unconfirmed write locks it, only the owner unlocks."""
from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType

from .effects import Effect, Log, Persist
from .fsm import Executable
from .state import ActionResult, DeviceState, LockEvent, LockKind, LockState, Snapshot
from .tables import LOCK
from .types import ActionKind, Actor, Instant, LocalDay, Outcome

UNLOCKED = LockState(LockKind.UNLOCKED)

type _Update = tuple[LockState, tuple[Effect, ...]]


def _lockable(s: LockState, e: LockEvent, now: Instant) -> bool:
    return e.lockable


def _k1(s: LockState, e: LockEvent, now: Instant) -> _Update:
    return LockState(LockKind.LOCKED, e.reason, now.wall, e.requested, e.observed), (Persist(),)


def _k4(s: LockState, e: LockEvent, now: Instant) -> _Update:
    return UNLOCKED, (Persist(),)


LOCK_EXEC: Executable[LockState, LockEvent, Instant] = Executable(
    LOCK, guards=MappingProxyType({"lockable": _lockable}), updates=MappingProxyType({"K1": _k1, "K4": _k4}))


def lock_step(state: LockState, event: LockEvent, now: Instant) -> tuple[LockState, tuple[Effect, ...]]:
    """Step one setting's LOCK; the effects of the edge taken (K1 and K4 save)."""
    step = LOCK_EXEC.step(state, event, now)
    return step.state, step.effects


def unlock(state: DeviceState, key: str, actor: Actor, now: Instant,
           day: LocalDay) -> tuple[Snapshot, tuple[Effect, ...], ActionResult]:
    """The owner's unlock from the options or the repair: K4 saves and logs who unlocked; a stale click is a no-op."""
    lock, effects = lock_step(state.locks.get(key, UNLOCKED), LockEvent("unlock"), now)
    if effects:
        effects = (*effects, Log("info", "setting_unlocked", MappingProxyType({"setting": key, "by": str(actor)})))
    locks = MappingProxyType({**state.locks, key: lock}) if key in state.locks else state.locks
    new = replace(state, seq=state.seq + 1, locks=locks, saved_mono=now.mono if effects else state.saved_mono)
    result = ActionResult(ActionKind.UNLOCK_SETTING, Outcome.OK, MappingProxyType({"setting": key}))
    return Snapshot(new, (), now, day), effects, result
