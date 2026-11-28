"""The twelve machine tables: sound, stable edge ids, the expected shape of each machine, and docs/fsm current."""
from __future__ import annotations

import re
import runpy
import typing
from pathlib import Path

import pytest

from custom_components.hybrid_inverter.core import effects, state, tables
from custom_components.hybrid_inverter.core.fsm import Machine
from custom_components.hybrid_inverter.core.tables import MACHINES
from custom_components.hybrid_inverter.core.types import Verdict

ROOT = Path(__file__).resolve().parents[2]
check = runpy.run_path(str(ROOT / "tools" / "fsm_check.py"))["check"]     # the tools load by path, not as `tools`
to_markdown = runpy.run_path(str(ROOT / "tools" / "gen_fsm_docs.py"))["to_markdown"]

PREFIX = {"LINK": "L", "BLOCK": "B", "IDENTITY": "I", "GRID": "G", "ENERGY": "E", "WRITE": "W", "LOCK": "K",
          "ISSUE": "Q", "CONFIG_FLOW": "F", "RECONFIGURE_FLOW": "R", "OPTIONS_FLOW": "O", "REPAIR_FLOW": "P"}
EDGE_COUNT = {"LINK": 10, "BLOCK": 25, "IDENTITY": 22, "GRID": 18, "ENERGY": 11, "WRITE": 33, "LOCK": 5, "ISSUE": 8,
              "CONFIG_FLOW": 19, "RECONFIGURE_FLOW": 12, "OPTIONS_FLOW": 35, "REPAIR_FLOW": 3}

# (kind, initial, rest, home, terminal, lifecycle) as the design states them
CLASSES = {
    "LINK": ("cyclic", {"idle"}, {"up", "down"}, {"up"}, set(), set()),
    "BLOCK": ("cyclic", {"due"}, {"due", "waiting", "backoff", "unsupported"}, {"waiting"}, set(), set()),
    "IDENTITY": ("cyclic", {"unverified"}, {"confirmed", "mismatch"}, {"confirmed"}, set(), set()),
    "GRID": ("cyclic", {"unknown"}, {"unknown", "present", "absent"}, {"present"}, set(), set()),
    "ENERGY": ("cyclic", {"empty"}, {"empty", "primed"}, {"primed"}, set(), set()),
    "WRITE": ("dag", {"admitting"}, set(), set(),
              {"refused", "skipped", "cancelled", "rejected", "confirmed", "mismatch", "unconfirmed"},
              {"caller_cancelled", "shutdown"}),
    "LOCK": ("cyclic", {"unlocked", "locked"}, {"unlocked", "locked"}, {"unlocked"}, set(), set()),
    "ISSUE": ("cyclic", {"clear"}, {"clear", "open"}, {"clear"}, set(), set()),
    "CONFIG_FLOW": ("flow", {"user"}, set(), set(), {"created", "abort_already_configured", "abort_unsupported",
                                                      "closed"}, {"close"}),
    "RECONFIGURE_FLOW": ("flow", {"r_user"}, set(), set(), {"r_done", "r_abort_other", "r_abort_unsupported",
                                                           "r_closed"}, {"close"}),
    "OPTIONS_FLOW": ("flow", {"init"}, set(), set(), {"saved", "outcome", "closed"}, {"close"}),
    "REPAIR_FLOW": ("flow", {"confirm"}, set(), set(), {"fixed", "not_loaded", "closed"}, {"close"}),
}

STEP_KINDS = {
    "CONFIG_FLOW": {"user": "menu", "form": "form", "probe": "progress", "probe_result": "result",
                    "confirm": "form", "unsupported": "menu"},
    "RECONFIGURE_FLOW": {"r_user": "menu", "r_form": "form", "r_probe": "progress", "r_result": "result"},
    "OPTIONS_FLOW": {"init": "menu", "advanced": "menu", "actions": "menu", "page": "form", "consent": "form",
                     "info": "form", "unlock_pick": "form", "unlock_confirm": "form", "reset_energy": "form",
                     "action_progress": "progress", "action_result": "result"},
    "REPAIR_FLOW": {"confirm": "form"},
}
KIND_EVENTS = {"menu": {"pick"}, "form": {"submit"}, "progress": {"probe_done", "task_done"}, "result": {"done"}}
RESULT_OF = {"CONFIG_FLOW": {"probe": "probe_result"}, "RECONFIGURE_FLOW": {"r_probe": "r_result"},
             "OPTIONS_FLOW": {"action_progress": "action_result"}}

WRITE_ALPHABETS = {
    "admitting": ("check",),
    "waiting": ("write_locked", "caller_cancelled", "shutdown"),
    "spacing": ("slot_ready", "caller_cancelled", "shutdown"),
    "queued": ("device_locked", "caller_cancelled", "shutdown"),
    "pre_reading": ("read_ok", "read_failed", "caller_cancelled", "shutdown"),
    "sending": ("acked", "no_ack", "rejected", "not_sent", "caller_cancelled", "shutdown"),
    "verifying": ("read_ok", "read_failed", "caller_cancelled", "shutdown"),
}

# the state of each stepped machine, and its event type
STATE_KINDS = {"LINK": state.LinkKind, "BLOCK": state.BlockKind, "IDENTITY": state.IdentityKind,
               "GRID": state.GridPhase, "ENERGY": state.CounterKind, "LOCK": state.LockKind, "ISSUE": state.IssuePhase}
EVENT_TYPES = {"LINK": state.LinkEvent, "BLOCK": state.BlockEvent, "IDENTITY": state.IdentityEvent,
               "GRID": state.GridEvent, "ENERGY": state.EnergyEvent, "LOCK": state.LockEvent,
               "ISSUE": state.IssueEvent, "WRITE": state.WriteEvent}
EFFECT_KINDS = {"Log", "Persist", "RecycleLink", "DomainEvent"}


def literal(cls: type, field: str = "kind") -> set[str]:
    """The values of a Literal-typed field."""
    return set(typing.get_args(typing.get_type_hints(cls)[field]))


@pytest.mark.parametrize("machine", MACHINES, ids=lambda m: m.name)
def test_machine_is_sound(machine: Machine) -> None:
    assert check(machine) == ()


def test_the_twelve_machines() -> None:
    assert [m.name for m in MACHINES] == list(PREFIX)
    assert all(getattr(tables, m.name) is m for m in MACHINES)


@pytest.mark.parametrize("machine", MACHINES, ids=lambda m: m.name)
def test_edge_ids_are_unique_prefixed_and_counted(machine: Machine) -> None:
    ids = [e.id for e in machine.edges]
    assert len(ids) == len(set(ids)) == EDGE_COUNT[machine.name]
    prefix = PREFIX[machine.name]
    for e in machine.edges:
        row = re.fullmatch(rf"{prefix}(\d+)(?:\.([a-z_]+))?", e.id)
        assert row, e.id
        assert row[2] in (None, e.event), f"{e.id}: an expanded id ends with its event"


def test_edge_ids_are_unique_across_machines() -> None:
    ids = [e.id for m in MACHINES for e in m.edges]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("machine", MACHINES, ids=lambda m: m.name)
def test_state_classes(machine: Machine) -> None:
    kind, initial, rest, home, terminal, lifecycle = CLASSES[machine.name]
    assert (machine.kind, set(machine.initial), set(machine.rest), set(machine.home), set(machine.terminal),
            set(machine.lifecycle)) == (kind, initial, rest, home, terminal, lifecycle)


@pytest.mark.parametrize("machine", MACHINES, ids=lambda m: m.name)
def test_guards_and_effects_are_names(machine: Machine) -> None:
    for e in machine.edges:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", e.guard), e.id
        assert set(e.effects) <= EFFECT_KINDS, e.id
    for kind in {k for e in machine.edges for k in e.effects}:
        assert hasattr(effects, kind) or hasattr(state, kind), kind


def test_write_alphabets() -> None:
    assert dict(tables.WRITE.alphabet) == WRITE_ALPHABETS
    assert set(tables.WRITE.states) == {*WRITE_ALPHABETS, *tables.WRITE.terminal}


@pytest.mark.parametrize("machine", [m for m in MACHINES if m.kind == "flow"], ids=lambda m: m.name)
def test_flow_alphabets_follow_the_step_kinds(machine: Machine) -> None:
    assert dict(machine.kinds) == STEP_KINDS[machine.name]
    for s, kind in machine.kinds.items():
        accepted = set(machine.alphabet[s])
        assert "close" in accepted and len(accepted) == 2 and accepted - {"close"} <= KIND_EVENTS[kind], s


@pytest.mark.parametrize("name", list(RESULT_OF))
def test_progress_goes_only_to_its_result(name: str) -> None:
    m = getattr(tables, name)
    for progress, result in RESULT_OF[name].items():
        live = [e for e in m.edges if e.source == progress and e.event not in m.lifecycle]
        assert [(e.target, e.flags) for e in live] == [(result, frozenset({"auto"}))]
        assert {e.source for e in m.edges if e.target == result and e.event not in m.lifecycle} == {progress}


@pytest.mark.parametrize("name", list(STATE_KINDS))
def test_states_are_the_state_enums(name: str) -> None:
    assert list(getattr(tables, name).states) == [k.value for k in STATE_KINDS[name]]


def test_write_states() -> None:
    assert list(tables.WRITE.states) == [k.value for k in state.WritePhase] + [
        "refused", "skipped", "cancelled", "rejected", "confirmed", "mismatch", "unconfirmed"]
    assert set(tables.WRITE.terminal) == {v.value for v in Verdict}


@pytest.mark.parametrize("name", list(EVENT_TYPES))
def test_events_are_the_event_kinds(name: str) -> None:
    assert set(getattr(tables, name).events) == literal(EVENT_TYPES[name])


def test_write_inputs_name_their_events() -> None:
    for cls in (effects.Check, effects.WriteLocked, effects.SlotReady, effects.DeviceLocked, effects.CallerCancelled,
                effects.Shutdown):
        event = re.sub(r"(?<!^)(?=[A-Z])", "_", cls.__name__).lower()
        assert event in tables.WRITE.events, cls.__name__


@pytest.mark.parametrize("machine", MACHINES, ids=lambda m: m.name)
def test_docs_fsm_up_to_date(machine: Machine) -> None:
    page = ROOT / "docs" / "fsm" / f"{machine.name.lower()}.md"
    assert page.is_file(), f"run python tools/gen_fsm_docs.py ({page.name} is missing)"
    assert page.read_text(encoding="utf-8") == to_markdown(machine), "run python tools/gen_fsm_docs.py"


def test_docs_fsm_has_no_extra_pages() -> None:
    assert {p.name for p in (ROOT / "docs" / "fsm").glob("*.md")} == {f"{m.name.lower()}.md" for m in MACHINES}
