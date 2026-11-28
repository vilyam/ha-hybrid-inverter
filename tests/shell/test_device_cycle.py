"""DeviceShell.async_poll_cycle: the latch, the device lock, the reduce, the effects (DEVELOPING §7.7; INV17, INV19)."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from custom_components.hybrid_inverter.core.effects import Log, Persist, PortError, RecycleLink
from custom_components.hybrid_inverter.core.state import EndpointView, IdentityKind, IdentityState
from custom_components.hybrid_inverter.core.types import LinkError
from tests.shell.fakes import BLOCK, LIVE, STATUS, FakeOps, bounded, fc16, harness, settle
from tests.support.mini_profile import MINI_IDENTITY
from tests.support.scripted_port import Reply


async def test_a_poll_reduces_its_results_and_returns_the_new_snapshot() -> None:
    """The plan goes out in order, reduce_cycle gets every result, and the poll returns what it built."""
    h = harness(FakeOps(plan=(LIVE, STATUS)))
    snap = await bounded(h.shell.async_poll_cycle())
    assert h.port.requests() == [LIVE.request, STATUS.request]
    ((results, _),) = h.ops.cycles
    assert [r.key for r in results] == ["live", "status"]
    assert snap is h.shell.snapshot and snap.state.seq == 1


async def test_effects_run_in_order_and_recycle_holds_the_device_lock() -> None:
    """Log, Persist and RecycleLink reach the sink and the port in the order given, the recycle under the lock."""
    h = harness(FakeOps(effects=(Log("warning", "link_down", {"kind": "timeout"}), Persist(), RecycleLink(),
                                 Log("info", "after", {}))))
    seen: list[str] = []
    recycle = h.port.recycle

    async def recycle_noting_the_lock() -> None:
        seen.append(f"recycle locked={h.shell._device_lock.locked()}")
        await recycle()

    h.port.recycle = recycle_noting_the_lock  # type: ignore[method-assign]
    await bounded(h.shell.async_poll_cycle())
    assert h.sink.calls == ["log:link_down", "save", "log:after"]
    assert seen == ["recycle locked=True"] and h.port.recycles == 1
    assert h.sink.saved() == [h.ops.to_persisted(h.shell.snapshot.state, h.clock.now())]


async def test_a_poll_never_publishes() -> None:
    """The coordinator publishes what the poll returns: the shell publishes no poll's snapshot (INV17)."""
    h = harness(FakeOps(effects=(Persist(),)))
    snap = await bounded(h.shell.async_poll_cycle())
    assert h.sink.published == [] and h.sink.calls == ["save"]
    assert snap.state.seq == 1


async def test_the_endpoint_view_after_the_sequence_reaches_reduce_cycle() -> None:
    """reduce_cycle sees the epoch and the last reply as they stand after this cycle's requests."""
    h = harness()
    h.endpoint.epoch = 7
    await h.port.recycle()
    await bounded(h.shell.async_poll_cycle())
    ((results, view),) = h.ops.cycles
    assert view == EndpointView(8, results[0].at.mono)


async def test_a_poll_after_the_latch_sends_nothing_and_returns_the_last_snapshot() -> None:
    """Once quiesce latched, a poll returns the last snapshot at once."""
    h = harness()
    before = await bounded(h.shell.async_poll_cycle())
    await bounded(h.shell.async_quiesce(1.0))
    assert await bounded(h.shell.async_poll_cycle()) is before
    assert len(h.port.calls) == 1 and len(h.ops.cycles) == 1


async def test_a_poll_queued_behind_a_write_returns_the_last_snapshot_at_the_latch() -> None:
    """The latch is checked again once the device lock is had: a poll that waited behind a write does nothing."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(gate=gate))
    writer = h.write()
    await settle()
    await h.clock.run_for(5.0)                       # the write spacing; the pre-read now holds the device lock
    assert h.port.requests() == [BLOCK.request]
    before = h.shell.snapshot
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(30.0))
    await settle()
    gate.set()
    await settle()
    assert (await bounded(poll)).state.seq == before.state.seq + 1     # only the write's verdict: the poll reduced nothing
    assert h.ops.planned == 0 and h.ops.cycles == [] and h.port.requests() == [BLOCK.request]
    await bounded(quiesce)
    assert (await bounded(writer)).verdict.value == "cancelled"


async def test_a_sequence_stopped_before_its_first_request_is_never_reduced() -> None:
    """A latch between the device lock and the first request leaves the cycle unreduced."""
    shells = []

    def plan_and_latch(state, now, ctx):                       # quiesce starts while the poll holds the lock
        asyncio.Task(shells[0].async_quiesce(1.0), loop=asyncio.get_running_loop(), eager_start=True)
        return (LIVE,)

    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), plan_cycle=plan_and_latch))
    shells.append(h.shell)
    before = h.shell.snapshot
    assert await bounded(h.shell.async_poll_cycle()) is before
    assert h.port.calls == [] and ops.cycles == []
    assert h.shell.closing


async def test_a_poll_mid_request_at_the_latch_commits_its_state_but_no_effect() -> None:
    """The request in flight finishes; the cycle is reduced and committed; its effects are dropped (INV19)."""
    h = harness(FakeOps(plan=(LIVE, STATUS), effects=(Persist(), Log("info", "x", {}))))
    gate = asyncio.Event()
    h.port.script(LIVE.request, Reply(gate=gate))
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(1.0))
    await settle()
    gate.set()
    snap = await bounded(poll)
    assert h.port.requests() == [LIVE.request]            # the latch stopped the sequence before STATUS
    assert snap.state.seq == 1 and h.shell.snapshot is snap
    assert h.sink.calls == []
    assert (await bounded(quiesce))["seq"] == 1          # quiesce waited for the poll's commit (DEVELOPING §7.5 step 4)
    assert h.shell._device_lock.locked()                 # and keeps the device lock


async def test_the_device_lock_excludes_a_write_sequence() -> None:
    """A write's pre-read waits for a poll in flight; the poll's requests are never interleaved with the write's."""
    h = harness(FakeOps(plan=(LIVE, STATUS)))
    gate = asyncio.Event()
    h.port.script(STATUS.request, Reply(gate=gate))
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())
    await settle()
    writer = h.write("s2", 9)
    await h.clock.run_for(5.0)
    assert h.port.requests() == [LIVE.request, STATUS.request]
    gate.set()
    await bounded(poll)
    await h.clock.run_for(5.0)
    assert (await bounded(writer)).verdict.value == "confirmed"
    assert h.port.requests() == [LIVE.request, STATUS.request, BLOCK.request, fc16("s2", 9), BLOCK.request]


@pytest.mark.parametrize("broken", ["plan_cycle", "reduce_cycle"])
async def test_a_failing_reducer_never_raises_out_of_the_poll(broken: str) -> None:
    """A bug in plan_cycle or reduce_cycle is logged; the poll returns the last snapshot and the next one runs."""
    ops = FakeOps()
    real, calls = getattr(ops.core(), broken), []

    def fails_once(*args: object) -> object:
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("a bug in the core")
        return real(*args)

    h = harness(ops, core=replace(ops.core(), **{broken: fails_once}))
    before = h.shell.snapshot
    assert await bounded(h.shell.async_poll_cycle()) is before
    assert h.locks_free() and not h.endpoint.lock.locked()
    assert (await bounded(h.shell.async_poll_cycle())).state.seq == before.state.seq + 1


async def test_a_failed_request_aborts_the_cycle_and_is_reduced() -> None:
    """R-SEQ inside the poll: the first timeout stops the plan, and the cycle with one failure is still reduced."""
    h = harness(FakeOps(plan=(LIVE, STATUS)))
    h.port.fail(LIVE.request, LinkError.TIMEOUT)
    await bounded(h.shell.async_poll_cycle())
    ((results, _),) = h.ops.cycles
    assert [(r.key, r.error) for r in results] == [("live", LinkError.TIMEOUT)]
    assert h.endpoint.quiet_until_mono == results[0].at.mono + h.ctx.quiet_s


async def test_the_state_a_poll_commits_is_what_the_next_write_judges() -> None:
    """A poll that turns identity suspect makes the next write refuse on arrival (the shell's state is shared)."""
    h = harness(FakeOps(patch={"identity": IdentityState(IdentityKind.SUSPECT, MINI_IDENTITY)}))
    await bounded(h.shell.async_poll_cycle())
    result = await bounded(h.shell.async_write(h.request()))
    assert (result.verdict.value, result.refusal.reason.value) == ("refused", "identity")
    assert h.spawner.tasks == [] and not h.shell.write_active


async def test_the_port_error_of_a_recycle_is_logged_not_raised() -> None:
    """A recycle that fails is the effect's problem: the poll still returns its snapshot."""
    h = harness(FakeOps(effects=(RecycleLink(), Persist())))

    async def failing() -> None:
        raise PortError(LinkError.CONNECTION)

    h.port.recycle = failing  # type: ignore[method-assign]
    snap = await bounded(h.shell.async_poll_cycle())
    assert snap.state.seq == 1 and h.sink.calls == ["save"]
