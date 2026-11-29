"""The port over Home Assistant's shared Modbus unit, the endpoint records, and R-SEQ, the one sequence rule.

`UnitPort` adapts a modbus_connection unit to core.effects.Port: FC03 for reads, FC16 for writes and nothing
else, with the endpoint's link timing set once, before the first request (INV3, INV14). `run_sequence` is the
only code that sends our requests. Each request holds its endpoint's lock from the quiet-gap check through its
reply; a sequence stops at its first abort-class failure, and never spans two link sessions; and every failure
after which a late reply may still be on the line keeps the endpoint quiet for `quiet_s`, for every consumer of
ours (INV12). Nothing here waits or gives up on a request by itself: the link timeout is the library's (INV13).
"""
from __future__ import annotations

import asyncio
import errno
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from modbus_connection import (ClientClosedError, ModbusConnectionError, ModbusExceptionError, ModbusProtocolError,
                               ModbusSerialParams, ModbusTcpParams, ModbusTimeoutError, ModbusUnit)

from ..core.effects import (Clock, PlannedRequest, Port, PortError, ReadRegisters, Request, Response, TxFailed, TxOk,
                            TxResult, WriteRegisters)
from ..core.state import EndpointView, LinkSpec, socket_url
from ..core.types import ABORTS, QUIETS, Instant, LinkError, TransportKind

_LOGGER = logging.getLogger(__name__)

# errno anywhere behind the failure names the port's problem; the first match wins, so EBUSY beats the others
_ERRNO_KINDS: tuple[tuple[int, LinkError], ...] = (
    (errno.EBUSY, LinkError.PORT_BUSY), (errno.EADDRINUSE, LinkError.PORT_BUSY),
    (errno.ENOENT, LinkError.PORT_MISSING), (errno.EACCES, LinkError.PORT_ACCESS))
# modbus_connection's classes, a subclass before its base (MC:exceptions.py L47-75)
_CLASS_KINDS: tuple[tuple[type[BaseException], LinkError], ...] = (
    (ModbusTimeoutError, LinkError.TIMEOUT), (ModbusProtocolError, LinkError.PROTOCOL),
    (ClientClosedError, LinkError.CLOSED), (ModbusConnectionError, LinkError.CONNECTION))
_IN_USE = "device_in_use"            # HA's modbus: the endpoint is open with other line settings (connection.py L134-143)
_NOT_READY = "ConfigEntryNotReady"   # an ESPHome serial proxy that is not ready yet, matched by class name
_SOCKET_BAUDRATE = 115200            # HA's spelling of RTU over a socket: tmodbus's 1.75 ms frame-gap floor


class UnitPort:
    """Implements core.effects.Port over one modbus_connection unit: FC03 reads and FC16 writes only."""

    def __init__(self, unit: ModbusUnit, *, timeout_s: float, spacing_s: float) -> None:
        """Set the endpoint's link timing on the unit, before any request (INV14)."""
        unit.require_timeout(timeout_s)
        unit.set_message_spacing(spacing_s)
        self._unit = unit

    @property
    def connected(self) -> bool:
        """True while the shared connection is open."""
        return self._unit.connected

    async def transact(self, request: Request) -> Response:
        """Send one request and return its register words (None for an FC16 ack); raise PortError on a failure."""
        try:
            if isinstance(request, ReadRegisters):
                return tuple(await self._unit.read_holding_registers(request.address, request.count))
            if isinstance(request, WriteRegisters):
                await self._unit.write_registers(request.address, list(request.values))
                return None
        except Exception as err:
            raise classify_exception(err) from err
        raise PortError(LinkError.UNKNOWN)

    async def recycle(self) -> None:
        """Drop the shared link; the next request of any of its consumers reconnects."""
        await self._unit.disconnect()


@dataclass(eq=False, slots=True)
class EndpointRecord:
    """What every request of ours on one endpoint shares, for the whole process (mutable; DEVELOPING §7.1)."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # held from the gap check through the reply
    quiet_until_mono: float = 0.0                              # no request of ours starts before it (R-SEQ)
    epoch: int = 0                                             # +1 whenever a request of ours finds the link down
    last_reply_mono: float | None = None                       # the last reply any request of ours got (LINK L9)
    holders: set[str] = field(default_factory=set)             # entry ids of the loaded entries on the endpoint
    timing: tuple[float, float] | None = None                  # (timeout_s, spacing_s) while holders is not empty

    def view(self) -> EndpointView:
        """What a cycle reads from the record: the session epoch and the last reply."""
        return EndpointView(self.epoch, self.last_reply_mono)


def _chain(exc: BaseException) -> list[BaseException]:
    """`exc` and every exception behind it (`__cause__`, `__context__`), each once, the outermost first."""
    chain: list[BaseException] = []
    todo: list[BaseException | None] = [exc]
    while todo:
        current = todo.pop(0)
        if current is not None and all(current is not seen for seen in chain):
            chain.append(current)
            todo += (current.__cause__, current.__context__)
    return chain


def _by_class(exc: BaseException) -> PortError | None:
    """The PortError that one exception's class means, or None."""
    if isinstance(exc, ModbusExceptionError):
        code = exc.exception_code
        return PortError(LinkError.REJECTED, int(code) if isinstance(code, int) else None)
    for cls, kind in _CLASS_KINDS:
        if isinstance(exc, cls):
            return PortError(kind)
    return PortError(LinkError.CONNECTION) if type(exc).__name__ == _NOT_READY else None


def classify_exception(exc: BaseException) -> PortError:
    """Classify a failed request (total): an errno behind it, then a conflicting endpoint, then the Modbus classes."""
    chain = _chain(exc)
    codes = {getattr(link, "errno", None) for link in chain}
    for code, kind in _ERRNO_KINDS:
        if code in codes:
            return PortError(kind)
    if any(getattr(link, "translation_key", None) == _IN_USE for link in chain):
        return PortError(LinkError.CONFLICT)
    return next((err for link in chain if (err := _by_class(link)) is not None), PortError(LinkError.UNKNOWN))


def link_params(link: LinkSpec) -> ModbusSerialParams | ModbusTcpParams:
    """The parameters of a link's shared connection, spelt as Home Assistant's modbus spells them."""
    # RTU over TCP is a serial link on a socket:// device (HA:components/modbus/connection.py L40-58), its host
    # lower-cased like the endpoint key; Modbus TCP takes no framer (MC:_client.py L62-101 deprecates it)
    if link.transport == TransportKind.SERIAL:
        return ModbusSerialParams(device=link.port, baudrate=link.baudrate, bytesize=link.bytesize,
                                  parity=link.parity, stopbits=link.stopbits, framer="rtu")
    if link.transport == TransportKind.RTU_OVER_TCP:
        return ModbusSerialParams(device=socket_url(link.host.lower(), link.tcp_port), baudrate=_SOCKET_BAUDRATE,
                                  framer="rtu")
    return ModbusTcpParams(host=link.host, port=link.tcp_port)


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
