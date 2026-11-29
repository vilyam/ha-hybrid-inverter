"""reduce_cycle (DEVELOPING §6.5), the read actions and reset_energy, on the shipped fixtures and the mini profile."""
from __future__ import annotations

import dataclasses
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.cycle import bit_transitions, plan_action, reduce_action, reduce_cycle
from custom_components.hybrid_inverter.core.effects import (Log, Persist, PlannedRequest, PortError, RecycleLink,
                                                            TxFailed, TxOk, TxResult)
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.core.energy import reset_energy
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_words
from custom_components.hybrid_inverter.core.identity import classify
from custom_components.hybrid_inverter.core.profile import Profile, StatusWord
from custom_components.hybrid_inverter.core.state import (REQUEST_LOG_CAP, BlockKind, BlockState, CounterKind,
                                                          DeviceState, EndpointView, GridPhase, GridState, IdentityKind,
                                                          IdentityState, LinkKind, LinkState)
from custom_components.hybrid_inverter.core.types import (ActionKind, Instant, LinkError, LocalDay,
                                                          Numbering)
from tests.support.builders import START, fixture_regs, make_ctx, make_state
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE, MINI_REGISTERS, MINI_SERIAL
from tests.support.fixtures import shipped_profile
from tests.support.schedule_sim import Endpoint, image_device, poll

DAY = LocalDay("2026-11-27")
CTX = make_ctx(MINI_PROFILE)
UP = LinkState(LinkKind.UP, session=1)
CONFIRMED = IdentityState(IdentityKind.CONFIRMED, MINI_IDENTITY, next_read_mono=START.mono + 3600)


def at(seconds: float) -> Instant:
    return Instant(START.mono + seconds, START.wall + seconds)


def reply(key: str, seconds: float = 0.0, registers: dict[int, int] | None = None,
          profile: Profile = MINI_PROFILE) -> TxOk:
    (planned,) = MODBUS_BLOCKS.plan(profile, (key,))
    return TxOk(key, planned.request, image_device(registers or dict(MINI_REGISTERS))(planned), at(seconds), 0.3)


def fail(key: str, error: LinkError, seconds: float = 0.0, code: int | None = None,
         profile: Profile = MINI_PROFILE) -> TxFailed:
    (planned,) = MODBUS_BLOCKS.plan(profile, (key,))
    return TxFailed(key, planned.request, error, code, at(seconds), 1.5)


def reduce(state: DeviceState, *results: TxResult, seconds: float = 1.0, epoch: int = 0,
           last_reply: float | None = 0.0, ctx: Any = CTX) -> tuple[Any, tuple[Any, ...]]:
    endpoint = EndpointView(epoch, None if last_reply is None else at(last_reply).mono)
    snapshot, effects = reduce_cycle(state, results, at(seconds), DAY, ctx, endpoint)
    assert sum(isinstance(e, Persist) for e in effects) <= 1
    return snapshot, effects


def confirmed(**over: Any) -> DeviceState:
    return make_state(MINI_PROFILE, **{"link": UP, "identity": CONFIRMED, **over})


# --------------------------------------------------------------------- temperatures as shown (step 4)

def _shown_temperatures(readings: list[tuple[float, int]]) -> list[Any]:
    """The inverter temperature its entity shows after each (seconds, °C) reading of the live block."""
    state, shown = confirmed(), []
    for seconds, celsius in readings:
        snapshot, _ = reduce(state, reply("live", seconds, {**MINI_REGISTERS, 110: celsius}), seconds=seconds)
        state = snapshot.state
        shown.append(state.held["inverter_temperature"].shown)
    return shown


def test_a_temperature_toggling_between_two_degrees_shows_the_first() -> None:
    assert _shown_temperatures([(5 * i, 19 + i % 2) for i in range(30)]) == [19] * 30


def test_a_new_temperature_shows_once_it_held_a_minute() -> None:
    readings = [(0, 19), *((5 * i, 20) for i in range(1, 15))]          # 20 °C from 5 s on
    assert _shown_temperatures(readings) == [19] * 13 + [20, 20]        # shown at 65 s


def test_a_temperature_two_degrees_away_shows_at_once() -> None:
    assert _shown_temperatures([(0, 19), (5, 21), (10, 20)]) == [19, 21, 21]


def test_a_new_session_shows_its_first_temperature_at_once() -> None:
    snapshot, _ = reduce(confirmed(), reply("live", 0, {**MINI_REGISTERS, 110: 19}), seconds=0)
    assert snapshot.state.held["inverter_temperature"].shown == 19
    snapshot, _ = reduce(snapshot.state, reply("live", 5), seconds=5, epoch=1)
    assert dict(snapshot.state.held) == {}
    snapshot, _ = reduce(snapshot.state, reply("id_serial"), reply("id_info"),
                         reply("live", 10, {**MINI_REGISTERS, 110: 20}), seconds=10, epoch=1)
    assert snapshot.state.held["inverter_temperature"].shown == 20


# --------------------------------------------------------------------- one cycle on the shipped fixtures

@pytest.mark.parametrize("profile_id, fixture", [("anl_4200t_24l_w", "smg_m1"), ("cvte_3ku_6k5", "cvte_6k5")])
def test_a_first_cycle_on_a_fixture(profile_id: str, fixture: str) -> None:
    profile, registers = shipped_profile(profile_id), fixture_regs(fixture)
    ctx = make_ctx(profile)
    keys = tuple(b.key for b in profile.identity.blocks)
    replies = {p.key: image_device(registers)(p) for p in MODBUS_BLOCKS.plan(profile, keys)}
    identity = classify(replies, profile, MODBUS_BLOCKS).identity
    assert identity is not None
    state = make_state(profile, identity=IdentityState(IdentityKind.UNVERIFIED, identity))
    clock, endpoint = FakeClock(), Endpoint()
    snapshot, effects, results = poll(state, ctx, image_device(registers), clock, endpoint)
    after = snapshot.state
    assert all(isinstance(r, TxOk) for r in results) and [r.key for r in results][:len(keys)] == list(keys)
    assert (after.link.kind, after.identity.kind, after.grid.kind) == (LinkKind.UP, IdentityKind.CONFIRMED,
                                                                       GridPhase.PRESENT)
    assert effects == (Persist(),) and snapshot.events == () and after.status_baseline
    read = {r.key for r in results} - set(keys)
    decoded = MODBUS_BLOCKS.decode(profile, {r.key: r.response for r in results if r.key in read})
    assert dict(after.values) == dict(decoded.values) and dict(after.settings) == dict(decoded.settings)
    assert {k for k, b in after.blocks.items() if b.kind == BlockKind.WAITING} == read
    assert all(after.energy[c.key].kind == CounterKind.PRIMED for c in profile.energy.counters)
    assert (after.seq, len(after.requests), after.epoch_seen, after.saved_mono) == (1, len(results), 1, clock.mono)
    assert after.identity_values == identity.flat()


# --------------------------------------------------------------------- the identity gate

def test_a_mismatch_discards_the_cycles_data() -> None:
    state = dataclasses.replace(confirmed(), identity=dataclasses.replace(CONFIRMED, kind=IdentityKind.MISMATCH,
                                                                          strikes=3))
    state = dataclasses.replace(state, energy=MappingProxyType({**state.energy, "output_energy": dataclasses.replace(
        state.energy["output_energy"], kind=CounterKind.PRIMED, last_mono=at(-5).mono, last_power_w=100.0)}))
    other = {**MINI_REGISTERS, 0: 0x4F54}                                    # another serial
    snapshot, _ = reduce(state, reply("id_serial", registers=other), reply("id_info"), reply("live"))
    after = snapshot.state
    assert after.identity.kind == IdentityKind.MISMATCH and dict(after.values) == {}
    assert after.grid == state.grid and after.energy["output_energy"].kind == CounterKind.EMPTY     # gap
    assert after.blocks["live"].kind == BlockKind.WAITING                    # BLOCK still saw the reply


def test_an_epoch_change_starts_a_session_and_discards_that_cycle() -> None:
    state = dataclasses.replace(confirmed(), epoch_seen=1)
    snapshot, _ = reduce(state, reply("live"), epoch=2)
    assert (snapshot.state.identity.kind, snapshot.state.epoch_seen) == (IdentityKind.UNVERIFIED, 2)
    assert dict(snapshot.state.values) == {}
    snapshot, _ = reduce(snapshot.state, reply("id_serial"), reply("id_info"), reply("live"), seconds=7.0, epoch=2)
    assert snapshot.state.identity.kind == IdentityKind.CONFIRMED and snapshot.state.values["grid_voltage"] == 230.1


def test_a_session_start_ends_the_grid_debounce_as_a_gap_does() -> None:
    """INV8: a `losing` begun on the old session never completes on the new one; the next outage starts afresh."""
    losing = GridState(GridPhase.LOSING, misses=1, first_miss=at(-5), last_sample_mono=at(-5).mono)
    state = dataclasses.replace(confirmed(), grid=losing, epoch_seen=1)
    snapshot, _ = reduce(state, reply("live", registers={**MINI_REGISTERS, 101: 0}), epoch=2)
    grid = snapshot.state.grid
    assert (grid.kind, grid.misses, grid.after_gap, snapshot.events) == (GridPhase.PRESENT, 0, True, ())   # G11
    returning = GridState(GridPhase.RETURNING, stable_since=at(-20), lost_at=at(-60), last_sample_mono=at(-5).mono)
    snapshot, _ = reduce(dataclasses.replace(state, grid=returning), reply("live"), epoch=2)
    assert (snapshot.state.grid.kind, snapshot.state.grid.gap_during_outage) == (GridPhase.ABSENT, True)  # G18


def test_a_link_session_start_sends_session_started() -> None:
    state = dataclasses.replace(confirmed(), link=LinkState(LinkKind.DOWN, failures=4))
    snapshot, effects = reduce(state, reply("live"))
    assert snapshot.state.link.kind == LinkKind.UP and snapshot.state.identity.kind == IdentityKind.UNVERIFIED
    assert [e.code for e in effects if isinstance(e, Log)] == ["link_restored"]


def test_a_read_identity_is_compared_and_a_glitch_keeps_the_gate_open() -> None:
    snapshot, _ = reduce(confirmed(), reply("id_serial", registers={}), reply("id_info", registers={}), reply("live"))
    assert snapshot.state.identity.kind == IdentityKind.CONFIRMED and snapshot.state.values["mode"] == "line"
    snapshot, _ = reduce(confirmed(), fail("id_serial", LinkError.REJECTED, code=2), reply("id_info"), reply("live"))
    assert snapshot.state.identity.kind == IdentityKind.CONFIRMED                # read_failed: ignored


# --------------------------------------------------------------------- LINK and BLOCK from the results

def test_implausible_counts_as_link_ok_and_block_backoff() -> None:
    snapshot, _ = reduce(confirmed(), fail("live", LinkError.IMPLAUSIBLE))
    assert snapshot.state.link.kind == LinkKind.UP
    assert (snapshot.state.blocks["live"].kind, snapshot.state.blocks["live"].failures) == (BlockKind.BACKOFF, 1)


def test_a_slow_block_timing_out_after_a_good_live_read_gives_link_ok_and_b4() -> None:
    snapshot, _ = reduce(confirmed(), reply("live"), reply("pv"), fail("status", LinkError.TIMEOUT))
    assert snapshot.state.link.kind == LinkKind.UP
    status = snapshot.state.blocks["status"]
    assert (status.kind, status.failures, status.next_due_mono) == (BlockKind.BACKOFF, 1, at(0).mono + 30.0)


def test_a_cycle_without_a_reply_fails_link_with_its_first_link_error() -> None:
    snapshot, _ = reduce(confirmed(), fail("live", LinkError.PORT_MISSING))
    link = snapshot.state.link
    assert (link.kind, link.last_error, link.failures) == (LinkKind.DEGRADED, LinkError.PORT_MISSING, 1)
    assert snapshot.state.blocks["live"] == BlockState(BlockKind.DUE, failures=1, last_error=LinkError.PORT_MISSING)


@pytest.mark.parametrize("last_reply, recycled", [(None, True), (-300.0, True), (-299.0, False)])
def test_the_endpoint_last_reply_decides_the_recycle(last_reply: float | None, recycled: bool) -> None:
    state = confirmed(link=LinkState(LinkKind.DOWN, failures=6, timeouts=3, session=1))
    _, effects = reduce(state, fail("live", LinkError.TIMEOUT), seconds=0.0, last_reply=last_reply)
    assert (RecycleLink() in effects) is recycled


def test_only_executed_requests_reach_block_and_ticks_make_blocks_due() -> None:
    blocks = {"live": BlockState(BlockKind.WAITING, next_due_mono=at(0).mono, ok_mono=at(-5).mono),
              "pv": BlockState(BlockKind.UNSUPPORTED),
              "status": BlockState(BlockKind.WAITING, next_due_mono=at(9).mono),
              "config": BlockState(BlockKind.BACKOFF, next_due_mono=at(0.5).mono, failures=2)}
    snapshot, _ = reduce(confirmed(blocks=blocks), reply("live"), seconds=1.0)
    after = snapshot.state.blocks
    assert after["live"] == BlockState(BlockKind.WAITING, next_due_mono=at(0).mono, ok_mono=at(0).mono)
    assert (after["pv"].kind, after["status"].kind, after["config"].kind) == (
        BlockKind.UNSUPPORTED, BlockKind.WAITING, BlockKind.DUE)


# --------------------------------------------------------------------- GRID, ENERGY and Persist

def test_no_grid_sample_is_counted_twice() -> None:
    state = confirmed(grid=GridState(GridPhase.LOSING, misses=1, first_miss=at(-5), last_sample_mono=at(-5).mono))
    snapshot, effects = reduce(state, reply("status"))
    assert snapshot.state.grid == state.grid and snapshot.events == () and effects == ()


def test_a_grid_change_and_due_energy_save_once() -> None:
    state = confirmed(grid=GridState(GridPhase.LOSING, misses=1, first_miss=at(-5), last_sample_mono=at(-5).mono),
                      saved_mono=at(-100).mono)
    absent = {**MINI_REGISTERS, 101: 0}
    snapshot, effects = reduce(state, reply("live", registers=absent))
    assert effects == (Persist(),) and snapshot.state.grid.kind == GridPhase.ABSENT
    assert [e.event_type for e in snapshot.events] == ["lost"] and snapshot.state.saved_mono == at(1).mono


# --------------------------------------------------------------------- status words

WORD = MINI_PROFILE.status[0]           # warning: u32 [131 high, 130 low], zero-based: 4 overload, 9, 17 (no PV: muted)


def status_reply(bits: int, seconds: float = 0.0) -> TxOk:
    return reply("status", seconds, {130: bits & 0xFFFF, 131: bits >> 16})


def test_the_first_status_read_fires_nothing_and_later_changes_fire_once() -> None:
    ctx = make_ctx(MINI_PROFILE, ignored_warnings={"pv_low_voltage"})
    snapshot, _ = reduce(confirmed(), status_reply(1 << 4), ctx=ctx)
    assert snapshot.events == () and snapshot.state.status_baseline
    snapshot, _ = reduce(snapshot.state, status_reply(1 << 4), ctx=ctx)
    assert snapshot.events == ()
    snapshot, _ = reduce(snapshot.state, status_reply(1 << 9 | 1 << 17 | 1 << 2), ctx=ctx)
    assert [(e.entity_key, e.event_type, dict(e.attributes)) for e in snapshot.events] == [
        ("warning_event", "cleared", {"code": "overload", "bit": 4, "muted": False}),
        ("warning_event", "raised", {"code": "battery_low_voltage", "bit": 9, "muted": False}),
        ("warning_event", "raised", {"code": "pv_low_voltage", "bit": 17, "muted": True}),
        ("warning_event", "raised", {"code": "other", "bit": 2, "muted": False})]
    snapshot, _ = reduce(snapshot.state, status_reply(1 << 9 | 1 << 17 | 1 << 2), ctx=ctx)
    assert snapshot.events == ()


def test_bit_transitions() -> None:
    assert bit_transitions(0, 0, WORD) == ()
    assert bit_transitions(0, 1 << 17 | 1 << 4, WORD) == (("overload", "raised"), ("pv_low_voltage", "raised"))
    assert bit_transitions(1 << 9 | 1 << 30, 1 << 1, WORD) == (("battery_low_voltage", "cleared"), ("other", "raised"),
                                                               ("other", "cleared"))
    one_based = StatusWord("fault", WORD.at, "status", Numbering.ONE_BASED, ((1, "first"), (5, "fifth")))
    assert bit_transitions(0, 0b10001, one_based) == (("first", "raised"), ("fifth", "raised"))
    assert bit_transitions(0, 0b10, one_based) == (("other", "raised"),)


def test_a_fault_word_fires_fault_events() -> None:
    fault = StatusWord("fault", WORD.at, "status", Numbering.ONE_BASED, ((5, "output_short_circuit"),))
    profile = dataclasses.replace(MINI_PROFILE, status=(fault,))
    ctx = make_ctx(profile)
    state = make_state(profile, link=UP, identity=CONFIRMED)
    snapshot, _ = reduce(state, status_reply(0), ctx=ctx)
    snapshot, _ = reduce(snapshot.state, status_reply(1 << 4), ctx=ctx)
    assert [(e.entity_key, e.event_type, dict(e.attributes)) for e in snapshot.events] == [
        ("fault_event", "raised", {"code": "output_short_circuit", "bit": 5})]


# --------------------------------------------------------------------- the diagnostics ring

def test_every_request_is_recorded_and_the_ring_is_capped() -> None:
    snapshot, _ = reduce(confirmed(), reply("live"), fail("pv", LinkError.REJECTED, code=2))
    first, second = snapshot.state.requests
    assert (dict(first.request), first.result, first.code, first.latency_ms) == (
        {"fc": 3, "address": 100, "count": 11}, "ok", None, 300)
    assert (second.result, second.code, second.latency_ms) == ("rejected", 2, 1500)
    state = snapshot.state
    for i in range(60):
        state = reduce(state, reply("live", i), reply("pv", i), seconds=float(i))[0].state
    assert len(state.requests) == REQUEST_LOG_CAP and state.requests[-1].at_mono == at(59).mono
    assert state.seq == 61


# --------------------------------------------------------------------- read actions

def test_plan_action() -> None:
    assert [p.key for p in plan_action(confirmed(), ActionKind.REFRESH_SETTINGS, CTX)] == ["config"]
    assert [p.key for p in plan_action(confirmed(), ActionKind.REPROBE_IDENTITY, CTX)] == ["id_serial", "id_info"]
    for action in (ActionKind.EXPORT_SETTINGS, ActionKind.UNLOCK_SETTING, ActionKind.RESET_ENERGY):
        with pytest.raises(ValueError):
            plan_action(confirmed(), action, CTX)


def act(state: DeviceState, action: ActionKind, *results: TxResult, epoch: int | None = None) -> tuple[Any, ...]:
    """Reduce a read action; the endpoint is in the state's link session unless `epoch` says otherwise."""
    endpoint = EndpointView(state.epoch_seen if epoch is None else epoch, None)
    return reduce_action(state, action, results, at(1), DAY, CTX, endpoint)


def test_refresh_settings_reads_and_ingests_every_settings_block() -> None:
    state = confirmed(blocks={**confirmed().blocks, "config": BlockState(BlockKind.WAITING,
                                                                         next_due_mono=at(50).mono)})
    snapshot, effects, result = act(state, ActionKind.REFRESH_SETTINGS, reply("config"))
    assert (result.outcome, dict(result.placeholders)) == ("ok", {"blocks": "1"})
    assert snapshot.state.settings["bulk_charge_voltage"] == 284 and effects == ()
    assert snapshot.state.blocks["config"].ok_mono == at(0).mono
    _, _, result = act(state, ActionKind.REFRESH_SETTINGS, fail("config", LinkError.TIMEOUT))
    assert (result.outcome, dict(result.placeholders)) == ("failed", {"error": "timeout"})
    snapshot, _, result = act(state, ActionKind.REFRESH_SETTINGS, fail("config", LinkError.REJECTED, code=2))
    assert result.outcome == "ok" and snapshot.state.blocks["config"].kind == BlockKind.BACKOFF  # forced, then B3


@pytest.mark.parametrize("serial, outcome, kind", [
    (MINI_SERIAL, "same", IdentityKind.CONFIRMED), ("MINI000002", "suspect", IdentityKind.SUSPECT),
    ("", "failed", IdentityKind.CONFIRMED)])
def test_reprobe_identity(serial: str, outcome: str, kind: IdentityKind) -> None:
    registers = {**MINI_REGISTERS, **dict(enumerate(ascii_words(serial, 5), 0))}
    if not serial:
        registers[10] = 0                                                       # zeros: an empty reading
    state = confirmed(blocks={**confirmed().blocks, "pv": BlockState(BlockKind.UNSUPPORTED)})
    snapshot, effects, result = act(state, ActionKind.REPROBE_IDENTITY, reply("id_serial", registers=registers),
                                    reply("id_info", registers=registers))
    assert (result.action, result.outcome, dict(result.placeholders)) == ("reprobe_identity", outcome, {})
    assert snapshot.state.identity.kind == kind
    assert snapshot.state.blocks["pv"].kind == BlockKind.DUE                     # every optional block is forced


def test_an_action_on_a_new_link_session_ingests_nothing_until_the_identity_reads_again() -> None:
    """The session rule of a poll: a refresh that reconnected changes no setting; a reprobe re-verifies first."""
    state = dataclasses.replace(confirmed(), epoch_seen=1)
    changed = {**MINI_REGISTERS, 204: 290}
    snapshot, _, result = act(state, ActionKind.REFRESH_SETTINGS, reply("config", registers=changed), epoch=2)
    assert (result.outcome, dict(result.placeholders)) == ("ok", {"blocks": "0"})
    assert snapshot.state.identity.kind == IdentityKind.UNVERIFIED and snapshot.state.epoch_seen == 2
    assert snapshot.state.settings == state.settings
    snapshot, _, result = act(state, ActionKind.REPROBE_IDENTITY, reply("id_serial"), reply("id_info"), epoch=2)
    assert (result.outcome, snapshot.state.identity.kind) == ("same", IdentityKind.CONFIRMED)


def test_reprobe_identity_fails_on_a_failed_read() -> None:
    _, _, result = act(confirmed(), ActionKind.REPROBE_IDENTITY, fail("id_serial", LinkError.TIMEOUT))
    assert result.outcome == "failed"


def test_reset_energy_resets_only_the_chosen_counters() -> None:
    state = confirmed()
    energy = {key: dataclasses.replace(c, total_kwh=5.0, today_kwh=1.0, day_key=DAY.key)
              for key, c in state.energy.items()}
    state = dataclasses.replace(state, energy=MappingProxyType(energy))
    snapshot, effects, result = reset_energy(state, frozenset({"pv_energy"}), at(1), DAY)
    assert effects == (Persist(),) and result.outcome == "ok"
    assert (snapshot.state.energy["pv_energy"].total_kwh, snapshot.state.energy["output_energy"].total_kwh) == (
        0.0, 5.0)


def test_a_live_block_answering_02_does_not_stop_the_cycle() -> None:
    clock, endpoint = FakeClock(), Endpoint()
    registers = dict(MINI_REGISTERS)

    def device(planned: PlannedRequest) -> Any:
        return PortError(LinkError.REJECTED, 2) if planned.key == "pv" else image_device(registers)(planned)

    state = make_state(MINI_PROFILE, identity=IdentityState(IdentityKind.UNVERIFIED, MINI_IDENTITY))
    snapshot, _, results = poll(state, CTX, device, clock, endpoint)
    assert [r.key for r in results] == ["id_serial", "id_info", "live", "pv", "status", "config"]
    assert snapshot.state.blocks["pv"].kind == BlockKind.UNSUPPORTED and snapshot.state.blocks["status"].ok_mono
    assert isinstance(results[3].request, ReadRegisters) and results[3].code == 2
    assert snapshot.state.blocks["live"].kind == BlockKind.WAITING
