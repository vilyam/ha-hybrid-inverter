"""LINK (DEVELOPING §6.2): is the inverter answering? Fed once per poll cycle; a wedged link is recycled."""
from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType
from typing import Literal

from .effects import Effect, Log, RecycleLink
from .fsm import Executable
from .state import LinkEvent, LinkKind, LinkState
from .tables import LINK
from .types import Instant, LinkError

_N_DOWN = 3              # failed cycles in a row that make the link down
_WEDGED_TIMEOUTS = 3     # timeouts in a row before a silent endpoint is recycled
_RECYCLE_S = 300.0       # at most one recycle per this many seconds

type _Update = tuple[LinkState, tuple[Effect, ...]]


def _timeout(event: LinkEvent) -> int:
    return 1 if event.error == LinkError.TIMEOUT else 0


def _log(level: Literal["info", "warning"], code: str, state: LinkState) -> Log:
    error = "" if state.last_error is None else str(state.last_error)
    return Log(level, code, MappingProxyType({"error": error, "session": state.session}))


def _down_confirmed(s: LinkState, e: LinkEvent, now: Instant) -> bool:
    return s.failures + 1 >= _N_DOWN


def _wedged(s: LinkState, e: LinkEvent, now: Instant) -> bool:
    rested = s.last_recycle_mono is None or now.mono - s.last_recycle_mono >= _RECYCLE_S
    return s.timeouts >= _WEDGED_TIMEOUTS and rested and e.endpoint_silent


def _l1(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    return replace(s, kind=LinkKind.UP, session=s.session + 1, since=now), ()


def _l2(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    new = replace(s, kind=LinkKind.DOWN, failures=1, last_error=e.error)
    return new, (_log("warning", "link_down", new),)


def _l3(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    return replace(s, timeouts=0), ()


def _l4(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    return replace(s, kind=LinkKind.DEGRADED, failures=1, timeouts=_timeout(e), last_error=e.error), ()


def _l5(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    return replace(s, kind=LinkKind.UP, failures=0, timeouts=0), ()


def _l6(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    new = replace(s, kind=LinkKind.DOWN, failures=s.failures + 1, last_error=e.error)
    return new, (_log("warning", "link_down", new),)


def _failed_again(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    """L7 and L10: one more failed cycle."""
    return replace(s, failures=s.failures + 1, timeouts=s.timeouts + _timeout(e), last_error=e.error), ()


def _l8(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    new = replace(s, kind=LinkKind.UP, session=s.session + 1, since=now, failures=0, timeouts=0)
    return new, (_log("info", "link_restored", new),)


def _l9(s: LinkState, e: LinkEvent, now: Instant) -> _Update:
    return replace(s, last_recycle_mono=now.mono, timeouts=0, last_error=e.error), (RecycleLink(),)


LINK_EXEC: Executable[LinkState, LinkEvent, Instant] = Executable(
    LINK,
    guards=MappingProxyType({"down_confirmed": _down_confirmed, "wedged": _wedged}),
    updates=MappingProxyType({"L1": _l1, "L2": _l2, "L3": _l3, "L4": _l4, "L5": _l5, "L6": _l6,
                              "L7": _failed_again, "L8": _l8, "L9": _l9, "L10": _failed_again}),
)


def link_step(state: LinkState, event: LinkEvent, now: Instant) -> tuple[LinkState, tuple[Effect, ...]]:
    """Step LINK with one cycle's verdict; the effects of the edge taken."""
    step = LINK_EXEC.step(state, event, now)
    return step.state, step.effects
