"""The FSM kernel and its tooling on tiny hand-made machines: C1-C9 (`tools/fsm_check.py`: sound machines, and one
case per clause with the exact messages it gives), the stepping interpreter (`core/fsm.py`), binding validation and
witness coverage (`tests/support/fsm_coverage.py`) and the page renderer (`tools/gen_fsm_docs.py`)."""
from __future__ import annotations

import dataclasses
import runpy
from pathlib import Path
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core.fsm import Edge, Executable, FsmError, Machine, Step
from tests.support.fsm_coverage import coverage, validate_executable

TOOLS = Path(__file__).resolve().parents[2] / "tools"
check = runpy.run_path(str(TOOLS / "fsm_check.py"))["check"]              # the tools load by path, not as `tools`
to_markdown = runpy.run_path(str(TOOLS / "gen_fsm_docs.py"))["to_markdown"]


def E(id: str, source: str, event: str, target: str, guard: str = "else", *flags: str,
      effects: tuple[str, ...] = ()) -> Edge:
    """An edge with flags given as arguments."""
    return Edge(id, source, event, target, guard, effects, frozenset(flags))


def machine(edges: list[Edge], *, kind: str = "cyclic", states: tuple[str, ...] | None = None,
            initial: tuple[str, ...] = ("a",), rest: tuple[str, ...] = (), terminal: tuple[str, ...] = (),
            home: tuple[str, ...] = (), events: tuple[str, ...] | None = None,
            alphabet: dict[str, tuple[str, ...]] | None = None, kinds: dict[str, str] | None = None,
            lifecycle: tuple[str, ...] = ()) -> Machine:
    """A machine named T; states and events default to those its edges name."""
    states = states or tuple(dict.fromkeys(s for e in edges for s in (e.source, e.target)))
    events = events or tuple(dict.fromkeys(e.event for e in edges))
    return Machine("T", kind, states, frozenset(initial), frozenset(rest),  # type: ignore[arg-type]
                   frozenset(terminal), frozenset(home), events, MappingProxyType(alphabet or {}),
                   MappingProxyType(kinds or {}), frozenset(lifecycle), tuple(edges))


def cyclic() -> Machine:
    """a <-> b; `a` is rest and home."""
    return machine([E("T1", "a", "go", "b"), E("T2", "b", "go", "a")], rest=("a",), home=("a",))


def dag() -> Machine:
    """a -> b (terminal) on `go`, a -> c (terminal) on the lifecycle event `stop`."""
    return machine([E("T1", "a", "go", "b"), E("T2", "a", "stop", "c")], kind="dag", terminal=("b", "c"),
                   alphabet={"a": ("go", "stop")}, lifecycle=("stop",))


_FLOW_KINDS = {"m": "menu", "f": "form", "p": "progress", "r": "result"}
_FLOW_ALPHABET = {"m": ("pick", "close"), "f": ("submit", "close"), "p": ("task_done", "close"), "r": ("done", "close")}


def flow(edges: list[Edge] | None = None, **over) -> Machine:
    """menu -> form (or back to itself on invalid input) -> progress -> result -> done; every state closes."""
    edges = edges if edges is not None else [
        E("T1", "m", "pick", "f", "else", "user"),
        E("T2", "f", "submit", "f", "invalid", "user"),
        E("T3", "f", "submit", "p", "else", "user"),
        E("T4", "p", "task_done", "r", "else", "auto"),
        E("T5", "r", "done", "f", "failed", "auto"),
        E("T6", "r", "done", "end", "else", "auto"),
        *(E(f"T{7 + i}", s, "close", "closed") for i, s in enumerate(_FLOW_KINDS)),
    ]
    args = dict(kind="flow", states=(*_FLOW_KINDS, "end", "closed"), initial=("m",), terminal=("end", "closed"),
                alphabet=_FLOW_ALPHABET, kinds=_FLOW_KINDS, lifecycle=("close",),
                events=("pick", "submit", "task_done", "done", "close"))
    return machine(edges, **{**args, **over})


def replace_edge(m: Machine, edge_id: str, **changes) -> Machine:
    """The machine with one edge changed."""
    return dataclasses.replace(m, edges=tuple(dataclasses.replace(e, **changes) if e.id == edge_id else e
                                              for e in m.edges))


def drop_edges(m: Machine, *ids: str) -> Machine:
    """The machine without the named edges."""
    return dataclasses.replace(m, edges=tuple(e for e in m.edges if e.id not in ids))


@pytest.mark.parametrize("sound", [cyclic, dag, flow], ids=["cyclic", "dag", "flow"])
def test_sound_machines_pass(sound) -> None:
    assert check(sound()) == ()


# ---------------------------------------------------------------- every clause, with its exact messages
#
# Each case breaks one clause and states every message `check` returns. A case whose clause implies another
# property (a flow state left only through close is also a dead end) lists both messages. Deleting any clause of
# the checker therefore fails at least one case.

def before(m: Machine, edge_id: str, *new: Edge) -> Machine:
    """The machine with `new` edges inserted before `edge_id` (a guarded edge goes before the group's else)."""
    edges = list(m.edges)
    at = next(i for i, e in enumerate(edges) if e.id == edge_id)
    return dataclasses.replace(m, edges=(*edges[:at], *new, *edges[at:]))


def flow_with_close_only_state() -> Machine:
    """flow() plus a form `g`, picked from the menu, whose only exit is close."""
    m = before(flow(), "T1", E("T20", "m", "pick", "g", "jump", "user"))
    return dataclasses.replace(m, states=(*m.states, "g"), edges=(*m.edges, E("T21", "g", "close", "closed")),
                               alphabet=MappingProxyType({**_FLOW_ALPHABET, "g": ("close",)}),
                               kinds=MappingProxyType({**_FLOW_KINDS, "g": "form"}))


CASES = {
    # C1 well-formed
    "machine-kind": (lambda: dataclasses.replace(cyclic(), kind="tree"), ("C1 T: unknown machine kind tree",)),
    "duplicate-state": (lambda: dataclasses.replace(cyclic(), states=("a", "b", "a")), ("C1 T: duplicate state a",)),
    "duplicate-event": (lambda: dataclasses.replace(cyclic(), events=("go", "go")), ("C1 T: duplicate event go",)),
    "no-initial": (lambda: machine([], states=(), initial=()), ("C1 T: no initial state",)),
    "class-unknown-state": (lambda: dataclasses.replace(cyclic(), home=frozenset({"a", "zz"})),
                            ("C1 T: home names the unknown state zz",)),
    "lifecycle-unknown-event": (lambda: dataclasses.replace(cyclic(), lifecycle=frozenset({"zz"})),
                                ("C1 T: lifecycle names the unknown event zz",)),
    "alphabet-unknown-event": (lambda: dataclasses.replace(dag(), alphabet=MappingProxyType(
        {"a": ("go", "stop"), "b": ("zz",)})), ("C1 T: the alphabet of b names the unknown event zz",)),
    "unknown-step-kind": (lambda: dataclasses.replace(flow(), kinds=MappingProxyType({**_FLOW_KINDS, "end": "dialog"})),
                          ("C1 T: end has the unknown step kind dialog",)),
    "missing-alphabet": (lambda: dataclasses.replace(dag(), alphabet=MappingProxyType({})),
                         ("C1 T: a declares no alphabet",)),
    "missing-step-kind": (lambda: dataclasses.replace(flow(), kinds=MappingProxyType(
        {s: k for s, k in _FLOW_KINDS.items() if s != "m"})), ("C1 T: m declares no step kind",)),
    "duplicate-edge-id": (lambda: before(cyclic(), "T1", E("T2", "a", "go", "a", "lucky")),
                          ("C1 T: duplicate edge id T2",)),
    "edge-unknown-state": (lambda: before(cyclic(), "T1", E("T3", "a", "go", "nowhere", "lucky")),
                           ("C1 T: T3 names an unknown state",)),
    "edge-unknown-event": (lambda: dataclasses.replace(cyclic(), edges=(*cyclic().edges, E("T3", "a", "jump", "a"))),
                           ("C1 T: T3 names the unknown event jump", "C3 T: T3 uses jump, outside the alphabet of a")),
    "empty-guard": (lambda: before(cyclic(), "T1", E("T0", "a", "go", "a", "")), ("C1 T: T0 has an empty guard",)),
    "unknown-flag": (lambda: replace_edge(cyclic(), "T1", flags=frozenset({"sometimes"})),
                     ("C1 T: T1 has the unknown flag sometimes",)),
    "ignore-and-variant": (lambda: before(cyclic(), "T1", E("T0", "a", "go", "a", "lucky", "ignore", "variant")),
                           ("C1 T: T0 is flagged both ignore and variant",)),
    "ignore-emits": (lambda: before(cyclic(), "T1", E("T0", "a", "go", "a", "lucky", "ignore", effects=("Log",))),
                     ("C1 T: T0 is flagged ignore but lists effects",)),
    "ignore-moves": (lambda: replace_edge(cyclic(), "T1", flags=frozenset({"ignore"})),
                     ("C1 T: T1 is flagged ignore but is not a self-loop",)),
    "variant-moves": (lambda: replace_edge(dag(), "T1", flags=frozenset({"variant"})),
                      ("C1 T: T1 is flagged variant but is not a self-loop",)),
    # C2 no edge out of a terminal
    "terminal-exit": (lambda: dataclasses.replace(dag(), edges=(*dag().edges, E("T3", "b", "go", "c"))),
                      ("C2 T: T3 leaves the terminal state b",)),
    # C3 totality
    "missing-event": (lambda: dataclasses.replace(drop_edges(cyclic(), "T2"), rest=frozenset({"a", "b"}),
                                                  home=frozenset({"a", "b"})), ("C3 T: b x go has no edge",)),
    "no-else": (lambda: replace_edge(cyclic(), "T1", guard="lucky"), ("C3 T: a x go does not end with else (T1)",)),
    "else-first": (lambda: before(cyclic(), "T1", E("T0", "a", "go", "a")),
                   ("C3 T: a x go has else before the end of its group (T0)",)),
    "repeated-guard": (lambda: before(cyclic(), "T1", E("T0", "a", "go", "a", "lucky"),
                                      E("T9", "a", "go", "a", "lucky")), ("C3 T: a x go repeats the guard lucky",)),
    "outside-alphabet": (lambda: dataclasses.replace(dag(), alphabet=MappingProxyType({"a": ("go",)})),
                         ("C3 T: T2 uses stop, outside the alphabet of a",)),
    # C4 reachability
    "unreachable": (lambda: machine([*cyclic().edges, E("T3", "c", "go", "a")], rest=("a",), home=("a",)),
                    ("C4 T: c is unreachable",)),
    # C5 liveness (a cyclic dead end can reach no home either)
    "dead-end": (lambda: machine([E("T1", "a", "go", "b"), E("T2", "b", "go", "b", "else", "ignore")], rest=("a",),
                                 home=("a",)),
                 ("C5 T: b cannot reach a rest or terminal state", "C8 T: b cannot reach a home state")),
    # C6 dag
    "unflagged-self-loop": (lambda: before(dag(), "T1", E("T0", "a", "go", "a", "lucky")),
                            ("C6 T: T0 is a self-loop flagged neither ignore nor variant",)),
    "dag-cycle": (lambda: machine([E("T1", "a", "go", "b"), E("T2", "b", "go", "a"), E("T3", "a", "done", "c"),
                                   E("T4", "b", "done", "c")], kind="dag", terminal=("c",),
                                  alphabet={"a": ("go", "done"), "b": ("go", "done")}),
                  ("C6 T: cycle through b -> a",)),
    "no-terminal": (lambda: machine([E("T1", "a", "go", "d"), E("T2", "a", "stop", "c"),
                                     E("T3", "d", "go", "d", "else", "variant"), E("T4", "d", "stop", "c")],
                                    kind="dag", terminal=("c",), alphabet={"a": ("go", "stop"), "d": ("go", "stop")},
                                    lifecycle=("stop",)),
                    ("C5 T: a cannot reach a rest or terminal state", "C5 T: d cannot reach a rest or terminal state",
                     "C6 T: a cannot reach a terminal state", "C6 T: d cannot reach a terminal state")),
    # C7 flow
    "no-close": (lambda: dataclasses.replace(drop_edges(flow(), "T8"), alphabet=MappingProxyType(
        {**_FLOW_ALPHABET, "f": ("submit",)})), ("C7 T: f has no close (lifecycle) exit",)),
    "only-close": (flow_with_close_only_state,
                   ("C5 T: g cannot reach a rest or terminal state", "C7 T: g has no exit other than close")),
    "unflagged": (lambda: replace_edge(flow(), "T1", flags=frozenset()),
                  ("C7 T: T1 leaves a menu state and must be flagged user only",)),
    "cycle-through-close": (lambda: replace_edge(flow(), "T10", target="p"),
                            ("C7 T: cycle without a user edge through r -> p",)),
    "auto-cycle": (lambda: before(flow(), "T5", E("T20", "r", "done", "p", "retry", "auto")),
                   ("C7 T: cycle without a user edge through r -> p",)),
    # C8 cyclic
    "no-home": (lambda: dataclasses.replace(cyclic(), lifecycle=frozenset({"go"}), rest=frozenset({"a", "b"})),
                ("C8 T: b cannot reach a home state",)),
    # C9 progress and result
    "progress-exit": (lambda: before(flow(), "T4", E("T20", "p", "task_done", "f", "early", "auto")),
                      ("C9 T: progress state p must have exactly one auto edge, to a result state",)),
    "result-entry": (lambda: before(flow(), "T1", E("T99", "m", "pick", "r", "jump", "user")),
                     ("C9 T: result state r must be entered only from a progress state",)),
}


@pytest.mark.parametrize("name", CASES)
def test_each_clause_reports_exactly_its_messages(name: str) -> None:
    build, expected = CASES[name]
    assert check(build()) == expected


def test_every_property_has_a_case() -> None:
    assert {message.split(" ", 1)[0] for _, expected in CASES.values() for message in expected} == {
        f"C{n}" for n in range(1, 10)}


# ---------------------------------------------------------------- the interpreter

@dataclasses.dataclass(frozen=True)
class S:
    kind: str
    n: int = 0


@dataclasses.dataclass(frozen=True)
class Ev:
    kind: str


COUNTER = machine([E("C1", "low", "inc", "high", "full"), E("C2", "low", "inc", "low"),
                   E("C3", "high", "inc", "high", "else", "ignore"), E("C4", "high", "reset", "low", effects=("Log",)),
                   E("C5", "low", "reset", "low", "else", "ignore")],
                  initial=("low",), rest=("low", "high"), home=("low",))


def counter(**over) -> Executable:
    """COUNTER bound to its guard and updates; `over` replaces either mapping."""
    guards = {"full": lambda s, e, c: s.n + 1 >= c}
    updates = {"C1": lambda s, e, c: (S("high", s.n + 1), ()),
               "C2": lambda s, e, c: (S("low", s.n + 1), ()),
               "C4": lambda s, e, c: (S("low"), ("logged",))}
    return Executable(COUNTER, over.get("guards", guards), over.get("updates", updates))


def test_counter_machine_is_sound() -> None:
    assert check(COUNTER) == ()
    assert validate_executable(counter()) == ()


def test_step_takes_the_first_edge_whose_guard_holds() -> None:
    x = counter()
    assert x.step(S("low", 0), Ev("inc"), 3) == Step(S("low", 1), (), "C2")
    assert x.step(S("low", 2), Ev("inc"), 3) == Step(S("high", 3), (), "C1")


def test_step_ignore_keeps_the_state_and_update_effects_are_returned() -> None:
    x = counter()
    assert x.step(S("high", 3), Ev("inc"), 3) == Step(S("high", 3), (), "C3")
    assert x.step(S("high", 3), Ev("reset"), 3) == Step(S("low"), ("logged",), "C4")


@pytest.mark.parametrize("x, state, event, message", [
    (counter(), S("low"), Ev("jump"), "no edge for low x jump"),
    (counter(guards={}), S("low"), Ev("inc"), "guard full is not bound"),
    (counter(updates={"C1": lambda s, e, c: (S("low"), ())}), S("low", 5), Ev("inc"), "the table says high"),
    (counter(updates={}), S("high"), Ev("reset"), "C4: no update"),
])
def test_step_raises_fsm_error(x, state, event, message) -> None:
    with pytest.raises(FsmError, match=message):
        x.step(state, event, 3)


@pytest.mark.parametrize("x, message", [
    (counter(guards={}), "guard full is not bound"),
    (counter(guards={"full": lambda *a: True, "spare": lambda *a: True}), "guard spare is used by no edge"),
    (counter(updates={"C1": lambda *a: None}), "C2: no update"),
    (counter(updates={**counter().updates, "C3": lambda *a: None}), "an ignore edge has an update"),
    (counter(updates={**counter().updates, "C9": lambda *a: None}), "update for the unknown edge C9"),
    (counter(guards={"full": None}), "full is not callable"),
])
def test_validate_executable(x, message) -> None:
    assert any(message in p for p in validate_executable(x)), validate_executable(x)


WITNESSES = {"C1": (S("low", 2), Ev("inc"), 3), "C2": (S("low", 0), Ev("inc"), 3), "C3": (S("high"), Ev("inc"), 3),
             "C4": (S("high"), Ev("reset"), 3), "C5": (S("low"), Ev("reset"), 3)}


def test_coverage_complete() -> None:
    assert coverage(counter(), WITNESSES) == ()


@pytest.mark.parametrize("witnesses, message", [
    ({k: v for k, v in WITNESSES.items() if k != "C5"}, "C5: no witness"),
    ({**WITNESSES, "C1": (S("low", 0), Ev("inc"), 3)}, "C1: the witness takes C2"),
    ({**WITNESSES, "C2": (S("low"), Ev("jump"), 3)}, "C2: the witness raised FsmError"),
    ({**WITNESSES, "C7": (S("low"), Ev("inc"), 3)}, "witness for the unknown edge C7"),
])
def test_coverage_reports(witnesses, message) -> None:
    assert any(message in p for p in coverage(counter(), witnesses))


def test_coverage_includes_the_binding_problems() -> None:
    assert any("no update" in p for p in coverage(counter(updates={}), WITNESSES))


# ---------------------------------------------------------------- the page renderer

def test_to_markdown_is_deterministic_and_complete() -> None:
    page = to_markdown(COUNTER)
    assert page == to_markdown(COUNTER) and page.endswith("\n")
    assert page.startswith("# T\n")
    for e in COUNTER.edges:
        assert f"| {e.id} | `{e.source}` | `{e.event}` |" in page
    assert "| C1 | `low` | `inc` | `full` | `high` |" in page          # a named guard
    assert "| C2 | `low` | `inc` | else | `low` |" in page               # the trailing else of a group
    assert "| C4 | `high` | `reset` | — | `low` | Log | — |" in page     # an unguarded edge alone in its group
    assert "```mermaid" in page and "    low --> high: C1 inc (full)" in page
    assert "high --> high" not in page                                    # ignore self-loops are left out


def test_to_markdown_flow_shows_step_kinds_and_alphabets() -> None:
    page = to_markdown(flow())
    assert "| `p` | — | progress | `task_done`, `close` |" in page
    assert "| `end` | terminal | — | — |" in page
    assert "    end --> [*]" in page and "    [*] --> m" in page
