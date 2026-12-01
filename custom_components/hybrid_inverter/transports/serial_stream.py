"""The text cable (DEVELOPING §7.9): a serial port of this host, or a converter or proxy that serialx reaches by URL
(`socket://`, `rfc2217://`, `esphome://`, Home Assistant's `esphome-hass://`), carrying any engine with frames as a
byte stream. The kind names no protocol.

serialx locks a port for one opener, and a Reconfigure probes next to the loaded entry (§7.6). So one
`SharedStream` per port holds it for the Home Assistant process (`Host.shared`): an entry and its probes share the
one open port, and a holder with other line settings is refused (CONFLICT). The port opens at the first exchange,
not in `open`, so an inverter that is off or a port that is busy never fails a setup; the last holder closes it.
`StreamCarrier` is the carrier `shell.carrier.CodecPort` sends the engine's frames through: before each request it
keeps the spacing and drops what the line holds, so a late reply never answers the next request. A timeout keeps the
port; any other failure of the port closes it, and the next request opens a new link session. For this transport
the carrier holds the link timeout (INV13). serialx is imported where a port is opened, so the transport's pure side
loads without it, as the tools and the profile validation need. The stream takes its opener injected, so the
inverter's own USB port (`usb_hid.py`) is the same stream behind another opener (`stream_port`).
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from types import MappingProxyType
from typing import Any, ClassVar, Literal, Protocol

from ..core.effects import Port, PortError, Response
from ..core.engine import Engine
from ..core.transport import Link, facts
from ..core.types import LinkError, LinkTiming
from ..shell.carrier import Carrier, CodecPort
from ..shell.connect import Connector, Host
from ..shell.log import logged
from .common import (BAUDRATE, BYTESIZE, EXAMPLE_HOST, PARITY, STOPBITS, discard_input, port_error, read_frame,
                     stable_port)


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamLink(Link):
    """A serial port or a URL serialx opens, with its line settings. Neither text protocol addresses a unit on the
    wire, so the link names none."""

    transport: ClassVar[str] = "serial_stream"
    port: str = field(metadata=facts("serial_port"))
    baudrate: int = field(metadata=BAUDRATE)
    bytesize: Literal[7, 8] = field(metadata=BYTESIZE)
    parity: Literal["N", "E", "O"] = field(metadata=PARITY)
    stopbits: Literal[1, 2] = field(metadata=STOPBITS)

    @property
    def endpoint(self) -> str:
        """The port, as a Modbus cable's: one endpoint record per port, whatever speaks on it."""
        if not self.port:
            raise ValueError("a serial link needs a port")
        return self.port


class ByteWriter(Protocol):
    """What a stream needs of its port's writer; asyncio's `StreamWriter`, which serialx gives, is one. The stream
    always awaits `drain` after `write`, so a writer may send in `drain`."""

    def write(self, data: bytes) -> None:
        """Queue `data` for the port."""

    async def drain(self) -> None:
        """Wait until what was queued is on its way."""

    def close(self) -> None:
        """Begin to close the port."""

    async def wait_closed(self) -> None:
        """Wait until the port is closed; raise what it was lost with, if anything."""

    def is_closing(self) -> bool:
        """Whether the port is closed or closing, from either end."""


type Opener[L: Link] = Callable[[L], Awaitable[tuple[asyncio.StreamReader, ByteWriter]]]


async def open_serial(link: StreamLink) -> tuple[asyncio.StreamReader, ByteWriter]:
    """The link's port, opened by serialx with its line settings; PortError CONNECTION for a URL serialx cannot use
    or a setting the port does not take."""
    import serialx

    try:
        return await serialx.open_serial_connection(link.port, baudrate=link.baudrate, byte_size=link.bytesize,
                                                    parity=link.parity, stopbits=link.stopbits)
    except (serialx.SerialException, ValueError) as err:
        # an unknown scheme, a URL without its port, a line setting the far end refuses (an ESPHome proxy's parity)
        raise PortError(LinkError.CONNECTION) from err


class SharedStream[L: Link]:
    """One port for the Home Assistant process, opened by `opener` with its holders' link at the first exchange and
    closed by the last holder; each exchange runs under the caller's endpoint lock."""

    def __init__(self, opener: Opener[L]) -> None:
        self._opener = opener
        self._link: L | None = None                    # the holders' link: one port has one set of line settings
        self._holders: set[str] = set()
        self._open: tuple[asyncio.StreamReader, ByteWriter] | None = None
        self._idle_from = 0.0                          # when the last exchange ended, on the loop's clock

    @property
    def connected(self) -> bool:
        """True while the port is open and neither end closes it: a request that finds it otherwise advances the
        endpoint's epoch (shell/port.py)."""
        return self._open is not None and not self._open[1].is_closing()

    @logged("Holding a {link.transport} port for {holder}")
    def join(self, holder: str, link: L) -> None:
        """`holder` holds the port with `link`; PortError CONFLICT when another holder holds it with other line
        settings."""
        if self._link != link and self._holders - {holder}:
            raise PortError(LinkError.CONFLICT)
        self._link = link
        self._holders.add(holder)

    async def async_leave(self, holder: str) -> None:
        """`holder` lets go of the port; the last one closes it."""
        self._holders.discard(holder)
        if not self._holders:
            await self.close()

    async def close(self) -> None:
        """Close the port and wait until it is closed, so its lock is gone before anyone opens it again; the next
        exchange opens it: a new link session."""
        if self._open is None:
            return
        _, writer = self._open
        self._open = None
        writer.close()
        with contextlib.suppress(OSError):          # what the port was lost with, which is why it closes
            await writer.wait_closed()

    @logged("Opened a {link.transport} port")
    async def _connect(self, link: L) -> tuple[asyncio.StreamReader, ByteWriter]:
        """The port opened with `link`; a failure as the PortError it means."""
        try:
            return await self._opener(link)
        except OSError as err:                       # by its errno, else CONNECTION: a connect timeout too
            raise port_error(err) from err

    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None], timing: LinkTiming) -> bytes:
        """Send one request and return its reply, whose end `size` finds, within the link timeout."""
        if self._open is None:
            assert self._link is not None            # an exchange runs inside a holder's `open` context
            self._open = await self._connect(self._link)
        reader, writer = self._open
        loop = asyncio.get_running_loop()
        try:
            await asyncio.sleep(max(0.0, self._idle_from + timing.spacing_s - loop.time()))
            await discard_input(reader)              # a late reply to an earlier request, or a stray LF
            async with asyncio.timeout(timing.timeout_s):
                writer.write(payload)
                await writer.drain()
                return await read_frame(reader, size)
        except TimeoutError as err:
            # before OSError, its base: the port stays, and the quiet gap and the next discard drain a late reply
            raise PortError(LinkError.TIMEOUT) from err
        except OSError as err:                       # the port failed, or its far end closed it while it was idle
            await self.close()
            raise port_error(err) from err
        except asyncio.IncompleteReadError as err:   # its far end closed it inside a reply
            await self.close()
            raise PortError(LinkError.CONNECTION) from err
        finally:
            self._idle_from = loop.time()


class StreamCarrier(Carrier):
    """The carrier of one holder of a shared stream, on the endpoint's link timing."""

    def __init__(self, stream: SharedStream[Any], timing: LinkTiming) -> None:
        self._stream, self._timing = stream, timing

    @property
    def connected(self) -> bool:
        return self._stream.connected

    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None],
                       decode: Callable[[bytes], Response]) -> Response:
        return decode(await self._stream.exchange(payload, size, self._timing))

    async def recycle(self) -> None:
        await self._stream.close()


@asynccontextmanager
async def stream_port[L: Link](kind: str, opener: Opener[L], link: L, engine: Engine, host: Host,
                               timing: LinkTiming) -> AsyncGenerator[Port]:
    """The port of the link's stream, held for the context and shared with every other holder of it: one stream per
    transport kind and endpoint for the process, opened by `opener` at the first exchange. PortError CONFLICT when
    another holder has another link (other line settings)."""
    frames = engine.frames
    assert frames is not None                    # V1: a family lists only transports that carry its engine
    stream = host.shared(f"{kind}:{link.endpoint}", partial(SharedStream, opener))
    stream.join(host.holder, link)
    try:
        yield CodecPort(StreamCarrier(stream, timing), frames, 0)      # neither text protocol has an address
    finally:
        await stream.async_leave(host.holder)


class SerialStream(Connector[StreamLink]):
    """A cable to a COM or USB port of this host, or a converter or proxy that serialx reaches by URL, for an
    inverter that speaks a text protocol."""

    link = StreamLink
    diagnoses = MappingProxyType({
        LinkError.TIMEOUT: "no_answer_serial_stream", LinkError.CONNECTION: "cannot_connect_serial_stream",
        LinkError.CLOSED: "cannot_connect_serial_stream", LinkError.PORT_MISSING: "port_missing",
        LinkError.PORT_ACCESS: "port_access", LinkError.PORT_BUSY: "port_busy",
        LinkError.PROTOCOL: "garbled_serial_stream", LinkError.IMPLAUSIBLE: "garbled_serial_stream"})
    silent = "no_reply_serial_stream"
    # serialx's connect timeout of a network URL; a tty opens at once, but the value is one per transport
    opening_s = 10.0
    example = f"socket://{EXAMPLE_HOST}:8899"

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    def prefill(self, link: StreamLink, others: Iterable[Link]) -> StreamLink | None:
        """A port already in use keeps its line settings: one port has one set (§7.6)."""
        return next((other for other in others if isinstance(other, StreamLink) and other.port == link.port), None)

    async def prepare(self, link: StreamLink, host: Host) -> Link:
        """A URL passes; a device path of this host must be present, and a USB adapter is stored as its by-id
        alias."""
        port = await stable_port(link.port, host, self.address_field, self.diagnoses[LinkError.PORT_MISSING])
        return replace(link, port=port)

    def open(self, link: StreamLink, engine: Engine, host: Host,
             timing: LinkTiming) -> AbstractAsyncContextManager[Port]:
        """The port's stream, held for the context and shared with every other holder of it; it opens at the first
        exchange. PortError CONFLICT when another holder has other line settings."""
        return stream_port(self.kind, open_serial, link, engine, host, timing)
