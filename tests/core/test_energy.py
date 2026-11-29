"""ENERGY and its sources: the gap rule, the day pre-step, the spike guard, resets and the battery formulas."""
from __future__ import annotations

import dataclasses
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.cycle import reduce_cycle
from custom_components.hybrid_inverter.core.effects import Persist, TxFailed, TxOk
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.core.entities import build_specs, value
from custom_components.hybrid_inverter.core.energy import (ENERGY_EXEC, battery_power_w, energy_step, reset_energy,
                                                           source_power)
from custom_components.hybrid_inverter.core.profile import BatterySourceSpec, Counter, Profile
from custom_components.hybrid_inverter.core.state import (CounterKind, CounterState, EndpointView, EnergyEvent,
                                                          IdentityKind, IdentityState, InstallFacts, LinkKind,
                                                          LinkState, Snapshot)
from custom_components.hybrid_inverter.core.types import BatterySource, ControlLevel, Instant, LinkError, LocalDay
from tests.support.builders import START, make_ctx, make_state
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE, MINI_REGISTERS

DAY = LocalDay("2026-11-27")
NEXT_DAY = LocalDay("2026-11-28")
POLICY = MINI_PROFILE.energy


def at(seconds: float) -> Instant:
    return Instant(START.mono + seconds, START.wall + seconds)


def valid(seconds: float, power: float) -> EnergyEvent:
    return EnergyEvent("sample_valid", at(seconds), power)


def feed(events: list[EnergyEvent], *, gap: float = 18.5, limit: float = 1e9, day: LocalDay = DAY,
         state: CounterState = CounterState(CounterKind.EMPTY)) -> CounterState:
    for event in events:
        state, _ = energy_step(state, event, day, gap, limit)
    return state


# --------------------------------------------------------------------- ENERGY rows and the integration

def test_constant_power_integrates_exactly() -> None:
    state = feed([valid(5 * i, 1200.0) for i in range(13)])            # one minute at 1.2 kW
    assert state.total_kwh == pytest.approx(0.02, rel=1e-12) and state.today_kwh == state.total_kwh
    assert (state.kind, state.last_mono, state.last_power_w) == (CounterKind.PRIMED, at(60).mono, 1200.0)


def test_a_left_riemann_sum_on_the_real_stamps() -> None:
    state = feed([valid(0, 1000.0), valid(3.6, 0.0), valid(10, 500.0)])
    assert state.total_kwh == pytest.approx(1000 * 3.6 / 3.6e6)


@pytest.mark.parametrize("live_s, integrated", [(3, True), (5, True), (30, False), (60, False)])
def test_one_failed_cycle_between_two_good_ones_fits_the_gap_only_at_short_intervals(live_s: int,
                                                                                    integrated: bool) -> None:
    ctx = make_ctx(MINI_PROFILE, live_interval_s=live_s)
    healthy = ctx.profile.timing.healthy_cycle_s
    # good sample, the rest of its cycle, the interval, a cycle that times out, the interval, the next sample
    span = healthy + live_s + ctx.link_timeout_s + live_s + 0.3
    state = feed([valid(0, 1000.0), valid(span, 1000.0)], gap=ctx.max_gap_s)
    assert (state.skipped_gaps == 0) is integrated
    assert state.total_kwh == (pytest.approx(1000 * span / 3.6e6) if integrated else 0.0)


@pytest.mark.parametrize("live_s", [3, 5, 30, 60])
def test_a_poll_behind_a_write_that_holds_the_lock_is_still_integrated(live_s: int) -> None:
    ctx = make_ctx(MINI_PROFILE, live_interval_s=live_s)
    span = ctx.profile.timing.healthy_cycle_s + live_s + ctx.write_budget_s + 0.3
    state = feed([valid(0, 800.0), valid(span, 800.0)], gap=ctx.max_gap_s)
    assert state.skipped_gaps == 0 and state.total_kwh == pytest.approx(800 * span / 3.6e6)


def test_no_integration_across_a_gap() -> None:
    state = feed([valid(0, 1000.0), valid(18.6, 1000.0), valid(23.6, 1000.0)])
    assert state.skipped_gaps == 1 and state.total_kwh == pytest.approx(1000 * 5 / 3.6e6)


def test_a_sample_at_the_same_time_integrates_nothing() -> None:
    state = feed([valid(0, 1000.0), valid(0, 1000.0)])
    assert (state.total_kwh, state.skipped_gaps) == (0.0, 1)                  # dt = 0 is outside (0, gap]


@pytest.mark.parametrize("kind", ["sample_none", "gap"])
def test_none_and_gap_empty_the_counter_and_keep_the_totals(kind: str) -> None:
    primed = feed([valid(0, 1000.0), valid(5, 1000.0)])
    state = feed([EnergyEvent(kind, at(6))], state=primed)
    assert state.kind == CounterKind.EMPTY and state.total_kwh == primed.total_kwh
    state = feed([valid(10, 1000.0), valid(15, 1000.0)], state=state)          # starts again: 6..10 not integrated
    assert state.total_kwh == pytest.approx(primed.total_kwh + 1000 * 5 / 3.6e6)


def test_the_spike_guard_rejects_and_never_clamps() -> None:
    state = feed([valid(0, 1000.0), valid(5, 6001.0), valid(10, 1000.0), valid(15, 1000.0)], limit=6000.0)
    assert state.rejected_samples == 1 and state.total_kwh == pytest.approx(1000 * 5 / 3.6e6)
    assert feed([valid(0, 6001.0)], limit=6000.0).kind == CounterKind.EMPTY       # E3
    assert feed([valid(0, -6001.0)], limit=6000.0).rejected_samples == 1
    assert feed([EnergyEvent("sample_implausible", at(0), 1.0)]).rejected_samples == 1


def test_totals_never_decrease_but_by_reset() -> None:
    state = feed([valid(5 * i, 300.0 * (i % 4)) for i in range(40)])
    assert state.total_kwh > 0
    for kind in (CounterKind.EMPTY, CounterKind.PRIMED):
        new, effects = energy_step(dataclasses.replace(state, kind=kind), EnergyEvent("reset", at(500)), DAY, 18.5,
                                   1e9)
        assert (new.kind, new.total_kwh, new.today_kwh, effects) == (CounterKind.EMPTY, 0.0, 0.0, (Persist(),))


# --------------------------------------------------------------------- the day

def test_the_daily_value_drops_at_midnight() -> None:
    state = feed([valid(0, 1000.0), valid(5, 1000.0)])
    assert state.day_key == DAY.key and state.today_kwh > 0
    state = feed([valid(10, 1000.0)], day=NEXT_DAY, state=state)
    assert state.day_key == NEXT_DAY.key and state.today_kwh == pytest.approx(1000 * 5 / 3.6e6)
    assert state.total_kwh == pytest.approx(1000 * 10 / 3.6e6)


def test_the_day_pre_step_runs_on_every_event() -> None:
    state = feed([valid(0, 1000.0), valid(5, 1000.0)])
    for kind in ("gap", "sample_none", "reset", "sample_implausible"):
        assert feed([EnergyEvent(kind, at(6), 1e12)], day=NEXT_DAY, state=state).day_key == NEXT_DAY.key


def test_a_backward_clock_jump_across_midnight_resets_today_once_at_most() -> None:
    state = feed([valid(0, 1000.0), valid(5, 1000.0)], day=NEXT_DAY)
    today = state.today_kwh
    state = feed([valid(10, 1000.0)], day=DAY, state=state)                  # the clock went back a day
    assert state.day_key == NEXT_DAY.key and state.today_kwh == pytest.approx(today + 1000 * 5 / 3.6e6)
    state = feed([valid(15, 1000.0)], day=NEXT_DAY, state=state)             # forward again: no second reset
    assert state.today_kwh == pytest.approx(today + 1000 * 10 / 3.6e6)


def test_every_row_keeps_its_counters() -> None:
    edges = {e.id: e for e in ENERGY_EXEC.machine.edges}
    assert set(edges) == {"E1", "E2.sample_none", "E2.gap", "E3", "E4", "E5", "E6", "E7.sample_none", "E7.gap", "E8",
                          "E9"}


# --------------------------------------------------------------------- sources

OPTIONS = make_ctx(MINI_PROFILE).options                 # battery_power, deadband 20 W, not inverted


def options(**over: Any) -> Any:
    return dataclasses.replace(OPTIONS, **over)


def counter(source: str) -> Counter:
    return Counter("x", source)


@pytest.mark.parametrize("source, value, expected", [
    ("positive:grid_power", 300.0, 300.0), ("positive:grid_power", -300.0, 0.0),
    ("negative:grid_power", -300.0, 300.0), ("negative:grid_power", 300.0, 0.0),
    ("positive:grid_power", None, None), ("positive:missing", 1.0, None),
])
def test_channel_sources_are_one_sided(source: str, value: float | None, expected: float | None) -> None:
    assert source_power(counter(source), {"grid_power": value}, POLICY, OPTIONS) == expected


def test_battery_power_with_its_sign_inversion_and_deadband() -> None:
    values = {"battery_power": 100, "battery_voltage": 26.5, "battery_current": -3.8}
    assert battery_power_w(values, POLICY, OPTIONS) == 100
    assert battery_power_w(values, POLICY, options(battery_inverted=True)) == -100
    assert battery_power_w({"battery_power": 19}, POLICY, OPTIONS) == 0.0            # inside the 20 W deadband
    assert battery_power_w({"battery_power": 20}, POLICY, OPTIONS) == 20
    assert battery_power_w({}, POLICY, OPTIONS) is None
    vxi = options(battery_source=BatterySource.VOLTAGE_X_CURRENT, deadband_w=0.0)
    assert battery_power_w(values, POLICY, vxi) == pytest.approx(-100.7)
    assert battery_power_w({"battery_voltage": 26.5}, POLICY, vxi) is None


def test_positive_is_charge_false_flips_the_sign() -> None:
    policy = dataclasses.replace(POLICY, battery=(BatterySourceSpec(BatterySource.BATTERY_POWER, "battery_power", None,
                                                                    None, False, 0.0),))
    assert battery_power_w({"battery_power": 117}, policy, options(deadband_w=0.0)) == -117
    assert battery_power_w({"battery_power": 117}, policy, options(deadband_w=0.0, battery_inverted=True)) == 117
    assert battery_power_w({"battery_power": 117}, policy, options(battery_source=BatterySource.VOLTAGE_X_CURRENT)) \
        is None                                                                      # no such source in the policy


def test_charge_and_discharge_split_the_battery_power() -> None:
    charge, discharge = counter("battery_charge"), counter("battery_discharge")
    assert (source_power(charge, {"battery_power": 250}, POLICY, OPTIONS),
            source_power(discharge, {"battery_power": 250}, POLICY, OPTIONS)) == (250, 0.0)
    assert (source_power(charge, {"battery_power": -250}, POLICY, OPTIONS),
            source_power(discharge, {"battery_power": -250}, POLICY, OPTIONS)) == (0.0, 250)
    assert source_power(charge, {}, POLICY, OPTIONS) is None


# --------------------------------------------------------------------- in the cycle

CONFIRMED = IdentityState(IdentityKind.CONFIRMED, MINI_IDENTITY, next_read_mono=START.mono + 3600)


def live_reply(seconds: float, **registers: int) -> TxOk:
    image = {**MINI_REGISTERS, **{int(k[1:]): v for k, v in registers.items()}}
    return TxOk("live", ReadRegisters(100, 11), tuple(image.get(100 + i, 0) for i in range(11)), at(seconds), 0.3)


def cycle(state: Any, results: tuple[Any, ...], seconds: float, profile: Profile = MINI_PROFILE) -> Any:
    endpoint = EndpointView(0, at(seconds).mono)
    snapshot, effects = reduce_cycle(state, results, at(seconds), DAY, make_ctx(profile), endpoint)
    return snapshot.state, effects


def primed_state(profile: Profile = MINI_PROFILE, **over: Any) -> Any:
    state = make_state(profile, link=LinkState(LinkKind.UP, session=1), identity=CONFIRMED, **over)
    return cycle(state, (live_reply(0),), 0, profile)[0]


def test_a_failed_cycle_sends_no_event_and_the_next_good_one_integrates() -> None:
    state = primed_state()
    assert state.energy["output_energy"].kind == CounterKind.PRIMED
    failed = TxFailed("live", ReadRegisters(100, 11), LinkError.TIMEOUT, None, at(6.5), 1.5)
    after, _ = cycle(state, (failed,), 6.5)
    assert after.energy == state.energy
    after, _ = cycle(after, (live_reply(13),), 13)
    assert after.energy["output_energy"].total_kwh == pytest.approx(380 * 13 / 3.6e6)


def test_sample_none_only_after_a_successful_read() -> None:
    channels = dict(MINI_PROFILE.channels)
    channels["output_power"] = dataclasses.replace(channels["output_power"], enum="mode")   # decodes to None
    profile = dataclasses.replace(MINI_PROFILE, channels=MappingProxyType(channels))
    state = primed_state()
    state = dataclasses.replace(state, energy=MappingProxyType({**state.energy}))
    after, _ = cycle(state, (TxFailed("live", ReadRegisters(100, 11), LinkError.TIMEOUT, None, at(5), 1.5),), 5,
                     profile)
    assert after.energy["output_energy"].kind == CounterKind.PRIMED              # no read, no event
    after, _ = cycle(after, (live_reply(10),), 10, profile)
    assert after.energy["output_energy"].kind == CounterKind.EMPTY              # read, but no value: sample_none
    assert after.energy["grid_import_energy"].kind == CounterKind.PRIMED


@pytest.mark.parametrize("expected_fields, hardware, limit", [
    ({"model_code": 42, "rated_power_w": 1000}, True, 2000.0),                # the identity's rated power
    ({"model_code": 42}, True, 6000.0),                                        # else the model's hardware (3000 W)
    ({"model_code": 42}, False, 12000.0),                                      # else the family maximum (6000 W)
])
def test_the_spike_guard_uses_each_rated_power_source(expected_fields: dict[str, int], hardware: bool,
                                                     limit: float) -> None:
    profile = MINI_PROFILE if hardware else dataclasses.replace(MINI_PROFILE, hardware=None)
    identity = dataclasses.replace(CONFIRMED, expected=dataclasses.replace(MINI_IDENTITY,
                                                                           fields=MappingProxyType(expected_fields)))
    state = make_state(profile, link=LinkState(LinkKind.UP, session=1), identity=identity)
    for power, rejected in ((int(limit), 0), (int(limit) + 1, 1)):
        after, _ = cycle(state, (live_reply(0, r105=power),), 0, profile)
        assert after.energy["output_energy"].rejected_samples == rejected, power


def test_energy_alone_saves_once_a_minute() -> None:
    state = dataclasses.replace(primed_state(), saved_mono=at(0).mono)
    saves = []
    for i in range(1, 30):
        state, effects = cycle(state, (live_reply(5 * i),), 5 * i)
        saves.append(Persist() in effects)
    assert [5 * (i + 1) for i, saved in enumerate(saves) if saved] == [60, 120]


def test_the_entities_show_the_counters_of_the_last_save() -> None:
    """Between two saves the shown counters stay; a save shows the live ones, so a restart restores what was shown."""
    state = dataclasses.replace(primed_state(), saved_mono=at(0).mono)
    shown = state.shown_energy
    for i in range(1, 12):                                    # up to 55 s: no save, nothing new shown
        state, effects = cycle(state, (live_reply(5 * i),), 5 * i)
        assert Persist() not in effects and state.shown_energy == shown
    state, effects = cycle(state, (live_reply(60),), 60)
    assert Persist() in effects and state.shown_energy == state.energy != shown


def test_an_energy_entity_shows_the_saved_total_at_its_precision() -> None:
    ctx = make_ctx(MINI_PROFILE)
    (spec,) = (s for s in build_specs(MINI_PROFILE, ctx.support, ControlLevel.MONITOR, InstallFacts(has_pv=False))
               if s.key == "output_energy")
    saved = CounterState(CounterKind.PRIMED, total_kwh=0.681133652609053, day_key=DAY.key)
    state = make_state(MINI_PROFILE, shown_energy=MappingProxyType({"output_energy": saved}))
    assert value(spec, Snapshot(state, (), at(0), DAY), ctx) == 0.681


def test_reset_energy_collects_one_persist_and_counts() -> None:
    state = primed_state()
    snapshot, effects, result = reset_energy(state, frozenset({"output_energy", "pv_energy", "unknown"}), at(30), DAY)
    assert effects == (Persist(),) and (result.action, result.outcome, dict(result.placeholders)) == (
        "reset_energy", "ok", {"count": "2"})
    energy = snapshot.state.energy
    assert (energy["output_energy"].total_kwh, energy["pv_energy"].total_kwh) == (0.0, 0.0)
    assert snapshot.state.shown_energy == energy                          # a reset shows at once
    assert energy["grid_import_energy"] == state.energy["grid_import_energy"]
    assert (snapshot.state.saved_mono, snapshot.state.seq, snapshot.events) == (at(30).mono, state.seq + 1, ())
    _, effects, result = reset_energy(state, frozenset(), at(30), DAY)
    assert effects == () and dict(result.placeholders) == {"count": "0"}
