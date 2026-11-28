"""DeviceShell.async_quiesce: latch, drain, cancel after the grace, keep the device lock (DEVELOPING §7.5; INV19)."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from custom_components.hybrid_inverter.core.effects import Persist, PortError
from custom_components.hybrid_inverter.core.types import ActionKind, Actor, LinkError, Verdict
from tests.shell.fakes import BLOCK, LIVE, SETTLE_S, FakeOps, bounded, fc16, harness, settle
from tests.support.scripted_port import Reply


async def test_the_latch_cancels_pre_commit_writes_and_the_grace_drains_a_post_commit_one() -> None:
    """Writes queued behind the running one end CANCELLED at once; the running one finishes within the grace."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(), Reply(gate=gate))         # s1's read-back waits
    running = h.write("s1", 7)
    await settle()
    await h.clock.run_for(SETTLE_S)
    queued = [h.write("s2", 8), h.write("s3", 9)]                  # both wait for the write lock
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(8.0))
    await settle()
    assert [(await bounded(w)).verdict for w in queued] == [Verdict.CANCELLED, Verdict.CANCELLED]
    assert not quiesce.done()
    await h.clock.run_for(3.0)
    gate.set()
    await settle()
    assert (await bounded(running)).verdict == Verdict.CONFIRMED
    final = await bounded(quiesce)
    assert final["seq"] == h.shell.snapshot.state.seq == 3
    assert h.port.writes() == [fc16("s1", 7)]
    assert h.sink.calls == []                                         # nothing saved or published after the latch


async def test_a_post_commit_write_past_the_grace_is_cancelled_unconfirmed_and_locked() -> None:
    """After the grace the write task is cancelled: UNCONFIRMED and a lock, in the state quiesce returns."""
    h = harness()
    h.port.script(fc16("s1", 7), Reply(gate=asyncio.Event()))      # the FC16 never answers
    writer = h.write()
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(8.0))
    await h.clock.run_for(7.9)
    assert not quiesce.done() and not writer.done()
    await h.clock.run_for(0.2)
    result = await bounded(writer)
    assert result.verdict == Verdict.UNCONFIRMED
    assert (await bounded(quiesce))["locked"] == ["s1"]
    assert h.port.calls[-1].outcome == "cancelled"
    assert h.endpoint.quiet_until_mono == pytest.approx(h.clock.mono - 0.1 + h.ctx.quiet_s)


async def test_nothing_reaches_the_sink_after_the_latch() -> None:
    """A poll mid-request and a write mid-verification at the latch commit their state, but emit nothing (INV19)."""
    ops = FakeOps(plan=(LIVE,), effects=(Persist(),))
    h = harness(ops)
    poll_gate, back_gate = asyncio.Event(), asyncio.Event()
    h.port.script(BLOCK.request, Reply(), Reply(gate=back_gate))
    writer = h.write()
    await settle()
    await h.clock.run_for(SETTLE_S)
    assert h.port.calls[-1].request == BLOCK.request and h.port.calls[-1].outcome == "pending"
    h.port.script(LIVE.request, Reply(gate=poll_gate))
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())        # waits for the write's device lock
    await settle()
    calls_before = list(h.sink.calls)
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(8.0))
    await settle()
    back_gate.set()
    await settle()
    poll_gate.set()
    final = await bounded(quiesce)
    assert (await bounded(writer)).verdict == Verdict.CONFIRMED
    assert (await bounded(poll)) is h.shell.snapshot
    assert h.sink.calls == calls_before == []
    assert ops.cycles == [] and final["seq"] == 1                   # the queued poll did nothing after the latch
    h.shell.unlock("s1", Actor.ADMIN)
    h.shell.reset_energy(frozenset({"pv_energy"}))
    assert h.sink.calls == []


async def test_unlock_reset_and_actions_return_not_loaded_after_the_latch() -> None:
    """After the latch every action says not_loaded; the raw dump raises CLOSED; nothing is sent or committed."""
    h = harness()
    await bounded(h.shell.async_quiesce(1.0))
    before = h.shell.snapshot
    assert h.shell.unlock("s1", Actor.ADMIN).outcome == "not_loaded"
    assert h.shell.reset_energy(frozenset({"pv_energy"})).outcome == "not_loaded"
    for action in (ActionKind.REFRESH_SETTINGS, ActionKind.REPROBE_IDENTITY):
        result = await bounded(h.shell.async_action(action))
        assert (result.action, result.outcome) == (action, "not_loaded")
    with pytest.raises(PortError) as caught:
        await bounded(h.shell.async_raw_dump())
    assert caught.value.kind == LinkError.CLOSED
    assert h.shell.snapshot is before and h.port.calls == [] and h.sink.calls == []


async def test_closing_is_true_from_the_latch_on() -> None:
    """The latch is synchronous in the first call: closing is set before the drain has done anything."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(gate=gate))
    writer = h.write()
    await settle()
    assert not h.shell.closing
    quiesce = asyncio.Task(h.shell.async_quiesce(8.0), loop=asyncio.get_running_loop(), eager_start=True)
    assert h.shell.closing and not quiesce.done()
    gate.set()
    await bounded(quiesce)
    assert h.shell.closing and (await bounded(writer)).verdict == Verdict.CANCELLED


async def test_concurrent_quiesce_calls_share_one_task_and_one_result() -> None:
    """Every caller awaits the same shielded task and gets the same data, also a late one."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(fc16("s1", 7), Reply(gate=gate))
    writer = h.write()
    await settle()
    first, second = (asyncio.ensure_future(h.shell.async_quiesce(8.0)) for _ in range(2))
    await settle()
    gate.set()
    await h.clock.run_for(1.0)
    one, two = await bounded(first), await bounded(second)
    assert one is two and one is await bounded(h.shell.async_quiesce(1.0))
    assert [task.get_name() for task in h.spawner.tasks].count("quiesce") == 1
    assert (await bounded(writer)).verdict == Verdict.CONFIRMED


async def test_cancelling_one_caller_does_not_interrupt_quiesce() -> None:
    """The stage-1 job may time out: its cancel ends its own wait, not the drain the unload still awaits."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(fc16("s1", 7), Reply(gate=gate))
    writer = h.write()
    await settle()
    job, unload = (asyncio.ensure_future(h.shell.async_quiesce(8.0)) for _ in range(2))
    await settle()
    job.cancel()
    await settle()
    with pytest.raises(asyncio.CancelledError):
        await bounded(job)
    drain = h.spawner.named("quiesce")
    assert not drain.done() and not unload.done()
    gate.set()
    await h.clock.run_for(1.0)
    assert (await bounded(unload))["seq"] == 1 and not drain.cancelled()
    assert (await bounded(writer)).verdict == Verdict.CONFIRMED


async def test_a_quiesce_after_its_drain_task_was_cancelled_returns_the_last_committed_state() -> None:
    """HA's stop stage 2 cancels the drain task; a later quiesce (an unload at teardown) returns the state as is."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(fc16("s1", 7), Reply(gate=gate))
    writer = h.write()
    await settle()
    unload = asyncio.ensure_future(h.shell.async_quiesce(8.0))
    await settle()
    h.spawner.named("quiesce").cancel()                  # stage 2: every background task of the entry is cancelled
    h.spawner.named("write s1").cancel()
    assert (await bounded(writer)).verdict == Verdict.UNCONFIRMED
    final = await bounded(unload)                        # a caller that is not cancelled itself gets the state
    assert final == h.ops.to_persisted(h.shell.snapshot.state, h.clock.now()) and final["locked"] == ["s1"]
    assert await bounded(h.shell.async_quiesce(8.0)) == final


async def test_quiesce_never_raises() -> None:
    """A write whose verdict cannot be computed, and a sink that raises, still let quiesce return its data."""
    ops = FakeOps()

    def write_finish(*args: object) -> object:
        raise RuntimeError("a bug in the core")

    h = harness(ops, core=replace(ops.core(), write_finish=write_finish))
    h.sink.fail_publish = h.sink.fail_save = True
    h.port.script(fc16("s1", 7), Reply(gate=asyncio.Event()))
    writer = h.write()
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(1.0))
    await h.clock.run_for(1.5)
    final = await bounded(quiesce)
    assert final["locked"] == ["s1"]
    assert (await bounded(writer)).verdict == Verdict.UNCONFIRMED and len(ops.fallbacks) == 1


async def test_quiesce_without_a_write_returns_at_once_and_keeps_the_device_lock() -> None:
    """With nothing running quiesce takes the device lock for good and returns the state as it stands."""
    h = harness()
    await bounded(h.shell.async_poll_cycle())
    final = await bounded(h.shell.async_quiesce(8.0))
    assert final == h.ops.to_persisted(h.shell.snapshot.state, h.clock.now())
    assert h.shell._device_lock.locked() and h.clock.sleepers == 0
