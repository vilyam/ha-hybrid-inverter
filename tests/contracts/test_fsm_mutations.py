"""The checker is itself tested: each structural mutant of a sound table is rejected by exactly the clause it breaks.

A mutant is rejected only when `check` (tools/fsm_check.py) returns its expected message and no other message of the
same property, so deleting that clause from the checker makes the mutant pass (and this test fail).
"""
from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from custom_components.hybrid_inverter.core import fsm, tables

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "fsm_check.py"
CHECKER = runpy.run_path(str(TOOL))       # the tool owns the checker and its mutants; loaded by path, not as `tools`
check, MUTANTS = CHECKER["check"], CHECKER["mutants"]()
IDS = [f"m{number}" for number, *_ in MUTANTS]


def test_thirteen_mutants_cover_every_property() -> None:
    assert [number for number, *_ in MUTANTS] == list(range(1, 14))
    assert {prop for _, _, prop, _, _ in MUTANTS} == {f"C{n}" for n in range(1, 10)}
    assert all(expected.startswith(f"{prop} ") for _, _, prop, expected, _ in MUTANTS)


@pytest.mark.parametrize("number, description, prop, expected, machine", MUTANTS, ids=IDS)
def test_mutant_is_rejected_by_exactly_its_clause(number: int, description: str, prop: str, expected: str,
                                                  machine: fsm.Machine) -> None:
    problems = check(machine)
    assert [p for p in problems if p.startswith(f"{prop} ")] == [expected], (description, problems)


@pytest.mark.parametrize("number, description, prop, expected, machine", MUTANTS, ids=IDS)
def test_mutant_comes_from_a_sound_table(number: int, description: str, prop: str, expected: str,
                                         machine: fsm.Machine) -> None:
    original = getattr(tables, machine.name)
    assert check(original) == ()
    assert machine != original


def test_fsm_check_tool() -> None:
    run = subprocess.run([sys.executable, "-B", str(TOOL)], capture_output=True, text=True, cwd=ROOT.parent,
                         timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    lines = run.stdout.splitlines()
    assert lines[-1] == f"{len(tables.MACHINES)} machines OK, {len(MUTANTS)} mutants rejected"
    for number, _, _, expected, _ in MUTANTS:
        assert any(line.startswith(f"mutant {number:2d} ") and line.endswith(f"rejected, {expected}")
                   for line in lines), number
