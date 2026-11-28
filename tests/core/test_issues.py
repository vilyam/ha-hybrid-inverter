"""Repair issues (DEVELOPING §11): every row's condition, hold, variant, severity and fixability, INV5, ISSUE walks."""
from __future__ import annotations

import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core import issues
from custom_components.hybrid_inverter.core.state import (Budget, Identity, IdentityKind, IssueEvent, IssuePhase,
                                                          IssueState, LinkKind, LinkState, LockKind, LockState,
                                                          Snapshot)
from custom_components.hybrid_inverter.core.types import (Instant, IssueKind, LinkError, LockReason,
                                                          SupportLevel)
from tests.support.builders import START, make_ctx, make_snapshot, make_state
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE

ENTRY = "01JENTRY"
KYIV = timezone(timedelta(hours=2))
UP, DOWN = LinkState(LinkKind.UP), LinkState(LinkKind.DOWN, last_error=LinkError.TIMEOUT)


def at(seconds: float) -> Instant:
    """START plus `seconds`."""
    return Instant(START.mono + seconds, START.wall + seconds)


def healthy(**over: Any):
    """A state with LINK up and the identity confirmed."""
    base = make_state(MINI_PROFILE, link=UP)
    return replace(base, identity=replace(base.identity, kind=IdentityKind.CONFIRMED), **over)


def evaluate(snapshots: list[tuple[float, Snapshot]], ctx=None):
    """desired_issues over a timed series of snapshots; the specs of the last evaluation."""
    ctx = ctx or make_ctx(MINI_PROFILE)
    states: Any = {}
    specs: tuple[issues.IssueSpec, ...] = ()
    for seconds, snap in snapshots:
        states, specs = issues.desired_issues(snap, states, ctx, ENTRY, at(seconds))
    return {spec.issue_id: spec for spec in specs}


def once(state, seconds: float = 0.0, ctx=None):
    """The desired specs of one evaluation."""
    return evaluate([(seconds, make_snapshot(state))], ctx)


# ---------------------------------------------------------------- link_down

def test_link_down_opens_after_600_s() -> None:
    """LINK down is held 600 s, then `link_down_<cause>` by the last error: a warning, informational."""
    down = make_snapshot(healthy(link=DOWN))
    assert evaluate([(0, down), (599, down)]) == {}
    found = evaluate([(0, down), (300, down), (600, down)])
    spec = found[f"link_down_{ENTRY}"]
    assert (spec.kind, spec.translation_key, spec.severity, spec.fixable, dict(spec.placeholders), dict(spec.data)) \
        == (IssueKind.LINK_DOWN, "link_down_no_answer", "warning", False, {}, {})
    assert evaluate([(0, down), (600, down), (601, make_snapshot(healthy()))]) == {}


@pytest.mark.parametrize(("error", "variant", "hold"), [
    (LinkError.TIMEOUT, "no_answer", 600), (LinkError.PROTOCOL, "no_answer", 600), (LinkError.UNKNOWN, "no_answer", 600),
    (None, "no_answer", 600), (LinkError.CONNECTION, "cannot_connect", 600), (LinkError.CLOSED, "cannot_connect", 600),
    (LinkError.PORT_ACCESS, "cannot_connect", 600), (LinkError.CONFLICT, "cannot_connect", 600),
    (LinkError.PORT_MISSING, "port_missing", 600), (LinkError.PORT_BUSY, "port_busy", 120)])
def test_the_link_down_variant_and_its_hold(error: LinkError | None, variant: str, hold: float) -> None:
    """The variant follows LINK's last error; a busy port is reported after 120 s, the rest after 600 s."""
    down = make_snapshot(healthy(link=LinkState(LinkKind.DOWN, last_error=error)))
    assert evaluate([(0, down), (hold - 1, down)]) == {}
    assert evaluate([(0, down), (hold, down)])[f"link_down_{ENTRY}"].translation_key == f"link_down_{variant}"


@pytest.mark.parametrize("kind", [IdentityKind.UNVERIFIED, IdentityKind.SUSPECT])
def test_an_identity_that_never_reads_while_link_is_up(kind: IdentityKind) -> None:
    """Replies arrive but the identity stays unverified or suspect for 600 s: link_down_identity_unreadable."""
    base = healthy()
    stuck = make_snapshot(replace(base, identity=replace(base.identity, kind=kind)))
    assert evaluate([(0, stuck), (599, stuck)]) == {}
    assert evaluate([(0, stuck), (600, stuck)])[f"link_down_{ENTRY}"].translation_key == \
        "link_down_identity_unreadable"
    degraded = make_snapshot(replace(stuck.state, link=LinkState(LinkKind.DEGRADED)))
    assert evaluate([(0, degraded), (900, degraded)]) == {}
    assert evaluate([(0, stuck), (600, stuck), (601, make_snapshot(base))]) == {}


def test_the_hold_runs_on_across_a_variant_change() -> None:
    """One issue id: the condition stays true from unreadable identity to link down, so the hold is not reset."""
    base = healthy()
    stuck = make_snapshot(replace(base, identity=replace(base.identity, kind=IdentityKind.UNVERIFIED)))
    down = make_snapshot(replace(stuck.state, link=DOWN))
    assert evaluate([(0, stuck), (400, down), (600, down)])[f"link_down_{ENTRY}"].translation_key == \
        "link_down_no_answer"


# ---------------------------------------------------------------- identity, support

def test_identity_changed_opens_at_once_with_masked_serials() -> None:
    """IDENTITY mismatch: an error, the stored and the read serial (last 4) and model codes."""
    other = Identity("OTHER99977", MappingProxyType({"model_code": 77, "rated_power_w": 5000}))
    base = healthy()
    state = replace(base, identity=replace(base.identity, kind=IdentityKind.MISMATCH, observed=other))
    spec = once(state)[f"identity_changed_{ENTRY}"]
    assert (spec.translation_key, spec.severity, spec.fixable) == ("identity_changed", "error", False)
    assert dict(spec.placeholders) == {"expected_serial": "…0001", "expected_model": "42",
                                       "observed_serial": "…9977", "observed_model": "77"}
    unknown = replace(base, identity=replace(base.identity, kind=IdentityKind.MISMATCH, observed=None))
    assert once(unknown)[f"identity_changed_{ENTRY}"].placeholders["observed_serial"] == "—"
    assert MINI_IDENTITY.serial.endswith("0001")


@pytest.mark.parametrize(("support", "wanted"), [
    (SupportLevel.UNSUPPORTED, {"unsupported_model"}), (SupportLevel.EXPERIMENTAL, {"experimental_model"}),
    (SupportLevel.MONITOR, set()), (SupportLevel.FULL, set())])
def test_the_support_issues(support: SupportLevel, wanted: set[str]) -> None:
    """An entry added for diagnostics, or an experimental profile, has its warning from the first evaluation."""
    found = once(healthy(), ctx=make_ctx(MINI_PROFILE, support=support))
    assert {spec.translation_key for spec in found.values()} == wanted
    assert all(spec.severity == "warning" and not spec.fixable and spec.issue_id == f"{spec.kind}_{ENTRY}"
               for spec in found.values())


# ---------------------------------------------------------------- setting_locked

@pytest.mark.parametrize(("reason", "severity"), [(LockReason.MISMATCH, "error"), (LockReason.UNCONFIRMED, "error"),
                                                  (LockReason.REJECTED, "warning")])
def test_a_locked_setting_is_a_fixable_issue(reason: LockReason, severity: str) -> None:
    """setting_locked_<reason>: fixable, with the setting key, the requested and read values and the program."""
    locks = {**make_state(MINI_PROFILE).locks,
             "max_ac_charge_current": LockState(LockKind.LOCKED, reason, START.wall, 300, 250)}
    spec = once(healthy(locks=locks))[f"setting_locked_{ENTRY}_max_ac_charge_current"]
    assert (spec.kind, spec.translation_key, spec.severity, spec.fixable) == (
        IssueKind.SETTING_LOCKED, f"setting_locked_{reason}", severity, True)
    assert dict(spec.placeholders) == {"setting": "max_ac_charge_current", "requested": "30.0", "observed": "25.0",
                                       "program": "11"}
    assert dict(spec.data) == {"entry_id": ENTRY, "key": "max_ac_charge_current"}


def test_lock_placeholders_without_a_reading_or_a_program() -> None:
    """An unconfirmed write has no read value, and a setting without an LCD program shows «—»."""
    locks = {**make_state(MINI_PROFILE).locks,
             "bulk_charge_voltage": LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, START.wall, 288, None)}
    spec = once(healthy(locks=locks))[f"setting_locked_{ENTRY}_bulk_charge_voltage"]
    assert dict(spec.placeholders) == {"setting": "bulk_charge_voltage", "requested": "28.8", "observed": "—",
                                       "program": "—"}


def test_locked_iff_the_issue_is_desired_along_a_walk() -> None:
    """INV5 on every evaluation of a seeded walk of locks and unlocks."""
    rng = random.Random(5)
    ctx, keys = make_ctx(MINI_PROFILE), sorted(make_state(MINI_PROFILE).locks)
    locks = dict(make_state(MINI_PROFILE).locks)
    states: Any = {}
    for step in range(400):
        key = rng.choice(keys)
        locks[key] = (LockState(LockKind.LOCKED, rng.choice(list(LockReason)), START.wall, 1, 2)
                      if rng.random() < 0.5 else LockState(LockKind.UNLOCKED))
        snap = make_snapshot(healthy(locks=locks))
        states, specs = issues.desired_issues(snap, states, ctx, ENTRY, at(step))
        locked = {k for k, lock in locks.items() if lock.kind == LockKind.LOCKED}
        assert {s.data["key"] for s in specs if s.kind == IssueKind.SETTING_LOCKED} == locked, step


# ---------------------------------------------------------------- write_budget_exhausted

def test_the_write_budget_issue_while_the_24_h_count_reaches_the_limit() -> None:
    """Open while the writes of the last 24 h reach the daily limit; {retry_at} is local HH:MM in ctx.tz."""
    ctx = make_ctx(MINI_PROFILE, write_daily_limit=3, tz=KYIV)
    stamps = (START.wall - 80_000, START.wall - 3_600, START.wall - 60)
    spec = once(healthy(budget=Budget(stamps)), ctx=ctx)[f"write_budget_exhausted_{ENTRY}"]
    retry = datetime.fromtimestamp(stamps[0] + 86_400, KYIV).strftime("%H:%M")
    assert (spec.translation_key, spec.severity, spec.fixable) == ("write_budget_exhausted", "warning", False)
    assert dict(spec.placeholders) == {"limit": "3", "retry_at": retry}
    assert retry != datetime.fromtimestamp(stamps[0] + 86_400, timezone.utc).strftime("%H:%M")
    assert once(healthy(budget=Budget(stamps[1:])), ctx=ctx) == {}
    assert once(healthy(budget=Budget((START.wall - 90_000, *stamps[1:]))), ctx=ctx) == {}


def test_a_healthy_entry_has_no_issue_and_every_rule_is_stepped() -> None:
    """Nothing is desired on a healthy FULL entry; the states cover every rule and the input is not changed."""
    snap = make_snapshot(healthy())
    before: dict[str, IssueState] = {}
    states, specs = issues.desired_issues(snap, before, make_ctx(MINI_PROFILE), ENTRY, START)
    assert specs == () and before == {}
    assert set(states) == {f"{kind}_{ENTRY}" for kind in ("link_down", "identity_changed", "unsupported_model",
                                                          "experimental_model", "write_budget_exhausted")} | {
        f"setting_locked_{ENTRY}_{key}" for key in snap.state.locks}
    assert all(state.kind == "clear" for state in states.values())


# ---------------------------------------------------------------- ISSUE walks (DEVELOPING §6.1)

@pytest.mark.parametrize("seed", range(200))
def test_issue_walk(seed: int) -> None:
    """ISSUE opens exactly when its condition has held for the hold time, and clears as soon as it fails."""
    rng = random.Random(seed)
    hold = rng.choice((0.0, 120.0, 600.0))
    state, now, run_start = IssueState(IssuePhase.CLEAR), 0.0, None
    for step in range(2_000):
        now += rng.choice((0.0, 1.0, 5.0, 60.0, 300.0))
        cond = rng.random() < 0.8
        run_start = (run_start if run_start is not None else now) if cond else None
        state = issues.ISSUE_EXEC.step(state, IssueEvent("eval", cond, hold), at(now)).state
        expected = "open" if cond and now - run_start >= hold else "holding" if cond else "clear"
        assert state.kind == expected, f"seed {seed} step {step}"
