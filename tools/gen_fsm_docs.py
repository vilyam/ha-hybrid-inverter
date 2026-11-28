"""Write docs/fsm/<machine>.md from the tables of core/tables.py, or compare them with --check.

Usage: python tools/gen_fsm_docs.py [--check]   (--check exits 1 when a page is stale, missing or extra)
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path

if __name__ == "__main__":
    from _core import bootstrap
    bootstrap()

from custom_components.hybrid_inverter.core import tables  # noqa: E402
from custom_components.hybrid_inverter.core.fsm import ELSE, Edge, Machine  # noqa: E402

DOCS = Path(__file__).resolve().parents[1] / "docs" / "fsm"


# ---------------------------------------------------------------- the page of one machine

def _names(values: Iterable[str]) -> str:
    text = ", ".join(f"`{v}`" for v in values)
    return text or "—"


def _ordered(m: Machine, group: frozenset[str]) -> list[str]:
    return [s for s in m.states if s in group]


def _guard_cell(m: Machine, e: Edge) -> str:
    if e.guard != ELSE:
        return f"`{e.guard}`"
    alone = sum(1 for x in m.edges if x.source == e.source and x.event == e.event) == 1
    return "—" if alone else "else"


def _label(e: Edge) -> str:
    text = e.id if e.id.endswith(f".{e.event}") else f"{e.id} {e.event}"
    return text if e.guard == ELSE else f"{text} ({e.guard})"


def to_markdown(machine: Machine) -> str:
    """Render a machine as a Markdown page: its classes, states, edges and a Mermaid diagram."""
    m = machine
    declared = bool(m.alphabet)
    lines = [
        f"# {m.name}", "",
        "_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`;"
        " do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds"
        " its guards and updates (`core.fsm.Executable`)._", "",
        "| Property | Value |", "|---|---|",
        f"| Kind | {m.kind} |",
        f"| Initial | {_names(_ordered(m, m.initial))} |",
        f"| Rest | {_names(_ordered(m, m.rest))} |",
        f"| Home | {_names(_ordered(m, m.home))} |",
        f"| Terminal | {_names(_ordered(m, m.terminal))} |",
        f"| Events | {_names(m.events)} |",
        f"| Lifecycle events | {_names(e for e in m.events if e in m.lifecycle)} |",
        "", "## States", "",
    ]
    header = ["State", "Class"] + (["Step kind"] if m.kinds else []) + (["Alphabet"] if declared else [])
    lines += ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for s in m.states:
        classes = [c for c, group in (("initial", m.initial), ("rest", m.rest), ("home", m.home),
                                      ("terminal", m.terminal)) if s in group]
        row = [f"`{s}`", ", ".join(classes) or "—"]
        if m.kinds:
            row.append(m.kinds.get(s, "—"))
        if declared:
            row.append("—" if s in m.terminal else _names(m.accepted(s)))
        lines.append("| " + " | ".join(row) + " |")
    lines += ["", "## Edges", "", "| Edge | From | Event | Guard | To | Effects | Flags |",
              "|---|---|---|---|---|---|---|"]
    for e in m.edges:
        flags = ", ".join(f for f in ("ignore", "variant", "user", "auto") if f in e.flags) or "—"
        lines.append(f"| {e.id} | `{e.source}` | `{e.event}` | {_guard_cell(m, e)} | `{e.target}` | "
                     f"{', '.join(e.effects) or '—'} | {flags} |")
    arrows: dict[tuple[str, str], list[str]] = {}
    for e in m.edges:
        if "ignore" not in e.flags:
            arrows.setdefault((e.source, e.target), []).append(_label(e))
    lines += ["", "## Diagram", "", "Self-loops flagged `ignore` are left out.", "", "```mermaid", "stateDiagram-v2"]
    lines += [f"    [*] --> {s}" for s in _ordered(m, m.initial)]
    lines += [f"    {u} --> {v}: {', '.join(labels)}" for (u, v), labels in arrows.items()]
    lines += [f"    {s} --> [*]" for s in _ordered(m, m.terminal)]
    lines += ["```", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- the pages

def pages() -> dict[str, str]:
    """Return every generated page by file name."""
    return {f"{m.name.lower()}.md": to_markdown(m) for m in tables.MACHINES}


def main(argv: list[str] | None = None) -> int:
    """Write the pages, or with --check report the stale ones; return 1 when --check finds any."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    check = parser.parse_args(argv).check
    wanted = pages()
    present = {p.name for p in DOCS.glob("*.md")} if DOCS.is_dir() else set()
    stale = sorted(name for name, text in wanted.items()
                   if not (DOCS / name).is_file() or (DOCS / name).read_text(encoding="utf-8") != text)
    extra = sorted(present - set(wanted))
    if check:
        for name in stale:
            print(f"stale: docs/fsm/{name}")
        for name in extra:
            print(f"extra: docs/fsm/{name} (no machine of that name)")
        if stale or extra:
            print("run: python tools/gen_fsm_docs.py")
            return 1
        print(f"docs/fsm: {len(wanted)} pages up to date")
        return 0
    DOCS.mkdir(parents=True, exist_ok=True)
    for name in stale:
        (DOCS / name).write_text(wanted[name], encoding="utf-8")
    for name in extra:
        (DOCS / name).unlink()
    print(f"docs/fsm: {len(stale)} written, {len(extra)} removed, {len(wanted) - len(stale)} unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
