"""The schedule simulation (V13): 2 hours of the real plan_cycle and reduce_cycle per profile and interval.

No slow block loses freshness in steady state, and each one is read as often as DEVELOPING §6.5 promises: on time while
the slow demand per cycle fits `max_slow_per_cycle`, else a status block every cycle and each settings block once
per share of the remaining slots.
"""
from __future__ import annotations

import math

import pytest

from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.types import Cadence
from tests.support.mini_profile import MINI_PROFILE
from tests.support.fixtures import shipped_profile
from tests.support.schedule_sim import SHIPPED, ScheduleReport, simulate

LIVE_S = (3, 5, 10, 30, 60)
SETTINGS_S = (30, 60)


def promised(profile: Profile, settings_s: float, report: ScheduleReport) -> dict[str, float]:
    """DEVELOPING §6.5's longest read interval per slow block, for the cycle the simulation measured.

    A block is on time when it is read at the first poll after it falls due: within its period plus one cycle and
    one sequence. While the demand exceeds the slots, the blocks due at every poll share them: status first, then
    each settings block once per round of the slots left.
    """
    cycle, busy, slots = report.cycle_s, report.busy_s, profile.timing.max_slow_per_cycle
    slow = [b for b in profile.blocks if b.cadence in (Cadence.STATUS, Cadence.SETTINGS)]
    period = {b.key: profile.timing.status_s if b.cadence == Cadence.STATUS else settings_s for b in slow}
    bound = {key: t + cycle + busy for key, t in period.items()}
    if sum(min(1.0, cycle / t) for t in period.values()) <= slots:
        return bound
    every = [b for b in slow if period[b.key] <= cycle]
    status = [b.key for b in every if b.cadence == Cadence.STATUS]
    settings = [b.key for b in every if b.cadence == Cadence.SETTINGS]
    rounds = math.ceil(len(settings) / (slots - len(status)))
    return {**bound, **{key: cycle + busy for key in status}, **{key: rounds * cycle + busy for key in settings}}


def check(profile: Profile, live_s: int, settings_s: int) -> None:
    report = simulate(profile, live_s, settings_s, hours=2)
    assert report.stale == (), report
    assert report.cycles * report.cycle_s >= 2 * 3600 and report.cycle_s <= live_s + report.busy_s + 0.05
    limits = promised(profile, settings_s, report)
    late = {key: (round(interval, 2), round(limits[key], 2)) for key, interval in report.intervals_s.items()
            if interval > limits[key]}
    assert not late, (late, report)


@pytest.mark.parametrize("settings_s", SETTINGS_S)
@pytest.mark.parametrize("live_s", LIVE_S)
def test_the_mini_profile(live_s: int, settings_s: int) -> None:
    check(MINI_PROFILE, live_s, settings_s)


@pytest.mark.parametrize("settings_s", SETTINGS_S)
@pytest.mark.parametrize("live_s", LIVE_S)
@pytest.mark.parametrize("profile_id", SHIPPED)
def test_every_shipped_profile(profile_id: str, live_s: int, settings_s: int) -> None:
    check(shipped_profile(profile_id), live_s, settings_s)


def test_the_smg_slow_slot_table_of_developing_6_5() -> None:
    """Settings at 60 s: on time at 3 and 10 s; status every cycle and settings every 2 cycles at 30 and 60 s."""
    profile = shipped_profile("anl_4200t_24l_w")
    settings = [b.key for b in profile.blocks if b.cadence == Cadence.SETTINGS]
    for live_s in (30, 60):
        report = simulate(profile, live_s, 60, hours=2)
        assert report.intervals_s["status"] <= report.cycle_s + report.busy_s
        assert max(report.intervals_s[key] for key in settings) <= 2 * report.cycle_s + report.busy_s
    for live_s in (3, 10):
        report = simulate(profile, live_s, 60, hours=2)
        assert report.intervals_s["status"] <= 15 + report.cycle_s + report.busy_s
        assert max(report.intervals_s[key] for key in settings) <= 60 + report.cycle_s + report.busy_s
