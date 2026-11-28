"""Guard feasibility of every reducer machine (DEVELOPING §6.1): its executable binds exactly the table, and each edge
has a witness that takes it alone and returns exactly the effect kinds the edge declares."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from custom_components.hybrid_inverter.core import fsm, issues, tables, write
from tests.core.witnesses import MACHINES, WRITE
from tests.support.fsm_coverage import coverage, validate_executable

IDS = [machine.name for machine, _, _ in MACHINES]


@pytest.mark.parametrize("machine, executable, witnesses", MACHINES, ids=IDS)
def test_every_edge_has_a_witness(machine: fsm.Machine, executable: fsm.Executable[Any, Any, Any],
                                  witnesses: Mapping[str, tuple[Any, Any, Any]]) -> None:
    assert executable.machine is machine
    assert validate_executable(executable) == ()
    assert coverage(executable, witnesses) == ()
    assert set(witnesses) == {edge.id for edge in machine.edges}


@pytest.mark.parametrize("machine, executable, witnesses", MACHINES, ids=IDS)
def test_each_step_returns_exactly_the_effect_kinds_of_its_edge(
        machine: fsm.Machine, executable: fsm.Executable[Any, Any, Any],
        witnesses: Mapping[str, tuple[Any, Any, Any]]) -> None:
    """No step returns a kind its edge does not list, and no edge lists a kind its update never returns."""
    edges = {edge.id: edge for edge in machine.edges}
    for edge_id, (state, event, ctx) in witnesses.items():
        step = executable.step(state, event, ctx)
        assert step.edge == edge_id
        assert {type(effect).__name__ for effect in step.effects} == set(edges[edge_id].effects), edge_id


def test_issue_exec_binds_exactly_the_table_s_guards() -> None:
    """ISSUE's executable names the table's guards and nothing else (its `else` rows need none)."""
    assert set(issues.ISSUE_EXEC.guards) == {edge.guard for edge in tables.ISSUE.edges} - {"else"}


def test_the_write_witnesses_take_their_edge_through_write_step() -> None:
    """The witnesses are what the shell's `write_step` sees: the adapter gives each its event."""
    for edge_id, (ws, event, wctx) in WRITE.items():
        assert write.write_step(ws, event.input, wctx).edge == edge_id
