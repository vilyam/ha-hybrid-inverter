"""BLOCK (every row, the backoff, B2's Log) and plan_cycle (every rule of DEVELOPING §6.5; never empty)."""
from __future__ import annotations

import dataclasses
import itertools
from typing import Any

import pytest

from custom_components.hybrid_inverter.engines.modbus_blocks.registers import RegisterBlock
from custom_components.hybrid_inverter.core.effects import Log
from custom_components.hybrid_inverter.core.profile import Block
from custom_components.hybrid_inverter.core.schedule import BLOCK_EXEC, BlockCtx, block_step, plan_cycle
from custom_components.hybrid_inverter.core.state import (BlockEvent, BlockKind, BlockState, Ctx, IdentityKind,
                                                          IdentityState, LinkKind, LinkState)
from custom_components.hybrid_inverter.core.types import Cadence, Instant, LinkError, SupportLevel
from tests.support.builders import START, make_ctx, make_state
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE

T = Instant(5_000.0, 1_795_800_000.0)
FIELDS = [field.name for field in dataclasses.fields(BlockState)]
LIVE = MINI_PROFILE.blocks[0]                       # live, required
PV = MINI_PROFILE.blocks[1]                         # live, optional
STATUS = MINI_PROFILE.blocks[2]                     # status, every 15 s
CONFIG = MINI_PROFILE.blocks[3]                     # settings, required: every settings interval (60 s)
TICK, FORCE, OK, SKIPPED = BlockEvent("tick"), BlockEvent("force"), BlockEvent("read_ok"), BlockEvent("skipped")


def failed(error: LinkError, code: int | None = None, reply: bool = False) -> BlockEvent:
    return BlockEvent("read_failed", error, code, reply)


def period_of(block: Block, ctx: Ctx) -> float:
    """The period of DEVELOPING §6.3: 0 for a live block, the status cadence, or the settings interval."""
    return {Cadence.LIVE: 0.0, Cadence.STATUS: ctx.profile.timing.status_s,
            Cadence.SETTINGS: float(ctx.options.settings_interval_s)}[block.cadence]


def expect(before: BlockState, event: BlockEvent, edge: str, *, live: int = 5, block: Block = CONFIG,
           **after: Any) -> tuple[object, ...]:
    """block_step takes `edge` and changes exactly the fields in `after`; returns the effects."""
    ctx = make_ctx(MINI_PROFILE, live_interval_s=live)
    inner = BlockCtx(T, period_of(block, ctx), live, block.optional, block.key, ctx.engine.absent)
    assert BLOCK_EXEC.step(before, event, inner).edge == edge
    new, effects = block_step(before, event, T, block, ctx)
    assert {name: getattr(new, name) for name in FIELDS if getattr(new, name) != getattr(before, name)} == after
    return effects


# --------------------------------------------------------------------- BLOCK rows

def test_b1_a_due_block_read_waits_one_period() -> None:
    before = BlockState(BlockKind.DUE, failures=2)
    assert expect(before, OK, "B1", kind=BlockKind.WAITING, ok_mono=T.mono, next_due_mono=T.mono + 60, failures=0) == ()


def test_b2_an_optional_block_answering_02_is_unsupported_with_a_log() -> None:
    effects = expect(BlockState(BlockKind.DUE), failed(LinkError.REJECTED, 2), "B2", block=PV,
                     kind=BlockKind.UNSUPPORTED, last_error=LinkError.REJECTED)
    assert effects == (Log("info", "block_unsupported", {"block": "pv", "code": 2}),)


@pytest.mark.parametrize("event, block", [
    (failed(LinkError.REJECTED, 2), LIVE),            # a required block is never unsupported
    (failed(LinkError.REJECTED, 3), PV),              # another exception code
    (failed(LinkError.IMPLAUSIBLE), LIVE),            # a reply that failed its canary
])
def test_b3_the_device_answered_so_the_block_backs_off(event: BlockEvent, block: Block) -> None:
    before = BlockState(BlockKind.DUE, failures=1)           # a live block backs off from the live interval
    assert expect(before, event, "B3", block=block, live=60, kind=BlockKind.BACKOFF, failures=2,
                  next_due_mono=T.mono + 240, last_error=event.error) == ()


@pytest.mark.parametrize("error", [LinkError.TIMEOUT, LinkError.CONNECTION, LinkError.PROTOCOL, LinkError.UNKNOWN])
def test_b4_another_request_was_answered_so_the_block_backs_off(error: LinkError) -> None:
    assert expect(BlockState(BlockKind.DUE), failed(error, reply=True), "B4", kind=BlockKind.BACKOFF, failures=1,
                  next_due_mono=T.mono + 120, last_error=error) == ()


@pytest.mark.parametrize("event", [failed(LinkError.TIMEOUT), failed(LinkError.PORT_MISSING, reply=True),
                                   failed(LinkError.CLOSED)])
def test_b5_nothing_answered_so_the_block_stays_due_and_counts(event: BlockEvent) -> None:
    before = BlockState(BlockKind.DUE, failures=1)
    assert expect(before, event, "B5", failures=2, last_error=event.error) == ()


def test_the_ignore_rows() -> None:
    cases = [(BlockKind.DUE, "B6", (TICK, SKIPPED, FORCE)), (BlockKind.WAITING, "B11", (failed(LinkError.TIMEOUT),
             SKIPPED)), (BlockKind.BACKOFF, "B16", (failed(LinkError.TIMEOUT), SKIPPED)),
             (BlockKind.UNSUPPORTED, "B19", (TICK, failed(LinkError.TIMEOUT), SKIPPED))]
    for kind, row, events in cases:
        for event in events:
            before = BlockState(kind, next_due_mono=T.mono + 10, failures=1, ok_mono=1.0)
            assert expect(before, event, f"{row}.{event.kind}") == ()


@pytest.mark.parametrize("kind, due, wait", [(BlockKind.WAITING, "B7", "B8"), (BlockKind.BACKOFF, "B12", "B13")])
def test_a_tick_makes_a_block_due_once_its_time_has_come(kind: BlockKind, due: str, wait: str) -> None:
    assert expect(BlockState(kind, next_due_mono=T.mono), TICK, due, kind=BlockKind.DUE) == ()
    assert expect(BlockState(kind, next_due_mono=T.mono + 0.1), TICK, wait) == ()


def test_b9_a_waiting_block_read_by_a_write_restarts_its_period() -> None:
    before = BlockState(BlockKind.WAITING, next_due_mono=T.mono + 5, ok_mono=1.0)
    assert expect(before, OK, "B9", ok_mono=T.mono, next_due_mono=T.mono + 60) == ()


def test_b14_a_backed_off_block_read_recovers() -> None:
    before = BlockState(BlockKind.BACKOFF, next_due_mono=T.mono + 5, failures=3)
    assert expect(before, OK, "B14", kind=BlockKind.WAITING, failures=0, ok_mono=T.mono,
                  next_due_mono=T.mono + 60) == ()


def test_b17_an_unsupported_block_read_waits() -> None:
    assert expect(BlockState(BlockKind.UNSUPPORTED, next_due_mono=2.0), OK, "B17", block=PV,
                  kind=BlockKind.WAITING, ok_mono=T.mono) == ()


@pytest.mark.parametrize("kind, edge", [(BlockKind.WAITING, "B10"), (BlockKind.BACKOFF, "B15"),
                                        (BlockKind.UNSUPPORTED, "B18")])
def test_force_makes_a_block_due(kind: BlockKind, edge: str) -> None:
    assert expect(BlockState(kind, next_due_mono=T.mono + 50), FORCE, edge, kind=BlockKind.DUE) == ()


@pytest.mark.parametrize("block, live, failures, delay", [
    (LIVE, 5, 1, 10.0), (LIVE, 5, 2, 20.0), (LIVE, 5, 6, 320.0), (LIVE, 5, 7, 600.0),   # live: from the interval
    (STATUS, 60, 1, 120.0), (STATUS, 5, 1, 30.0), (CONFIG, 5, 1, 120.0), (CONFIG, 5, 4, 600.0),
])
def test_backoff_grows_from_the_larger_of_period_and_live_interval_up_to_600_s(
        block: Block, live: int, failures: int, delay: float) -> None:
    state = BlockState(BlockKind.DUE, failures=failures - 1)
    new, _ = block_step(state, failed(LinkError.REJECTED), T, block, make_ctx(MINI_PROFILE, live_interval_s=live))
    assert (new.kind, new.failures, new.next_due_mono - T.mono) == (BlockKind.BACKOFF, failures, delay)


def test_b5_counts_until_another_request_answers() -> None:
    state, ctx = BlockState(BlockKind.DUE), make_ctx(MINI_PROFILE, live_interval_s=5)
    for _ in range(3):
        state, _ = block_step(state, failed(LinkError.TIMEOUT), T, LIVE, ctx)
    assert (state.kind, state.failures) == (BlockKind.DUE, 3)
    state, _ = block_step(state, failed(LinkError.TIMEOUT, reply=True), T, LIVE, ctx)
    assert (state.kind, state.failures, state.next_due_mono) == (BlockKind.BACKOFF, 4, T.mono + 80)


# --------------------------------------------------------------------- plan_cycle

CONFIRMED = IdentityState(IdentityKind.CONFIRMED, MINI_IDENTITY, next_read_mono=START.mono + 3600)
UP = LinkState(LinkKind.UP, session=1)
SECOND = RegisterBlock("config2", Cadence.SETTINGS, start=220, count=2)
THIRD = RegisterBlock("status2", Cadence.STATUS, start=140, count=1)
WIDE = dataclasses.replace(MINI_PROFILE, blocks=(*MINI_PROFILE.blocks, SECOND, THIRD))


def keys(profile: Any = MINI_PROFILE, *, support: SupportLevel | None = None, now: Instant = START,
         **over: Any) -> list[str]:
    ctx = make_ctx(profile, support=support)
    return [planned.key for planned in plan_cycle(make_state(profile, **over), now, ctx)]


def waiting(due_in: float, **fields: Any) -> BlockState:
    return BlockState(BlockKind.WAITING, next_due_mono=START.mono + due_in, ok_mono=START.mono - 1, **fields)


STEADY = {"live": waiting(0), "pv": waiting(0), "status": waiting(10), "config": waiting(30)}


def test_a_session_start_reads_identity_first_then_everything_due() -> None:
    assert keys() == ["id_serial", "id_info", "live", "pv", "status", "config"]


@pytest.mark.parametrize("link, identity", [
    (UP, IdentityState(IdentityKind.UNVERIFIED, MINI_IDENTITY)),                       # not verified yet
    (LinkState(LinkKind.DEGRADED, failures=1), CONFIRMED),                              # the last cycle got no reply
    (LinkState(LinkKind.DOWN, failures=5), CONFIRMED),
    (LinkState(LinkKind.IDLE), CONFIRMED),
    (UP, dataclasses.replace(CONFIRMED, next_read_mono=START.mono)),                    # the hourly re-check
])
def test_identity_first_with_the_live_blocks(link: LinkState, identity: IdentityState) -> None:
    assert keys(link=link, identity=identity, blocks=STEADY) == ["id_serial", "id_info", "live", "pv"]


def test_a_confirmed_identity_is_read_only_hourly() -> None:
    assert keys(link=UP, identity=CONFIRMED, blocks=STEADY) == ["live", "pv"]


@pytest.mark.parametrize("kind", [IdentityKind.SUSPECT, IdentityKind.MISMATCH])
def test_suspect_and_mismatch_read_identity_only(kind: IdentityKind) -> None:
    identity = IdentityState(kind, MINI_IDENTITY, strikes=1)
    assert keys(link=UP, identity=identity) == ["id_serial", "id_info"]


def test_diagnostics_only_reads_identity_only() -> None:
    assert keys(support=SupportLevel.UNSUPPORTED, link=UP, identity=CONFIRMED) == ["id_serial", "id_info"]


def test_live_blocks_every_cycle_unless_backing_off_or_unsupported() -> None:
    blocks = {**STEADY, "pv": BlockState(BlockKind.BACKOFF, next_due_mono=START.mono + 40, failures=1)}
    assert keys(link=UP, identity=CONFIRMED, blocks=blocks) == ["live"]
    blocks = {**STEADY, "pv": BlockState(BlockKind.UNSUPPORTED)}
    assert keys(link=UP, identity=CONFIRMED, blocks=blocks) == ["live"]
    blocks = {**STEADY, "pv": BlockState(BlockKind.BACKOFF, next_due_mono=START.mono, failures=1)}
    assert keys(link=UP, identity=CONFIRMED, blocks=blocks) == ["live", "pv"]      # its backoff ran out


def test_a_live_block_with_failures_goes_after_the_others() -> None:
    blocks = {**STEADY, "live": BlockState(BlockKind.DUE, failures=1)}
    assert keys(link=UP, identity=CONFIRMED, blocks=blocks) == ["pv", "live"]


def test_slow_items_by_overdue_ratio_then_status_first_then_table_order() -> None:
    def plan(**slow: BlockState) -> list[str]:
        live = {"live": waiting(0), "pv": waiting(0)}
        return keys(WIDE, link=UP, identity=CONFIRMED, blocks={**live, **slow})[2:]

    behind = waiting(-120)                                 # settings: 2 periods late; status: 8
    assert plan(status=waiting(-15), config=behind, config2=waiting(-60), status2=waiting(10)) == ["config", "status"]
    assert plan(status=waiting(-15), config=waiting(-60), config2=waiting(-60), status2=waiting(10)) == [
        "status", "config"]                                # equal ratios: status first
    assert plan(status=waiting(10), config=waiting(-60), config2=waiting(-60), status2=waiting(10)) == [
        "config", "config2"]                               # then table order
    assert plan(status=waiting(-15), config=waiting(-60), config2=waiting(-60), status2=waiting(-15)) == [
        "status", "status2"]                               # at most max_slow_per_cycle (2)


def test_a_fully_backed_off_plan_reads_the_first_live_block() -> None:
    blocks = {key: BlockState(BlockKind.BACKOFF, next_due_mono=START.mono + 100, failures=2) for key in STEADY}
    assert keys(link=UP, identity=CONFIRMED, blocks=blocks) == ["live"]


def test_plan_cycle_is_never_empty() -> None:
    block_states = [BlockState(BlockKind.DUE), waiting(100), BlockState(BlockKind.UNSUPPORTED),
                    BlockState(BlockKind.BACKOFF, next_due_mono=START.mono + 100, failures=1), waiting(0)]
    identities = [IdentityState(kind, MINI_IDENTITY, next_read_mono=START.mono + due)
                  for kind in IdentityKind for due in (0, 100)]
    contexts = {support: make_ctx(MINI_PROFILE, support=support) for support in SupportLevel}
    for support, link, identity, (live, slow) in itertools.product(SupportLevel, LinkKind, identities,
                                                                   itertools.product(block_states, repeat=2)):
        blocks = {"live": live, "pv": live, "status": slow, "config": slow}
        state = make_state(MINI_PROFILE, link=LinkState(link), identity=identity, blocks=blocks)
        assert plan_cycle(state, START, contexts[support]), (support, link, identity, live, slow)
