"""The endpoint records, and R-SEQ, the one sequence rule (DEVELOPING §7.2).

`run_sequence` is the only code that sends our requests, through any `core.effects.Port` (a transport opens it).
Each request holds its endpoint's lock from the quiet-gap check through its reply; a sequence stops at its first
abort-class failure, and never spans two link sessions; and every failure after which a late reply may still be on
the line keeps the endpoint quiet for `quiet_s`, for every consumer of ours (INV12). Nothing here waits or gives up
on a request by itself: the link timeout is the port's (INV13).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from ..core.effects import Clock, PlannedRequest, Port, PortError, Response, TxFailed, TxOk, TxResult
from ..core.state import EndpointView
from ..core.types import ABORTS, QUIETS, Instant, LinkError, LinkTiming

_LOGGER = logging.getLogger(__name__)


@dataclass(eq=False, slots=True)
class EndpointRecord:
    """What every request of ours on one endpoint shares, for the whole process (mutable; DEVELOPING §7.1)."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # held from the gap check through the reply
    quiet_until_mono: float = 0.0                              # no request of ours starts before it (R-SEQ)
    epoch: int = 0                                             # +1 whenever a request of ours finds the link down
    last_reply_mono: float | None = None                       # the last reply any request of ours got (LINK L9)
    holders: set[str] = field(default_factory=set)             # entry ids of the loaded entries on the endpoint
    timing: LinkTiming | None = None                           # the holders' link timing while there are any

    def view(self) -> EndpointView:
        """What a cycle reads from the record: the session epoch and the last reply."""
        return EndpointView(self.epoch, self.last_reply_mono)


def _quiet(endpoint: EndpointRecord, at: Instant, quiet_s: float) -> None:
    """Keep the endpoint quiet for `quiet_s` after `at`: a late reply may still be on the line."""
    endpoint.quiet_until_mono = max(endpoint.quiet_until_mono, at.mono + quiet_s)


def _failed(planned: PlannedRequest, error: LinkError, code: int | None, started: Instant, at: Instant) -> TxFailed:
    return TxFailed(planned.key, planned.request, error, code, at, at.mono - started.mono)


async def _exchange(port: Port, planned: PlannedRequest, clock: Clock, quiet_s: float,
                    endpoint: EndpointRecord) -> TxResult:
    """One request on the wire; one cut in flight keeps the endpoint quiet, as a timeout would (R-SEQ rule 3)."""
    started = clock.now()
    try:
        response = await port.transact(planned.request)
    except PortError as err:
        return _failed(planned, err.kind, err.code, started, clock.now())
    except asyncio.CancelledError:
        _quiet(endpoint, clock.now(), quiet_s)
        raise
    except Exception:
        _LOGGER.exception("Request %s failed outside the port's classification", planned.key)
        return _failed(planned, LinkError.UNKNOWN, None, started, clock.now())
    ended = clock.now()
    return TxOk(planned.key, planned.request, response, ended, ended.mono - started.mono)


def _in_session(port: Port, endpoint: EndpointRecord, session: int | None, first: bool) -> bool:
    """Whether a request may go out: never on another link session than its sequence's (checked under the lock).

    A request that finds the link down would open a new session: only the first of a sequence may, and none when the
    caller pins `session`, the epoch its requests must go out in.
    """
    if session is not None:
        return port.connected and endpoint.epoch == session
    return first or port.connected


async def run_sequence(port: Port, plan: tuple[PlannedRequest, ...], clock: Clock, *, quiet_s: float,
                       endpoint: EndpointRecord, plausible: Callable[[PlannedRequest, Response], bool],
                       stop: Callable[[], bool] = lambda: False, session: int | None = None) -> tuple[TxResult, ...]:
    """Send `plan` in order under R-SEQ (DEVELOPING §7.2) and return one result per request sent.

    The sequence ends, unsent, at a request that would go out on another link session (`_in_session`).
    """
    results: list[TxResult] = []
    for planned in plan:     # stop at the first abort-class failure; a reply failing `plausible` is IMPLAUSIBLE
        if stop():
            break
        async with endpoint.lock:
            await clock.sleep_until(endpoint.quiet_until_mono)       # every gap is set under this lock
            if not _in_session(port, endpoint, session, first=not results):
                break
            if not port.connected:
                endpoint.epoch += 1                                    # this request opens a new link session
            result = await _exchange(port, planned, clock, quiet_s, endpoint)
            if isinstance(result, TxOk) or result.error == LinkError.REJECTED:
                endpoint.last_reply_mono = result.at.mono
            if isinstance(result, TxOk) and not plausible(planned, result.response):
                result = TxFailed(planned.key, planned.request, LinkError.IMPLAUSIBLE, None, result.at, result.took_s)
            if isinstance(result, TxFailed) and result.error in QUIETS:
                _quiet(endpoint, result.at, quiet_s)
        results.append(result)
        if isinstance(result, TxFailed) and result.error in ABORTS:
            break
    return tuple(results)
