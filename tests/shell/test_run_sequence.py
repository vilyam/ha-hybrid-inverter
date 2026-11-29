"""run_sequence: R-SEQ, the endpoint lock and the per-endpoint quiet gap (DEVELOPING §7.2, §7.7; INV12, INV13)."""
from __future__ import annotations

import asyncio
import random

import pytest
from modbus_connection._pacing import Pacer   # the real FIFO pacer every unit of a connection goes through

from custom_components.hybrid_inverter.core.effects import PlannedRequest, PortError, Request, Response, TxFailed, TxOk
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.core.types import ABORTS, QUIETS, LinkError
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence
from tests.shell.fakes import FakeOps, harness, settle
from tests.support.fake_clock import FakeClock
from tests.support.scripted_port import Reply, ScriptedPort

QUIET_S = 1.5
A = PlannedRequest("a", ReadRegisters(100, 4))
B = PlannedRequest("b", ReadRegisters(130, 2))
C = PlannedRequest("c", ReadRegisters(200, 8))


def _always(planned: PlannedRequest, response: Response) -> bool:
    return True


def _setup() -> tuple[FakeClock, ScriptedPort, EndpointRecord]:
    clock = FakeClock()
    return clock, ScriptedPort(registers={}, clock=clock), EndpointRecord()


async def _run(port: ScriptedPort, clock: FakeClock, endpoint: EndpointRecord, plan: tuple[PlannedRequest, ...] = (
        A, B, C), **kwargs: object) -> tuple[TxOk | TxFailed, ...]:
    kwargs.setdefault("plausible", _always)
    return await run_sequence(port, plan, clock, quiet_s=QUIET_S, endpoint=endpoint, **kwargs)  # type: ignore[arg-type]


async def _drive(clock: FakeClock, *tasks: asyncio.Future[object], step: float = 0.25, limit: int = 4000) -> None:
    """Advance the fake clock until every task is done."""
    for _ in range(limit):
        if all(task.done() for task in tasks):
            return
        await clock.run_for(step)
    raise AssertionError("the tasks did not finish")


@pytest.mark.parametrize("error", sorted(ABORTS), ids=str)
async def test_the_sequence_stops_at_its_first_abort_class_failure(error: LinkError) -> None:
    """Every LinkError but REJECTED aborts: the requests after it are not sent."""
    clock, port, endpoint = _setup()
    port.fail(B.request, error)
    results = await _run(port, clock, endpoint)
    assert [r.key for r in results] == ["a", "b"]
    assert isinstance(results[1], TxFailed) and results[1].error == error
    assert port.requests() == [A.request, B.request]


async def test_an_exception_reply_does_not_stop_the_sequence() -> None:
    """REJECTED is an answer: the sequence goes on, and it keeps its code."""
    clock, port, endpoint = _setup()
    port.fail(B.request, LinkError.REJECTED, 2)
    results = await _run(port, clock, endpoint)
    assert [type(r).__name__ for r in results] == ["TxOk", "TxFailed", "TxOk"]
    assert (results[1].error, results[1].code) == (LinkError.REJECTED, 2)
    assert endpoint.quiet_until_mono == 0.0


@pytest.mark.parametrize("error", sorted(QUIETS), ids=str)
async def test_every_quiets_failure_keeps_the_endpoint_quiet(error: LinkError) -> None:
    """After TIMEOUT, PROTOCOL, IMPLAUSIBLE, UNKNOWN and CONNECTION the endpoint is quiet for quiet_s."""
    clock, port, endpoint = _setup()
    port.script(B.request, Reply(delay_s=0.4, error=PortError(error)))
    task = asyncio.ensure_future(_run(port, clock, endpoint))
    await _drive(clock, task)
    results = task.result()
    assert endpoint.quiet_until_mono == pytest.approx(results[-1].at.mono + QUIET_S)
    assert results[-1].at.mono == pytest.approx(1_000.4)


@pytest.mark.parametrize("error", sorted(ABORTS - QUIETS), ids=str)
async def test_a_failure_that_leaves_no_reply_behind_sets_no_gap(error: LinkError) -> None:
    """CLOSED, the port errors and CONFLICT abort, but nothing can still be on the line."""
    clock, port, endpoint = _setup()
    port.fail(A.request, error)
    await _run(port, clock, endpoint)
    assert endpoint.quiet_until_mono == 0.0


async def test_a_canary_failure_is_implausible_and_counts_as_a_reply() -> None:
    """A reply that fails `plausible` is IMPLAUSIBLE: it stamps the last reply, sets the gap and aborts."""
    clock, port, endpoint = _setup()
    port.script(B.request, Reply(delay_s=0.5))
    task = asyncio.ensure_future(_run(port, clock, endpoint, plausible=lambda planned, response: planned.key != "b"))
    await _drive(clock, task, step=0.1)
    results = task.result()
    assert [r.key for r in results] == ["a", "b"] and results[1].at.mono > results[0].at.mono
    assert (results[1].error, results[1].code) == (LinkError.IMPLAUSIBLE, None)
    assert endpoint.last_reply_mono == results[1].at.mono
    assert endpoint.quiet_until_mono == results[1].at.mono + QUIET_S


async def test_the_last_reply_is_stamped_at_every_reply_and_only_then() -> None:
    """A TxOk and an exception reply stamp `last_reply_mono`; a timeout does not."""
    clock, port, endpoint = _setup()
    port.script(A.request, Reply(delay_s=1.0))
    port.script(B.request, Reply(delay_s=1.0, error=PortError(LinkError.REJECTED, 3)))
    port.script(C.request, Reply(delay_s=1.0, error=PortError(LinkError.TIMEOUT)))
    task = asyncio.ensure_future(_run(port, clock, endpoint))
    await _drive(clock, task)
    ok, rejected, timeout = task.result()
    assert ok.at.mono < rejected.at.mono < timeout.at.mono
    assert endpoint.last_reply_mono == rejected.at.mono


async def test_the_next_sequence_waits_out_the_gap() -> None:
    """The first request of the next sequence on the endpoint starts only when the gap ends."""
    clock, port, endpoint = _setup()
    port.fail(A.request, LinkError.TIMEOUT)
    await _run(port, clock, endpoint)
    gap_end = endpoint.quiet_until_mono
    task = asyncio.ensure_future(_run(port, clock, endpoint, (B,)))
    await clock.run_for(QUIET_S - 0.01)
    assert port.requests() == [A.request]
    await _drive(clock, task)
    assert port.calls[1].started.mono == pytest.approx(gap_end)


async def test_another_shell_and_a_new_shell_after_a_reload_honour_the_gap() -> None:
    """Shells on one EndpointRecord share its gap: a neighbour's poll and the next instance's first poll wait."""
    clock, endpoint = FakeClock(), EndpointRecord()
    first = harness(FakeOps(plan=(A,)), endpoint=endpoint, clock=clock)
    first.port.fail(A.request, LinkError.TIMEOUT)
    await first.shell.async_poll_cycle()
    gap_end = endpoint.quiet_until_mono
    assert gap_end == clock.mono + QUIET_S

    neighbour = harness(FakeOps(plan=(B,)), endpoint=endpoint, clock=clock)
    reloaded = harness(FakeOps(plan=(A,)), endpoint=endpoint, clock=clock)   # the next instance of the first entry
    polls = [asyncio.ensure_future(h.shell.async_poll_cycle()) for h in (neighbour, reloaded)]
    await clock.run_for(QUIET_S / 2)
    assert neighbour.port.calls == [] and reloaded.port.calls == []
    await _drive(clock, *polls)
    assert min(neighbour.port.calls[0].started.mono, reloaded.port.calls[0].started.mono) >= gap_end


async def test_a_request_cut_in_flight_sets_the_gap() -> None:
    """Cancelling a sequence while its request is on the wire keeps the endpoint quiet from the cut on."""
    clock, port, endpoint = _setup()
    gate = asyncio.Event()
    port.script(B.request, Reply(gate=gate))
    task = asyncio.ensure_future(_run(port, clock, endpoint))
    await settle()
    clock.advance(2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert port.calls[1].outcome == "cancelled"
    assert endpoint.quiet_until_mono == clock.mono + QUIET_S
    assert not endpoint.lock.locked()


async def test_a_sequence_cancelled_before_its_request_sets_no_gap() -> None:
    """A sequence cut while it waits for the endpoint lock sent nothing, so nothing can come back late."""
    clock, port, endpoint = _setup()
    await endpoint.lock.acquire()
    task = asyncio.ensure_future(_run(port, clock, endpoint))
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    endpoint.lock.release()
    assert (port.calls, endpoint.quiet_until_mono) == ([], 0.0)


async def test_a_request_that_starts_on_a_disconnected_port_bumps_the_epoch() -> None:
    """The epoch counts link sessions: +1 for every request of ours that finds the link down and opens one."""
    clock, port, endpoint = _setup()
    await _run(port, clock, endpoint, (A,))
    assert endpoint.epoch == 0
    port.script(A.request, Reply(disconnect=True))
    await _run(port, clock, endpoint, (A,))
    assert endpoint.epoch == 0                                   # the link dropped after the reply
    await _run(port, clock, endpoint, (B,))
    assert endpoint.epoch == 1 and port.calls[-1].reconnected
    await port.recycle()
    await _run(port, clock, endpoint, (C,))
    assert endpoint.epoch == 2


async def test_a_sequence_never_spans_two_link_sessions() -> None:
    """A request after the first that finds the link down is not sent: the sequence ends with what was read."""
    clock, port, endpoint = _setup()
    port.script(A.request, Reply(disconnect=True))
    results = await _run(port, clock, endpoint, (A, B, C))
    assert [r.key for r in results] == ["a"] and port.requests() == [A.request]
    assert endpoint.epoch == 0 and not port.connected            # nothing reconnected; the next sequence will


async def test_a_pinned_session_sends_nothing_on_another_one() -> None:
    """With `session`, a request goes out only on that epoch and a connected link: no reconnect, no other session."""
    clock, port, endpoint = _setup()
    assert [r.key for r in await _run(port, clock, endpoint, (A,), session=0)] == ["a"]
    await port.recycle()
    assert await _run(port, clock, endpoint, (B,), session=0) == ()      # it would reconnect
    assert endpoint.epoch == 0 and len(port.calls) == 1
    await _run(port, clock, endpoint, (B,))                              # a poll reconnects: session 1
    assert endpoint.epoch == 1
    assert await _run(port, clock, endpoint, (C,), session=0) == ()      # connected, but another session
    assert [r.key for r in await _run(port, clock, endpoint, (C,), session=1)] == ["c"]


async def test_stop_is_honoured_between_requests() -> None:
    """`stop()` is asked before every request; a true answer ends the sequence there."""
    clock, port, endpoint = _setup()
    asked: list[int] = []

    def stop() -> bool:
        asked.append(len(port.calls))
        return len(port.calls) >= 2

    results = await _run(port, clock, endpoint, stop=stop)
    assert [r.key for r in results] == ["a", "b"]
    assert asked == [0, 1, 2]
    assert await _run(port, clock, endpoint, stop=lambda: True) == ()


async def test_no_timeout_of_ours_wraps_a_request() -> None:
    """A reply far later than any link timeout still arrives: the port sees no cancellation (INV13)."""
    clock, port, endpoint = _setup()
    port.script(A.request, Reply(delay_s=1_000.0))
    task = asyncio.ensure_future(_run(port, clock, endpoint, (A,)))
    await _drive(clock, task, step=50.0)
    (result,) = task.result()
    assert isinstance(result, TxOk)
    assert port.calls[0].outcome == "ok"
    assert result.took_s == pytest.approx(1_000.0)


async def test_a_bug_below_the_port_is_an_unknown_failure() -> None:
    """An exception that is not a PortError becomes TxFailed(UNKNOWN): the gap is set and the sequence stops."""
    clock, endpoint = FakeClock(), EndpointRecord()

    class BrokenPort(ScriptedPort):
        async def transact(self, request: Request) -> Response:
            raise RuntimeError("a bug below the classification")

    results = await _run(BrokenPort(clock=clock), clock, endpoint)
    assert [(r.key, r.error) for r in results] == [("a", LinkError.UNKNOWN)]
    assert endpoint.quiet_until_mono == clock.mono + QUIET_S


async def test_results_carry_the_clock() -> None:
    """`at` is the clock when the result came, `took_s` the time on the wire."""
    clock, port, endpoint = _setup()
    port.script(A.request, Reply(delay_s=0.7))
    task = asyncio.ensure_future(_run(port, clock, endpoint, (A,)))
    await _drive(clock, task, step=0.1)
    (result,) = task.result()
    assert result.at.mono == pytest.approx(1_000.7) and result.took_s == pytest.approx(0.7)
    assert result.at.wall - result.at.mono == clock.wall - clock.mono


class _PacedPort(ScriptedPort):
    """A unit of a shared connection: every request goes through the connection's one Pacer, as the library's do."""

    def __init__(self, *, clock: FakeClock, pacer: Pacer, unit_id: int) -> None:
        super().__init__(clock=clock)
        self.pacer, self.unit_id = pacer, unit_id

    async def transact(self, request: Request) -> Response:
        async with self.pacer.paced(self.unit_id):
            return await super().transact(request)


@pytest.mark.parametrize("seed", range(20))
async def test_two_shells_on_one_endpoint_never_start_inside_each_others_gap(seed: int) -> None:
    """Over modbus-connection's real Pacer, a request queued behind a failing one still waits out its gap."""
    rng = random.Random(seed)
    clock, endpoint, pacer = FakeClock(), EndpointRecord(), Pacer(0.0)
    shells = []
    for unit_id, plan in ((1, (A, B, C)), (2, (A, B))):
        port = _PacedPort(clock=clock, pacer=pacer, unit_id=unit_id)
        if unit_id == 1:
            port.script(A.request, Reply(delay_s=1.5, error=PortError(LinkError.TIMEOUT)))   # at least one gap
        for planned in plan:
            port.script(planned.request, *(_random_reply(rng) for _ in range(12)))
        shells.append(harness(FakeOps(plan=plan), endpoint=endpoint, clock=clock, port=port))
    for _ in range(6):
        polls = [asyncio.ensure_future(h.shell.async_poll_cycle()) for h in shells]
        await clock.run_for(rng.uniform(0.0, 0.3))
        await _drive(clock, *polls, step=0.05)
    calls = sorted((c for h in shells for c in h.port.calls), key=lambda c: c.started.mono)
    gaps = [(c.ended.mono, c.ended.mono + QUIET_S) for c in calls if c.outcome in _QUIET_OUTCOMES]
    assert len(calls) >= 8 and gaps and all(c.outcome == "ok" or c.outcome in _QUIET_OUTCOMES for c in calls)
    for call in calls:
        assert not any(start <= call.started.mono < end - 1e-9 for start, end in gaps), (seed, call)


_QUIET_OUTCOMES = frozenset(f"error:{kind}" for kind in QUIETS)


def _random_reply(rng: random.Random) -> Reply:
    delay = rng.choice((0.05, 0.1, 0.3))
    if rng.random() < 0.3:
        return Reply(delay_s=1.5, error=PortError(rng.choice((LinkError.TIMEOUT, LinkError.PROTOCOL))))
    return Reply(delay_s=delay)
