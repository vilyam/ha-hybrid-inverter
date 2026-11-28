"""The binding and witness checks of an `Executable` (DEVELOPING §6.1). Only tests run them, so they live here."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from custom_components.hybrid_inverter.core.fsm import ELSE, Executable


def validate_executable(x: Executable[Any, Any, Any]) -> tuple[str, ...]:
    """Return the binding problems: unbound or unused guards, missing or stray updates; () when complete."""
    m = x.machine
    out: list[str] = []
    for e in m.edges:
        if e.guard != ELSE and e.guard not in x.guards:
            out.append(f"{m.name} {e.id}: guard {e.guard} is not bound")
        if "ignore" in e.flags:
            if e.id in x.updates:
                out.append(f"{m.name} {e.id}: an ignore edge has an update")
        elif e.id not in x.updates:
            out.append(f"{m.name} {e.id}: no update")
    used = {e.guard for e in m.edges}
    out += [f"{m.name}: guard {g} is used by no edge" for g in sorted(set(x.guards) - used)]
    ids = {e.id for e in m.edges}
    out += [f"{m.name}: update for the unknown edge {i}" for i in sorted(set(x.updates) - ids)]
    out += [f"{m.name}: {name} is not callable" for name, fn in (*x.guards.items(), *x.updates.items())
            if not callable(fn)]
    return tuple(out)


def coverage(x: Executable[Any, Any, Any], witnesses: Mapping[str, tuple[Any, Any, Any]]) -> tuple[str, ...]:
    """Return the binding problems plus every edge without a witness (state, event, ctx) that takes exactly it."""
    m = x.machine
    out = list(validate_executable(x))
    ids = [e.id for e in m.edges]
    out += [f"{m.name}: witness for the unknown edge {i}" for i in sorted(set(witnesses) - set(ids))]
    for edge_id in ids:
        if edge_id not in witnesses:
            out.append(f"{m.name} {edge_id}: no witness")
            continue
        state, event, ctx = witnesses[edge_id]
        try:
            taken = x.step(state, event, ctx).edge
        except Exception as err:  # a witness that raises is a coverage problem, reported with the others
            out.append(f"{m.name} {edge_id}: the witness raised {type(err).__name__}: {err}")
            continue
        if taken != edge_id:
            out.append(f"{m.name} {edge_id}: the witness takes {taken}")
    return tuple(out)
