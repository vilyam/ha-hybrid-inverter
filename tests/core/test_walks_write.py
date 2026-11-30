"""WRITE, exhaustively (DEVELOPING §6.1, §6.8): every path through the DAG x a lifecycle event at every step x a state
change between steps, each judged on the verdict and on what `write_finish` makes of it.

A path answers each pending action with every result it can have: the pre-read (the value to write, the value
already set, a value a rule refuses, a failure), the FC16 (an ack, no ack, exception codes 1, 3 and 4, a port that
never opened) and every read-back (a match, another value, a failure), with the read-back deadline deciding how
many there are. On top, at most one lifecycle event (caller_cancelled or shutdown) is inserted before any step after
arrival, and at most one change of the device or its options is made before any step. The walker reports problems
instead of asserting, so the same walk shows that the behavioural mutant of DEVELOPING §6.1 is caught.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

import pytest

from tests.support.transports import COLLECTOR, MODBUS_TCP, RTU_OVER_TCP, SERIAL
from tests.support.transports import TRANSPORTS
from custom_components.hybrid_inverter.core import write
from custom_components.hybrid_inverter.core.effects import CallerCancelled, Check, Shutdown, Transact, WriteInput
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import WriteRegisters
from custom_components.hybrid_inverter.core.fsm import Executable, FsmError
from custom_components.hybrid_inverter.core.state import (Ctx, DeviceState, IdentityKind, LinkKind, LockKind,
                                                          LockState, WriteCtx, WriteEvent, WritePhase, WriteState)
from custom_components.hybrid_inverter.core.types import (ControlLevel, Instant, LinkError, LockReason, RefusalReason,
                                                          Verdict)
from tests.core.test_guard import KEY, ask, ready_ctx, ready_state
from tests.core.test_write import WRITTEN, Reply, Run
from tests.support.builders import START, make_wctx
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_PROFILE
from custom_components.hybrid_inverter.core.blocks import plan as plan_reads

PRE_READS: tuple[Reply, ...] = (None, WRITTEN, {202: 250}, LinkError.TIMEOUT)
FC16_REPLIES: tuple[Reply, ...] = (None, LinkError.TIMEOUT, (LinkError.REJECTED, 1), (LinkError.REJECTED, 3),
                                   (LinkError.REJECTED, 4), LinkError.CLOSED)
READ_BACKS: tuple[Reply, ...] = (WRITTEN, {203: 250}, LinkError.TIMEOUT)
PRE_COMMIT = (WritePhase.WAITING, WritePhase.SPACING, WritePhase.QUEUED, WritePhase.PRE_READING)


def _lock(state: DeviceState, ctx: Ctx) -> tuple[DeviceState, Ctx]:
    lock = LockState(LockKind.LOCKED, LockReason.MISMATCH, START.wall, 1, 2)
    return replace(state, locks=MappingProxyType({**state.locks, KEY: lock})), ctx


def _level(state: DeviceState, ctx: Ctx) -> tuple[DeviceState, Ctx]:
    return state, replace(ctx, options=replace(ctx.options, control=ControlLevel.MONITOR))


def _suspect(state: DeviceState, ctx: Ctx) -> tuple[DeviceState, Ctx]:
    return replace(state, identity=replace(state.identity, kind=IdentityKind.SUSPECT)), ctx


def _down(state: DeviceState, ctx: Ctx) -> tuple[DeviceState, Ctx]:
    return replace(state, link=replace(state.link, kind=LinkKind.DOWN)), ctx


def _daily(state: DeviceState, ctx: Ctx) -> tuple[DeviceState, Ctx]:
    stamps = tuple(START.wall - 3_600.0 + i for i in range(ctx.options.write_daily_limit))   # other settings' writes
    return replace(state, budget=replace(state.budget, stamps=(*state.budget.stamps, *stamps))), ctx


# a change between steps, and the refusal it gives when the request is judged after it (W1 or W6)
CHANGES: Mapping[str, tuple[Callable[[DeviceState, Ctx], tuple[DeviceState, Ctx]], RefusalReason]] = {
    "a lock created": (_lock, RefusalReason.LOCKED),
    "the level lowered": (_level, RefusalReason.CONTROL_LEVEL),
    "identity going suspect": (_suspect, RefusalReason.IDENTITY),
    "the link going down": (_down, RefusalReason.LINK_DOWN),
    "the daily limit reached": (_daily, RefusalReason.RATE_DAILY),
}


@dataclass(frozen=True)
class Taken:
    """One step of a path: where it was, what it got, which edge it took, and what it waits for next."""

    source: str
    event: str
    edge: str
    pending: object


@dataclass(frozen=True)
class Path:
    """A path in the making: the request, the moment, what changed and was injected, and the steps so far."""

    ws: WriteState
    now: Instant
    state: DeviceState
    ctx: Ctx
    steps: tuple[Taken, ...] = ()
    change: tuple[str, int] | None = None              # (the change, the number of steps taken before it)
    lifecycle: tuple[str, str] | None = None           # (the event, the phase it hit)


type Step = Callable[[WriteState, WriteInput, WriteCtx], Any]


def _step(executable: Executable[WriteState, WriteEvent, WriteCtx]) -> Step:
    return lambda ws, inp, wctx: executable.step(ws, write.event_of(ws, inp), wctx)


def _replies(ws: WriteState) -> tuple[Reply, ...]:
    pending = ws.pending
    if not isinstance(pending, Transact):
        return (None,)
    if isinstance(pending.planned.request, WriteRegisters):
        return FC16_REPLIES
    return PRE_READS if ws.kind == WritePhase.PRE_READING else READ_BACKS


def _take(path: Path, inp: WriteInput, now: Instant, step: Step) -> Path:
    wctx = make_wctx(path.state, path.ctx, now)
    taken = step(path.ws, inp, wctx)
    state = path.state
    if taken.edge == "W2":                                 # the shell's `writing += {key}` before any await
        state = replace(state, writing=state.writing | {KEY})
    record = Taken(str(path.ws.kind), write.event_of(path.ws, inp).kind, taken.edge, taken.state.pending)
    return replace(path, ws=taken.state, now=now, state=state, steps=(*path.steps, record))


def _natural(path: Path, reply: Reply) -> tuple[WriteInput, Instant]:
    """The result of the pending action, and the moment it arrives (a read 0.3 s, a timeout the link timeout)."""
    driver = Run(state=path.state, ctx=path.ctx, clock=FakeClock(mono=path.now.mono, wall=path.now.wall))
    inp = driver.answer(path.ws, reply)
    return inp, driver.clock.now()


def paths(step: Step, ctx: Ctx) -> Iterator[Path | str]:
    """Every path to a verdict, or the problem that stopped one (a step that raised)."""
    todo = [Path(write.write_begin(ask(), make_wctx(ready_state(), ctx)), START, ready_state(), ctx)]
    while todo:
        path = todo.pop()
        if path.ws.kind not in WritePhase:
            yield path
            continue
        if path.change is None:
            for name, (change, _) in CHANGES.items():
                state, ctx = change(path.state, path.ctx)
                todo.append(replace(path, state=state, ctx=ctx, change=(name, len(path.steps))))
        try:
            if not path.steps:
                todo.append(_take(path, Check(path.now), path.now, step))
                continue
            if path.lifecycle is None:
                for signal in (CallerCancelled(path.now), Shutdown(path.now)):
                    hit = replace(path, lifecycle=(type(signal).__name__, str(path.ws.kind)))
                    todo.append(_take(hit, signal, path.now, step))
            for reply in _replies(path.ws):
                inp, now = _natural(path, reply)
                todo.append(_take(path, inp, now, step))
        except (FsmError, ValueError, KeyError, AttributeError, TypeError) as err:
            yield f"{[s.edge for s in path.steps]} at {path.ws.kind}: {type(err).__name__}: {err}"


def problems_of(path: Path) -> list[str]:
    """What is wrong with one finished path: the verdict, what was sent, and what write_finish made of it."""
    out: list[str] = []
    edges = [s.edge for s in path.steps]
    where = f"{edges} change={path.change} lifecycle={path.lifecycle}"
    if path.ws.kind in WritePhase or any(s.source not in WritePhase for s in path.steps):
        out.append(f"not exactly one verdict, at the end: {where}")
    previous = (None, *(s.pending for s in path.steps))
    sends = [i for i, s in enumerate(path.steps) if isinstance(s.pending, Transact) and s.pending != previous[i]
             and isinstance(s.pending.planned.request, WriteRegisters)]      # the steps that put an FC16 out
    if any(path.steps[i].edge != "W8" or path.steps[i].event != "read_ok" for i in sends) or len(sends) > 1:
        out.append(f"an FC16 not put out by W8 after a pre-read read_ok: {where}")
    if any(s.edge in ("W1", "W6", "W7", "W9") for s in path.steps) and sends:
        out.append(f"an FC16 on a refused or skipped path: {where}")
    if path.ws.committed != ("W8" in edges):
        out.append(f"committed without W8, or W8 without the commit: {where}")
    verdict = path.ws.kind
    if path.lifecycle is not None and path.lifecycle[1] in PRE_COMMIT and (verdict != Verdict.CANCELLED or sends):
        out.append(f"a pre-commit cancellation that is not CANCELLED with nothing sent: {where}")
    if path.lifecycle == ("CallerCancelled", "sending") and "W30" not in edges or \
            path.lifecycle == ("CallerCancelled", "verifying") and "W32" not in edges:
        out.append(f"a caller cancel after the commit was not ignored: {where}")
    if path.change is not None:                        # judged after the change: on arrival, or on the pre-read
        name, taken_before = path.change
        reason = CHANGES[name][1]
        judged = next((s for s in path.steps[taken_before:] if s.event in ("check", "read_ok")
                       and s.source in ("admitting", "pre_reading")), None)
        if judged is not None and (judged.edge not in ("W1", "W6") or path.ws.refusal is None
                                   or path.ws.refusal.reason != reason):
            out.append(f"{name} before admission was not refused {reason}: {where}")
    out += _finished(path, where, sends)
    return out


def _finished(path: Path, where: str, sends: list[int]) -> list[str]:
    ws, out = path.ws, []
    if [s.edge for s in path.steps] == ["W1"]:
        result = write.write_result(ws, path.now)
        return [] if result.verdict == Verdict.REFUSED and not sends else [f"W1 gave {result.verdict}: {where}"]
    snapshot, effects, result = write.write_finish(path.state, ws, path.now, FakeClock().local_day(path.now.wall),
                                                   path.ctx)
    spent = len(snapshot.state.budget.stamps) - len(path.state.budget.stamps)
    if spent != int(ws.committed and ws.kind != Verdict.CANCELLED):
        out.append(f"the budget changed by {spent}: {where}")
    if [event.entity_key for event in snapshot.events] != ["setting_change"] or \
            snapshot.events[0].event_type != str(ws.kind):
        out.append(f"not exactly one setting_change of the verdict: {where}")
    if path.lifecycle is not None and path.lifecycle[0] == "Shutdown" and path.lifecycle[1] not in PRE_COMMIT:
        if ws.kind != Verdict.UNCONFIRMED or snapshot.state.locks[KEY].kind != LockKind.LOCKED:
            out.append(f"a post-commit shutdown gave {ws.kind} without a lock: {where}")
    if KEY in snapshot.state.writing or result.verdict != ws.kind:
        out.append(f"the request did not end cleanly: {where}")
    return out


@dataclass
class Walk:
    """What one exhaustive walk found: its problems, the edges its paths took, and its plain paths."""

    problems: list[str]
    edges: set[str]
    plain: list[list[str]]                       # the edge sequences of the paths without a change or lifecycle
    count: int


def walk(step: Step, ctx: Ctx) -> Walk:
    found = Walk([], set(), [], 0)
    for path in paths(step, ctx):
        if isinstance(path, str):
            found.problems.append(path)
            continue
        found.count += 1
        found.edges |= {s.edge for s in path.steps}
        found.problems += problems_of(path)
        if path.change is None and path.lifecycle is None:
            found.plain.append([s.edge for s in path.steps])
    return found


# per transport the mini profile lists: the paths without a change or a lifecycle event (4 pre-read outcomes, 6 FC16
# outcomes and the read-back trees the 5.0 s deadline leaves), and every distinct execution (a path ended by a
# cancellation is one execution whatever would have followed). With the 2.5 s link timeout of the TCP kinds a failed
# read-back ends at 2.8 s at the earliest and another could not end before the deadline, so W19 never happens there.
EXPECTED = {SERIAL.kind: (31, 2_674, frozenset()),
            RTU_OVER_TCP.kind: (23, 1_727, frozenset({"W19"})),
            MODBUS_TCP.kind: (23, 1_727, frozenset({"W19"})),
            COLLECTOR.kind: (23, 1_727, frozenset({"W19"}))}


@pytest.mark.parametrize("transport", [kind for kind in TRANSPORTS if kind in MINI_PROFILE.transports], ids=str)
def test_every_path_with_every_cancellation_and_change_ends_in_one_sound_verdict(transport: str) -> None:
    found = walk(write.write_step, ready_ctx(transport=transport))
    assert not found.problems, f"{len(found.problems)} problems, e.g.\n" + "\n".join(found.problems[:10])
    plain, executions, never = EXPECTED[transport]
    assert (len(found.plain), len({*map(tuple, found.plain)}), found.count) == (plain, plain, executions)
    assert found.edges == {edge.id for edge in write.WRITE_EXEC.machine.edges} - never   # W1 by a change


def test_a_terminal_has_no_further_step() -> None:
    for path in paths(write.write_step, ready_ctx()):
        if isinstance(path, str) or path.change is not None or path.lifecycle is not None:
            continue
        with pytest.raises(FsmError):
            write.WRITE_EXEC.step(path.ws, WriteEvent("shutdown", Shutdown(path.now)),
                                  make_wctx(path.state, path.ctx, path.now))


def _fc16_before_the_pre_read(ws: WriteState, e: WriteEvent, c: WriteCtx) -> tuple[WriteState, tuple[()]]:
    """The behavioural mutant of DEVELOPING §6.1: W5 puts the FC16 out instead of the pre-read."""
    profile = c.runtime.profile
    spec = profile.settings[KEY]
    fc16 = replace(plan_reads(profile, (spec.block,))[0], key=f"write:{KEY}",
                   request=spec.at.write(ws.raw, spec.scale, None))
    return replace(ws, kind=WritePhase.PRE_READING, pending=Transact(fc16)), ()


def test_the_walk_catches_an_fc16_before_the_pre_read() -> None:
    real = write.WRITE_EXEC
    mutant = replace(real, updates=MappingProxyType({**real.updates, "W5": _fc16_before_the_pre_read}))
    found = walk(_step(mutant), ready_ctx())
    assert any("an FC16 not put out by W8" in problem for problem in found.problems)
