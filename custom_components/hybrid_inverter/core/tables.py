"""The twelve state machines as data. Reducers bind them through `core.fsm.Executable`; docs/fsm is generated.

Edge ids are stable: they name witnesses, traces and tests. A table row with one id that lists several events
(`a | b`) expands to one edge per event, with the ids `<row>.<event>` (for example `B6.tick`). A row that spans an
id range (W22-W33, F14-F19, R9-R12, O25-O35) expands to consecutive numbered ids, in the order the row lists its
states or events.

`Edge.effects` names the kinds of what the edge's update returns through `Executable.step` (`Step.effects`); a
reducer's witnesses show that it returns nothing else. An edge whose update may emit `Persist` saves the state
when its persisted part changed (a lock, the grid record, a reset).
"""
from __future__ import annotations

from types import MappingProxyType

from .fsm import Edge, Machine

_IGNORE = ("ignore",)
_VARIANT = ("variant",)
_USER = ("user",)
_AUTO = ("auto",)
_LOG = ("Log",)
_PERSIST = ("Persist",)
_LOST_OR_RESTORED = ("DomainEvent", "Persist")
_CLOSE = "close"
_STEP_EVENTS = {"menu": ("pick",), "form": ("submit",), "result": ("done",)}


def _e(id: str, source: str, event: str, target: str, guard: str = "else", *,
       effects: tuple[str, ...] = (), flags: tuple[str, ...] = ()) -> Edge:
    return Edge(id, source, event, target, guard, effects, frozenset(flags))


def _each(row: str, source: str, events: tuple[str, ...], target: str, **kw: tuple[str, ...]) -> tuple[Edge, ...]:
    return tuple(_e(f"{row}.{event}", source, event, target, **kw) for event in events)


def _numbered(prefix: str, first: int, sources: tuple[str, ...], event: str, target: str) -> tuple[Edge, ...]:
    return tuple(_e(f"{prefix}{first + i}", s, event, target) for i, s in enumerate(sources))


def _cyclic(name: str, states: tuple[str, ...], *, initial: tuple[str, ...], rest: tuple[str, ...],
            home: tuple[str, ...], events: tuple[str, ...], edges: tuple[Edge, ...]) -> Machine:
    return Machine(name, "cyclic", states, frozenset(initial), frozenset(rest), frozenset(), frozenset(home), events,
                   MappingProxyType({}), MappingProxyType({}), frozenset(), edges)


def _flow(name: str, kinds: dict[str, str], *, terminal: tuple[str, ...], progress_event: str | None,
          edges: tuple[Edge, ...]) -> Machine:
    # every flow state accepts the events of its step kind plus `close`
    steps = {**_STEP_EVENTS, "progress": (progress_event,) if progress_event else ()}
    alphabet = {state: (*steps[kind], _CLOSE) for state, kind in kinds.items()}
    events = tuple(dict.fromkeys(event for accepted in alphabet.values() for event in accepted))
    return Machine(name, "flow", (*kinds, *terminal), frozenset({next(iter(kinds))}), frozenset(), frozenset(terminal),
                   frozenset(), events, MappingProxyType(alphabet), MappingProxyType(dict(kinds)),
                   frozenset({_CLOSE}), edges)


LINK = _cyclic(
    "LINK", ("idle", "up", "degraded", "down"),
    initial=("idle",), rest=("up", "down"), home=("up",), events=("ok", "fail"),
    edges=(
        _e("L1", "idle", "ok", "up"),
        _e("L2", "idle", "fail", "down", effects=_LOG),
        _e("L3", "up", "ok", "up"),
        _e("L4", "up", "fail", "degraded"),
        _e("L5", "degraded", "ok", "up"),
        _e("L6", "degraded", "fail", "down", "down_confirmed", effects=_LOG),     # failures + 1 >= N_DOWN
        _e("L7", "degraded", "fail", "degraded"),
        _e("L8", "down", "ok", "up", effects=_LOG),
        _e("L9", "down", "fail", "down", "wedged", effects=("RecycleLink",)),
        _e("L10", "down", "fail", "down"),
    ))

_BLOCK_EVENTS = ("tick", "read_ok", "read_failed", "skipped", "force")
BLOCK = _cyclic(
    "BLOCK", ("due", "waiting", "backoff", "unsupported"),
    initial=("due",), rest=("due", "waiting", "backoff", "unsupported"), home=("waiting",), events=_BLOCK_EVENTS,
    edges=(
        _e("B1", "due", "read_ok", "waiting"),
        _e("B2", "due", "read_failed", "unsupported", "optional_absent", effects=_LOG),
        _e("B3", "due", "read_failed", "backoff", "device_answered"),
        _e("B4", "due", "read_failed", "backoff", "answered_elsewhere"),
        _e("B5", "due", "read_failed", "due"),
        *_each("B6", "due", ("tick", "skipped", "force"), "due", flags=_IGNORE),
        _e("B7", "waiting", "tick", "due", "due_now"),                                 # t >= next_due
        _e("B8", "waiting", "tick", "waiting", flags=_IGNORE),
        _e("B9", "waiting", "read_ok", "waiting"),
        _e("B10", "waiting", "force", "due"),
        *_each("B11", "waiting", ("read_failed", "skipped"), "waiting", flags=_IGNORE),
        _e("B12", "backoff", "tick", "due", "due_now"),
        _e("B13", "backoff", "tick", "backoff", flags=_IGNORE),
        _e("B14", "backoff", "read_ok", "waiting"),
        _e("B15", "backoff", "force", "due"),
        *_each("B16", "backoff", ("read_failed", "skipped"), "backoff", flags=_IGNORE),
        _e("B17", "unsupported", "read_ok", "waiting"),
        _e("B18", "unsupported", "force", "due"),
        *_each("B19", "unsupported", ("tick", "read_failed", "skipped"), "unsupported", flags=_IGNORE),
    ))

IDENTITY = _cyclic(
    "IDENTITY", ("unverified", "confirmed", "suspect", "mismatch"),
    initial=("unverified",), rest=("confirmed", "mismatch"), home=("confirmed",),
    events=("read_same", "read_different", "read_glitch", "read_failed", "session_started"),
    edges=(
        _e("I1", "unverified", "read_same", "confirmed"),
        _e("I2", "unverified", "read_different", "suspect"),
        *_each("I3", "unverified", ("read_glitch", "read_failed", "session_started"), "unverified", flags=_IGNORE),
        _e("I4", "confirmed", "read_same", "confirmed"),
        _e("I5", "confirmed", "read_different", "suspect", effects=_LOG),
        *_each("I6", "confirmed", ("read_glitch", "read_failed"), "confirmed", flags=_IGNORE),
        _e("I7", "confirmed", "session_started", "unverified"),
        _e("I8", "suspect", "read_same", "confirmed"),
        _e("I9", "suspect", "read_different", "mismatch", "mismatch_confirmed", effects=_LOG),  # strikes + 1 >= STRIKES
        _e("I10", "suspect", "read_different", "suspect"),
        _e("I11", "suspect", "session_started", "unverified"),
        *_each("I12", "suspect", ("read_glitch", "read_failed"), "suspect", flags=_IGNORE),
        _e("I13", "mismatch", "read_same", "confirmed", "return_confirmed", effects=_LOG),  # matches + 1 >= MATCHES
        _e("I14", "mismatch", "read_same", "mismatch"),
        _e("I15", "mismatch", "read_different", "mismatch"),
        _e("I16", "mismatch", "session_started", "mismatch"),
        *_each("I17", "mismatch", ("read_glitch", "read_failed"), "mismatch", flags=_IGNORE),
    ))

GRID = _cyclic(
    "GRID", ("unknown", "present", "losing", "absent", "returning"),
    initial=("unknown",), rest=("unknown", "present", "absent"), home=("present",),
    events=("sample_present", "sample_absent", "stale"),
    edges=(
        _e("G1", "unknown", "sample_present", "present", effects=_PERSIST),     # when the stored record differs
        _e("G2", "unknown", "sample_absent", "absent", effects=_PERSIST),
        _e("G3", "unknown", "stale", "unknown", flags=_IGNORE),
        _e("G4", "present", "sample_present", "present"),
        _e("G5", "present", "sample_absent", "absent", "single_sample_loss", effects=_LOST_OR_RESTORED),  # LOSS == 1
        _e("G6", "present", "sample_absent", "losing"),
        _e("G7", "present", "stale", "present"),
        _e("G8", "losing", "sample_absent", "absent", "loss_confirmed",                 # misses + 1 >= LOSS
           effects=_LOST_OR_RESTORED),
        _e("G9", "losing", "sample_absent", "losing"),
        _e("G10", "losing", "sample_present", "present"),
        _e("G11", "losing", "stale", "present"),
        _e("G12", "absent", "sample_present", "returning"),
        _e("G13", "absent", "sample_absent", "absent", flags=_IGNORE),
        _e("G14", "absent", "stale", "absent"),
        _e("G15", "returning", "sample_present", "present", "restore_confirmed",  # t - stable_since >= RESTORE
           effects=_LOST_OR_RESTORED),
        _e("G16", "returning", "sample_present", "returning", flags=_IGNORE),
        _e("G17", "returning", "sample_absent", "absent"),
        _e("G18", "returning", "stale", "absent"),
    ))

ENERGY = _cyclic(
    "ENERGY", ("empty", "primed"),
    initial=("empty",), rest=("empty", "primed"), home=("primed",),
    events=("sample_valid", "sample_none", "sample_implausible", "gap", "reset"),
    edges=(
        _e("E1", "empty", "sample_valid", "primed"),
        *_each("E2", "empty", ("sample_none", "gap"), "empty", flags=_IGNORE),
        _e("E3", "empty", "sample_implausible", "empty"),
        _e("E4", "empty", "reset", "empty", effects=_PERSIST),
        _e("E5", "primed", "sample_valid", "primed", "within_gap"),                 # 0 < dt <= max_gap_s
        _e("E6", "primed", "sample_valid", "primed"),
        *_each("E7", "primed", ("sample_none", "gap"), "empty"),
        _e("E8", "primed", "sample_implausible", "empty"),
        _e("E9", "primed", "reset", "empty", effects=_PERSIST),
    ))

_WRITE_LIFECYCLE = ("caller_cancelled", "shutdown")
_WRITE_PENDING = ("waiting", "spacing", "queued", "pre_reading", "sending", "verifying")
_WRITE_VERDICTS = ("refused", "skipped", "cancelled", "rejected", "confirmed", "mismatch", "unconfirmed")
_WRITE_ALPHABET = {
    "admitting": ("check",),                         # W1/W2 run synchronously in the caller
    "waiting": ("write_locked", *_WRITE_LIFECYCLE),
    "spacing": ("slot_ready", *_WRITE_LIFECYCLE),
    "queued": ("device_locked", *_WRITE_LIFECYCLE),
    "pre_reading": ("read_ok", "read_failed", *_WRITE_LIFECYCLE),
    "sending": ("acked", "no_ack", "rejected", "not_sent", *_WRITE_LIFECYCLE),
    "verifying": ("read_ok", "read_failed", *_WRITE_LIFECYCLE),
}
WRITE = Machine(
    "WRITE", "dag", ("admitting", *_WRITE_PENDING, *_WRITE_VERDICTS),
    initial=frozenset({"admitting"}), rest=frozenset(), terminal=frozenset(_WRITE_VERDICTS), home=frozenset(),
    events=("check", "write_locked", "slot_ready", "device_locked", "read_ok", "read_failed", "acked", "no_ack",
            "rejected", "not_sent", *_WRITE_LIFECYCLE),
    alphabet=MappingProxyType(_WRITE_ALPHABET), kinds=MappingProxyType({}), lifecycle=frozenset(_WRITE_LIFECYCLE),
    edges=(
        _e("W1", "admitting", "check", "refused", "static_refusal"),
        _e("W2", "admitting", "check", "waiting"),
        _e("W3", "waiting", "write_locked", "spacing"),
        _e("W4", "spacing", "slot_ready", "queued"),
        _e("W5", "queued", "device_locked", "pre_reading"),
        _e("W6", "pre_reading", "read_ok", "refused", "admission_refusal"),
        _e("W7", "pre_reading", "read_ok", "skipped", "already_set"),               # fresh[key] == raw
        _e("W8", "pre_reading", "read_ok", "sending"),                               # the commit point
        _e("W9", "pre_reading", "read_failed", "refused"),
        _e("W10", "sending", "acked", "verifying"),
        _e("W11", "sending", "no_ack", "verifying"),
        _e("W12", "sending", "rejected", "rejected", "rejected_lockable"),           # read_only, bad_address
        _e("W13", "sending", "rejected", "rejected", "rejected_unchanged"),          # value, mode
        _e("W14", "sending", "rejected", "verifying"),                               # uncertain
        _e("W15", "sending", "not_sent", "cancelled"),
        _e("W16", "verifying", "read_ok", "confirmed", "read_back_matches"),         # value == raw
        _e("W17", "verifying", "read_ok", "verifying", "can_retry", flags=_VARIANT),
        _e("W18", "verifying", "read_ok", "mismatch"),
        _e("W19", "verifying", "read_failed", "verifying", "can_retry", flags=_VARIANT),
        _e("W20", "verifying", "read_failed", "mismatch", "had_read_back"),          # last_read is not None
        _e("W21", "verifying", "read_failed", "unconfirmed"),
        _e("W22", "waiting", "caller_cancelled", "cancelled"),
        _e("W23", "waiting", "shutdown", "cancelled"),
        _e("W24", "spacing", "caller_cancelled", "cancelled"),
        _e("W25", "spacing", "shutdown", "cancelled"),
        _e("W26", "queued", "caller_cancelled", "cancelled"),
        _e("W27", "queued", "shutdown", "cancelled"),
        _e("W28", "pre_reading", "caller_cancelled", "cancelled"),
        _e("W29", "pre_reading", "shutdown", "cancelled"),
        _e("W30", "sending", "caller_cancelled", "sending", flags=_IGNORE),         # committed
        _e("W31", "sending", "shutdown", "unconfirmed"),
        _e("W32", "verifying", "caller_cancelled", "verifying", flags=_IGNORE),     # committed
        _e("W33", "verifying", "shutdown", "unconfirmed"),
    ))

LOCK = _cyclic(
    "LOCK", ("unlocked", "locked"),
    initial=("unlocked", "locked"), rest=("unlocked", "locked"), home=("unlocked",), events=("verdict", "unlock"),
    edges=(
        _e("K1", "unlocked", "verdict", "locked", "lockable", effects=_PERSIST),
        _e("K2", "unlocked", "verdict", "unlocked", flags=_IGNORE),
        _e("K3", "unlocked", "unlock", "unlocked", flags=_IGNORE),                   # a stale click
        _e("K4", "locked", "unlock", "unlocked", effects=_PERSIST),
        _e("K5", "locked", "verdict", "locked", flags=_IGNORE),
    ))

ISSUE = _cyclic(
    "ISSUE", ("clear", "holding", "open"),
    initial=("clear",), rest=("clear", "open"), home=("clear",), events=("eval",),
    edges=(
        _e("Q1", "clear", "eval", "open", "cond_immediate"),                         # cond and hold == 0
        _e("Q2", "clear", "eval", "holding", "cond"),
        _e("Q3", "clear", "eval", "clear", flags=_IGNORE),
        _e("Q4", "holding", "eval", "open", "cond_held"),                            # cond and t - since >= hold
        _e("Q5", "holding", "eval", "holding", "cond", flags=_IGNORE),
        _e("Q6", "holding", "eval", "clear"),
        _e("Q7", "open", "eval", "open", "cond", flags=_IGNORE),
        _e("Q8", "open", "eval", "clear"),
    ))

CONFIG_FLOW = _flow(
    "CONFIG_FLOW",
    {"user": "menu", "form": "form", "probe": "progress", "probe_result": "result", "confirm": "form",
     "unsupported": "menu"},
    terminal=("created", "abort_already_configured", "abort_unsupported", "closed"), progress_event="probe_done",
    edges=(
        _e("F1", "user", "pick", "form", flags=_USER),
        _e("F2", "form", "submit", "form", "input_invalid", flags=_USER),
        _e("F3", "form", "submit", "form", "port_missing", flags=_USER),
        _e("F4", "form", "submit", "probe", flags=_USER),
        _e("F5", "probe", "probe_done", "probe_result", flags=_AUTO),
        _e("F6", "probe_result", "done", "form", "failed", flags=_AUTO),
        _e("F7", "probe_result", "done", "form", "identity_unusable", flags=_AUTO),
        _e("F8", "probe_result", "done", "abort_already_configured", "configured", flags=_AUTO),
        _e("F9", "probe_result", "done", "unsupported", "unsupported", flags=_AUTO),
        _e("F10", "probe_result", "done", "confirm", flags=_AUTO),
        _e("F11", "confirm", "submit", "created", flags=_USER),
        _e("F12", "unsupported", "pick", "created", "add_for_diagnostics", flags=_USER),
        _e("F13", "unsupported", "pick", "abort_unsupported", flags=_USER),           # finish
        *_numbered("F", 14, ("user", "form", "probe", "probe_result", "confirm", "unsupported"), _CLOSE, "closed"),
    ))

RECONFIGURE_FLOW = _flow(
    "RECONFIGURE_FLOW",
    {"r_user": "menu", "r_form": "form", "r_probe": "progress", "r_result": "result"},
    terminal=("r_done", "r_abort_other", "r_abort_unsupported", "r_closed"), progress_event="probe_done",
    edges=(
        _e("R1", "r_user", "pick", "r_form", flags=_USER),
        _e("R2", "r_form", "submit", "r_form", "input_invalid_or_port_missing", flags=_USER),
        _e("R3", "r_form", "submit", "r_probe", flags=_USER),
        _e("R4", "r_probe", "probe_done", "r_result", flags=_AUTO),
        _e("R5", "r_result", "done", "r_form", "failed_or_identity_unusable", flags=_AUTO),
        _e("R6", "r_result", "done", "r_abort_other", "other_serial", flags=_AUTO),
        _e("R7", "r_result", "done", "r_abort_unsupported", "unsupported", flags=_AUTO),
        _e("R8", "r_result", "done", "r_done", flags=_AUTO),                          # same serial, usable profile
        *_numbered("R", 9, ("r_user", "r_form", "r_probe", "r_result"), _CLOSE, "r_closed"),
    ))

_OPTION_STEPS = {"init": "menu", "advanced": "menu", "actions": "menu", "page": "form", "consent": "form",
                 "info": "form", "unlock_pick": "form", "unlock_confirm": "form", "reset_energy": "form",
                 "action_progress": "progress", "action_result": "result"}
OPTIONS_FLOW = _flow(
    "OPTIONS_FLOW", _OPTION_STEPS, terminal=("saved", "outcome", "closed"), progress_event="task_done",
    edges=(
        _e("O1", "init", "pick", "page", "picked_page", flags=_USER),                # control, battery, grid
        _e("O2", "init", "pick", "info", "picked_status", flags=_USER),
        _e("O3", "init", "pick", "actions", "picked_actions", flags=_USER),
        _e("O4", "init", "pick", "advanced", flags=_USER),
        _e("O5", "advanced", "pick", "page", "picked_page", flags=_USER),            # polling, write_limits, warnings
        _e("O6", "advanced", "pick", "info", "picked_info", flags=_USER),            # write_log, notifications
        _e("O7", "advanced", "pick", "init", flags=_USER),                           # back
        _e("O8", "actions", "pick", "unlock_pick", "picked_unlock_setting", flags=_USER),
        _e("O9", "actions", "pick", "reset_energy", "picked_reset_energy", flags=_USER),
        _e("O10", "actions", "pick", "action_progress", "picked_task_action", flags=_USER),
        _e("O11", "actions", "pick", "init", flags=_USER),                           # back
        _e("O12", "page", "submit", "page", "invalid", flags=_USER),
        _e("O13", "page", "submit", "consent", "raises_risk", flags=_USER),
        _e("O14", "page", "submit", "saved", flags=_USER),
        _e("O15", "consent", "submit", "consent", "not_ticked", flags=_USER),
        _e("O16", "consent", "submit", "saved", flags=_USER),
        _e("O17", "info", "submit", "init", flags=_USER),
        _e("O18", "unlock_pick", "submit", "init", "nothing_locked", flags=_USER),
        _e("O19", "unlock_pick", "submit", "unlock_confirm", flags=_USER),
        _e("O20", "unlock_confirm", "submit", "outcome", flags=_USER),
        _e("O21", "reset_energy", "submit", "reset_energy", "invalid_or_not_ticked", flags=_USER),
        _e("O22", "reset_energy", "submit", "outcome", flags=_USER),
        _e("O23", "action_progress", "task_done", "action_result", flags=_AUTO),
        _e("O24", "action_result", "done", "outcome", flags=_AUTO),
        *_numbered("O", 25, tuple(_OPTION_STEPS), _CLOSE, "closed"),
    ))

REPAIR_FLOW = _flow(
    "REPAIR_FLOW", {"confirm": "form"}, terminal=("fixed", "not_loaded", "closed"), progress_event=None,
    edges=(
        _e("P1", "confirm", "submit", "fixed", "runtime_loaded", flags=_USER),
        _e("P2", "confirm", "submit", "not_loaded", flags=_USER),
        _e("P3", "confirm", _CLOSE, "closed"),
    ))

MACHINES: tuple[Machine, ...] = (LINK, BLOCK, IDENTITY, GRID, ENERGY, WRITE, LOCK, ISSUE,
                                 CONFIG_FLOW, RECONFIGURE_FLOW, OPTIONS_FLOW, REPAIR_FLOW)
