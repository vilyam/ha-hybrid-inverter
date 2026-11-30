"""The read actions, the raw dump, unlock and reset_energy (DEVELOPING §3.8, §7.7, §13)."""
from __future__ import annotations

import asyncio
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core.effects import Log, Persist, PlannedRequest, PortError, TxFailed, TxOk
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.core.state import LockKind, LockState
from custom_components.hybrid_inverter.core.types import ABORTS, SILENT, ActionKind, Actor, LinkError, LockReason
from tests.shell.fakes import BLOCK, LIVE, STATUS, FakeOps, bounded, harness, ready_state, settle
from tests.support.mini_profile import MINI_PROFILE, MINI_REGISTERS
from tests.support.scripted_port import Reply
from custom_components.hybrid_inverter.core.blocks import plan as plan_reads

ID_SERIAL = ReadRegisters(0, 5)
FIRMWARE = ReadRegisters(20, 4)          # MINI_PROFILE's probe block
DUMP = (ID_SERIAL, ReadRegisters(10, 2), ReadRegisters(100, 11), ReadRegisters(120, 4), ReadRegisters(130, 2),
        ReadRegisters(200, 8), FIRMWARE)
LOCKED = ready_state(locks=MappingProxyType({"s1": LockState(LockKind.LOCKED, LockReason.MISMATCH, 1.0, 7, 1)}))


@pytest.mark.parametrize("action", [ActionKind.REFRESH_SETTINGS, ActionKind.REPROBE_IDENTITY])
async def test_a_read_action_runs_its_plan_under_the_device_lock(action: ActionKind) -> None:
    """The action waits for a poll in flight, then sends its plan; its reduce is committed and published once."""
    ops = FakeOps(action_plan=(BLOCK, STATUS), effects=(Persist(), Log("info", "refreshed", {})))
    h = harness(ops)
    gate = asyncio.Event()
    h.port.script(LIVE.request, Reply(gate=gate))
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())
    await settle()
    acting = asyncio.ensure_future(h.shell.async_action(action))
    await settle()
    assert h.port.requests() == [LIVE.request]
    gate.set()
    await bounded(poll)
    result = await bounded(acting)
    assert (result.action, result.outcome, dict(result.placeholders)) == (action, "ok", {"blocks": "2"})
    assert h.port.requests() == [LIVE.request, BLOCK.request, STATUS.request]
    ((done, results),) = ops.actions
    assert done == action and [r.key for r in results] == ["config", "status"]
    poll_effects, action_effects = ["save", "log:refreshed"], ["save", "log:refreshed", "publish"]
    assert h.sink.calls == poll_effects + action_effects        # the poll publishes nothing, the action once
    assert h.sink.published == [h.shell.snapshot] and h.shell.snapshot.state.seq == 2


async def test_a_read_action_stops_at_its_first_failure() -> None:
    """R-SEQ inside an action: a timeout ends it, the endpoint goes quiet, and the partial result is reduced."""
    ops = FakeOps(action_plan=(BLOCK, STATUS))
    h = harness(ops)
    h.port.fail(BLOCK.request, LinkError.TIMEOUT)
    await bounded(h.shell.async_action(ActionKind.REFRESH_SETTINGS))
    ((_, results),) = ops.actions
    assert [(r.key, r.error) for r in results] == [("config", LinkError.TIMEOUT)]
    assert h.port.requests() == [BLOCK.request]
    assert h.endpoint.quiet_until_mono == results[0].at.mono + h.ctx.quiet_s


async def test_an_action_with_nothing_to_read_is_still_reduced() -> None:
    """An empty plan (a profile without settings blocks) is reduced with no results, not reported not_loaded."""
    ops = FakeOps(action_plan=())
    h = harness(ops)
    result = await bounded(h.shell.async_action(ActionKind.REFRESH_SETTINGS))
    assert result.outcome == "ok" and ops.actions == [(ActionKind.REFRESH_SETTINGS, ())]


async def test_an_action_queued_behind_a_write_at_the_latch_is_not_loaded() -> None:
    """The latch is checked again after the device lock: the action that waited does nothing."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(BLOCK.request, Reply(gate=gate))
    writer = h.write()
    await settle()
    acting = asyncio.ensure_future(h.shell.async_action(ActionKind.REFRESH_SETTINGS))
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(8.0))
    await settle()
    gate.set()
    assert (await bounded(acting)).outcome == "not_loaded"
    await bounded(quiesce)
    await bounded(writer)
    assert h.ops.actions == []


async def test_unlock_commits_saves_once_and_publishes_once() -> None:
    """unlock needs no lock: the reducer's state is committed, its Persist saved and the snapshot published once."""
    h = harness(state=LOCKED)
    result = h.shell.unlock("s1", Actor.ADMIN)
    assert (result.action, result.outcome) == (ActionKind.UNLOCK_SETTING, "ok")
    assert "s1" not in h.shell.snapshot.state.locks
    assert h.sink.calls == ["save", "publish"] and h.sink.published == [h.shell.snapshot]
    assert h.sink.saved() == [{"seq": 1, "locked": []}]


async def test_reset_energy_commits_saves_once_and_publishes_once() -> None:
    h = harness()
    result = h.shell.reset_energy(frozenset({"pv_energy", "output_energy"}))
    assert (result.action, result.outcome, dict(result.placeholders)) == (ActionKind.RESET_ENERGY, "ok", {"count": "2"})
    assert h.sink.calls == ["save", "publish"] and h.sink.published == [h.shell.snapshot]
    assert h.shell.snapshot.state.seq == 1


async def test_unlock_and_reset_run_while_a_poll_holds_the_device_lock() -> None:
    """They take no lock: the next reduce starts from the unlocked state."""
    h = harness(state=LOCKED)
    gate = asyncio.Event()
    h.port.script(LIVE.request, Reply(gate=gate))
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())
    await settle()
    h.shell.unlock("s1", Actor.ADMIN)
    h.shell.reset_energy(frozenset({"pv_energy"}))
    gate.set()
    snap = await bounded(poll)
    assert "s1" not in snap.state.locks and snap.state.seq == 3


async def test_the_raw_dump_reads_every_identity_block_block_and_probe_block() -> None:
    """Under the device lock, each block a sequence of its own: each block's result, keyed by block, its words
    replayable as registers (diagnostics renders them, core/diagnostics.dump_entry)."""
    h = harness()
    dump = await bounded(h.shell.async_raw_dump())
    assert h.port.requests() == list(DUMP)
    assert list(dump) == ["id_serial", "id_info", "live", "pv", "status", "config", "firmware"]
    blocks = {b.key: b for b in (*MINI_PROFILE.identity.blocks, *MINI_PROFILE.blocks, *MINI_PROFILE.probe_blocks)}
    for key, result in dump.items():
        start = blocks[key].start
        assert isinstance(result, TxOk)
        assert result.response == tuple(MINI_REGISTERS.get(start + i, 0) for i in range(blocks[key].count))
    assert h.ops.cycles == [] and h.sink.calls == [] and h.locks_free()


async def test_the_raw_dump_records_an_exception_reply_without_failing() -> None:
    """An exception reply (a probe block the model lacks) is recorded as its code; the dump goes on."""
    h = harness()
    h.port.fail(FIRMWARE, LinkError.REJECTED, 2)
    h.port.fail(ReadRegisters(120, 4), LinkError.REJECTED, 11)
    dump = await bounded(h.shell.async_raw_dump())
    refused = (dump["firmware"], dump["pv"])
    assert all(isinstance(r, TxFailed) and r.error == LinkError.REJECTED for r in refused)
    assert tuple(r.code for r in refused) == (2, 11)                  # diagnostics shows exception_02, exception_11
    assert len(dump) == 7


@pytest.mark.parametrize("error", sorted(SILENT))
async def test_the_raw_dump_records_a_silent_block_and_goes_on(error: LinkError) -> None:
    """A block that got no frame back is recorded and ends only its own sequence: the next block goes out after the
    quiet gap (R-SEQ), and opens a new link session when the failure ended the session (a bare collector's timeout
    does, DEVELOPING §7.8)."""
    h = harness()
    h.port.script(ReadRegisters(100, 11), Reply(error=PortError(error), disconnect=True))
    dumping = asyncio.ensure_future(h.shell.async_raw_dump())
    await h.clock.run_for(h.ctx.quiet_s)
    dump = await bounded(dumping)
    live, after = dump["live"], h.port.calls[3]
    assert isinstance(live, TxFailed) and live.error == error and h.port.requests() == list(DUMP)
    assert [key for key, result in dump.items() if isinstance(result, TxOk)] == [
        "id_serial", "id_info", "pv", "status", "config", "firmware"]
    assert after.started is not None and after.started.mono == live.at.mono + h.ctx.quiet_s
    assert after.reconnected and h.endpoint.epoch == 1 and h.locks_free()


@pytest.mark.parametrize("error", sorted(ABORTS - SILENT))
async def test_a_failure_of_the_port_itself_fails_the_raw_dump(error: LinkError) -> None:
    """Any other failure stops the dump, releases the lock and raises the failure's PortError (the diagnostics say
    why)."""
    h = harness()
    h.port.fail(ReadRegisters(100, 11), error)
    with pytest.raises(PortError) as caught:
        await bounded(h.shell.async_raw_dump())
    assert caught.value.kind == error
    assert h.port.requests() == list(DUMP[:3]) and h.locks_free()


async def test_the_raw_dump_records_a_reply_that_fails_its_canary() -> None:
    """A block of another layout is the evidence the dump is read for: it is recorded, not an IMPLAUSIBLE abort."""
    h = harness(FakeOps(implausible={"live"}))
    dump = await bounded(h.shell.async_raw_dump())
    live = dump["live"]
    assert isinstance(live, TxOk) and live.response == tuple(MINI_REGISTERS.get(100 + i, 0) for i in range(11))
    assert len(dump) == 7


async def test_the_raw_dump_waits_ten_seconds_at_most_for_the_device_lock() -> None:
    """A write holding the device lock longer makes the dump fail with TIMEOUT, on the runtime's clock."""
    h = harness()
    await h.shell._device_lock.acquire()
    dump = asyncio.ensure_future(h.shell.async_raw_dump())
    await h.clock.run_for(9.9)
    assert not dump.done()
    await h.clock.run_for(0.2)
    with pytest.raises(PortError) as caught:
        await bounded(dump)
    assert caught.value.kind == LinkError.TIMEOUT and h.port.calls == []
    h.shell._device_lock.release()
    assert not h.shell._device_lock.locked()
    assert len(await bounded(h.shell.async_raw_dump())) == 7


async def test_a_raw_dump_stopped_by_the_latch_is_closed() -> None:
    """A dump that waited for the device lock across the latch, or was cut by it, raises CLOSED."""
    h = harness()
    gate = asyncio.Event()
    h.port.script(ID_SERIAL, Reply(gate=gate))
    dump = asyncio.ensure_future(h.shell.async_raw_dump())
    await settle()
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(1.0))
    await settle()
    gate.set()
    with pytest.raises(PortError) as caught:
        await bounded(dump)
    assert caught.value.kind == LinkError.CLOSED and h.port.requests() == [ID_SERIAL]
    await bounded(quiesce)


async def test_a_raw_dump_reads_whole_declared_blocks() -> None:
    """The dump's requests come from the core's plan: whole declared blocks only."""
    planned = plan_reads(MINI_PROFILE, ("firmware",))
    assert planned == (PlannedRequest("firmware", FIRMWARE),)
