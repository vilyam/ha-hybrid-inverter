"""Seeded random walks over the read-side machines, and composition walks over the real reducers.

Each machine walk runs seeds 0-199 for 2,000 steps and names its seed on failure. The composition walks poll a
device for simulated hours with plan_cycle, R-SEQ and reduce_cycle, as the shell does.
"""
from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.effects import Log, PlannedRequest, PortError, RecycleLink, Response, TxOk
from custom_components.hybrid_inverter.core.energy import energy_step
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS
from custom_components.hybrid_inverter.core.grid import grid_step
from custom_components.hybrid_inverter.core.identity import classify, identity_step
from custom_components.hybrid_inverter.core.link import link_step
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.specs import block_fresh
from custom_components.hybrid_inverter.core.state import (BlockKind, CounterKind, CounterState, DeviceState,
                                                          EnergyEvent, GridEvent, GridPhase, GridState, Identity,
                                                          IdentityEvent, IdentityKind, IdentityReading, IdentityState,
                                                          LinkEvent, LinkKind, LinkState, ReadingKind)
from custom_components.hybrid_inverter.core.types import Cadence, Instant, LinkError, LocalDay
from tests.support.builders import START, fixture_regs, make_ctx, make_state
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE, MINI_REGISTERS
from tests.support.fixtures import shipped_profile
from tests.support.schedule_sim import Endpoint, image_device, next_poll, poll

SEEDS = range(200)
STEPS = 2_000
CTX = make_ctx(MINI_PROFILE)
type Device = Callable[[PlannedRequest], Response | PortError]


def walk(check: Callable[[random.Random], None]) -> None:
    for seed in SEEDS:
        try:
            check(random.Random(seed))
        except AssertionError as err:
            raise AssertionError(f"seed {seed}: {err}") from err


def instant(t: float) -> Instant:
    return Instant(START.mono + t, START.wall + t)


# --------------------------------------------------------------------- one machine at a time

def test_grid_never_loses_across_a_gap_and_fires_once_per_transition() -> None:
    def check(rng: random.Random) -> None:
        state, t, fired, absent_run = GridState(GridPhase.UNKNOWN), 0.0, [], 0
        for _ in range(STEPS):
            t += rng.choice((5.0, 5.0, 5.0, 12.0, CTX.max_gap_s + 1.0))
            present = rng.random() < 0.6
            gap = state.last_sample_mono is not None and instant(t).mono - state.last_sample_mono > CTX.max_gap_s
            absent_run = 0 if present or gap else absent_run
            absent_run += not present           # absent samples in a row, none before a gap
            before = state.kind
            event = GridEvent("sample_present" if present else "sample_absent", instant(t))
            state, events, _ = grid_step(state, event, CTX)
            assert len(events) <= 1 and state.last_sample_mono == instant(t).mono
            for out in events:
                fired.append(out.event_type)
                if out.event_type == "lost":
                    assert absent_run >= CTX.options.loss_samples, "a loss counted a sample from before a gap"
                    assert before in (GridPhase.PRESENT, GridPhase.LOSING) and state.kind == GridPhase.ABSENT
                else:
                    assert (before, state.kind, gap) == (GridPhase.RETURNING, GridPhase.PRESENT, False)
        assert all(a != b for a, b in zip(fired, fired[1:])), "two events of one kind in a row"
    walk(check)


def test_identity_counts_never_span_a_session() -> None:
    other = Identity("MINI000009", MappingProxyType({"model_code": 42, "rated_power_w": 3000}))
    events = [IdentityEvent("read_same", IdentityReading(ReadingKind.VALID, MINI_IDENTITY)),
              IdentityEvent("read_different", IdentityReading(ReadingKind.VALID, other)),
              IdentityEvent("read_glitch", IdentityReading(ReadingKind.EMPTY, None)), IdentityEvent("read_failed"),
              IdentityEvent("session_started")]

    def check(rng: random.Random) -> None:
        state = IdentityState(IdentityKind.UNVERIFIED, MINI_IDENTITY)
        for _ in range(STEPS):
            event, before = rng.choice(events), state
            state, _ = identity_step(state, event, START, MINI_PROFILE)
            if event.kind == "session_started":                     # INV8
                assert state.kind != IdentityKind.CONFIRMED and state.matches == 0
                assert state.strikes == 0 or state.kind == IdentityKind.MISMATCH
            if state.kind == IdentityKind.CONFIRMED and before.kind != IdentityKind.CONFIRMED:
                assert event.kind == "read_same", "the gate opened without the expected inverter"
            assert state.matches == 0 or state.kind == IdentityKind.MISMATCH
    walk(check)


def test_energy_totals_never_decrease_but_by_reset() -> None:
    days = [LocalDay("2026-11-27"), LocalDay("2026-11-28"), LocalDay("2026-11-29")]
    kinds = ("sample_valid",) * 5 + ("sample_none", "sample_implausible", "gap", "reset")

    def check(rng: random.Random) -> None:
        state, t, day = CounterState(CounterKind.EMPTY), 0.0, 0
        for _ in range(STEPS):
            t += rng.choice((0.0, 3.0, 5.0, 20.0, 80.0))
            day = max(0, min(2, day + rng.choice((0, 0, 0, 0, 1, -1))))     # the clock may also jump back
            kind = rng.choice(kinds)
            power = rng.uniform(0, 7000) if kind == "sample_valid" else None
            before = state
            state, _ = energy_step(state, EnergyEvent(kind, instant(t), power), days[day], CTX.max_gap_s, 6000.0)
            if kind == "reset":
                assert (state.total_kwh, state.today_kwh) == (0.0, 0.0)
                continue
            assert state.total_kwh >= before.total_kwh, "the total decreased (INV6)"
            assert state.total_kwh - before.total_kwh <= 6000.0 * CTX.max_gap_s / 3.6e6 + 1e-12, "a step spans a gap"
            assert state.day_key >= before.day_key, "the day moved back"
    walk(check)


def test_link_is_up_after_every_ok() -> None:
    errors = [LinkError.TIMEOUT, LinkError.CONNECTION, LinkError.PORT_MISSING, LinkError.PROTOCOL]

    def check(rng: random.Random) -> None:
        state, t = LinkState(LinkKind.IDLE), 0.0
        for _ in range(STEPS):
            t += rng.choice((5.0, 60.0, 400.0))
            ok = rng.random() < 0.4
            event = LinkEvent("ok") if ok else LinkEvent("fail", rng.choice(errors), rng.random() < 0.5)
            before = state
            state, effects = link_step(state, event, instant(t))
            assert (state.kind == LinkKind.UP) is ok and (state.failures == 0 or not ok)
            assert state.session - before.session == (ok and before.kind in (LinkKind.IDLE, LinkKind.DOWN))
            if RecycleLink() in effects:
                assert before.kind == state.kind == LinkKind.DOWN and event.endpoint_silent
            logs = [e.code for e in effects if isinstance(e, Log)]
            assert logs == (["link_down"] if state.kind == LinkKind.DOWN != before.kind else
                            ["link_restored"] if before.kind == LinkKind.DOWN != state.kind else [])
    walk(check)


# --------------------------------------------------------------------- composition: the real reducers

@dataclass(frozen=True)
class Poll:
    """One poll of a composition walk: the state after it, its results and when it ended."""

    state: DeviceState
    results: tuple[Any, ...]
    at: Instant


def failing(registers: dict[int, int], key: str, error: PortError) -> Device:
    answer = image_device(registers)
    return lambda planned: error if planned.key == key else answer(planned)


def identity_of(profile: Profile, registers: dict[int, int]) -> Identity:
    keys = tuple(b.key for b in profile.identity.blocks)
    replies = {p.key: image_device(registers)(p) for p in MODBUS_BLOCKS.plan(profile, keys)}
    reading = classify(replies, profile, MODBUS_BLOCKS)
    assert reading.identity is not None
    return reading.identity


def polls(profile: Profile, device: Device, hours: float, *, expected: Identity, state: DeviceState | None = None,
          clock: FakeClock | None = None, endpoint: Endpoint | None = None) -> list[Poll]:
    """Poll every 5 s for `hours` with the real reducers."""
    ctx, clock, endpoint = make_ctx(profile), clock or FakeClock(), endpoint or Endpoint()
    state = state or make_state(profile, identity=IdentityState(IdentityKind.UNVERIFIED, expected))
    out: list[Poll] = []
    end = clock.mono + hours * 3600
    while clock.mono < end:
        snapshot, _, results = poll(state, ctx, device, clock, endpoint)
        state = snapshot.state
        out.append(Poll(state, results, clock.now()))
        next_poll(clock, 5)
    return out


def live_keys(profile: Profile, without: str) -> list[str]:
    return [b.key for b in profile.blocks if b.cadence == Cadence.LIVE and b.key != without]


@pytest.mark.parametrize("key", ["live", "pv", "status", "config"])
def test_a_block_that_always_times_out_backs_off_while_link_stays_up(key: str) -> None:
    history = polls(MINI_PROFILE, failing(dict(MINI_REGISTERS), key, PortError(LinkError.TIMEOUT)), 2,
                    expected=MINI_IDENTITY)
    assert all(p.state.link.kind != LinkKind.DOWN for p in history) and history[-1].state.link.kind == LinkKind.UP
    no_reply = [p for p in history if not any(isinstance(r, TxOk) for r in p.results)]
    episodes = sum(1 for a, b in zip(history, history[1:])
                   if a.state.blocks[key].kind != BlockKind.DUE == b.state.blocks[key].kind)
    assert len(no_reply) <= 1 + episodes and len(no_reply) <= 1          # at most one, the first time only
    assert history[-1].state.blocks[key].failures > 3                     # it kept backing off
    for p in history[1:]:
        assert all(block_fresh(p.state, other, p.at, CTX) for other in live_keys(MINI_PROFILE, key))


def test_a_silent_first_live_block_is_planned_after_the_others() -> None:
    history = polls(MINI_PROFILE, failing(dict(MINI_REGISTERS), "live", PortError(LinkError.TIMEOUT)), 0.1,
                    expected=MINI_IDENTITY)
    plans = [[r.key for r in p.results] for p in history]
    assert plans[0] == ["id_serial", "id_info", "live"]                   # the one cycle without a reply
    assert all(keys[-1] == "live" for keys in plans[1:] if "live" in keys)


def test_a_partial_identity_after_a_session_start_gives_suspect_then_identity_every_cycle() -> None:
    clock, endpoint = FakeClock(), Endpoint()
    steady = polls(MINI_PROFILE, image_device(dict(MINI_REGISTERS)), 0.05, expected=MINI_IDENTITY, clock=clock,
                   endpoint=endpoint)[-1].state
    assert steady.identity.kind == IdentityKind.CONFIRMED
    endpoint.epoch += 1                                                   # the link reconnected
    partial = {**MINI_REGISTERS, 10: 0}                                   # the model code reads zero
    history = polls(MINI_PROFILE, image_device(partial), 12 / 3600, expected=MINI_IDENTITY, state=steady, clock=clock,
                    endpoint=endpoint)                            # three polls: two strikes, short of a mismatch
    first, second = history[0].state, history[1].state       # the reconnect's cycle was planned before it
    assert (first.identity.kind, first.values) == (IdentityKind.UNVERIFIED, steady.values)   # discarded
    assert second.identity.kind == IdentityKind.SUSPECT and [r.key for r in history[1].results][:2] == [
        "id_serial", "id_info"]
    assert len(history) == 3 and [r.key for r in history[2].results] == ["id_serial", "id_info"]
    assert history[2].state.identity.strikes == 2
    assert all(p.state.link.kind == LinkKind.UP for p in history)
    back = polls(MINI_PROFILE, image_device(dict(MINI_REGISTERS)), 5 / 3600, expected=MINI_IDENTITY,
                 state=history[-1].state, clock=clock, endpoint=endpoint)
    assert back[0].state.identity.kind == IdentityKind.CONFIRMED          # I8


@pytest.mark.parametrize("key", ["status_grid", "load", "battery_pv", "pv_total", "work_mode"])
def test_a_cvte_live_block_answering_02_leaves_the_other_live_blocks_fresh(key: str) -> None:
    profile, registers = shipped_profile("cvte_3ku_6k5"), fixture_regs("cvte_6k5")
    history = polls(profile, failing(registers, key, PortError(LinkError.REJECTED, 2)), 2,
                    expected=identity_of(profile, registers))
    ctx = make_ctx(profile)
    for p in history[1:]:
        assert all(block_fresh(p.state, other, p.at, ctx) for other in live_keys(profile, key))
        assert (p.state.link.kind, p.state.identity.kind) == (LinkKind.UP, IdentityKind.CONFIRMED)
    assert history[-1].state.blocks[key].kind == BlockKind.BACKOFF


def test_reduce_cycle_never_ingests_outside_confirmed() -> None:
    images = {"same": dict(MINI_REGISTERS), "other": {**MINI_REGISTERS, 0: 0x5A5A}, "zeros": {
        a: v for a, v in MINI_REGISTERS.items() if a >= 100}}

    def check(rng: random.Random) -> None:
        clock, endpoint = FakeClock(), Endpoint()
        state = make_state(MINI_PROFILE, identity=IdentityState(IdentityKind.UNVERIFIED, MINI_IDENTITY))
        for step in range(50):                    # 50 polls per seed: the full reducer is the costly part
            image = {**images[rng.choice(("same", "same", "same", "other", "zeros"))], 101: 2000 + step}
            endpoint.epoch += rng.random() < 0.1

            def device(planned: PlannedRequest, image: dict[int, int] = image) -> Response | PortError:
                return PortError(LinkError.TIMEOUT) if rng.random() < 0.05 else image_device(image)(planned)

            snapshot, _, _ = poll(state, CTX, device, clock, endpoint)
            if snapshot.state.values != state.values:
                assert snapshot.state.identity.kind == IdentityKind.CONFIRMED, "ingested outside confirmed"
            state = snapshot.state
            next_poll(clock, 5)
    walk(check)
