"""The write budget (DEVELOPING §8.2 rows 13-14): the 24-h window, the spacing, the daily limit, the per-setting gap."""
from __future__ import annotations

import math
import random
from dataclasses import replace
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core import budget
from custom_components.hybrid_inverter.core.state import Budget, Refusal
from custom_components.hybrid_inverter.core.types import Instant, RefusalReason
from tests.support.builders import START, make_ctx
from tests.support.mini_profile import MINI_PROFILE
from tests.support.fixtures import shipped_profile

DAY = 86_400.0
OPTS = make_ctx(MINI_PROFILE).options                 # a minimum interval of 60 s, 20 writes a day
NOW = START


def at(offset_s: float) -> Instant:
    return Instant(NOW.mono + offset_s, NOW.wall + offset_s)


def stamps(*ages_s: float, key: str = "a") -> Budget:
    """A budget of sends `ages_s` seconds before NOW, the last of them for `key`."""
    walls = tuple(NOW.wall - age for age in ages_s)
    return Budget(walls, MappingProxyType({key: max(walls)}) if walls else MappingProxyType({}), None)


def test_prune_keeps_exactly_the_last_24_hours() -> None:
    b = Budget((NOW.wall - DAY - 1, NOW.wall - DAY, NOW.wall - DAY + 1, NOW.wall - 100),
               MappingProxyType({"old": NOW.wall - DAY, "new": NOW.wall - 100}), 42.0)
    pruned = budget.budget_prune(b, NOW)
    assert pruned.stamps == (NOW.wall - DAY + 1, NOW.wall - 100)
    assert pruned.last_by_key == {"new": NOW.wall - 100}
    assert pruned.last_send_mono == 42.0
    assert budget.writes_today(b, NOW) == 2


def test_future_stamps_are_clamped_to_now() -> None:
    b = Budget((NOW.wall - 10, NOW.wall + 500), MappingProxyType({"a": NOW.wall + 500}), None)
    pruned = budget.budget_prune(b, NOW)
    assert pruned.stamps == (NOW.wall - 10, NOW.wall) and pruned.last_by_key == {"a": NOW.wall}
    assert budget.writes_today(b, NOW) == 2
    # a send stamped in the future (the wall clock was set back) counts as a send now
    assert budget.next_allowed_wall(b, "a", NOW, OPTS) == NOW.wall + OPTS.write_min_interval_s


@pytest.mark.parametrize("profile_id, spacing_s", [("anj_4000w_24v_p1", 5.0), ("anl_4200t_24l_w", 5.0),
                                                   ("cvte_3ku_6k5", 1.0)])
def test_the_write_spacing_is_the_familys(profile_id: str, spacing_s: float) -> None:
    timing = shipped_profile(profile_id).timing
    assert timing.write_spacing_s == spacing_s
    assert budget.spacing_until(Budget(last_send_mono=1_000.0), timing.write_spacing_s) == 1_000.0 + spacing_s
    assert budget.spacing_until(Budget(), timing.write_spacing_s) == -math.inf     # nothing sent yet


def test_the_daily_limit_counts_every_setting() -> None:
    walls = tuple(NOW.wall - 3_600.0 + i for i in range(OPTS.write_daily_limit))
    b = Budget(walls, MappingProxyType({"a": walls[-2], "b": walls[-1]}), None)
    refusal = budget.budget_check(b, "c", NOW, OPTS)
    assert refusal == Refusal(RefusalReason.RATE_DAILY, placeholders=MappingProxyType({"limit": "20"}))
    assert budget.budget_check(replace(b, stamps=walls[1:]), "c", NOW, OPTS) is None
    assert budget.next_allowed_wall(b, "c", NOW, OPTS) == walls[0] + DAY


def test_the_minimum_interval_is_per_setting() -> None:
    b = stamps(30.0, key="a")
    assert budget.budget_check(b, "a", NOW, OPTS) == Refusal(RefusalReason.RATE_SETTING)
    assert budget.budget_check(b, "b", NOW, OPTS) is None
    assert budget.budget_check(b, "a", at(30.0), OPTS) is None                    # 60 s after its send
    assert budget.next_allowed_wall(b, "a", NOW, OPTS) == NOW.wall + 30.0
    assert budget.next_allowed_wall(b, "b", NOW, OPTS) is None


def test_the_setting_interval_wins_over_the_daily_limit() -> None:
    walls = tuple(NOW.wall - 3_600.0 + i for i in range(OPTS.write_daily_limit - 1)) + (NOW.wall - 30.0,)
    b = Budget(walls, MappingProxyType({"a": NOW.wall - 30.0}), None)
    assert budget.budget_check(b, "a", NOW, OPTS).reason == RefusalReason.RATE_SETTING
    assert budget.next_allowed_wall(b, "a", NOW, OPTS) == max(NOW.wall + 30.0, walls[0] + DAY)


def test_a_lowered_limit_waits_for_enough_sends_to_leave_the_window() -> None:
    walls = tuple(NOW.wall - 7_200.0 + 60 * i for i in range(10))
    b, opts = Budget(walls, MappingProxyType({}), None), replace(OPTS, write_daily_limit=6)
    assert budget.writes_today(b, NOW) == 10
    assert budget.next_allowed_wall(b, "x", NOW, opts) == walls[4] + DAY        # five must leave: 5 < 6
    later = Instant(NOW.mono, walls[4] + DAY)
    assert budget.budget_check(b, "x", later, opts) is None
    assert budget.budget_check(b, "x", Instant(NOW.mono, later.wall - 1), opts).reason == RefusalReason.RATE_DAILY


def test_consume_stamps_the_send() -> None:
    sent = at(-2.0)
    b = budget.budget_consume(stamps(500.0, key="a"), "b", sent)
    assert b.stamps == (NOW.wall - 500.0, sent.wall)
    assert b.last_by_key == {"a": NOW.wall - 500.0, "b": sent.wall}
    assert b.last_send_mono == sent.mono
    assert budget.writes_today(b, NOW) == 2


def test_next_allowed_wall_is_the_first_moment_the_check_admits() -> None:
    """For sends in the past; a future stamp counts as now at every check (test above)."""
    rng = random.Random(7)
    for _ in range(500):
        opts = replace(OPTS, write_min_interval_s=rng.choice((60, 300, 3_600, 86_400)),
                       write_daily_limit=rng.randint(1, 6))
        ages = sorted((rng.uniform(0.0, DAY * 1.2) for _ in range(rng.randint(0, 8))), reverse=True)
        b = Budget(tuple(NOW.wall - age for age in ages),
                   MappingProxyType({key: NOW.wall - rng.choice(ages) for key in "ab" if ages and rng.random() < .7}),
                   None)
        key = rng.choice("abc")
        retry = budget.next_allowed_wall(b, key, NOW, opts)
        refused = budget.budget_check(b, key, NOW, opts) is not None
        assert refused == (retry is not None), (b, key, opts)
        if retry is not None:
            assert budget.budget_check(b, key, Instant(NOW.mono, retry), opts) is None
            assert budget.budget_check(b, key, Instant(NOW.mono, retry - 0.5), opts) is not None
