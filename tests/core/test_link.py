"""LINK: every row of DEVELOPING §6.2, the wedged guard (L9 only with a silent endpoint) and the logs."""
from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.effects import Log, RecycleLink
from custom_components.hybrid_inverter.core.link import LINK_EXEC, link_step
from custom_components.hybrid_inverter.core.state import LinkEvent, LinkKind, LinkState
from custom_components.hybrid_inverter.core.types import Instant, LinkError

T = Instant(5_000.0, 1_795_800_000.0)
OK = LinkEvent("ok")
TIMEOUT = LinkEvent("fail", LinkError.TIMEOUT)
SILENT = LinkEvent("fail", LinkError.TIMEOUT, endpoint_silent=True)
MISSING = LinkEvent("fail", LinkError.PORT_MISSING)
FIELDS = [field.name for field in dataclasses.fields(LinkState)]


def expect(before: LinkState, event: LinkEvent, edge: str, **after: Any) -> tuple[object, ...]:
    """link_step takes `edge` and changes exactly the fields in `after`; returns the effects."""
    assert LINK_EXEC.step(before, event, T).edge == edge
    new, effects = link_step(before, event, T)
    changed = {name: getattr(new, name) for name in FIELDS if getattr(new, name) != getattr(before, name)}
    assert changed == after
    return effects


def test_l1_idle_ok_starts_the_first_session() -> None:
    assert expect(LinkState(LinkKind.IDLE), OK, "L1", kind=LinkKind.UP, session=1, since=T) == ()


def test_l2_idle_fail_is_down_at_once() -> None:
    effects = expect(LinkState(LinkKind.IDLE), TIMEOUT, "L2", kind=LinkKind.DOWN, failures=1,
                     last_error=LinkError.TIMEOUT)
    assert effects == (Log("warning", "link_down", {"error": "timeout", "session": 0}),)


def test_l3_up_ok_clears_the_timeouts() -> None:
    assert expect(LinkState(LinkKind.UP, timeouts=2, session=1), OK, "L3", timeouts=0) == ()


@pytest.mark.parametrize("event, timeouts", [(TIMEOUT, 1), (MISSING, 0)])
def test_l4_up_fail_degrades(event: LinkEvent, timeouts: int) -> None:
    before = LinkState(LinkKind.UP, session=1)
    fields = {"kind": LinkKind.DEGRADED, "failures": 1, "last_error": event.error}
    assert expect(before, event, "L4", **fields, **({"timeouts": timeouts} if timeouts else {})) == ()


def test_l5_degraded_ok_is_up_in_the_same_session() -> None:
    before = LinkState(LinkKind.DEGRADED, failures=2, timeouts=2, session=4, last_error=LinkError.TIMEOUT)
    assert expect(before, OK, "L5", kind=LinkKind.UP, failures=0, timeouts=0) == ()


def test_l6_the_third_failure_is_down() -> None:
    before = LinkState(LinkKind.DEGRADED, failures=2, timeouts=2, session=1, last_error=LinkError.TIMEOUT)
    effects = expect(before, MISSING, "L6", kind=LinkKind.DOWN, failures=3, last_error=LinkError.PORT_MISSING)
    assert effects == (Log("warning", "link_down", {"error": "port_missing", "session": 1}),)


@pytest.mark.parametrize("event, timeouts", [(TIMEOUT, 2), (MISSING, 1)])
def test_l7_degraded_fail_counts(event: LinkEvent, timeouts: int) -> None:
    before = LinkState(LinkKind.DEGRADED, failures=1, timeouts=1, session=1, last_error=LinkError.CONNECTION)
    fields: dict[str, Any] = {"failures": 2, "last_error": event.error}
    if timeouts != 1:
        fields["timeouts"] = timeouts
    assert expect(before, event, "L7", **fields) == ()


def test_l8_down_ok_starts_a_new_session() -> None:
    before = LinkState(LinkKind.DOWN, failures=7, timeouts=4, session=2, since=Instant(1.0, 1.0),
                       last_error=LinkError.TIMEOUT)
    effects = expect(before, OK, "L8", kind=LinkKind.UP, failures=0, timeouts=0, session=3, since=T)
    assert effects == (Log("info", "link_restored", {"error": "timeout", "session": 3}),)


def test_l9_recycles_a_wedged_link_only_when_the_endpoint_is_silent() -> None:
    before = LinkState(LinkKind.DOWN, failures=5, timeouts=3, session=1, last_error=LinkError.TIMEOUT)
    assert expect(before, SILENT, "L9", last_recycle_mono=T.mono, timeouts=0) == (RecycleLink(),)
    assert LINK_EXEC.step(before, TIMEOUT, T).edge == "L10"                  # a neighbour still gets replies


@pytest.mark.parametrize("timeouts, last_recycle, edge", [
    (2, None, "L10"),                       # fewer than three timeouts
    (3, T.mono - 299.0, "L10"),             # recycled less than 300 s ago
    (3, T.mono - 300.0, "L9"),
    (3, None, "L9"),
])
def test_the_wedged_guard(timeouts: int, last_recycle: float | None, edge: str) -> None:
    before = LinkState(LinkKind.DOWN, failures=5, timeouts=timeouts, last_recycle_mono=last_recycle)
    assert LINK_EXEC.step(before, SILENT, T).edge == edge


@pytest.mark.parametrize("event, timeouts", [(TIMEOUT, 2), (MISSING, 1)])
def test_l10_down_fail_counts(event: LinkEvent, timeouts: int) -> None:
    before = LinkState(LinkKind.DOWN, failures=5, timeouts=1, last_error=LinkError.CONNECTION)
    fields: dict[str, Any] = {"failures": 6, "last_error": event.error}
    if timeouts != 1:
        fields["timeouts"] = timeouts
    assert expect(before, event, "L10", **fields) == ()


def test_one_ok_reaches_up_from_every_state() -> None:
    for kind in LinkKind:
        assert link_step(LinkState(kind), OK, T)[0].kind == LinkKind.UP


def test_three_failed_cycles_take_an_up_link_down() -> None:
    state = LinkState(LinkKind.UP, session=1)
    kinds = []
    for _ in range(3):
        state, _ = link_step(state, TIMEOUT, T)
        kinds.append(state.kind)
    assert kinds == [LinkKind.DEGRADED, LinkKind.DEGRADED, LinkKind.DOWN]
