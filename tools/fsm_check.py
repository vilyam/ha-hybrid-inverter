"""The C1-C9 checker of the state machines of core/tables.py, run on every machine and proven by thirteen mutants.

Usage: python tools/fsm_check.py        (exit 0 when every machine is sound and every mutant is rejected)

`check(machine)` returns every violated property, each message starting with its id. A mutant counts as rejected
only when `check` returns its expected message, the one clause of its property that the mutation breaks; every
other clause of that property must stay silent, so no clause hides behind another.
"""
from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable, Iterable

if __name__ == "__main__":
    from _core import bootstrap
    bootstrap()

from custom_components.hybrid_inverter.core import tables  # noqa: E402
from custom_components.hybrid_inverter.core.fsm import ELSE, Edge, Machine  # noqa: E402

_FLAGS = frozenset({"ignore", "variant", "user", "auto"})
_STEP_KINDS = frozenset({"menu", "form", "progress", "result"})
_MACHINE_KINDS = frozenset({"flow", "dag", "cyclic"})


# ---------------------------------------------------------------- graph helpers

def _reach(m: Machine, start: Iterable[str], *, operational: bool) -> set[str]:
    seen = set(start)
    todo = list(seen)
    while todo:
        state = todo.pop()
        for e in m.edges:
            if e.source == state and e.target not in seen and not (operational and e.event in m.lifecycle):
                seen.add(e.target)
                todo.append(e.target)
    return seen


def _back_edges(order: Iterable[str], pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    adjacent: dict[str, list[str]] = {}
    for u, v in pairs:
        adjacent.setdefault(u, []).append(v)
    colour: dict[str, int] = {}
    found: list[tuple[str, str]] = []

    def visit(u: str) -> None:
        colour[u] = 1
        for v in adjacent.get(u, ()):
            if colour.get(v) == 1 and (u, v) not in found:
                found.append((u, v))
            elif v not in colour:
                visit(v)
        colour[u] = 2

    for u in (*order, *adjacent):
        if u not in colour:
            visit(u)
    return found


# ---------------------------------------------------------------- C1-C9

def _c1(m: Machine) -> list[str]:
    out: list[str] = []
    p = f"C1 {m.name}:"
    if m.kind not in _MACHINE_KINDS:
        out.append(f"{p} unknown machine kind {m.kind}")
    for label, names in (("state", m.states), ("event", m.events)):
        out += [f"{p} duplicate {label} {n}" for n in dict.fromkeys(n for n in names if names.count(n) > 1)]
    states, events = set(m.states), set(m.events)
    if not m.initial:
        out.append(f"{p} no initial state")
    for label, group in (("initial", m.initial), ("rest", m.rest), ("terminal", m.terminal), ("home", m.home),
                         ("alphabet", m.alphabet), ("kinds", m.kinds)):
        out += [f"{p} {label} names the unknown state {s}" for s in sorted(set(group) - states)]
    out += [f"{p} lifecycle names the unknown event {e}" for e in sorted(m.lifecycle - events)]
    for state, accepted in m.alphabet.items():
        out += [f"{p} the alphabet of {state} names the unknown event {e}" for e in accepted if e not in events]
    out += [f"{p} {s} has the unknown step kind {k}" for s, k in m.kinds.items() if k not in _STEP_KINDS]
    for s in m.states:
        if s in m.terminal:
            continue
        if m.kind in ("flow", "dag") and s not in m.alphabet:
            out.append(f"{p} {s} declares no alphabet")
        if m.kind == "flow" and s not in m.kinds:
            out.append(f"{p} {s} declares no step kind")
    seen: set[str] = set()
    for e in m.edges:
        if e.id in seen:
            out.append(f"{p} duplicate edge id {e.id}")
        seen.add(e.id)
        if e.source not in states or e.target not in states:
            out.append(f"{p} {e.id} names an unknown state")
        if e.event not in events:
            out.append(f"{p} {e.id} names the unknown event {e.event}")
        if not e.guard:
            out.append(f"{p} {e.id} has an empty guard")
        out += [f"{p} {e.id} has the unknown flag {f}" for f in sorted(e.flags - _FLAGS)]
        if {"ignore", "variant"} <= e.flags:
            out.append(f"{p} {e.id} is flagged both ignore and variant")
        if "ignore" in e.flags and e.effects:
            out.append(f"{p} {e.id} is flagged ignore but lists effects")
        for flag in ("ignore", "variant"):
            if flag in e.flags and e.source != e.target:
                out.append(f"{p} {e.id} is flagged {flag} but is not a self-loop")
    return out


def _c2(m: Machine) -> list[str]:
    return [f"C2 {m.name}: {e.id} leaves the terminal state {e.source}" for e in m.edges if e.source in m.terminal]


def _c3(m: Machine) -> list[str]:
    out: list[str] = []
    p = f"C3 {m.name}:"
    for s in m.states:
        if s in m.terminal:
            continue
        accepted = m.accepted(s)
        for event in accepted:
            group = [e for e in m.edges if e.source == s and e.event == event]
            if not group:
                out.append(f"{p} {s} x {event} has no edge")
                continue
            if group[-1].guard != ELSE:
                out.append(f"{p} {s} x {event} does not end with else ({group[-1].id})")
            out += [f"{p} {s} x {event} has else before the end of its group ({e.id})"
                    for e in group[:-1] if e.guard == ELSE]
            guards = [e.guard for e in group if e.guard != ELSE]
            out += [f"{p} {s} x {event} repeats the guard {g}" for g in dict.fromkeys(guards) if guards.count(g) > 1]
        out += [f"{p} {e.id} uses {e.event}, outside the alphabet of {s}"
                for e in m.edges if e.source == s and e.event not in accepted]
    return out


def _c4(m: Machine) -> list[str]:
    reached = _reach(m, m.initial, operational=False)
    return [f"C4 {m.name}: {s} is unreachable" for s in m.states if s not in reached]


def _c5(m: Machine) -> list[str]:
    goal = m.rest | m.terminal
    return [f"C5 {m.name}: {s} cannot reach a rest or terminal state" for s in m.states
            if s not in goal and not _reach(m, {s}, operational=True) & goal]


def _c6(m: Machine) -> list[str]:
    out = [f"C6 {m.name}: {e.id} is a self-loop flagged neither ignore nor variant"
           for e in m.edges if e.source == e.target and not {"ignore", "variant"} & e.flags]
    pairs = [(e.source, e.target) for e in m.edges if e.source != e.target]
    out += [f"C6 {m.name}: cycle through {u} -> {v}" for u, v in _back_edges(m.states, pairs)]
    out += [f"C6 {m.name}: {s} cannot reach a terminal state" for s in m.states
            if s not in m.terminal and not _reach(m, {s}, operational=True) & m.terminal]
    return out


def _c7(m: Machine) -> list[str]:
    # "at least two exits" follows from one close exit plus one other exit, and "the auto edges form a DAG"
    # follows from "every cycle has a user edge" (an auto cycle has none), so each is checked once
    out: list[str] = []
    p = f"C7 {m.name}:"
    for s in m.states:
        if s in m.terminal:
            continue
        exits = [e for e in m.edges if e.source == s]
        if not any(e.event in m.lifecycle for e in exits):
            out.append(f"{p} {s} has no close (lifecycle) exit")
        if not any(e.event not in m.lifecycle for e in exits):
            out.append(f"{p} {s} has no exit other than close")
    for e in m.edges:
        kind = m.kinds.get(e.source)
        if e.event in m.lifecycle or kind is None:
            continue
        want = "user" if kind in ("menu", "form") else "auto"
        if {"user", "auto"} & e.flags != {want}:
            out.append(f"{p} {e.id} leaves a {kind} state and must be flagged {want} only")
    non_user = [(e.source, e.target) for e in m.edges if "user" not in e.flags]
    out += [f"{p} cycle without a user edge through {u} -> {v}" for u, v in _back_edges(m.states, non_user)]
    return out


def _c8(m: Machine) -> list[str]:
    return [f"C8 {m.name}: {s} cannot reach a home state" for s in m.states
            if s not in m.terminal and not _reach(m, {s}, operational=True) & m.home]


def _c9(m: Machine) -> list[str]:
    out: list[str] = []
    for s in m.states:
        kind = m.kinds.get(s)
        if kind == "progress":
            live = [e for e in m.edges if e.source == s and e.event not in m.lifecycle]
            if len(live) != 1 or "auto" not in live[0].flags or m.kinds.get(live[0].target) != "result":
                out.append(f"C9 {m.name}: progress state {s} must have exactly one auto edge, to a result state")
        elif kind == "result":
            entries = [e for e in m.edges if e.target == s and e.event not in m.lifecycle]
            if not entries or any(m.kinds.get(e.source) != "progress" for e in entries):
                out.append(f"C9 {m.name}: result state {s} must be entered only from a progress state")
    return out


def check(machine: Machine) -> tuple[str, ...]:
    """Return every violated property C1-C9, each message starting with its id; () when the machine is sound."""
    by_kind = {"dag": (_c6,), "flow": (_c7, _c9), "cyclic": (_c8,)}.get(machine.kind, ())
    checks = (_c1, _c2, _c3, _c4, _c5, *by_kind)
    return tuple(problem for check_one in checks for problem in check_one(machine))


# ---------------------------------------------------------------- the mutants that prove the checker

def _edges(m: Machine, change: Callable[[Edge], Edge | None]) -> Machine:
    kept = (change(e) for e in m.edges)
    return dataclasses.replace(m, edges=tuple(e for e in kept if e is not None))


def _self_loop(e: Edge, source: str) -> Edge:
    if e.source != source:
        return e
    return dataclasses.replace(e, target=e.source, flags=e.flags | {"ignore"})


def _drop(*ids: str) -> Callable[[Edge], Edge | None]:
    return lambda e: None if e.id in ids else e


def _retarget(edge_id: str, target: str) -> Callable[[Edge], Edge]:
    return lambda e: dataclasses.replace(e, target=target) if e.id == edge_id else e


def _insert_before(m: Machine, edge_id: str, new: Edge) -> Machine:
    edges = list(m.edges)
    edges.insert(next(i for i, e in enumerate(edges) if e.id == edge_id), new)
    return dataclasses.replace(m, edges=tuple(edges))


def mutants() -> tuple[tuple[int, str, str, str, Machine], ...]:
    """Return the structural mutants as (number, description, property, expected message, machine)."""
    orphan = dataclasses.replace(tables.ISSUE, states=(*tables.ISSUE.states, "orphan"),
                                 edges=(*tables.ISSUE.edges, Edge("Q9", "orphan", "eval", "clear")))
    retry = Edge("O36", "action_result", "done", "action_progress", "retry", flags=frozenset({"auto"}))
    early = Edge("F20", "probe", "probe_done", "form", "early_error", flags=frozenset({"auto"}))
    return (
        (1, "a dead end: the info page only returns to itself", "C5",
         "C5 OPTIONS_FLOW: info cannot reach a rest or terminal state",
         _edges(tables.OPTIONS_FLOW, _retarget("O17", "info"))),
        (2, "a flow state without close: the confirm step cannot be closed", "C7",
         "C7 CONFIG_FLOW: confirm has no close (lifecycle) exit", _edges(tables.CONFIG_FLOW, _drop("F18"))),
        (3, "a cycle in a DAG: a WRITE read-back goes back to the pre-read", "C6",
         "C6 WRITE: cycle through verifying -> pre_reading", _edges(tables.WRITE, _retarget("W18", "pre_reading"))),
        (4, "a guard group without else: a LOCK verdict that no edge takes when not lockable", "C3",
         "C3 LOCK: unlocked x verdict does not end with else (K1)", _edges(tables.LOCK, _drop("K2"))),
        (5, "an unreachable state: an ISSUE state that no edge enters", "C4", "C4 ISSUE: orphan is unreachable",
         orphan),
        (6, "an edge out of a terminal: a confirmed write is checked again", "C2",
         "C2 WRITE: W34 leaves the terminal state confirmed",
         dataclasses.replace(tables.WRITE, edges=(*tables.WRITE.edges, Edge("W34", "confirmed", "check", "refused")))),
        (7, "an automatic flow cycle: an action result restarts its task by itself", "C7",
         "C7 OPTIONS_FLOW: cycle without a user edge through action_result -> action_progress",
         _insert_before(tables.OPTIONS_FLOW, "O24", retry)),
        (8, "a flow state with a single exit: the unlock confirmation can only be closed", "C7",
         "C7 OPTIONS_FLOW: unlock_confirm has no exit other than close", _edges(tables.OPTIONS_FLOW, _drop("O20"))),
        (9, "a lock whose only exit is a lifecycle event", "C8", "C8 LOCK: locked cannot reach a home state",
         dataclasses.replace(tables.LOCK, lifecycle=frozenset({"unlock"}))),
        (10, "an event missing from a state's alphabet: a WRITE being sent has no shutdown edge", "C3",
         "C3 WRITE: sending x shutdown has no edge", _edges(tables.WRITE, _drop("W31"))),
        (11, "an issue that cannot leave holding", "C5", "C5 ISSUE: holding cannot reach a rest or terminal state",
         _edges(tables.ISSUE, lambda e: _self_loop(e, "holding"))),
        (12, "an ignore edge that changes the state", "C1", "C1 LOCK: K3 is flagged ignore but is not a self-loop",
         _edges(tables.LOCK, _retarget("K3", "locked"))),
        (13, "a progress state with an edge to a form: a failed probe returns to the form without its result step",
         "C9", "C9 CONFIG_FLOW: progress state probe must have exactly one auto edge, to a result state",
         _insert_before(tables.CONFIG_FLOW, "F5", early)),
    )


def verdict(prop: str, expected: str, machine: Machine) -> tuple[bool, list[str]]:
    """Whether the checker rejects a mutant with exactly its expected clause, and every message of its property."""
    hits = [p for p in check(machine) if p.startswith(f"{prop} ")]
    return hits == [expected], hits


def main() -> int:
    """Print each machine's check and each mutant's rejection; return 1 on any failure."""
    sound = 0
    for m in tables.MACHINES:
        problems = check(m)
        sound += not problems
        print(f"{m.name:17s} {'OK' if not problems else 'FAIL'} ({len(m.states)} states, {len(m.edges)} edges)")
        for problem in problems:
            print(f"    {problem}")
    rejected = 0
    for number, description, prop, expected, machine in mutants():
        ok, hits = verdict(prop, expected, machine)
        rejected += ok
        print(f"mutant {number:2d} {description}: " + (f"rejected, {expected}" if ok else
                                                         f"MISSED (expected {expected!r}, got {hits})"))
    total, count = len(tables.MACHINES), len(mutants())
    if sound == total and rejected == count:
        print(f"{total} machines OK, {count} mutants rejected")
        return 0
    print(f"{sound} of {total} machines OK, {rejected} of {count} mutants rejected")
    return 1


if __name__ == "__main__":
    sys.exit(main())
