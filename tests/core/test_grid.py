"""Grid presence (DEVELOPING §9.7) and GRID (§6.6): the traces, the sample pre-step and timed outage walks."""
from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.effects import Persist
from custom_components.hybrid_inverter.core.grid import grid_step, presence, window
from custom_components.hybrid_inverter.core.state import Ctx, DomainEvent, GridEvent, GridPhase, GridState
from custom_components.hybrid_inverter.core.types import Instant
from tests.support.builders import START, make_ctx
from tests.support.mini_profile import MINI_PROFILE
from tests.support.fixtures import shipped_profile

CTX = make_ctx(MINI_PROFILE)                   # serial, live 5 s: max_gap_s 20.0; loss 2 samples, restore 30 s


def at(seconds: float) -> Instant:
    return Instant(START.mono + seconds, START.wall + seconds)


def sample(present: bool, seconds: float) -> GridEvent:
    return GridEvent("sample_present" if present else "sample_absent", at(seconds))


# --------------------------------------------------------------------- presence

def present(voltage: float, frequency: float = 50.0, ctx: Ctx = CTX, **settings: int) -> bool | None:
    values = {ctx.profile.grid.voltage: voltage, ctx.profile.grid.frequency: frequency}
    return presence(values, settings, ctx.profile, ctx.options)


def test_a_brownout_under_ups_is_absent_and_present_under_apl() -> None:
    assert present(150.0, ac_input_range=1) is False
    assert present(120.0, ac_input_range=0) is True
    assert (present(170.0, ac_input_range=1), present(280.0, ac_input_range=1), present(281.0, ac_input_range=0)) == (
        True, True, False)


def test_a_never_read_range_takes_the_unknown_window_and_a_stale_one_keeps_its_own() -> None:
    assert present(120.0) is False and present(230.0) is True                    # UPS while never read
    assert present(120.0, ac_input_range=0) is True                              # the last value, whatever its age
    assert present(120.0, ac_input_range=7) is False                             # an unmapped raw: unknown window


def test_the_nominal_frequency_comes_from_the_rated_setting() -> None:
    assert present(230.0, 60.0, rated_output_frequency=6000) is True
    assert present(230.0, 50.0, rated_output_frequency=6000) is False
    assert present(230.0, 55.0) is True and present(230.0, 55.1) is False        # 50 Hz +- 5 Hz by default
    assert present(230.0, 50.0, rated_output_frequency=1234) is True             # an unknown raw: the default


def test_a_custom_window_wins() -> None:
    ctx = make_ctx(MINI_PROFILE, grid_window_v=(100.0, 250.0))
    assert present(120.0, ctx=ctx, ac_input_range=1) is True and present(251.0, ctx=ctx, ac_input_range=0) is False


def test_the_window_in_use_is_the_custom_one_else_the_range_settings_else_the_unknown_one() -> None:
    windows = MINI_PROFILE.grid.windows_v
    assert window({}, MINI_PROFILE, CTX.options) == windows[MINI_PROFILE.grid.unknown_window]
    assert window({"ac_input_range": 0}, MINI_PROFILE, CTX.options) == windows["apl"]
    assert window({"ac_input_range": 7}, MINI_PROFILE, CTX.options) == windows[MINI_PROFILE.grid.unknown_window]
    custom = make_ctx(MINI_PROFILE, grid_window_v=(100.0, 250.0)).options
    assert window({"ac_input_range": 0}, MINI_PROFILE, custom) == (100.0, 250.0)


def test_no_sample_without_both_channels() -> None:
    assert presence({"grid_voltage": 230.0}, {}, MINI_PROFILE, CTX.options) is None
    assert presence({"grid_voltage": None, "grid_frequency": 50.0}, {}, MINI_PROFILE, CTX.options) is None


@pytest.mark.parametrize("profile_id, range_raw", [("anl_4200t_24l_w", 0), ("cvte_3ku_6k5", 0)])
def test_120_v_under_apl_and_app_is_present(profile_id: str, range_raw: int) -> None:
    ctx = make_ctx(shipped_profile(profile_id))
    assert present(120.0, ctx=ctx, ac_input_range=range_raw) is True
    assert present(150.0, ctx=ctx, ac_input_range=1) is False                    # UPS
    assert present(120.0, ctx=ctx) is False                                      # never read: UPS


def test_the_cvte_ups_window_ends_at_264_v() -> None:
    ctx = make_ctx(shipped_profile("cvte_3ku_6k5"))
    assert present(264.0, ctx=ctx, ac_input_range=1) is True and present(265.0, ctx=ctx, ac_input_range=1) is False


def test_60_hz_from_321() -> None:
    ctx = make_ctx(shipped_profile("anl_4200t_24l_w"))
    assert present(230.0, 60.0, ctx=ctx, ac_input_range=0, rated_output_frequency=6000) is True
    assert present(230.0, 60.0, ctx=ctx, ac_input_range=0, rated_output_frequency=5000) is False


# --------------------------------------------------------------------- GRID rows and the stored record

def step(state: GridState, event: GridEvent, ctx: Ctx = CTX) -> tuple[GridState, tuple[DomainEvent, ...], bool]:
    return grid_step(state, event, ctx)


def test_g1_g2_keep_the_stored_since_only_for_the_same_phase_and_save_otherwise() -> None:
    first = sample(True, 0)
    for stored, since, saved in (("present", 123.0, False), ("absent", START.wall, True), (None, START.wall, True)):
        state, events, persist = step(GridState(GridPhase.UNKNOWN, stored_phase=stored, stored_since=123.0), first)
        assert (state.kind, state.since_wall, events, persist) == (GridPhase.PRESENT, since, (), saved)
    for stored, since, saved in (("absent", 123.0, False), ("present", START.wall, True), (None, START.wall, True)):
        state, events, persist = step(GridState(GridPhase.UNKNOWN, stored_phase=stored, stored_since=123.0),
                                      sample(False, 0))
        assert (state.kind, state.since_wall, events, persist) == (GridPhase.ABSENT, since, (), saved)
        assert (state.lost_at, state.lost_uncertain) == (None, True)


def run(timeline: list[tuple[float, bool]], ctx: Ctx = CTX,
        state: GridState = GridState(GridPhase.UNKNOWN)) -> tuple[GridState, list[DomainEvent], list[GridPhase]]:
    events, kinds = [], []
    for seconds, is_present in timeline:
        state, out, _ = step(state, sample(is_present, seconds), ctx)
        events += out
        kinds.append(state.kind)
    return state, events, kinds


def every(start: float, stop: float, step_s: float, value: bool) -> list[tuple[float, bool]]:
    count = int((stop - start) // step_s)
    return [(start + i * step_s, value) for i in range(count)]


def kinds_of(events: list[DomainEvent]) -> list[str]:
    return [e.event_type for e in events]


def test_two_absent_samples_lose_the_grid_and_restore_needs_30_s() -> None:
    timeline = [(0, True), (5, True), (10, False), (15, False), (20, True), (35, True), (49.9, True), (50, True)]
    state, events, kinds = run(timeline)
    assert kinds == [GridPhase.PRESENT, GridPhase.PRESENT, GridPhase.LOSING, GridPhase.ABSENT, GridPhase.RETURNING,
                     GridPhase.RETURNING, GridPhase.RETURNING, GridPhase.PRESENT]
    lost, restored = events
    assert (lost.entity_key, lost.event_type, dict(lost.attributes)) == ("grid_event", "lost", {
        "lost_at": "2026-11-27T10:00:10+00:00", "restored_at": None, "duration_s": None, "uncertain": False})
    assert dict(restored.attributes) == {"lost_at": "2026-11-27T10:00:10+00:00",
                                         "restored_at": "2026-11-27T10:00:20+00:00", "duration_s": 10.0,
                                         "uncertain": False}
    assert (state.since_wall, state.lost_at) == (at(20).wall, None)


def test_a_single_present_sample_ends_losing() -> None:
    _, events, kinds = run([(0, True), (5, False), (10, True), (15, False), (20, True)])
    assert events == [] and kinds[-1] == GridPhase.PRESENT


def test_loss_samples_one_loses_at_once() -> None:
    ctx = make_ctx(MINI_PROFILE, loss_samples=1)
    state, events, kinds = run([(0, True), (5, False)], ctx)
    assert kinds == [GridPhase.PRESENT, GridPhase.ABSENT] and kinds_of(events) == ["lost"]
    assert state.lost_at == at(5) and state.since_wall == at(5).wall


def test_g5_g8_g15_save() -> None:
    ctx = make_ctx(MINI_PROFILE, loss_samples=1)
    state, _, _ = run([(0, True)], ctx)
    state, _, saved = step(state, sample(False, 5), ctx)
    assert saved
    state, _, _ = run([(0, True), (5, True), (10, False)])
    for event, expected in ((sample(False, 15), True), (sample(True, 20), False), (sample(True, 35), False),
                            (sample(True, 50), True)):
        state, _, saved = step(state, event)
        assert saved is expected


def test_a_restart_in_an_outage_fires_no_lost_then_restored_without_a_duration() -> None:
    stored = GridState(GridPhase.UNKNOWN, stored_phase="absent", stored_since=at(-3600).wall)
    state, events, kinds = run([(0, False), (5, False), *every(10, 45, 5, True)], state=stored)
    assert kinds[0] == GridPhase.ABSENT and kinds_of(events) == ["restored"]
    assert dict(events[0].attributes)["duration_s"] is None and dict(events[0].attributes)["uncertain"] is True
    assert dict(events[0].attributes)["lost_at"] is None


# --------------------------------------------------------------------- gaps: the sample pre-step

GAP = CTX.max_gap_s + 0.5


def test_the_pre_step_takes_stale_only_before_a_sample_after_a_gap() -> None:
    state, _, _ = step(GridState(GridPhase.UNKNOWN), sample(True, 0))
    assert state.last_sample_mono == at(0).mono
    state, _, _ = step(state, sample(True, CTX.max_gap_s))                     # exactly the gap: no stale
    assert (state.after_gap, state.last_sample_mono) == (False, at(CTX.max_gap_s).mono)
    state, _, _ = step(state, sample(True, CTX.max_gap_s + GAP))               # after a gap: stale, then present
    assert (state.kind, state.after_gap) == (GridPhase.PRESENT, False)          # G7 then G4
    stale, _, _ = step(state, GridEvent("stale", at(500)))                      # a stale event writes no stamp
    assert stale.last_sample_mono == state.last_sample_mono


def test_a_link_gap_before_an_outage_makes_lost_uncertain() -> None:
    _, events, _ = run([(0, True), (5, True), (5 + GAP, False), (10 + GAP, False)])
    assert kinds_of(events) == ["lost"] and dict(events[0].attributes)["uncertain"] is True


def test_a_gap_never_completes_a_loss() -> None:
    state, events, kinds = run([(0, True), (5, False), (5 + GAP, False)])
    assert events == [] and kinds == [GridPhase.PRESENT, GridPhase.LOSING, GridPhase.LOSING]
    assert state.misses == 1 and state.after_gap is True                        # G11 then G6 again


def test_a_gap_mid_outage_gives_no_restore_and_marks_the_restore_uncertain() -> None:
    timeline = [(0, True), (5, False), (10, False), (15, True), (40, True), (45, True)]     # 15 -> 40 is a gap
    state, events, kinds = run(timeline)
    assert kinds_of(events) == ["lost"] and kinds[-3:] == [GridPhase.RETURNING] * 3
    assert state.gap_during_outage is True and state.stable_since == at(40)
    state, events, _ = run(every(50, 75, 5, True), state=state)
    assert kinds_of(events) == ["restored"] and dict(events[0].attributes)["uncertain"] is True


def test_a_confirmed_restore_ends_the_gap_so_the_next_outage_is_certain() -> None:
    """A gap before one outage marks that outage alone: G15 starts a present phase with no gap behind it."""
    state, events, _ = run([(0, True), (GAP, False), (5 + GAP, False), *every(10 + GAP, 45 + GAP, 5, True)])
    assert [(e.event_type, e.attributes["uncertain"]) for e in events] == [("lost", True), ("restored", True)]
    assert state.kind == GridPhase.PRESENT and state.after_gap is False
    _, events, _ = run([(45 + GAP, False), (50 + GAP, False)], state=state)     # the next sample drops again
    assert [(e.event_type, e.attributes["uncertain"]) for e in events] == [("lost", False)]


def test_a_gap_while_absent_is_remembered() -> None:
    state, events, kinds = run([(0, True), (5, False), (10, False), (10 + GAP, False),
                                *every(15 + GAP, 50 + GAP, 5, True)])
    assert kinds_of(events) == ["lost", "restored"] and dict(events[1].attributes)["uncertain"] is True


# --------------------------------------------------------------------- timed outage walks

@pytest.mark.parametrize("live_s", [5, 60])
@pytest.mark.parametrize("restore_s", [30.0, 600.0])
def test_a_120_s_outage_gives_exactly_one_lost_and_one_restored(live_s: int, restore_s: float) -> None:
    ctx = make_ctx(MINI_PROFILE, live_interval_s=live_s, restore_after_s=restore_s)
    period = live_s + 2.0                                       # a poll every interval plus a healthy cycle
    outage_start, outage_end, end = 600.0, 720.0, 720.0 + restore_s + 5 * period
    timeline = [(t, not outage_start <= t < outage_end) for t in (i * period for i in range(int(end / period)))]
    state, events, _ = run(timeline, ctx)
    assert kinds_of(events) == ["lost", "restored"]
    lost, restored = (dict(e.attributes) for e in events)
    assert not lost["uncertain"] and not restored["uncertain"]
    assert abs(restored["duration_s"] - (outage_end - outage_start)) <= period
    assert state.kind == GridPhase.PRESENT


def test_grid_step_takes_times_from_the_sample() -> None:
    state, _, _ = grid_step(GridState(GridPhase.UNKNOWN), sample(True, 0), CTX)
    assert (state.since_wall, state.last_sample_mono) == (at(0).wall, at(0).mono)


def fields(state: GridState, **over: Any) -> GridState:
    return dataclasses.replace(state, **over)


def test_g6_copies_after_gap_into_lost_uncertain() -> None:
    state, _, _ = step(fields(GridState(GridPhase.PRESENT), after_gap=True, last_sample_mono=at(0).mono),
                       sample(False, 5))
    assert (state.kind, state.misses, state.first_miss, state.lost_uncertain) == (GridPhase.LOSING, 1, at(5), True)


def test_persist_is_reported_by_the_bool_and_never_as_an_event() -> None:
    _, events, saved = step(GridState(GridPhase.UNKNOWN), sample(True, 0))
    assert saved is True and events == ()
    assert not any(isinstance(event, Persist) for event in events)
