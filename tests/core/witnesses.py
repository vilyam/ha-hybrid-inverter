"""One witness per edge of every reducer machine: a (state, event, context) that takes exactly that edge.

`coverage` (tests/support/fsm_coverage.py) proves each witness takes its edge alone, and `test_witnesses.py` checks
the effects of each step against the edge's declared effect kinds. A WRITE witness needs a whole device state, context
and profile, so WRITE's are built by driving MINI_PROFILE requests as the shell does.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

from custom_components.hybrid_inverter.core import energy, fsm, grid, identity, issues, link, lock, schedule, tables
from custom_components.hybrid_inverter.core import write
from custom_components.hybrid_inverter.core.effects import CallerCancelled, Check, Shutdown, WriteInput
from custom_components.hybrid_inverter.core.grid import GridCtx
from custom_components.hybrid_inverter.core.identity import IdentityCtx
from custom_components.hybrid_inverter.core.lock import UNLOCKED
from custom_components.hybrid_inverter.core.schedule import BlockCtx
from custom_components.hybrid_inverter.core.state import (BlockEvent, BlockKind, BlockState, CounterKind,
                                                          CounterState, EnergyEvent, GridEvent, GridPhase, GridState,
                                                          Identity, IdentityEvent, IdentityKind, IdentityReading,
                                                          IdentityState, IssueEvent, IssuePhase, IssueState,
                                                          LinkEvent, LinkKind, LinkState, LockEvent, LockKind,
                                                          LockState, ReadingKind, WriteCtx, WriteEvent, WritePhase,
                                                          WriteState)
from custom_components.hybrid_inverter.core.types import Instant, LinkError, LockReason
from tests.core.test_guard import ask, ready_ctx, ready_state
from tests.core.test_write import WRITTEN, Reply, Run
from tests.support.builders import START, make_wctx

type Witness = tuple[Any, Any, Any]

T = Instant(1_000.0, 1_795_773_600.0)
_EARLIER = Instant(T.mono - 60.0, T.wall - 60.0)

# ---------------------------------------------------------------- LINK (the context is the time)

_OK = LinkEvent("ok")
_TIMEOUT = LinkEvent("fail", LinkError.TIMEOUT)

LINK: Mapping[str, Witness] = MappingProxyType({
    "L1": (LinkState(LinkKind.IDLE), _OK, T),
    "L2": (LinkState(LinkKind.IDLE), _TIMEOUT, T),
    "L3": (LinkState(LinkKind.UP, timeouts=1), _OK, T),
    "L4": (LinkState(LinkKind.UP), _TIMEOUT, T),
    "L5": (LinkState(LinkKind.DEGRADED, failures=2, timeouts=2), _OK, T),
    "L6": (LinkState(LinkKind.DEGRADED, failures=2), _TIMEOUT, T),
    "L7": (LinkState(LinkKind.DEGRADED, failures=1), _TIMEOUT, T),
    "L8": (LinkState(LinkKind.DOWN, failures=5, timeouts=5), _OK, T),
    "L9": (LinkState(LinkKind.DOWN, failures=5, timeouts=3), LinkEvent("fail", LinkError.TIMEOUT, True), T),
    "L10": (LinkState(LinkKind.DOWN, failures=5, timeouts=3), _TIMEOUT, T),
})

# ---------------------------------------------------------------- BLOCK

BLOCK_CTX = BlockCtx(T, 60.0, 5.0, False, "witness", frozenset({2}))     # exception 02 means «absent»
_OPTIONAL = replace(BLOCK_CTX, optional=True)
_LATER = replace(BLOCK_CTX, now=Instant(2_000.0, T.wall + 1_000.0))
_TICK = BlockEvent("tick")
_FAILED = BlockEvent("read_failed", LinkError.TIMEOUT)
_REJECTED_02 = BlockEvent("read_failed", LinkError.REJECTED, 2, True)


def _block(kind: BlockKind, event: BlockEvent, ctx: BlockCtx = BLOCK_CTX, **fields: Any) -> Witness:
    return BlockState(kind, **fields), event, ctx


BLOCK: Mapping[str, Witness] = MappingProxyType({
    "B1": _block(BlockKind.DUE, BlockEvent("read_ok")),
    "B2": _block(BlockKind.DUE, _REJECTED_02, _OPTIONAL),
    "B3": _block(BlockKind.DUE, _REJECTED_02),
    "B4": _block(BlockKind.DUE, BlockEvent("read_failed", LinkError.TIMEOUT, cycle_had_reply=True)),
    "B5": _block(BlockKind.DUE, _FAILED),
    **{f"B6.{kind}": _block(BlockKind.DUE, BlockEvent(kind)) for kind in ("tick", "skipped", "force")},
    "B7": _block(BlockKind.WAITING, _TICK, next_due_mono=T.mono),
    "B8": _block(BlockKind.WAITING, _TICK, next_due_mono=T.mono + 1.0),
    "B9": _block(BlockKind.WAITING, BlockEvent("read_ok")),
    "B10": _block(BlockKind.WAITING, BlockEvent("force")),
    **{f"B11.{kind}": _block(BlockKind.WAITING, BlockEvent(kind)) for kind in ("read_failed", "skipped")},
    "B12": _block(BlockKind.BACKOFF, _TICK, _LATER, next_due_mono=T.mono + 20.0, failures=1),
    "B13": _block(BlockKind.BACKOFF, _TICK, next_due_mono=T.mono + 20.0, failures=1),
    "B14": _block(BlockKind.BACKOFF, BlockEvent("read_ok"), failures=1),
    "B15": _block(BlockKind.BACKOFF, BlockEvent("force"), failures=1),
    **{f"B16.{kind}": _block(BlockKind.BACKOFF, BlockEvent(kind), failures=1) for kind in ("read_failed", "skipped")},
    "B17": _block(BlockKind.UNSUPPORTED, BlockEvent("read_ok")),
    "B18": _block(BlockKind.UNSUPPORTED, BlockEvent("force")),
    **{f"B19.{kind}": _block(BlockKind.UNSUPPORTED, BlockEvent(kind)) for kind in ("tick", "read_failed", "skipped")},
})

# ---------------------------------------------------------------- IDENTITY

IDENTITY_CTX = IdentityCtx(T, 3_600.0)
_EXPECTED = Identity("WITNESS001", MappingProxyType({"model_code": 1}))
_OTHER = IdentityReading(ReadingKind.VALID, Identity("WITNESS002", MappingProxyType({"model_code": 1})))
_SAME = IdentityEvent("read_same", IdentityReading(ReadingKind.VALID, _EXPECTED))
_DIFFERENT = IdentityEvent("read_different", _OTHER)
_IGNORED = {"I3": ("read_glitch", "read_failed", "session_started"), "I6": ("read_glitch", "read_failed"),
            "I12": ("read_glitch", "read_failed"), "I17": ("read_glitch", "read_failed")}
_IGNORED_IN = {"I3": IdentityKind.UNVERIFIED, "I6": IdentityKind.CONFIRMED, "I12": IdentityKind.SUSPECT,
               "I17": IdentityKind.MISMATCH}


def _identity(kind: IdentityKind, event: IdentityEvent, *, strikes: int = 0, matches: int = 0) -> Witness:
    return IdentityState(kind, _EXPECTED, strikes=strikes, matches=matches), event, IDENTITY_CTX


IDENTITY: Mapping[str, Witness] = MappingProxyType({
    "I1": _identity(IdentityKind.UNVERIFIED, _SAME),
    "I2": _identity(IdentityKind.UNVERIFIED, _DIFFERENT),
    "I4": _identity(IdentityKind.CONFIRMED, _SAME),
    "I5": _identity(IdentityKind.CONFIRMED, _DIFFERENT),
    "I7": _identity(IdentityKind.CONFIRMED, IdentityEvent("session_started")),
    "I8": _identity(IdentityKind.SUSPECT, _SAME, strikes=1),
    "I9": _identity(IdentityKind.SUSPECT, _DIFFERENT, strikes=2),
    "I10": _identity(IdentityKind.SUSPECT, _DIFFERENT, strikes=1),
    "I11": _identity(IdentityKind.SUSPECT, IdentityEvent("session_started"), strikes=2),
    "I13": _identity(IdentityKind.MISMATCH, _SAME, strikes=3, matches=1),
    "I14": _identity(IdentityKind.MISMATCH, _SAME, strikes=3),
    "I15": _identity(IdentityKind.MISMATCH, _DIFFERENT, strikes=3, matches=1),
    "I16": _identity(IdentityKind.MISMATCH, IdentityEvent("session_started"), strikes=3, matches=1),
    **{f"{row}.{kind}": _identity(_IGNORED_IN[row], IdentityEvent(kind))
       for row, kinds in _IGNORED.items() for kind in kinds},
})

# ---------------------------------------------------------------- GRID

GRID_CTX = GridCtx(2, 30.0)
_PRESENT = GridEvent("sample_present", T)
_ABSENT = GridEvent("sample_absent", T)
_STALE = GridEvent("stale", T)


def _grid(kind: GridPhase, event: GridEvent, ctx: GridCtx = GRID_CTX, **fields: Any) -> Witness:
    return GridState(kind, **fields), event, ctx


GRID: Mapping[str, Witness] = MappingProxyType({
    "G1": _grid(GridPhase.UNKNOWN, _PRESENT),
    "G2": _grid(GridPhase.UNKNOWN, _ABSENT),
    "G3": _grid(GridPhase.UNKNOWN, _STALE),
    "G4": _grid(GridPhase.PRESENT, _PRESENT),
    "G5": _grid(GridPhase.PRESENT, _ABSENT, GridCtx(1, 30.0)),
    "G6": _grid(GridPhase.PRESENT, _ABSENT),
    "G7": _grid(GridPhase.PRESENT, _STALE),
    "G8": _grid(GridPhase.LOSING, _ABSENT, misses=1, first_miss=_EARLIER),
    "G9": _grid(GridPhase.LOSING, _ABSENT, GridCtx(3, 30.0), misses=1, first_miss=_EARLIER),
    "G10": _grid(GridPhase.LOSING, _PRESENT, misses=1, first_miss=_EARLIER),
    "G11": _grid(GridPhase.LOSING, _STALE, misses=1, first_miss=_EARLIER),
    "G12": _grid(GridPhase.ABSENT, _PRESENT, lost_at=_EARLIER),
    "G13": _grid(GridPhase.ABSENT, _ABSENT, lost_at=_EARLIER),
    "G14": _grid(GridPhase.ABSENT, _STALE, lost_at=_EARLIER),
    "G15": _grid(GridPhase.RETURNING, _PRESENT, lost_at=_EARLIER, stable_since=_EARLIER),
    "G16": _grid(GridPhase.RETURNING, _PRESENT, lost_at=_EARLIER, stable_since=T),
    "G17": _grid(GridPhase.RETURNING, _ABSENT, lost_at=_EARLIER, stable_since=_EARLIER),
    "G18": _grid(GridPhase.RETURNING, _STALE, lost_at=_EARLIER, stable_since=_EARLIER),
})

# ---------------------------------------------------------------- ENERGY (the context is the gap limit)

_GAP_S = 18.5
_PRIMED = CounterState(CounterKind.PRIMED, 1.0, 0.5, "2026-11-27", T.mono - 5.0, 500.0)
_EMPTY = CounterState(CounterKind.EMPTY, 1.0, 0.5, "2026-11-27")


def _sample(kind: str, power_w: float | None = None) -> EnergyEvent:
    return EnergyEvent(kind, T, power_w)


ENERGY: Mapping[str, Witness] = MappingProxyType({
    "E1": (_EMPTY, _sample("sample_valid", 400.0), _GAP_S),
    "E2.sample_none": (_EMPTY, _sample("sample_none"), _GAP_S),
    "E2.gap": (_EMPTY, _sample("gap"), _GAP_S),
    "E3": (_EMPTY, _sample("sample_implausible", 9e9), _GAP_S),
    "E4": (_EMPTY, _sample("reset"), _GAP_S),
    "E5": (_PRIMED, _sample("sample_valid", 400.0), _GAP_S),
    "E6": (replace(_PRIMED, last_mono=T.mono - 60.0), _sample("sample_valid", 400.0), _GAP_S),
    "E7.sample_none": (_PRIMED, _sample("sample_none"), _GAP_S),
    "E7.gap": (_PRIMED, _sample("gap"), _GAP_S),
    "E8": (_PRIMED, _sample("sample_implausible", 9e9), _GAP_S),
    "E9": (_PRIMED, _sample("reset"), _GAP_S),
})

# ---------------------------------------------------------------- LOCK and ISSUE (the context is the time)

_LOCKED = LockState(LockKind.LOCKED, LockReason.MISMATCH, T.wall, 300, 250)
_VERDICT = LockEvent("verdict", lockable=True, reason=LockReason.MISMATCH, requested=300, observed=250)

LOCK: Mapping[str, Witness] = MappingProxyType({
    "K1": (UNLOCKED, _VERDICT, T),
    "K2": (UNLOCKED, LockEvent("verdict"), T),
    "K3": (UNLOCKED, LockEvent("unlock"), T),
    "K4": (_LOCKED, LockEvent("unlock"), T),
    "K5": (_LOCKED, _VERDICT, T),
})

_CLEAR, _HOLDING = IssueState(IssuePhase.CLEAR), IssueState(IssuePhase.HOLDING, T.mono - 60.0)

ISSUE: Mapping[str, Witness] = MappingProxyType({
    "Q1": (_CLEAR, IssueEvent("eval", True, 0.0), T),
    "Q2": (_CLEAR, IssueEvent("eval", True, 600.0), T),
    "Q3": (_CLEAR, IssueEvent("eval", False, 0.0), T),
    "Q4": (_HOLDING, IssueEvent("eval", True, 60.0), T),
    "Q5": (_HOLDING, IssueEvent("eval", True, 600.0), T),
    "Q6": (_HOLDING, IssueEvent("eval", False, 600.0), T),
    "Q7": (IssueState(IssuePhase.OPEN), IssueEvent("eval", True, 0.0), T),
    "Q8": (IssueState(IssuePhase.OPEN), IssueEvent("eval", False, 0.0), T),
})

# ---------------------------------------------------------------- WRITE (driven through the shell's steps)


def _at(phase: WritePhase, *replies: Reply, attempts: int = 0) -> tuple[Run, WriteState]:
    """A request driven until it waits in `phase` (after `attempts` read-backs when verifying)."""
    driver = Run(replies)
    ws = driver.advance(driver.start(), lambda ws: ws.kind == phase and ws.attempts == attempts)
    return driver, ws


def _write(phase: WritePhase, answer: Reply | WriteInput, *replies: Reply, attempts: int = 0) -> Witness:
    """The state waiting in `phase`, the event its pending action's result gives, and the context of that step."""
    driver, ws = _at(phase, *replies, attempts=attempts)
    inp = answer if isinstance(answer, CallerCancelled | Shutdown) else driver.answer(ws, answer)
    return ws, write.event_of(ws, inp), driver.wctx()


def _arrival(closing: bool) -> tuple[WriteState, WriteEvent, WriteCtx]:
    wctx = make_wctx(ready_state(), ready_ctx(), closing=closing)
    ws = write.write_begin(ask(), wctx)
    return ws, write.event_of(ws, Check(START)), wctx


_CANCEL, _STOP = CallerCancelled(START), Shutdown(START)
_PRE = (WritePhase.WAITING, WritePhase.SPACING, WritePhase.QUEUED, WritePhase.PRE_READING)
_ACKED = (None, None)                                  # the pre-read and an acked FC16
_SILENT = (None, LinkError.TIMEOUT)                    # the pre-read and an FC16 without an ack

WRITE: Mapping[str, Witness] = MappingProxyType({
    "W1": _arrival(closing=True),
    "W2": _arrival(closing=False),
    "W3": _write(WritePhase.WAITING, None),
    "W4": _write(WritePhase.SPACING, None),
    "W5": _write(WritePhase.QUEUED, None),
    "W6": _write(WritePhase.PRE_READING, {202: 250}),          # the rule fails on the fresh values
    "W7": _write(WritePhase.PRE_READING, WRITTEN),             # the inverter holds the value already
    "W8": _write(WritePhase.PRE_READING, None),
    "W9": _write(WritePhase.PRE_READING, LinkError.TIMEOUT),
    "W10": _write(WritePhase.SENDING, None, None),
    "W11": _write(WritePhase.SENDING, LinkError.TIMEOUT, None),
    "W12": _write(WritePhase.SENDING, (LinkError.REJECTED, 1), None),
    "W13": _write(WritePhase.SENDING, (LinkError.REJECTED, 3), None),
    "W14": _write(WritePhase.SENDING, (LinkError.REJECTED, 4), None),
    "W15": _write(WritePhase.SENDING, LinkError.CLOSED, None),
    "W16": _write(WritePhase.VERIFYING, WRITTEN, *_ACKED),
    "W17": _write(WritePhase.VERIFYING, {203: 250}, *_ACKED),
    "W18": _write(WritePhase.VERIFYING, {203: 250}, *_ACKED, {203: 250}, {203: 250}, attempts=2),
    "W19": _write(WritePhase.VERIFYING, LinkError.TIMEOUT, *_ACKED),
    "W20": _write(WritePhase.VERIFYING, LinkError.TIMEOUT, *_ACKED, {203: 250}, {203: 250}, attempts=2),
    "W21": _write(WritePhase.VERIFYING, LinkError.TIMEOUT, *_SILENT),
    **{f"W{22 + 2 * i + j}": _write(phase, signal) for i, phase in enumerate(_PRE)
       for j, signal in enumerate((_CANCEL, _STOP))},
    "W30": _write(WritePhase.SENDING, _CANCEL, None),
    "W31": _write(WritePhase.SENDING, _STOP, None),
    "W32": _write(WritePhase.VERIFYING, _CANCEL, *_ACKED),
    "W33": _write(WritePhase.VERIFYING, _STOP, *_ACKED),
})

# ---------------------------------------------------------------- every reducer machine with its executable

MACHINES: tuple[tuple[fsm.Machine, fsm.Executable[Any, Any, Any], Mapping[str, Witness]], ...] = (
    (tables.LINK, link.LINK_EXEC, LINK), (tables.BLOCK, schedule.BLOCK_EXEC, BLOCK),
    (tables.IDENTITY, identity.IDENTITY_EXEC, IDENTITY), (tables.GRID, grid.GRID_EXEC, GRID),
    (tables.ENERGY, energy.ENERGY_EXEC, ENERGY), (tables.LOCK, lock.LOCK_EXEC, LOCK),
    (tables.ISSUE, issues.ISSUE_EXEC, ISSUE), (tables.WRITE, write.WRITE_EXEC, WRITE),
)
