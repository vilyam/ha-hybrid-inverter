"""DeviceShell.async_write: the cancellation matrix (DEVELOPING §7.4), locks, spacing and shield (INV4, INV18)."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core.effects import WriteInput
from custom_components.hybrid_inverter.core.state import (Budget, IdentityKind, IdentityState, LockKind, LockState,
                                                          WriteCtx, WriteState)
from custom_components.hybrid_inverter.core.types import LockReason, RefusalReason, Verdict
from custom_components.hybrid_inverter.shell.cancel import HeldLocks, Ticket, acquire_or_cancel
from tests.shell.fakes import (BLOCK, GAP_S, LIVE, SETTLE_S, SPACING_S, FakeOps, Harness, Spawner, bounded, fc16,
                               harness, ready_state, settle)
from tests.support.mini_profile import MINI_IDENTITY, MINI_REGISTERS
from tests.support.scripted_port import FROM_REGISTERS, Reply

PRE_COMMIT = ("write_lock", "spacing", "device_lock", "pre_read")
POST_COMMIT = ("fc16", "read_back_1", "read_back_2")
NEW_BLOCK = tuple(7 if address == 201 else MINI_REGISTERS[address] for address in range(200, 208))   # s1 = 7


@dataclass
class _Hold:
    """Where a write is held: how to get it there and how to let it go on."""

    arrange: Callable[[Harness], Awaitable[None]]       # before the write starts
    reach: Callable[[Harness], Awaitable[None]]         # once it has started
    release: Callable[[Harness], Awaitable[None]]
    step: int                                           # the write_step call that takes this point's result


async def _nothing(h: Harness) -> None:
    await settle()


def _gated(request: object, before: int, *, value: object = FROM_REGISTERS, wait_s: float = 0.0,
           arrange_also: Callable[[Harness], None] = lambda h: None) -> tuple[Callable[[Harness], Awaitable[None]], ...]:
    """A hold on the `before`-th next request equal to `request`, answered with `value` once released."""
    gate = asyncio.Event()

    async def arrange(h: Harness) -> None:
        h.port.script(request, *(Reply() for _ in range(before)), Reply(gate=gate, value=value))
        arrange_also(h)

    async def reach(h: Harness) -> None:
        await settle()
        await h.clock.run_for(wait_s)

    async def release(h: Harness) -> None:
        gate.set()
        await settle()

    return arrange, reach, release


def _never_applied(h: Harness) -> None:
    h.port.script(fc16("s1", 7), Reply(value=None))      # acked, not applied: the first read-back differs


def _holds() -> dict[str, _Hold]:
    async def take_write_lock(h: Harness) -> None:
        await h.shell._write_lock.acquire()

    async def take_device_lock(h: Harness) -> None:
        await h.shell._device_lock.acquire()

    async def free_write_lock(h: Harness) -> None:
        h.shell._write_lock.release()
        await settle()

    async def free_device_lock(h: Harness) -> None:
        h.shell._device_lock.release()
        await settle()

    async def spacing_ends(h: Harness) -> None:
        await h.clock.run_for(SPACING_S)

    async def no_arrangement(h: Harness) -> None:
        return None

    pre_read = _gated(BLOCK.request, 0)
    fc16_held = _gated(fc16("s1", 7), 0)
    first_back = _gated(BLOCK.request, 1, wait_s=SETTLE_S)
    second_back = _gated(BLOCK.request, 2, value=NEW_BLOCK, wait_s=SETTLE_S + GAP_S, arrange_also=_never_applied)
    return {
        "write_lock": _Hold(take_write_lock, _nothing, free_write_lock, 1),
        "spacing": _Hold(no_arrangement, _nothing, spacing_ends, 2),
        "device_lock": _Hold(take_device_lock, _nothing, free_device_lock, 3),
        "pre_read": _Hold(*pre_read, 4),
        "fc16": _Hold(*fc16_held, 5),
        "read_back_1": _Hold(*first_back, 6),
        "read_back_2": _Hold(*second_back, 7),
    }


def _ops_failing_at(step: int | None) -> tuple[FakeOps, object]:
    """FakeOps whose write_step raises on its `step`-th call (0 is the arrival check); None: never."""
    ops, calls = FakeOps(), []

    def write_step(ws: WriteState, inp: WriteInput, wctx: WriteCtx) -> object:
        calls.append(inp)
        if len(calls) - 1 == step:
            raise RuntimeError("a bug in the table")
        return ops.write_step(ws, inp, wctx)

    return ops, replace(ops.core(), write_step=write_step)


async def _until_done(h: Harness) -> None:
    for _ in range(40):
        await h.clock.run_for(1.0)
        if all(task.done() for task in h.spawner.tasks):
            return
    raise AssertionError("the write did not end")


_EXPECTED = {   # (verdict, locked, saves) per action, before and after the commit
    ("caller", False): (Verdict.CANCELLED, False, 0), ("caller", True): (Verdict.CONFIRMED, False, 1),
    ("task", False): (Verdict.CANCELLED, False, 0), ("task", True): (Verdict.UNCONFIRMED, True, 1),
    ("error", False): (Verdict.REFUSED, False, 1), ("error", True): (Verdict.UNCONFIRMED, True, 1),
}


@pytest.mark.parametrize("action", ["caller", "task", "error"])
@pytest.mark.parametrize("point", [*PRE_COMMIT, *POST_COMMIT])
async def test_the_cancellation_matrix(point: str, action: str) -> None:
    """Every await point x a caller cancel, a task cancel or a bug: one verdict, its lock, its save, no lock held."""
    hold = _holds()[point]
    ops, core = _ops_failing_at(hold.step if action == "error" else None)
    state = ready_state(budget=Budget(last_send_mono=1_000.0)) if point == "spacing" else ready_state()
    h = harness(ops, state=state, core=core)      # type: ignore[arg-type]
    await hold.arrange(h)
    writer = h.write("s1", 7)
    await hold.reach(h)
    if action == "caller":
        writer.cancel()
    elif action == "task":
        h.spawner.named("write s1").cancel()
    await settle()
    if action != "error" and point in ("write_lock", "spacing", "device_lock"):
        assert h.spawner.named("write s1").done()       # a wait before the commit ends at the cancel, not later
    await hold.release(h)
    await _until_done(h)

    committed = point in POST_COMMIT
    verdict, locked, saves = _EXPECTED[(action, committed)]
    if action == "caller":
        with pytest.raises(asyncio.CancelledError):
            await bounded(writer)
        result_verdict = ops.finished[-1].kind
    else:
        result = await bounded(writer)
        result_verdict = result.verdict
        assert h.locked() is locked
    assert result_verdict == verdict
    if action == "error":
        assert (len(ops.finished), len(ops.fallbacks)) == (0, 1)
        if not committed:
            assert result.refusal.reason == RefusalReason.INTERNAL
    else:
        assert (len(ops.finished), len(ops.fallbacks)) == (1, 0)    # exactly one setting_change (INV4)
    lock = h.shell.snapshot.state.locks.get("s1")
    assert (lock is not None and lock.kind == LockKind.LOCKED) is locked
    assert len(h.sink.saves) == saves
    if saves:
        assert h.sink.saved()[-1]["locked"] == (["s1"] if locked else [])
    sent = [call for call in h.port.calls if call.request == fc16("s1", 7)]
    assert bool(sent) is committed                  # nothing is sent before the commit
    assert h.locks_free() and not h.shell.write_active    # INV18


@pytest.mark.parametrize("by", ["caller", "quiesce"])
async def test_a_cancel_while_the_pre_read_is_on_the_wire_ends_cancelled_with_no_fc16(by: str) -> None:
    """The pre-read is not cut: its result arrives, the cancel wins over it, and nothing is written (W28, W29)."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(gate=gate))
    writer = h.write()
    await settle()
    quiesce = None
    if by == "caller":
        writer.cancel()
    else:
        quiesce = asyncio.ensure_future(h.shell.async_quiesce(8.0))
    await settle()
    assert h.port.calls[-1].outcome == "pending"
    gate.set()
    await _until_done(h)
    assert h.port.calls[-1].outcome == "ok" and h.port.writes() == []
    assert h.ops.finished[-1].kind == Verdict.CANCELLED
    assert h.ops.steps[-1] == ("W28" if by == "caller" else "W29")
    if quiesce is not None:
        assert (await bounded(writer)).verdict == Verdict.CANCELLED
        await bounded(quiesce)


async def test_a_caller_cancel_after_the_commit_never_stops_the_write() -> None:
    """The shield: the caller goes, the write runs to its verdict, and the verdict is recorded and published."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(fc16("s1", 7), Reply(gate=gate))
    writer = h.write()
    await settle()
    writer.cancel()
    await settle()
    gate.set()
    await _until_done(h)
    with pytest.raises(asyncio.CancelledError):
        await bounded(writer)
    assert h.ops.finished[-1].kind == Verdict.CONFIRMED
    assert [call.request for call in h.port.calls] == [BLOCK.request, fc16("s1", 7), BLOCK.request]
    assert h.sink.published[-1].events[0].event_type == "confirmed"


async def test_a_caller_whose_task_quiesce_cancelled_receives_the_verdict_through_its_ticket() -> None:
    """After the grace quiesce cancels the write task; its caller still gets that verdict, not an exception."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(), Reply(gate=gate))         # the read-back never answers
    writer = h.write()
    await settle()
    await h.clock.run_for(SETTLE_S)
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(2.0))
    await h.clock.run_for(2.5)
    result = await bounded(writer)
    assert (result.verdict, h.locked()) == (Verdict.UNCONFIRMED, True)
    assert h.ops.steps[-1] == "W33"
    final = await bounded(quiesce)
    assert final["locked"] == ["s1"]
    assert h.sink.saves == [] and h.sink.published == []               # INV19: the final save is the glue's
    assert h.endpoint.quiet_until_mono > h.clock.mono                  # the read-back cut in flight keeps it quiet


async def test_no_result_outlives_its_request() -> None:
    """A loop of refused and caller-cancelled writes leaves no task, ticket or result behind."""
    h = harness(FakeOps(forbidden={"s5"}))
    for _ in range(25):
        assert (await bounded(h.shell.async_write(h.request("s5")))).verdict == Verdict.REFUSED
        await h.shell._device_lock.acquire()
        writer = h.write("s1")
        await settle()
        writer.cancel()
        await settle()
        h.shell._device_lock.release()
        await settle()
        with pytest.raises(asyncio.CancelledError):
            await bounded(writer)
    assert h.shell._writes == {}
    assert all(task.done() for task in h.spawner.tasks) and len(h.spawner.tasks) == 25
    assert not h.shell.write_active and h.locks_free()
    assert [ws.kind for ws in h.ops.finished] == [Verdict.CANCELLED] * 25


async def test_the_spacing_is_waited_outside_the_device_lock() -> None:
    """A poll runs while a write waits out its spacing; the write's pre-read comes after the poll."""
    h = harness(state=ready_state(budget=Budget(last_send_mono=1_000.0)))
    writer = h.write()
    await settle()
    assert not h.shell._device_lock.locked() and h.shell._write_lock.locked()
    await bounded(h.shell.async_poll_cycle())
    assert h.port.requests() == [LIVE.request]
    await _until_done(h)
    assert (await bounded(writer)).verdict == Verdict.CONFIRMED
    assert h.port.calls[1].request == BLOCK.request and h.port.calls[1].started.mono >= 1_000.0 + SPACING_S


async def test_a_second_request_for_a_key_with_an_unfinished_request_is_refused_busy() -> None:
    """`writing` holds the key from admission on, so a second request for it refuses at once; another key waits."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(gate=gate))
    first = h.write("s1", 7)
    await settle()
    assert h.shell.write_active
    again = await bounded(h.shell.async_write(h.request("s1", 8)))
    assert (again.verdict, again.refusal.reason) == (Verdict.REFUSED, RefusalReason.BUSY)
    other = h.write("s2", 9)
    await settle()
    assert not other.done()
    gate.set()
    await _until_done(h)
    assert ((await bounded(first)).verdict, (await bounded(other)).verdict) == (Verdict.CONFIRMED, Verdict.CONFIRMED)
    assert len(h.spawner.tasks) == 2


async def test_after_a_mismatch_a_new_request_is_refused_locked() -> None:
    """A write the device never applies ends MISMATCH and locks the setting; the next request refuses."""
    h = harness()
    h.port.script(fc16("s1", 7), Reply(value=None))      # acked, never applied: every read-back shows the old value
    writer = h.write()
    await _until_done(h)
    assert (await bounded(writer)).verdict == Verdict.MISMATCH
    assert h.shell.snapshot.state.locks["s1"] == LockState(LockKind.LOCKED, LockReason.MISMATCH,
                                                          h.shell.snapshot.state.locks["s1"].since_wall, 7, 1)
    again = await bounded(h.shell.async_write(h.request("s1", 7)))
    assert (again.verdict, again.refusal.reason) == (Verdict.REFUSED, RefusalReason.LOCKED)
    assert len(h.port.writes()) == 1


async def test_five_requests_to_five_keys_send_their_fc16s_at_least_the_spacing_apart() -> None:
    """The write lock queues writes; each FC16 starts at least write_spacing_s after the previous one's result."""
    h = harness()
    writers = [h.write(f"s{n}", 10 + n) for n in range(1, 6)]
    await _until_done(h)
    assert [(await bounded(w)).verdict for w in writers] == [Verdict.CONFIRMED] * 5
    fc16s = [call for call in h.port.calls if call.request in {fc16(f"s{n}", 10 + n) for n in range(1, 6)}]
    assert [call.request for call in fc16s] == [fc16(f"s{n}", 10 + n) for n in range(1, 6)]
    for earlier, later in zip(fc16s, fc16s[1:]):
        assert later.started.mono - earlier.ended.mono >= SPACING_S - 1e-9


@pytest.mark.parametrize("change", ["level", "lock", "identity"])
async def test_a_change_while_a_request_waits_refuses_it_at_w6_with_nothing_sent(change: str) -> None:
    """Admission runs again on the fresh pre-read, on the state of that moment (W6): nothing is written."""
    locked = LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, 1.0, 5, None)
    patch = {"lock": {"locks": MappingProxyType({"s1": locked})},
             "identity": {"identity": IdentityState(IdentityKind.SUSPECT, MINI_IDENTITY)}}.get(change, {})
    ops = FakeOps(patch=patch)
    h = harness(ops)
    gate = asyncio.Event()
    h.port.script(LIVE.request, Reply(gate=gate))
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())        # holds the device lock
    await settle()
    writer = h.write()
    await settle()
    if change == "level":
        ops.forbidden.add("s1")
    gate.set()
    await bounded(poll)
    await _until_done(h)
    result = await bounded(writer)
    reason = {"level": RefusalReason.CONTROL_LEVEL, "lock": RefusalReason.LOCKED,
              "identity": RefusalReason.IDENTITY}[change]
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, reason)
    assert ops.steps[-1] == "W6" and h.port.writes() == []
    assert len(ops.finished) == 1                        # admitted: one setting_change


async def test_a_cancel_in_the_same_iteration_as_the_lock_grant_leaves_no_lock_held() -> None:
    """The device lock is granted and the caller cancels in one loop iteration: the lock is given back (§7.1)."""
    h = harness()
    await h.shell._device_lock.acquire()
    writer = h.write()
    await settle()
    h.shell._device_lock.release()       # grants the lock to the waiting write...
    writer.cancel()                      # ...and its ticket is set before the write runs again
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await bounded(writer)
    assert h.ops.finished[-1].kind == Verdict.CANCELLED and h.ops.steps[-1] == "W26"
    assert h.locks_free() and h.port.calls == []
    await bounded(h.shell.async_poll_cycle())
    assert h.port.requests() == [LIVE.request]


async def test_a_refusal_on_arrival_starts_no_task_and_changes_nothing() -> None:
    """W1: the caller gets the refusal at once; no task, no state change, no record, nothing published (INV4)."""
    h = harness(FakeOps(forbidden={"s1"}))
    before = h.shell.snapshot
    result = await bounded(h.shell.async_write(h.request("s1")))
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, RefusalReason.CONTROL_LEVEL)
    assert h.spawner.tasks == [] and h.ops.finished == [] and h.sink.calls == []
    assert h.shell.snapshot is before and not h.shell.write_active


async def test_a_write_after_the_latch_refuses_shutting_down() -> None:
    """After the latch the WriteCtx says closing, so the request refuses on arrival."""
    h = harness()
    await bounded(h.shell.async_quiesce(1.0))
    result = await bounded(h.shell.async_write(h.request()))
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, RefusalReason.SHUTTING_DOWN)
    assert h.spawner.named("quiesce").done() and len(h.spawner.tasks) == 1


async def test_acquire_or_cancel_gives_back_a_lock_granted_with_the_cancel() -> None:
    """The helper's own contract: True exactly when the lock is held; a lock granted with the cancel goes back."""
    lock, ticket, held = asyncio.Lock(), Ticket(), HeldLocks()
    await lock.acquire()
    waiter = asyncio.ensure_future(acquire_or_cancel(lock, ticket, held))
    await settle()
    lock.release()
    ticket.cancel()
    assert await bounded(waiter) is False
    assert not lock.locked() and lock not in held
    other = Ticket()
    assert await bounded(acquire_or_cancel(lock, other, held)) is True and lock in held and lock.locked()
    held.release_all()
    assert not lock.locked()


async def test_a_write_task_cancelled_before_it_ever_ran_still_gives_its_caller_a_verdict() -> None:
    """With a spawn that starts tasks lazily, a task cancelled before its first step left no ticket result:
    the caller steps the Shutdown itself, so the key still leaves `writing` and the caller gets CANCELLED."""
    h = harness()
    h.shell._spawn = h.spawner = Spawner(eager=False)
    writer = h.write()
    await asyncio.sleep(0)                     # the caller admits and spawns; the task has not run yet
    h.spawner.named("write s1").cancel()
    result = await bounded(writer)
    assert (result.verdict, h.ops.steps[-1]) == (Verdict.CANCELLED, "W23")
    assert not h.shell.write_active and h.locks_free() and h.port.calls == []
