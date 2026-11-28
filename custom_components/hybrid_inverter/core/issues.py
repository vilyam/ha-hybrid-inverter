"""Repair issues (DEVELOPING §11): the pure rules that make an issue desired, debounced by ISSUE (DEVELOPING §6.10).

Every issue the owner can act on has one condition and one hold time; ISSUE only debounces it, because the latching
lives in the source machines (LOCK, IDENTITY, LINK). The glue reconciles the desired specs with HA's issue registry
after every published snapshot and every action, so a setting is locked exactly while its issue is desired (INV5).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from .budget import next_allowed_wall, writes_today
from .canon import MODEL_CODE
from .diagnostics import mask_serial
from .fsm import Executable
from .i18n import NO_VALUE, fmt_local_time, fmt_setting, issue_key, lcd_program
from .state import (Ctx, Identity, IdentityKind, IssueEvent, IssuePhase, IssueState, LinkKind, LockKind, LockState,
                    Snapshot)
from .tables import ISSUE
from .types import Instant, IssueKind, LinkDownCause, LinkError, LockReason, SupportLevel


@dataclass(frozen=True, slots=True)
class IssueSpec:
    """One desired repair issue: its id (with the entry id), translation key, fixability, severity and values."""

    issue_id: str
    kind: IssueKind
    translation_key: str
    fixable: bool
    severity: str
    placeholders: Mapping[str, str]
    data: Mapping[str, str | int]


_HOLD_S = 600.0                        # link down, or an identity that never reads, for 10 min
_PORT_BUSY_HOLD_S = 120.0
_WARNING, _ERROR = "warning", "error"  # HA's issue severities
_ANY_KEY = ""                          # no setting is named so: the budget's daily constraint alone
_CAUSES: Mapping[LinkError, LinkDownCause] = MappingProxyType({
    LinkError.PORT_BUSY: LinkDownCause.PORT_BUSY, LinkError.PORT_MISSING: LinkDownCause.PORT_MISSING,
    LinkError.CONNECTION: LinkDownCause.CANNOT_CONNECT, LinkError.CLOSED: LinkDownCause.CANNOT_CONNECT,
    LinkError.PORT_ACCESS: LinkDownCause.CANNOT_CONNECT, LinkError.CONFLICT: LinkDownCause.CANNOT_CONNECT})
_UNREADABLE = frozenset({IdentityKind.UNVERIFIED, IdentityKind.SUSPECT})
_CLEAR = IssueState(IssuePhase.CLEAR)
_NOTHING: Mapping[str, str] = MappingProxyType({})


# ---------------------------------------------------------------- ISSUE: the debounce (DEVELOPING §6.10)

def _cond_immediate(s: IssueState, e: IssueEvent, now: Instant) -> bool:
    return e.cond and e.hold_s == 0


def _cond(s: IssueState, e: IssueEvent, now: Instant) -> bool:
    return e.cond


def _cond_held(s: IssueState, e: IssueEvent, now: Instant) -> bool:
    return e.cond and s.since_mono is not None and now.mono - s.since_mono >= e.hold_s


def _open(s: IssueState, e: IssueEvent, now: Instant) -> tuple[IssueState, tuple[()]]:
    """Q1 and Q4: the spec becomes desired."""
    return replace(s, kind=IssuePhase.OPEN), ()


def _hold(s: IssueState, e: IssueEvent, now: Instant) -> tuple[IssueState, tuple[()]]:
    return IssueState(IssuePhase.HOLDING, now.mono), ()


def _clear(s: IssueState, e: IssueEvent, now: Instant) -> tuple[IssueState, tuple[()]]:
    """Q6 and Q8: no longer desired; the next refresh deletes it."""
    return _CLEAR, ()


ISSUE_EXEC: Executable[IssueState, IssueEvent, Instant] = Executable(
    ISSUE,
    guards=MappingProxyType({"cond_immediate": _cond_immediate, "cond": _cond, "cond_held": _cond_held}),
    updates=MappingProxyType({"Q1": _open, "Q2": _hold, "Q4": _open, "Q6": _clear, "Q8": _clear}),
)


# ---------------------------------------------------------------- the rules (DEVELOPING §11)

@dataclass(frozen=True, slots=True)
class _Rule:
    """One issue's evaluation: its id, condition and hold, and how to build its spec once it is open."""

    issue_id: str
    cond: bool
    hold_s: float
    spec: Callable[[], IssueSpec]


def _spec(issue_id: str, kind: IssueKind, severity: str, *, variant: str | None = None,
          placeholders: Mapping[str, str] = _NOTHING, fixable: bool = False,
          data: Mapping[str, str | int] = _NOTHING) -> IssueSpec:
    return IssueSpec(issue_id, kind, issue_key(kind, variant), fixable, severity, MappingProxyType(dict(placeholders)),
                     MappingProxyType(dict(data)))


def _link_down(snap: Snapshot, entry_id: str) -> _Rule:
    """LINK down, by its last error; or replies arrive while the identity never reads (a wrong unit id, zeros)."""
    link, identity = snap.state.link, snap.state.identity
    unreadable = link.kind == LinkKind.UP and identity.kind in _UNREADABLE
    if unreadable:
        cause = LinkDownCause.IDENTITY_UNREADABLE
    else:
        cause = LinkDownCause.NO_ANSWER if link.last_error is None else _CAUSES.get(link.last_error,
                                                                                     LinkDownCause.NO_ANSWER)
    issue_id = f"{IssueKind.LINK_DOWN}_{entry_id}"
    return _Rule(issue_id, link.kind == LinkKind.DOWN or unreadable,
                 _PORT_BUSY_HOLD_S if cause == LinkDownCause.PORT_BUSY else _HOLD_S,
                 lambda: _spec(issue_id, IssueKind.LINK_DOWN, _WARNING, variant=str(cause)))


def _model(identity: Identity | None) -> str:
    code = None if identity is None else identity.fields.get(MODEL_CODE)
    return NO_VALUE if code is None else str(code)


def _identity_changed(snap: Snapshot, entry_id: str) -> _Rule:
    """Three different readings in a row (IDENTITY mismatch): the stored and the read inverter, serials masked."""
    identity = snap.state.identity
    observed = identity.observed
    values = {"expected_serial": mask_serial(identity.expected.serial), "expected_model": _model(identity.expected),
              "observed_serial": NO_VALUE if observed is None else mask_serial(observed.serial),
              "observed_model": _model(observed)}
    issue_id = f"{IssueKind.IDENTITY_CHANGED}_{entry_id}"
    return _Rule(issue_id, identity.kind == IdentityKind.MISMATCH, 0.0,
                 lambda: _spec(issue_id, IssueKind.IDENTITY_CHANGED, _ERROR, placeholders=values))


def _support(ctx: Ctx, entry_id: str, kind: IssueKind, support: SupportLevel) -> _Rule:
    issue_id = f"{kind}_{entry_id}"
    return _Rule(issue_id, ctx.support == support, 0.0, lambda: _spec(issue_id, kind, _WARNING))


def _lock_spec(issue_id: str, key: str, lock: LockState, ctx: Ctx, entry_id: str) -> IssueSpec:
    """`{setting}` carries the setting's key: the glue renders its name from our translations (DEVELOPING §11)."""
    reason = LockReason(lock.reason)
    spec, enums = ctx.profile.settings[key], ctx.profile.enums
    values = {"setting": key, "requested": fmt_setting(spec, lock.requested, enums),
              "observed": fmt_setting(spec, lock.observed, enums),
              "program": lcd_program(spec)}
    return _spec(issue_id, IssueKind.SETTING_LOCKED, _WARNING if reason == LockReason.REJECTED else _ERROR,
                 variant=str(reason), placeholders=values, fixable=True, data={"entry_id": entry_id, "key": key})


def _locked(key: str, lock: LockState, ctx: Ctx, entry_id: str) -> _Rule:
    """A locked setting, fixable through the unlock repair (DEVELOPING §6.14)."""
    issue_id = f"{IssueKind.SETTING_LOCKED}_{entry_id}_{key}"
    return _Rule(issue_id, lock.kind == LockKind.LOCKED, 0.0, lambda: _lock_spec(issue_id, key, lock, ctx, entry_id))


def _budget(snap: Snapshot, ctx: Ctx, entry_id: str, now: Instant) -> _Rule:
    """The daily write limit reached; `{retry_at}` is when the oldest counted write leaves the 24 h, in `ctx.tz`."""
    budget, options = snap.state.budget, ctx.options
    issue_id = f"{IssueKind.WRITE_BUDGET_EXHAUSTED}_{entry_id}"

    def spec() -> IssueSpec:
        retry = next_allowed_wall(budget, _ANY_KEY, now, options) or now.wall
        values = {"limit": str(options.write_daily_limit), "retry_at": fmt_local_time(retry, ctx.tz)}
        return _spec(issue_id, IssueKind.WRITE_BUDGET_EXHAUSTED, _WARNING, placeholders=values)

    return _Rule(issue_id, writes_today(budget, now) >= options.write_daily_limit, 0.0, spec)


def _rules(snap: Snapshot, ctx: Ctx, entry_id: str, now: Instant) -> Iterator[_Rule]:
    yield _link_down(snap, entry_id)
    yield _identity_changed(snap, entry_id)
    yield _support(ctx, entry_id, IssueKind.UNSUPPORTED_MODEL, SupportLevel.UNSUPPORTED)
    yield _support(ctx, entry_id, IssueKind.EXPERIMENTAL_MODEL, SupportLevel.EXPERIMENTAL)
    for key, lock in snap.state.locks.items():
        yield _locked(key, lock, ctx, entry_id)
    yield _budget(snap, ctx, entry_id, now)


def desired_issues(snap: Snapshot, states: Mapping[str, IssueState], ctx: Ctx, entry_id: str,
                   now: Instant) -> tuple[Mapping[str, IssueState], tuple[IssueSpec, ...]]:
    """Step every issue's ISSUE with its condition: the new states, and the specs of the open ones."""
    stepped: dict[str, IssueState] = {}
    desired: list[IssueSpec] = []
    for rule in _rules(snap, ctx, entry_id, now):
        state = ISSUE_EXEC.step(states.get(rule.issue_id, _CLEAR), IssueEvent("eval", rule.cond, rule.hold_s), now)
        stepped[rule.issue_id] = state.state
        if state.state.kind == IssuePhase.OPEN:
            desired.append(rule.spec())
    return MappingProxyType(stepped), tuple(desired)
