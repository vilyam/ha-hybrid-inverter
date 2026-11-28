"""The Store mapping (DEVELOPING §9.6): to_json / from_json, the shape check, and every bootstrap row."""
from __future__ import annotations

import json
from dataclasses import replace
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core import persist
from custom_components.hybrid_inverter.core.persist import (BudgetRecord, EnergyRecord, GridRecord, LockRecord,
                                                            Persisted, WriteLogRecord)
from custom_components.hybrid_inverter.core.state import (WRITE_LOG_CAP, BlockKind, BlockState, Budget, CounterKind,
                                                          CounterState, GridPhase, GridState, IdentityKind, LinkKind,
                                                          LockKind, LockState, WriteRecord)
from custom_components.hybrid_inverter.core.types import (Actor, ControlLevel, Instant, LocalDay,
                                                          LockReason, Verdict)
from tests.support.builders import START, make_ctx, make_state
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE

DAY = LocalDay("2026-11-27")
LOCKED = LockState(LockKind.LOCKED, LockReason.MISMATCH, START.wall - 100, 288, 284)


def record(n: int, verdict: Verdict = Verdict.CONFIRMED) -> WriteRecord:
    """The n-th write record."""
    return WriteRecord(f"r{n}", "bulk_charge_voltage", verdict, None, None, 284, 288, 288, Actor.ADMIN,
                       START.wall - 1000 + n, START.wall - 999 + n)


def busy_state(**over: Any):
    """A state with energy, a grid record, a lock, a budget and a write log."""
    energy = {key: replace(counter, kind=CounterKind.PRIMED, total_kwh=10.0 + n, today_kwh=1.0 + n,
                           day_key=DAY.key, last_mono=START.mono - 5, last_power_w=300.0)
              for n, (key, counter) in enumerate(make_state(MINI_PROFILE).energy.items())}
    locks = {**make_state(MINI_PROFILE).locks, "bulk_charge_voltage": LOCKED}
    budget = Budget((START.wall - 600, START.wall - 60), MappingProxyType({"bulk_charge_voltage": START.wall - 60}),
                    START.mono - 60)
    fields = dict(energy=energy, grid=GridState(GridPhase.PRESENT, since_wall=START.wall - 3600), locks=locks,
                  budget=budget, write_log=(record(1), record(2, Verdict.MISMATCH)))
    return make_state(MINI_PROFILE, **{**fields, **over})


def stored(state=None) -> dict[str, Any]:
    """The Store content of a state after a JSON round trip, as HA's Store gives it back."""
    return json.loads(json.dumps(persist.to_json(state or busy_state(), START)))


# ---------------------------------------------------------------- to_json and from_json

def test_to_json_holds_the_persisted_part() -> None:
    """Energy records, the grid record, the locked settings only, the budget and the write log."""
    found = stored()
    assert set(found) == {"saved_at", "energy", "grid", "locks", "budget", "write_log"}
    assert found["saved_at"] == START.wall
    assert found["energy"]["grid_import_energy"] == {"total_kwh": 10.0, "today_kwh": 1.0, "day": DAY.key}
    assert found["grid"] == {"phase": "present", "since": START.wall - 3600}
    assert found["locks"] == {"bulk_charge_voltage": {"reason": "mismatch", "since": START.wall - 100,
                                                      "requested": 288, "observed": 284}}
    assert found["budget"] == {"stamps": [START.wall - 600, START.wall - 60],
                               "last_by_key": {"bulk_charge_voltage": START.wall - 60}}
    assert found["write_log"][1] == {"request_id": "r2", "key": "bulk_charge_voltage", "verdict": "mismatch",
                                     "reason": None, "exception_code": None, "old": 284, "requested": 288,
                                     "final": 288, "actor": "admin", "started": START.wall - 998,
                                     "finished": START.wall - 997}


@pytest.mark.parametrize(("phase", "shown"), [(GridPhase.PRESENT, "present"), (GridPhase.LOSING, "present"),
                                              (GridPhase.ABSENT, "absent"), (GridPhase.RETURNING, "absent")])
def test_the_grid_record_is_the_phase_the_sensor_shows(phase: GridPhase, shown: str) -> None:
    """present ∪ losing is present, absent ∪ returning is absent; since is the phase's start."""
    found = stored(busy_state(grid=GridState(phase, since_wall=START.wall - 30)))
    assert found["grid"] == {"phase": shown, "since": START.wall - 30}


def test_before_the_first_sample_the_stored_grid_record_is_kept() -> None:
    """While GRID is unknown a save writes back the record it was started with, never phase None over it."""
    unknown = GridState(GridPhase.UNKNOWN, stored_phase="absent", stored_since=START.wall - 7200)
    assert stored(busy_state(grid=unknown))["grid"] == {"phase": "absent", "since": START.wall - 7200}
    assert stored(busy_state(grid=GridState(GridPhase.UNKNOWN)))["grid"] == {"phase": None, "since": None}


def test_the_budget_is_saved_pruned() -> None:
    """Stamps older than 24 h are not saved; a future one is clamped to now."""
    budget = Budget((START.wall - 90_000, START.wall - 60, START.wall + 500),
                    MappingProxyType({"a": START.wall - 90_000, "b": START.wall + 500}), None)
    assert stored(busy_state(budget=budget))["budget"] == {"stamps": [START.wall - 60, START.wall],
                                                           "last_by_key": {"b": START.wall}}


def test_from_json_round_trips() -> None:
    """from_json gives back exactly what to_json saved."""
    content = stored()
    assert persist.from_json(content) == content
    assert persist.from_json(stored(make_state(MINI_PROFILE))) == stored(make_state(MINI_PROFILE))


def test_each_saved_record_has_exactly_the_fields_of_its_typed_dict() -> None:
    """The Store's records, the builders and the checks spell the same fields: the round trip above ties the
    builders to the checks, this ties both to the records."""
    found = stored()
    assert set(found) == set(Persisted.__annotations__)
    assert set(found["energy"]["grid_import_energy"]) == set(EnergyRecord.__annotations__)
    assert set(found["grid"]) == set(GridRecord.__annotations__)
    assert set(found["locks"]["bulk_charge_voltage"]) == set(LockRecord.__annotations__)
    assert set(found["budget"]) == set(BudgetRecord.__annotations__)
    assert found["write_log"] and all(set(r) == set(WriteLogRecord.__annotations__) for r in found["write_log"])


def test_unknown_keys_are_ignored() -> None:
    """A key the schema does not know, at the top or in a record, is dropped and the rest kept."""
    content = stored()
    noisy = {**content, "future": 1, "grid": {**content["grid"], "extra": True},
             "energy": {key: {**value, "x": 0} for key, value in content["energy"].items()}}
    assert persist.from_json(noisy) == content


def _broken() -> list[Any]:
    content = stored()

    def edit(**parts: Any) -> dict[str, Any]:
        return {**content, **parts}

    first = content["write_log"][0]
    lock = content["locks"]["bulk_charge_voltage"]
    return [None, [], "text", {}, {key: value for key, value in content.items() if key != "budget"},
            edit(saved_at="now"), edit(saved_at=True), edit(energy=[]),
            edit(energy={"grid_import_energy": {"total_kwh": "1", "today_kwh": 0.0, "day": DAY.key}}),
            edit(energy={"grid_import_energy": {"total_kwh": 1.0, "today_kwh": 0.0}}),
            edit(energy={7: {"total_kwh": 1.0, "today_kwh": 0.0, "day": DAY.key}}),
            edit(grid={"phase": "losing", "since": None}), edit(grid={"phase": None}),
            edit(locks={"bulk_charge_voltage": {**lock, "reason": "broken"}}),
            edit(locks={"bulk_charge_voltage": {**lock, "requested": True}}),
            edit(budget={"stamps": ["x"], "last_by_key": {}}), edit(budget={"stamps": [], "last_by_key": {"k": "v"}}),
            edit(write_log={}), edit(write_log=[{**first, "verdict": "won"}]),
            edit(write_log=[{**first, "actor": "root"}]),
            edit(write_log=[{key: value for key, value in first.items() if key != "requested"}])]


@pytest.mark.parametrize("content", _broken())
def test_from_json_refuses_content_without_the_shape(content: Any) -> None:
    """Anything that is not the shape of Persisted gives None, so the runtime starts fresh (DEVELOPING §9.6)."""
    assert persist.from_json(content) is None


# ---------------------------------------------------------------- bootstrap (DEVELOPING §9.6)

def boot(content: dict[str, Any] | None, now: Instant = START, day: LocalDay = DAY, **options: Any):
    """bootstrap() of a Store content on MINI_PROFILE."""
    return persist.bootstrap(persist.from_json(content) if content is not None else None,
                             make_ctx(MINI_PROFILE, **options), MINI_IDENTITY, now, day)


def test_every_machine_starts_initial() -> None:
    """LINK idle, IDENTITY unverified on the stored identity, every block due, GRID unknown, counters empty."""
    state = boot(stored())
    assert state.link.kind == LinkKind.IDLE and state.seq == 0
    assert (state.identity.kind, state.identity.expected) == (IdentityKind.UNVERIFIED, MINI_IDENTITY)
    assert dict(state.blocks) == {b.key: BlockState(BlockKind.DUE) for b in MINI_PROFILE.blocks}
    assert state.grid.kind == GridPhase.UNKNOWN
    assert all(c.kind == CounterKind.EMPTY and c.last_mono is None for c in state.energy.values())
    assert (dict(state.values), dict(state.settings), dict(state.status), state.status_baseline) == ({}, {}, {}, False)
    assert (state.writing, state.requests, state.epoch_seen, state.saved_mono) == (frozenset(), (), 0, START.mono)


def test_energy_totals_and_today_on_the_same_day_only() -> None:
    """The totals always come back; today's value only when the stored day is the current local day."""
    same = boot(stored())
    assert (same.energy["grid_import_energy"].total_kwh, same.energy["grid_import_energy"].today_kwh) == (10.0, 1.0)
    assert same.shown_energy == same.energy                    # the restored totals show at once
    later = boot(stored(), day=LocalDay("2026-11-28"))
    assert (later.energy["grid_import_energy"].total_kwh, later.energy["grid_import_energy"].today_kwh) == (10.0, 0.0)
    assert later.energy["grid_import_energy"].day_key == "2026-11-28"
    content = stored()
    del content["energy"]["pv_energy"]
    assert boot(content).energy["pv_energy"] == CounterState(CounterKind.EMPTY, day_key=DAY.key)


def test_the_stored_grid_record_is_kept_for_grid_since_only() -> None:
    """GRID starts unknown with the stored phase and since; they never become an event baseline (DEVELOPING §9.8)."""
    content = {**stored(), "grid": {"phase": "absent", "since": START.wall - 7200}}
    assert boot(content).grid == GridState(GridPhase.UNKNOWN, stored_phase="absent", stored_since=START.wall - 7200)


def test_one_lock_per_writable_setting_whatever_the_level() -> None:
    """A stored lock of a key with a write policy stays locked at any level; the others start unlocked."""
    content = stored()
    content["locks"]["float_charge_voltage"] = {"reason": "unconfirmed", "since": START.wall, "requested": 270,
                                                "observed": None}                # no write policy: dropped
    for level in ControlLevel:
        state = boot(content, control=level)
        writable = {key for key, spec in MINI_PROFILE.settings.items() if spec.write is not None}
        assert set(state.locks) == writable
        assert state.locks["bulk_charge_voltage"] == LOCKED
        assert all(state.locks[key].kind == LockKind.UNLOCKED for key in writable - {"bulk_charge_voltage"})


def test_the_budget_is_pruned_and_the_spacing_survives_a_reload() -> None:
    """Stamps of the last 24 h, future ones clamped to now; last_send_mono = now.mono - (now.wall - newest)."""
    content = stored()
    content["budget"] = {"stamps": [START.wall - 90_000, START.wall - 300, START.wall - 20, START.wall + 50],
                         "last_by_key": {"bulk_charge_voltage": START.wall - 20, "old": START.wall - 90_000}}
    budget = boot(content).budget
    assert budget.stamps == (START.wall - 300, START.wall - 20, START.wall)
    assert dict(budget.last_by_key) == {"bulk_charge_voltage": START.wall - 20}
    assert budget.last_send_mono == START.mono
    content["budget"]["stamps"] = [START.wall - 300, START.wall - 20]
    assert boot(content).budget.last_send_mono == START.mono - 20
    assert boot({**stored(), "budget": {"stamps": [], "last_by_key": {}}}).budget == Budget()


def test_the_write_log_is_capped() -> None:
    """The last 50 records come back, in order."""
    content = stored(busy_state(write_log=tuple(record(n) for n in range(WRITE_LOG_CAP + 10))))
    assert len(content["write_log"]) == WRITE_LOG_CAP
    content["write_log"] = [persist.to_json(busy_state(write_log=(record(n),)), START)[
        "write_log"][0] for n in range(WRITE_LOG_CAP + 10)]
    log = boot(content).write_log
    assert [r.request_id for r in log] == [f"r{n}" for n in range(10, WRITE_LOG_CAP + 10)]
    assert log[-1] == record(WRITE_LOG_CAP + 9)


def test_no_content_is_a_fresh_start() -> None:
    """A missing, corrupt or foreign Store gives totals 0, every setting unlocked, an empty budget and log."""
    for content in (None, {"saved_at": "x"}):
        state = boot(content)
        assert all(c.total_kwh == 0.0 and c.today_kwh == 0.0 for c in state.energy.values())
        assert all(lock.kind == LockKind.UNLOCKED for lock in state.locks.values()) and state.locks
        assert (state.budget, state.write_log, state.grid) == (Budget(), (), GridState(GridPhase.UNKNOWN))


def test_a_bootstrapped_state_saves_what_it_loaded() -> None:
    """bootstrap then to_json keeps every persisted fact (energy, the grid record, locks, budget, log)."""
    content = stored()
    again = json.loads(json.dumps(persist.to_json(boot(content), START)))
    assert again == content
