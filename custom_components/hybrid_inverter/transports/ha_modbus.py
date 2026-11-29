"""The transports over Home Assistant's shared Modbus connection (DEVELOPING §7.1): a serial line, RTU over a TCP
socket and Modbus TCP.

Their ports carry the requests of the engines that speak `modbus` (engines.modbus_blocks), mapped onto
modbus_connection's unit: FC03 for reads, FC16 for writes and nothing else, with the endpoint's link timing set
once, before the first request (INV3, INV14). Nothing here waits or gives up on a request by itself: the link
timeout is the library's (INV13). `classify_exception` is the one place where the library's failures become
`LinkError`s. modbus_connection is imported where a port is opened or a failure classified, so the transports'
pure side (forms, texts, link defaults) loads without it, as the tools and the profile validation need.
"""
from __future__ import annotations

import errno
from abc import abstractmethod
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

from ..core.effects import Port, PortError, Request, Response
from ..core.engine import Engine
from ..core.entry import EntryError
from ..core.keys import DATA_TRANSPORT
from ..core.profile import LinkDefaults, Profile
from ..core.transport import Field, Link, Transport
from ..core.types import LinkError
from ..engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from ..shell.connect import Connector, Host, LinkRefused
from ..shell.log import logged
from .fields import (BAUDRATE, BYTESIZE, DEVICE_ID, EXAMPLE_HOST, HOST, LINK_SECTION, PARITY, PORT, RTU_UNITS, STOPBITS,
                     TCP_PORT, TCP_PORTS, diagnosis, get, host, netloc, number, socket_url, text)

if TYPE_CHECKING:
    from modbus_connection import ModbusSerialParams, ModbusTcpParams, ModbusUnit

MODBUS = "modbus"                    # the language of ReadRegisters and WriteRegisters (Engine.speaks)
PARITIES: Mapping[str, str] = {"N": "none", "E": "even", "O": "odd"}      # stored -> form option
_STORED_PARITY = {option: stored for stored, option in PARITIES.items()}
_LINE = {BAUDRATE: (1, 10_000_000), BYTESIZE: (5, 8), STOPBITS: (1, 2)}
_SOCKET_BAUDRATE = 115200            # HA's spelling of RTU over a socket: tmodbus's 1.75 ms frame-gap floor
_SOCKET_SCHEME = "socket"            # a typed socket:// port is RTU over TCP

# errno anywhere behind the failure names the port's problem; the first match wins, so EBUSY beats the others
_ERRNO_KINDS: tuple[tuple[int, LinkError], ...] = (
    (errno.EBUSY, LinkError.PORT_BUSY), (errno.EADDRINUSE, LinkError.PORT_BUSY),
    (errno.ENOENT, LinkError.PORT_MISSING), (errno.EACCES, LinkError.PORT_ACCESS))
_IN_USE = "device_in_use"            # HA's modbus: the endpoint is open with other line settings (connection.py L134-143)
_NOT_READY = "ConfigEntryNotReady"   # an ESPHome serial proxy that is not ready yet, matched by class name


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
    from modbus_connection import (ClientClosedError, ModbusConnectionError, ModbusExceptionError,
                                   ModbusProtocolError, ModbusTimeoutError)
    if isinstance(exc, ModbusExceptionError):
        code = exc.exception_code
        return PortError(LinkError.REJECTED, int(code) if isinstance(code, int) else None)
    # modbus_connection's classes, a subclass before its base (MC:exceptions.py L47-75)
    kinds: tuple[tuple[type[BaseException], LinkError], ...] = (
        (ModbusTimeoutError, LinkError.TIMEOUT), (ModbusProtocolError, LinkError.PROTOCOL),
        (ClientClosedError, LinkError.CLOSED), (ModbusConnectionError, LinkError.CONNECTION))
    for cls, kind in kinds:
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


class UnitPort:
    """core.effects.Port over one modbus_connection unit: FC03 reads and FC16 writes only."""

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


# ---------------------------------------------------------------- the links

@dataclass(frozen=True, slots=True)
class SerialLink(Link):
    """A serial port with its line settings."""

    transport: ClassVar[str] = "serial"
    device_id: int
    port: str | None = None
    baudrate: int = 9600
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1

    @property
    def endpoint(self) -> str:
        if not self.port:
            raise ValueError("a serial link needs a port")
        return self.port


@dataclass(frozen=True, slots=True)
class GatewayLink(Link):
    """A converter or a gateway on the network: its host and TCP port."""

    device_id: int
    host: str | None = None
    tcp_port: int | None = None

    def _netloc(self) -> str:
        if not self.host or self.tcp_port is None:
            raise ValueError("a TCP link needs a host and a port")
        return netloc(self.host.lower(), self.tcp_port)    # one record per gateway, however its name is typed


@dataclass(frozen=True, slots=True)
class RtuOverTcpLink(GatewayLink):
    """A transparent converter: Modbus RTU over a TCP socket."""

    transport: ClassVar[str] = "rtu_over_tcp"

    @property
    def endpoint(self) -> str:
        return f"socket://{self._netloc()}"


@dataclass(frozen=True, slots=True)
class ModbusTcpLink(GatewayLink):
    """A Modbus TCP to RTU gateway."""

    transport: ClassVar[str] = "modbus_tcp"

    @property
    def endpoint(self) -> str:
        return f"tcp://{self._netloc()}"


# ---------------------------------------------------------------- the transports

_UNIT = Field(DEVICE_ID, "number", section=True, low=RTU_UNITS[0], high=RTU_UNITS[1])


class _HomeAssistantModbus(Transport, Connector):
    """Home Assistant's shared Modbus connection: one unit per entry, on the endpoint's link timing."""

    def carries(self, engine: Engine) -> bool:
        return engine.speaks == MODBUS

    @abstractmethod
    def params(self, link: Link) -> ModbusSerialParams | ModbusTcpParams:
        """The parameters of a link's shared connection, spelt as Home Assistant's modbus spells them."""

    def open(self, link: Link, engine: Engine, host_: Host,
             timing: tuple[float, float]) -> AbstractAsyncContextManager[Port]:
        return self._open(link, host_, timing)

    @asynccontextmanager
    async def _open(self, link: Link, host_: Host, timing: tuple[float, float]) -> AsyncIterator[Port]:
        assert isinstance(link, SerialLink | GatewayLink)
        async with AsyncExitStack() as stack:
            unit = await self._unit(stack, link, host_)
            yield UnitPort(unit, timeout_s=timing[0], spacing_s=timing[1])

    @logged("Holding the Modbus unit {link.device_id} on {link.endpoint} for {host_.holder}",
            failure="Home Assistant refused the Modbus unit on {link.endpoint}: {error!r}")
    async def _unit(self, stack: AsyncExitStack, link: SerialLink | GatewayLink, host_: Host) -> ModbusUnit:
        try:
            return await stack.enter_async_context(host_.modbus_unit(self.params(link), link.device_id))
        except Exception as err:                       # HA refused the hold: device_in_use, or a port of its own
            raise classify_exception(err) from err


class Serial(_HomeAssistantModbus):
    """A cable to a COM or USB port of this host (or an ESPHome serial proxy Home Assistant lists)."""

    kind = "serial"
    fields = (Field(PORT, "serial_port"), Field(BAUDRATE, "number", section=True, low=1, high=10_000_000), _UNIT,
              Field(BYTESIZE, "number", section=True, low=5, high=8),
              Field(PARITY, "choice", section=True, options=tuple(PARITIES.values())),
              Field(STOPBITS, "number", section=True, low=1, high=2))
    address_field = PORT
    errors = frozenset({"port_missing", "port_busy", "port_access", "cannot_connect_serial", "no_answer_serial",
                        "no_modbus_serial", "garbled_serial"})
    defaults_fields = {BAUDRATE: "int", BYTESIZE: "int", PARITY: "str", STOPBITS: "int", DEVICE_ID: "int"}
    example = socket_url(EXAMPLE_HOST, 8899)
    _OWN = {LinkError.TIMEOUT: "no_answer_serial", LinkError.CONNECTION: "cannot_connect_serial",
            LinkError.CLOSED: "cannot_connect_serial", LinkError.PORT_MISSING: "port_missing",
            LinkError.PORT_ACCESS: "port_access", LinkError.PORT_BUSY: "port_busy",
            LinkError.PROTOCOL: "garbled_serial", LinkError.IMPLAUSIBLE: "garbled_serial"}

    def parse(self, data: Mapping[str, Any]) -> SerialLink:
        parity = text(data, PARITY)
        if parity not in PARITIES:
            raise EntryError(f"{PARITY} is none of {tuple(PARITIES)}: {parity!r}")
        return SerialLink(number(data, DEVICE_ID, *RTU_UNITS), port=text(data, PORT),
                          baudrate=number(data, BAUDRATE, *_LINE[BAUDRATE]),
                          bytesize=number(data, BYTESIZE, *_LINE[BYTESIZE]), parity=parity,
                          stopbits=number(data, STOPBITS, *_LINE[STOPBITS]))

    def data(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, SerialLink)
        return {DATA_TRANSPORT: self.kind, DEVICE_ID: link.device_id, PORT: link.port, BAUDRATE: link.baudrate,
                BYTESIZE: link.bytesize, PARITY: link.parity, STOPBITS: link.stopbits}

    def from_form(self, values: Mapping[str, Any]) -> Link:
        line, port = values[LINK_SECTION], values[PORT].strip()
        if urlsplit(port).scheme.lower() == _SOCKET_SCHEME:
            return _socket_link(port, line[DEVICE_ID])
        return SerialLink(line[DEVICE_ID], port=port, baudrate=line[BAUDRATE], bytesize=line[BYTESIZE],
                          parity=_STORED_PARITY[line[PARITY]], stopbits=line[STOPBITS])

    def form_values(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, SerialLink)
        return {PORT: link.port, LINK_SECTION: {BAUDRATE: link.baudrate, DEVICE_ID: link.device_id,
                                               BYTESIZE: link.bytesize, PARITY: PARITIES[link.parity],
                                               STOPBITS: link.stopbits}}

    def diagnose(self, error: LinkError, *, frame_seen: bool) -> str:
        return diagnosis(self._OWN, "no_modbus_serial", error, frame_seen=frame_seen)

    def defaults(self, families: Iterable[Profile]) -> dict[str, Any]:
        """The families' agreed fields, the parity as the form's option."""
        found = Transport.defaults(self, families)
        if PARITY in found:
            found[PARITY] = PARITIES.get(found[PARITY], found[PARITY])
        return found

    def accepts(self, defaults: LinkDefaults) -> bool:
        if not Transport.accepts(self, defaults):
            return False
        values = defaults.values
        within = all(isinstance(values[key], int) and low <= values[key] <= high for key, (low, high) in _LINE.items())
        unit = values[DEVICE_ID]
        return values[PARITY] in PARITIES and within and isinstance(unit, int) and RTU_UNITS[0] <= unit <= RTU_UNITS[1]

    def prefill(self, link: Link, others: Iterable[Link]) -> Link | None:
        """A serial port already in use keeps its line settings: one port has one set (§7.6)."""
        if not isinstance(link, SerialLink):
            return None
        shared = next((other for other in others if isinstance(other, SerialLink) and other.port == link.port), None)
        return None if shared is None else replace(shared, port=link.port, device_id=link.device_id)

    async def prepare(self, link: Link, host_: Host) -> Link:
        """A device path of this host (no URL) must be present; a USB adapter is stored as its by-id alias."""
        if not isinstance(link, SerialLink) or "://" in (link.port or ""):
            return link
        if not await host_.serial_present(link.port or ""):
            raise LinkRefused(PORT, "port_missing")
        return replace(link, port=await host_.serial_by_id(link.port or ""))

    def params(self, link: Link) -> ModbusSerialParams:
        from modbus_connection import ModbusSerialParams
        assert isinstance(link, SerialLink)
        return ModbusSerialParams(device=link.port, baudrate=link.baudrate, bytesize=link.bytesize,
                                  parity=link.parity, stopbits=link.stopbits, framer="rtu")


def _socket_link(url: str, device_id: int) -> RtuOverTcpLink:
    """A typed `socket://host:port`: RTU over TCP; ValueError when the URL names no host and port."""
    parts = urlsplit(url)
    if not parts.hostname or not TCP_PORTS[0] <= (parts.port or 0) <= TCP_PORTS[1]:   # .port raises for garbage
        raise ValueError(f"not a socket://host:port URL: {url!r}")
    return RtuOverTcpLink(device_id, host=parts.hostname, tcp_port=parts.port)


class _Gateway(_HomeAssistantModbus):
    """A converter or gateway on the network: host, TCP port and the unit id."""

    units: ClassVar[tuple[int, int]] = RTU_UNITS
    link_class: ClassVar[type[GatewayLink]]
    errors = frozenset({"cannot_connect_tcp", "no_answer_tcp", "no_modbus_tcp", "garbled_tcp", "port_busy"})
    address_field = HOST
    defaults_fields = {DEVICE_ID: "int"}
    takes_port = True
    example = EXAMPLE_HOST
    _OWN = {LinkError.TIMEOUT: "no_answer_tcp", LinkError.CONNECTION: "cannot_connect_tcp",
            LinkError.CLOSED: "cannot_connect_tcp", LinkError.PORT_MISSING: "cannot_connect_tcp",
            LinkError.PORT_ACCESS: "cannot_connect_tcp", LinkError.PORT_BUSY: "port_busy",
            LinkError.PROTOCOL: "garbled_tcp", LinkError.IMPLAUSIBLE: "garbled_tcp"}

    def parse(self, data: Mapping[str, Any]) -> GatewayLink:
        return self.link_class(number(data, DEVICE_ID, *self.units), host=text(data, HOST),
                               tcp_port=number(data, TCP_PORT, *TCP_PORTS))

    def data(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, GatewayLink)
        return {DATA_TRANSPORT: self.kind, DEVICE_ID: link.device_id, HOST: link.host, TCP_PORT: link.tcp_port}

    def from_form(self, values: Mapping[str, Any]) -> Link:
        return self.link_class(values[LINK_SECTION][DEVICE_ID], host=host(get(values, HOST, str)),
                               tcp_port=values[TCP_PORT])

    def form_values(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, GatewayLink)
        return {HOST: link.host, TCP_PORT: link.tcp_port, LINK_SECTION: {DEVICE_ID: link.device_id}}

    def diagnose(self, error: LinkError, *, frame_seen: bool) -> str:
        return diagnosis(self._OWN, "no_modbus_tcp", error, frame_seen=frame_seen)

    def accepts(self, defaults: LinkDefaults) -> bool:
        unit = defaults.values.get(DEVICE_ID)
        return Transport.accepts(self, defaults) and isinstance(unit, int) and RTU_UNITS[0] <= unit <= RTU_UNITS[1]


class RtuOverTcp(_Gateway):
    """A transparent converter (an Elfin EW11, a USR-TCP232 or ser2net): RTU over a TCP socket."""

    kind = "rtu_over_tcp"
    link_class = RtuOverTcpLink
    fields = (Field(HOST, "host"), Field(TCP_PORT, "number", low=TCP_PORTS[0], high=TCP_PORTS[1]), _UNIT)

    def params(self, link: Link) -> ModbusSerialParams:
        # RTU over TCP is a serial link on a socket:// device (HA:components/modbus/connection.py L40-58), its host
        # lower-cased like the endpoint key
        from modbus_connection import ModbusSerialParams
        assert isinstance(link, RtuOverTcpLink) and link.host and link.tcp_port is not None
        return ModbusSerialParams(device=socket_url(link.host.lower(), link.tcp_port), baudrate=_SOCKET_BAUDRATE,
                                  framer="rtu")


class ModbusTcp(_Gateway):
    """A Modbus TCP to RTU gateway; Modbus TCP addresses units 1-255."""

    kind = "modbus_tcp"
    link_class = ModbusTcpLink
    units = (1, 255)
    fields = (Field(HOST, "host"), Field(TCP_PORT, "number", low=TCP_PORTS[0], high=TCP_PORTS[1]),
              Field(DEVICE_ID, "number", section=True, low=1, high=255))
    # Home Assistant's modbus connection opens a Modbus TCP socket within tmodbus's connect timeout, 10 s, not within
    # the request timeout (MC:tmodbus/__init__.py L240-249); a serial port and RTU over TCP open within the timeout
    opening_s = 10.0

    def params(self, link: Link) -> ModbusTcpParams:
        # Modbus TCP takes no framer (MC:_client.py L62-101 deprecates it)
        from modbus_connection import ModbusTcpParams
        assert isinstance(link, ModbusTcpLink)
        return ModbusTcpParams(host=link.host, port=link.tcp_port)
