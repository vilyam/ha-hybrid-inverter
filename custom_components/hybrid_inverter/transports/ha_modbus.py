"""The transports over Home Assistant's shared Modbus connection (DEVELOPING §7.1): a serial line, RTU over a TCP
socket and Modbus TCP.

Their ports carry the engines whose requests are FC03 reads and FC16 writes (`SENDS`, engines.modbus_blocks), mapped
onto modbus_connection's unit, with the endpoint's link timing set once, before the first request (INV3, INV14).
Nothing here waits or gives up on a request by itself: the link timeout is the library's (INV13).
`classify_exception` is the one place where the library's failures become `LinkError`s. modbus_connection is
imported where a port is opened or a failure classified, so the transports' pure side (links, forms, texts) loads
without it, as the tools and the profile validation need.
"""
from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal
from urllib.parse import urlsplit

from ..core.effects import Port, PortError, Request, Response
from ..core.engine import Engine
from ..core.transport import Link, facts, host
from ..core.types import LinkError, LinkTiming
from ..engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from ..shell.connect import Connector, Host, LinkRefused
from ..shell.log import logged
from .common import ERRNO_KINDS, EXAMPLE_HOST, RTU_UNIT, TCP_PORT, TCP_PORTS

if TYPE_CHECKING:
    from modbus_connection import ModbusSerialParams, ModbusTcpParams, ModbusUnit

SENDS: frozenset[type[Request]] = frozenset({ReadRegisters, WriteRegisters})   # what the library's unit maps
_PARITIES: Mapping[str, str] = MappingProxyType({"N": "none", "E": "even", "O": "odd"})   # stored -> form option
_SOCKET_BAUDRATE = 115200            # HA's spelling of RTU over a socket: tmodbus's 1.75 ms frame-gap floor
_SOCKET_SCHEME = "socket"            # a typed socket:// port is RTU over TCP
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
    for code, kind in ERRNO_KINDS:                    # an errno anywhere behind the failure names the port's problem
        if code in codes:
            return PortError(kind)
    if any(getattr(link, "translation_key", None) == _IN_USE for link in chain):
        return PortError(LinkError.CONFLICT)
    return next((err for link in chain if (err := _by_class(link)) is not None), PortError(LinkError.UNKNOWN))


class UnitPort:
    """core.effects.Port over one modbus_connection unit: FC03 reads and FC16 writes only."""

    def __init__(self, unit: ModbusUnit, timing: LinkTiming) -> None:
        """Set the endpoint's link timing on the unit, before any request (INV14)."""
        unit.require_timeout(timing.timeout_s)
        unit.set_message_spacing(timing.spacing_s)
        self._unit = unit

    @property
    def connected(self) -> bool:
        """True while the shared connection is open."""
        return self._unit.connected

    async def transact(self, request: Request) -> Response:
        """Send one request and return its register words (None for an FC16 ack); raise PortError on a failure."""
        try:
            match request:
                case ReadRegisters(address, count):
                    return tuple(await self._unit.read_holding_registers(address, count))
                case WriteRegisters(address, values):
                    await self._unit.write_registers(address, list(values))
                    return None
        except Exception as err:
            raise classify_exception(err) from err
        raise PortError(LinkError.UNKNOWN)

    async def recycle(self) -> None:
        """Drop the shared link; the next request of any of its consumers reconnects."""
        await self._unit.disconnect()


# ---------------------------------------------------------------- the links

def netloc(host_name: str, port: int) -> str:
    """`host:port`, an IPv6 literal in brackets."""
    bracketed = host_name if ":" not in host_name or host_name.startswith("[") else f"[{host_name}]"
    return f"{bracketed}:{port}"


def socket_url(host_name: str, port: int) -> str:
    """`socket://host:port`, an IPv6 literal in brackets."""
    return f"{_SOCKET_SCHEME}://{netloc(host_name, port)}"


@dataclass(frozen=True, slots=True, kw_only=True)
class SerialLink(Link):
    """A serial port with its line settings, as the library takes them (7 or 8 data bits for RTU)."""

    transport: ClassVar[str] = "serial"
    port: str = field(metadata=facts("serial_port"))
    baudrate: int = field(metadata=facts("number", section=True, low=1, high=10_000_000, family="value"))
    device_id: int = field(metadata=RTU_UNIT)
    bytesize: Literal[7, 8] = field(metadata=facts("number", section=True, low=7, high=8, family="value"))
    parity: Literal["N", "E", "O"] = field(metadata=facts("choice", section=True, options=_PARITIES, family="value"))
    stopbits: Literal[1, 2] = field(metadata=facts("number", section=True, low=1, high=2, family="value"))

    @property
    def endpoint(self) -> str:
        if not self.port:
            raise ValueError("a serial link needs a port")
        return self.port


@dataclass(frozen=True, slots=True, kw_only=True)
class GatewayLink(Link):
    """A converter or a gateway on the network: its host, its TCP port and the unit behind it. Its endpoint has the
    host lower-cased: one record per gateway, however its name is typed."""

    host: str = field(metadata=facts("host"))
    tcp_port: int = field(metadata=TCP_PORT)
    device_id: int = field(metadata=RTU_UNIT)


@dataclass(frozen=True, slots=True, kw_only=True)
class RtuOverTcpLink(GatewayLink):
    """A transparent converter: Modbus RTU over a TCP socket."""

    transport: ClassVar[str] = "rtu_over_tcp"

    @property
    def endpoint(self) -> str:
        return socket_url(self.host.lower(), self.tcp_port)


@dataclass(frozen=True, slots=True, kw_only=True)
class ModbusTcpLink(GatewayLink):
    """A Modbus TCP to RTU gateway; Modbus TCP addresses units 1-255."""

    transport: ClassVar[str] = "modbus_tcp"
    device_id: int = field(metadata=facts("number", section=True, low=1, high=255, family="value"))

    @property
    def endpoint(self) -> str:
        return f"tcp://{netloc(self.host.lower(), self.tcp_port)}"


# ---------------------------------------------------------------- the transports

class _HomeAssistantModbus[L: SerialLink | GatewayLink](Connector[L]):
    """Home Assistant's shared Modbus connection: one unit per entry, on the endpoint's link timing."""

    def carries(self, engine: Engine) -> bool:
        return engine.requests <= SENDS

    @abstractmethod
    def params(self, link: L) -> ModbusSerialParams | ModbusTcpParams:
        """The parameters of a link's shared connection, spelt as Home Assistant's modbus spells them."""

    @asynccontextmanager
    async def open(self, link: L, engine: Engine, host: Host, timing: LinkTiming) -> AsyncGenerator[Port]:
        async with AsyncExitStack() as stack:
            unit = await self._unit(stack, link, host)
            yield UnitPort(unit, timing)

    @logged("Holding the Modbus unit {link.device_id} on a {link.transport} link for {host.holder}",
            failure="Home Assistant refused the Modbus unit on {link.endpoint}: {error!r}")
    async def _unit(self, stack: AsyncExitStack, link: L, host: Host) -> ModbusUnit:
        try:
            return await stack.enter_async_context(host.modbus_unit(self.params(link), link.device_id))
        except Exception as err:                       # HA refused the hold: device_in_use, or a port of its own
            raise classify_exception(err) from err


class Serial(_HomeAssistantModbus[SerialLink]):
    """A cable to a COM or USB port of this host (or an ESPHome serial proxy Home Assistant lists)."""

    link = SerialLink
    diagnoses = MappingProxyType({
        LinkError.TIMEOUT: "no_answer_serial", LinkError.CONNECTION: "cannot_connect_serial",
        LinkError.CLOSED: "cannot_connect_serial", LinkError.PORT_MISSING: "port_missing",
        LinkError.PORT_ACCESS: "port_access", LinkError.PORT_BUSY: "port_busy",
        LinkError.PROTOCOL: "garbled_serial", LinkError.IMPLAUSIBLE: "garbled_serial"})
    silent = "no_modbus_serial"
    example = socket_url(EXAMPLE_HOST, 8899)

    def from_form(self, values: Mapping[str, Any]) -> Link:
        """A serial port; a typed socket:// is RTU over TCP to that socket, with the form's unit."""
        link = self.link.from_form(values)
        return _socket_link(link.port, link.device_id) if urlsplit(link.port).scheme.lower() == _SOCKET_SCHEME else link

    def prefill(self, link: SerialLink, others: Iterable[Link]) -> SerialLink | None:
        """A serial port already in use keeps its line settings: one port has one set (§7.6)."""
        shared = next((other for other in others if isinstance(other, SerialLink) and other.port == link.port), None)
        return None if shared is None else replace(shared, port=link.port, device_id=link.device_id)

    async def prepare(self, link: SerialLink, host: Host) -> Link:
        """A device path of this host (no URL) must be present; a USB adapter is stored as its by-id alias."""
        if "://" in link.port:
            return link
        if not await host.serial_present(link.port):
            raise LinkRefused(self.address_field, self.diagnoses[LinkError.PORT_MISSING])
        return replace(link, port=await host.serial_by_id(link.port))

    def params(self, link: SerialLink) -> ModbusSerialParams:
        from modbus_connection import ModbusSerialParams
        return ModbusSerialParams(device=link.port, baudrate=link.baudrate, bytesize=link.bytesize,
                                  parity=link.parity, stopbits=link.stopbits, framer="rtu")


def _socket_link(url: str, device_id: int) -> RtuOverTcpLink:
    """A typed `socket://host:port`: RTU over TCP, its host checked as the RTU-over-TCP form checks one (a URL's port
    passes through no selector, so its range is checked here); ValueError for an unusable one."""
    parts = urlsplit(url)
    port = parts.port                                   # raises ValueError for garbage
    if not parts.hostname or port is None or not TCP_PORTS[0] <= port <= TCP_PORTS[1]:
        raise ValueError(f"not a socket://host:port URL: {url!r}")
    return RtuOverTcpLink(host=host(parts.hostname), tcp_port=port, device_id=device_id)


class _Gateway[L: GatewayLink](_HomeAssistantModbus[L]):
    """A converter or gateway on the network: host, TCP port and the unit id."""

    diagnoses = MappingProxyType({
        LinkError.TIMEOUT: "no_answer_tcp", LinkError.CONNECTION: "cannot_connect_tcp",
        LinkError.CLOSED: "cannot_connect_tcp", LinkError.PORT_MISSING: "cannot_connect_tcp",
        LinkError.PORT_ACCESS: "cannot_connect_tcp", LinkError.PORT_BUSY: "port_busy",
        LinkError.PROTOCOL: "garbled_tcp", LinkError.IMPLAUSIBLE: "garbled_tcp"})
    silent = "no_modbus_tcp"
    example = EXAMPLE_HOST


class RtuOverTcp(_Gateway[RtuOverTcpLink]):
    """A transparent converter (an Elfin EW11, a USR-TCP232 or ser2net): RTU over a TCP socket."""

    link = RtuOverTcpLink

    def params(self, link: RtuOverTcpLink) -> ModbusSerialParams:
        # RTU over TCP is a serial link on a socket:// device (HA:components/modbus/connection.py L40-58): the
        # endpoint, its host lower-cased
        from modbus_connection import ModbusSerialParams
        return ModbusSerialParams(device=link.endpoint, baudrate=_SOCKET_BAUDRATE, framer="rtu")


class ModbusTcp(_Gateway[ModbusTcpLink]):
    """A Modbus TCP to RTU gateway; Modbus TCP addresses units 1-255."""

    link = ModbusTcpLink
    # Home Assistant's modbus connection opens a Modbus TCP socket within tmodbus's connect timeout, 10 s, not within
    # the request timeout (MC:tmodbus/__init__.py L240-249); a serial port and RTU over TCP open within the timeout
    opening_s = 10.0

    def params(self, link: ModbusTcpLink) -> ModbusTcpParams:
        # Modbus TCP takes no framer (MC:_client.py L62-101 deprecates it)
        from modbus_connection import ModbusTcpParams
        return ModbusTcpParams(host=link.host, port=link.tcp_port)
