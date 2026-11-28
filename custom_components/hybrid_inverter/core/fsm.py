"""The FSM kernel: machines as data and the stepping interpreter, which is all the runtime runs.

Outside the runtime, `tools/fsm_check.py` proves the tables sound (C1-C9), `tools/gen_fsm_docs.py` renders docs/fsm,
and `tests/support/fsm_coverage.py` checks each executable's bindings and witnesses."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

ELSE = "else"                            # the guard of an unguarded edge, the last of its group


@dataclass(frozen=True, slots=True)
class Edge:
    """One table row: `source` x `event` goes to `target` when `guard` holds (`else`: unguarded, last of its group)."""

    id: str
    source: str
    event: str
    target: str
    guard: str = ELSE
    effects: tuple[str, ...] = ()        # the effect kinds (class names) the update may emit
    flags: frozenset[str] = frozenset()  # ignore | variant | user | auto


@dataclass(frozen=True, slots=True)
class Machine:
    """A state machine as data; `check(machine) == ()` (tools/fsm_check.py) proves it sound."""

    name: str
    kind: Literal["flow", "dag", "cyclic"]
    states: tuple[str, ...]
    initial: frozenset[str]
    rest: frozenset[str]                 # may be held indefinitely
    terminal: frozenset[str]             # no outgoing edge
    home: frozenset[str]                 # cyclic: reachable from every non-terminal state
    events: tuple[str, ...]
    alphabet: Mapping[str, tuple[str, ...]]   # per-state accepted events; a state without an entry accepts every event
    kinds: Mapping[str, str]             # flows: the step kind of every non-terminal state
    lifecycle: frozenset[str]            # events that never count as progress
    edges: tuple[Edge, ...]

    def accepted(self, state: str) -> tuple[str, ...]:
        """The events `state` accepts: its alphabet entry, else every event of the machine."""
        return self.alphabet.get(state, self.events)


@dataclass(frozen=True, slots=True)
class Step[S]:
    """The outcome of one step: the new state, the effects of its update and the edge taken."""

    state: S
    effects: tuple[Any, ...]
    edge: str


class FsmError(Exception):
    """No edge matches, a binding is missing, or an update left the table."""


@dataclass(frozen=True, slots=True)
class Executable[S, E, C]:
    """A machine bound to guard predicates (by name) and updates (by edge id)."""

    machine: Machine
    guards: Mapping[str, Callable[[S, E, C], bool]]
    updates: Mapping[str, Callable[[S, E, C], tuple[S, tuple[Any, ...]]]]

    def step(self, state: S, event: E, ctx: C) -> Step[S]:
        """Take the first edge of (state.kind, event.kind) in table order whose guard holds."""
        source, name = state.kind, event.kind  # type: ignore[attr-defined]
        machine = self.machine.name
        for edge in self.machine.edges:
            if edge.source != source or edge.event != name:
                continue
            if edge.guard != ELSE:
                guard = self.guards.get(edge.guard)
                if guard is None:
                    raise FsmError(f"{machine} {edge.id}: guard {edge.guard} is not bound")
                if not guard(state, event, ctx):
                    continue
            if "ignore" in edge.flags:
                return Step(state, (), edge.id)
            update = self.updates.get(edge.id)
            if update is None:
                raise FsmError(f"{machine} {edge.id}: no update")
            new, effects = update(state, event, ctx)
            if new.kind != edge.target:  # type: ignore[attr-defined]
                raise FsmError(f"{machine} {edge.id}: the update gave {new.kind}, the table says {edge.target}")
            return Step(new, tuple(effects), edge.id)
        raise FsmError(f"{machine}: no edge for {source} x {name}")
