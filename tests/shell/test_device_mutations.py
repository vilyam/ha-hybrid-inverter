"""Bugs in the core or the shell during a write: one verdict, no lock held, the next poll runs (DEVELOPING §7.4; INV18).

A raising reducer or a raising `_perform` ends the write with the fallback verdict: UNCONFIRMED and locked once
committed, REFUSED(internal) before. A raising sink is an effect's failure: the verdict the table reached stands,
because its record and its event are already committed (one verdict per request, INV4).
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.effects import Check, DeviceLocked, Shutdown, TxOk, WriteInput
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import WriteRegisters
from custom_components.hybrid_inverter.core.state import WriteCtx, WriteState
from custom_components.hybrid_inverter.core.types import LinkError, LockReason, RefusalReason, Verdict
from tests.shell.fakes import BLOCK, LIVE, FakeOps, Harness, bounded, fc16, harness, settle
from tests.support.scripted_port import Reply


def _failing_step(ops: FakeOps, fails: Any) -> Any:
    """ops.write_step, raising for every input `fails(input)` is true for."""
    def write_step(ws: WriteState, inp: WriteInput, wctx: WriteCtx) -> Any:
        if fails(inp):
            raise RuntimeError("a bug in the WRITE table")
        return ops.write_step(ws, inp, wctx)
    return write_step


def _raises(*args: object) -> Any:
    raise RuntimeError("a bug in the core")


async def _finish(h: Harness, writer: asyncio.Task[Any]) -> Any:
    for _ in range(30):
        if writer.done():
            break
        await h.clock.run_for(1.0)
    return await bounded(writer)


async def _afterwards(h: Harness) -> None:
    """No lock is held, nothing is still writing, and the next poll completes."""
    assert h.locks_free() and not h.shell.write_active and h.shell._writes == {}
    seq = h.shell.snapshot.state.seq
    poll = asyncio.ensure_future(h.shell.async_poll_cycle())
    await h.clock.run_for(h.ctx.quiet_s)                  # a failure may have left the endpoint quiet
    assert (await bounded(poll)).state.seq == seq + 1
    assert h.port.requests()[-1] == LIVE.request


async def test_write_finish_raising_after_the_commit_gives_unconfirmed_and_a_lock() -> None:
    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), write_finish=_raises))
    result = await _finish(h, h.write())
    assert result.verdict == Verdict.UNCONFIRMED and h.locked()
    assert len(ops.fallbacks) == 1 and len(h.sink.saves) == 1 and len(h.sink.published) == 1
    assert h.sink.saved()[-1]["locked"] == ["s1"]
    await _afterwards(h)


async def test_write_finish_raising_before_the_commit_gives_refused_internal() -> None:
    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), write_finish=_raises))
    h.port.fail(BLOCK.request, LinkError.TIMEOUT)        # W9: the pre-read failed, nothing committed
    result = await _finish(h, h.write())
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, RefusalReason.INTERNAL)
    assert not h.locked() and h.port.writes() == []
    await _afterwards(h)


@pytest.mark.parametrize("fails, verdict", [
    (lambda inp: isinstance(inp, DeviceLocked), Verdict.REFUSED),
    (lambda inp: isinstance(inp, TxOk) and isinstance(inp.request, WriteRegisters), Verdict.UNCONFIRMED),
], ids=["before the commit", "after the commit"])
async def test_write_step_raising_gives_the_fallback_verdict(fails: Any, verdict: Verdict) -> None:
    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), write_step=_failing_step(ops, fails)))
    result = await _finish(h, h.write())
    assert result.verdict == verdict and len(ops.fallbacks) == 1 and ops.finished == []
    assert h.locked() is (verdict == Verdict.UNCONFIRMED)
    assert bool(h.port.writes()) is (verdict == Verdict.UNCONFIRMED)
    await _afterwards(h)


async def test_write_step_raising_on_arrival_admits_nothing() -> None:
    """A bug in W1/W2 ends the request REFUSED(internal) in the caller: no task, no state change."""
    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), write_step=_failing_step(ops, lambda inp: isinstance(inp, Check))))
    before = h.shell.snapshot
    result = await bounded(h.shell.async_write(h.request()))
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, RefusalReason.INTERNAL)
    assert h.spawner.tasks == [] and h.shell.snapshot is before and h.sink.calls == []
    await _afterwards(h)


@pytest.mark.parametrize("committed", [False, True])
async def test_write_step_raising_on_shutdown_gives_the_fallback_verdict(committed: bool) -> None:
    """Quiesce stops the write and the step of that Shutdown raises: the fallback verdict still reaches the caller."""
    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), write_step=_failing_step(ops, lambda inp: isinstance(inp, Shutdown))))
    gate = asyncio.Event()
    if committed:
        h.port.script(BLOCK.request, Reply(), Reply(gate=gate))            # the read-back hangs past the grace
    else:
        await h.shell._device_lock.acquire()                               # the write waits for the device lock
    writer = h.write()
    await settle()
    await h.clock.run_for(0.5)
    quiesce = asyncio.ensure_future(h.shell.async_quiesce(2.0))
    await settle()
    if not committed:
        h.shell._device_lock.release()
    await h.clock.run_for(3.0)
    result = await bounded(writer)
    assert (result.verdict, h.locked()) == ((Verdict.UNCONFIRMED, True) if committed else (Verdict.REFUSED, False))
    assert len(ops.fallbacks) == 1 and ops.finished == []
    final = await bounded(quiesce)
    assert final["locked"] == (["s1"] if committed else [])
    assert h.sink.calls == []                                              # after the latch nothing is saved (INV19)
    assert not h.shell._write_lock.locked() and not h.shell.write_active and h.shell._writes == {}


@pytest.mark.parametrize("on_call, verdict", [(0, Verdict.REFUSED), (3, Verdict.REFUSED), (4, Verdict.UNCONFIRMED),
                                              (5, Verdict.UNCONFIRMED)])
async def test_perform_raising_gives_the_fallback_verdict(on_call: int, verdict: Verdict) -> None:
    """`_perform` itself raises at its n-th call (0: the write lock, 3: the pre-read, 4: the FC16, 5: a read-back)."""
    h = harness()
    perform, calls = h.shell._perform, []

    async def raising(pending: Any, ticket: Any, held: Any) -> Any:
        calls.append(pending)
        if len(calls) - 1 == on_call:
            raise RuntimeError("a bug in the shell")
        return await perform(pending, ticket, held)

    h.shell._perform = raising  # type: ignore[method-assign]
    result = await _finish(h, h.write())
    assert result.verdict == verdict and len(h.ops.fallbacks) == 1
    assert h.locked() is (verdict == Verdict.UNCONFIRMED)
    if verdict == Verdict.UNCONFIRMED:
        assert h.shell.snapshot.state.locks["s1"].reason == LockReason.UNCONFIRMED
    await _afterwards(h)


@pytest.mark.parametrize("failing", ["fail_publish", "fail_save"])
async def test_a_raising_sink_leaves_the_tables_verdict(failing: str) -> None:
    """publish or save raising is logged: the verdict and its record stand, and nothing is held afterwards."""
    h = harness()
    setattr(h.sink, failing, True)
    result = await _finish(h, h.write())
    assert result.verdict == Verdict.CONFIRMED and h.ops.fallbacks == []
    assert len(h.ops.finished) == 1 and h.shell.snapshot.state.seq == 1
    assert h.sink.calls == ["save", "publish"]
    assert h.port.requests() == [BLOCK.request, fc16("s1", 7), BLOCK.request]
    setattr(h.sink, failing, False)
    await _afterwards(h)


async def test_a_raising_sink_on_a_fallback_still_ends_the_write() -> None:
    """Even the fallback's own save and publish may fail: the caller still gets its verdict."""
    ops = FakeOps()
    h = harness(ops, core=replace(ops.core(), write_finish=_raises))
    h.sink.fail_publish = h.sink.fail_save = True
    result = await _finish(h, h.write())
    assert (result.verdict, h.locked()) == (Verdict.UNCONFIRMED, True)
    h.sink.fail_publish = h.sink.fail_save = False
    await _afterwards(h)
