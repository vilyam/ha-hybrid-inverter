"""BLOCK, one instance per block of the profile, and `plan_cycle`, what the next poll reads (DEVELOPING §6.3, §6.5)."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from .effects import Effect, Log, PlannedRequest
from .fsm import Executable
from .profile import Block
from .specs import block_period
from .state import BlockEvent, BlockKind, BlockState, Ctx, DeviceState, IdentityKind, LinkKind
from .tables import BLOCK
from .types import Cadence, Instant, LinkError, SupportLevel

_BACKOFF_CAP_S = 600.0
_LINK_CLASS = frozenset({LinkError.TIMEOUT, LinkError.CONNECTION, LinkError.PROTOCOL, LinkError.UNKNOWN})
_ANSWERED = frozenset({LinkError.REJECTED, LinkError.IMPLAUSIBLE})
_TICK = BlockEvent("tick")
_INITIAL = BlockState(BlockKind.DUE)
_SLOW = (Cadence.STATUS, Cadence.SETTINGS)


@dataclass(frozen=True, slots=True)
class BlockCtx:
    """One BLOCK step: the time, the block's period and backoff floor, what the block is, and the refusal codes by
    which the engine says the device has no such block (Engine.absent)."""

    now: Instant
    period_s: float
    live_interval_s: float
    optional: bool
    key: str
    absent: frozenset[int | None] = frozenset()


type _Update = tuple[BlockState, tuple[Effect, ...]]


def _optional_absent(s: BlockState, e: BlockEvent, c: BlockCtx) -> bool:
    return c.optional and e.error == LinkError.REJECTED and e.code in c.absent


def _device_answered(s: BlockState, e: BlockEvent, c: BlockCtx) -> bool:
    return e.error in _ANSWERED


def _answered_elsewhere(s: BlockState, e: BlockEvent, c: BlockCtx) -> bool:
    return e.error in _LINK_CLASS and e.cycle_had_reply


def _due_now(s: BlockState, e: BlockEvent, c: BlockCtx) -> bool:
    return c.now.mono >= s.next_due_mono


def _read(s: BlockState, c: BlockCtx, **fields: Any) -> BlockState:
    return replace(s, kind=BlockKind.WAITING, ok_mono=c.now.mono, next_due_mono=c.now.mono + c.period_s, **fields)


def _b1(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    return _read(s, c, failures=0), ()


def _b2(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    log = Log("info", "block_unsupported", MappingProxyType({"block": c.key, "code": 2}))
    return replace(s, kind=BlockKind.UNSUPPORTED, last_error=e.error), (log,)


def _backoff(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    """B3 and B4: back off for min(max(period, live interval) x 2^failures, 600 s)."""
    failures = s.failures + 1
    delay = min(max(c.period_s, c.live_interval_s) * 2 ** failures, _BACKOFF_CAP_S)
    return replace(s, kind=BlockKind.BACKOFF, failures=failures, next_due_mono=c.now.mono + delay,
                   last_error=e.error), ()


def _b5(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    return replace(s, failures=s.failures + 1, last_error=e.error), ()


def _due(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    """B7, B10, B12, B15, B18."""
    return replace(s, kind=BlockKind.DUE), ()


def _b9(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    return _read(s, c), ()


def _b17(s: BlockState, e: BlockEvent, c: BlockCtx) -> _Update:
    return replace(s, kind=BlockKind.WAITING, ok_mono=c.now.mono), ()


BLOCK_EXEC: Executable[BlockState, BlockEvent, BlockCtx] = Executable(
    BLOCK,
    guards=MappingProxyType({"optional_absent": _optional_absent, "device_answered": _device_answered,
                             "answered_elsewhere": _answered_elsewhere, "due_now": _due_now}),
    updates=MappingProxyType({"B1": _b1, "B2": _b2, "B3": _backoff, "B4": _backoff, "B5": _b5, "B7": _due,
                              "B9": _b9, "B10": _due, "B12": _due, "B14": _b1, "B15": _due, "B17": _b17,
                              "B18": _due}),
)


def block_step(state: BlockState, event: BlockEvent, now: Instant, block: Block,
               ctx: Ctx) -> tuple[BlockState, tuple[Effect, ...]]:
    """Step one block's BLOCK at its period, backing off from at least the live interval; B2's Log names it."""
    inner = BlockCtx(now, block_period(block, ctx), ctx.options.live_interval_s, block.optional, block.key,
                     ctx.engine.absent)
    step = BLOCK_EXEC.step(state, event, inner)
    return step.state, step.effects


def _state(state: DeviceState, block: Block) -> BlockState:
    return state.blocks.get(block.key, _INITIAL)


def step_blocks(state: DeviceState, steps: Iterable[tuple[str, BlockEvent, Instant]],
                ctx: Ctx) -> tuple[DeviceState, tuple[Effect, ...]]:
    """Feed (block key, event, time) steps to the device's BLOCK instances, in order; the effects they return."""
    specs = {block.key: block for block in ctx.profile.blocks}
    blocks, effects = dict(state.blocks), ()
    for key, event, at in steps:
        blocks[key], out = block_step(blocks.get(key, _INITIAL), event, at, specs[key], ctx)
        effects += out
    return replace(state, blocks=MappingProxyType(blocks)), effects


def _due_blocks(state: DeviceState, now: Instant, ctx: Ctx) -> list[Block]:
    """The blocks a tick at `now` leaves due (the tick reduce_cycle then applies)."""
    return [b for b in ctx.profile.blocks if block_step(_state(state, b), _TICK, now, b, ctx)[0].kind == BlockKind.DUE]


def _overdue(block: Block, state: DeviceState, now: Instant, ctx: Ctx) -> float:
    return (now.mono - _state(state, block).next_due_mono) / block_period(block, ctx)


def plan_cycle(state: DeviceState, now: Instant, ctx: Ctx) -> tuple[PlannedRequest, ...]:
    """The next poll's requests (DEVELOPING §6.5): identity by the rules, due live blocks, slow items; never empty."""
    profile = ctx.profile
    identity = tuple(b.key for b in profile.identity.blocks)
    if ctx.support == SupportLevel.UNSUPPORTED or state.identity.kind in (IdentityKind.SUSPECT, IdentityKind.MISMATCH):
        return ctx.engine.plan(profile, identity)
    check = (state.identity.kind == IdentityKind.UNVERIFIED or state.link.kind != LinkKind.UP
             or now.mono >= state.identity.next_read_mono)
    due = _due_blocks(state, now, ctx)
    live = sorted((b for b in due if b.cadence == Cadence.LIVE), key=lambda b: _state(state, b).failures > 0)
    slow = sorted((b for b in due if b.cadence in _SLOW),
                  key=lambda b: (-_overdue(b, state, now, ctx), b.cadence != Cadence.STATUS))
    keys = (*(identity if check else ()), *(b.key for b in live),
            *(b.key for b in slow[:profile.timing.max_slow_per_cycle]))
    first_live = next(((b.key,) for b in profile.blocks if b.cadence == Cadence.LIVE), identity)
    return ctx.engine.plan(profile, keys or first_live)
