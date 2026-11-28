"""LOCK (DEVELOPING §6.9): every K row, and the owner's unlock from the options and from the repair."""
from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType

from custom_components.hybrid_inverter.core import lock
from custom_components.hybrid_inverter.core.effects import Log, Persist
from custom_components.hybrid_inverter.core.state import ActionResult, DeviceState, LockEvent, LockKind, LockState
from custom_components.hybrid_inverter.core.types import ActionKind, Actor, Instant, LocalDay, LockReason
from tests.support.builders import START, make_state
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_PROFILE

KEY = "max_ac_charge_current"
LATER = Instant(START.mono + 90.0, START.wall + 90.0)
DAY = FakeClock().local_day(LATER.wall)
LOCKED = LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, START.wall, 300, None)
VERDICT = LockEvent("verdict", lockable=True, reason=LockReason.UNCONFIRMED, requested=300, observed=None)


def test_k1_a_lockable_verdict_locks_and_saves() -> None:
    state, effects = lock.lock_step(lock.UNLOCKED, VERDICT, START)
    assert state == LOCKED and effects == (Persist(),)
    mismatch = LockEvent("verdict", lockable=True, reason=LockReason.MISMATCH, requested=300, observed=250)
    assert lock.lock_step(lock.UNLOCKED, mismatch, LATER)[0] == LockState(
        LockKind.LOCKED, LockReason.MISMATCH, LATER.wall, 300, 250)


def test_k2_another_verdict_changes_nothing() -> None:
    assert lock.lock_step(lock.UNLOCKED, LockEvent("verdict"), START) == (lock.UNLOCKED, ())


def test_k3_a_stale_unlock_changes_nothing() -> None:
    assert lock.lock_step(lock.UNLOCKED, LockEvent("unlock"), START) == (lock.UNLOCKED, ())


def test_k4_unlock_unlocks_and_saves() -> None:
    assert lock.lock_step(LOCKED, LockEvent("unlock"), LATER) == (lock.UNLOCKED, (Persist(),))


def test_k5_a_verdict_never_touches_a_lock() -> None:
    other = LockEvent("verdict", lockable=True, reason=LockReason.MISMATCH, requested=1, observed=2)
    assert lock.lock_step(LOCKED, other, LATER) == (LOCKED, ())


def locked_device() -> DeviceState:
    state = make_state(MINI_PROFILE, seq=7, saved_mono=START.mono - 100.0)
    return replace(state, locks=MappingProxyType({**state.locks, KEY: LOCKED}))


def test_unlock_from_the_options_and_from_the_repair_gives_one_state_and_one_save() -> None:
    from_options = lock.unlock(locked_device(), KEY, Actor.ADMIN, LATER, DAY)
    from_repair = lock.unlock(locked_device(), KEY, Actor.ADMIN, LATER, DAY)
    assert from_options == from_repair
    snapshot, effects, result = from_options
    assert snapshot.state.locks[KEY] == lock.UNLOCKED
    assert [type(e) for e in effects].count(Persist) == 1
    assert Log("info", "setting_unlocked", {"setting": KEY, "by": "admin"}) in effects
    assert snapshot.state.seq == 8 and snapshot.state.saved_mono == LATER.mono
    assert snapshot.events == () and snapshot.at == LATER
    assert result == ActionResult(ActionKind.UNLOCK_SETTING, "ok", MappingProxyType({"setting": KEY}))
    # who unlocked is only logged: the state is the same whoever it was
    assert lock.unlock(locked_device(), KEY, Actor.SYSTEM, LATER, DAY)[0] == snapshot


def test_a_stale_unlock_click_saves_nothing() -> None:
    state = make_state(MINI_PROFILE, seq=7, saved_mono=START.mono)
    snapshot, effects, result = lock.unlock(state, KEY, Actor.ADMIN, LATER, DAY)
    assert effects == () and snapshot.state.locks == state.locks and snapshot.state.saved_mono == START.mono
    assert result.outcome == "ok"
    unknown = lock.unlock(state, "no_such_setting", Actor.ADMIN, LATER, DAY)
    assert unknown[1] == () and unknown[0].state.locks == state.locks


def test_the_unlock_snapshot_carries_the_day_the_shell_gives() -> None:
    day = LocalDay("2026-11-26")          # the runtime clock's local day, whatever it is
    assert lock.unlock(locked_device(), KEY, Actor.ADMIN, START, day)[0].day == day
