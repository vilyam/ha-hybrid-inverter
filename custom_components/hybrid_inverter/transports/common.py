"""What the shipped transports share: the facts of their common link fields (the line settings of a serial port among
them), the link of a port and the connector of a byte link, the example host of their forms, what an errno behind a
failure says about the port, the stable name of a port, the two stream helpers that read a frame and drop stale
input, and the shared byte stream of the stream links (the text cable and the inverter's own USB port, DEVELOPING
§7.9, §7.10).

One `SharedStream` per port holds it for the Home Assistant process (`Host.shared`): an entry and its probes share the
one open port, and a holder with other line settings is refused (CONFLICT). The port opens at the first exchange, not
in `open`, so an inverter that is off or a port that is busy never fails an entry's load; the last holder closes it,
and so does any failure of the port but a timeout. `StreamCarrier` is the carrier `shell.carrier.CodecPort` sends the
engine's frames through: before each request it keeps the spacing and drops what the line holds, so a late reply
never answers the next request; it holds the link timeout (INV13). The stream takes its opener injected (`Opener`),
so each stream link is the same stream behind an opener of its own (`stream_port`).
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import Any, Protocol

from ..core.effects import Port, PortError, Response
from ..core.engine import Engine
from ..core.transport import Link, facts
from ..core.types import LinkError, LinkTiming
from ..shell.carrier import Carrier, CodecPort
from ..shell.connect import Connector, Host, LinkRefused
from ..shell.log import logged

RTU_UNITS = (1, 247)                             # an RTU line addresses 1-247; 0 broadcasts and is refused
TCP_PORTS = (1, 65_535)
EXAMPLE_HOST = "converter.local"                 # the `{example_url}` of `invalid_address` on a host field

TCP_PORT = facts("number", low=TCP_PORTS[0], high=TCP_PORTS[1], family="port")
RTU_UNIT = facts("number", section=True, low=RTU_UNITS[0], high=RTU_UNITS[1], family="value")

PARITIES: Mapping[str, str] = MappingProxyType({"N": "none", "E": "even", "O": "odd"})   # stored -> form option
BAUDRATE = facts("number", section=True, low=1, high=10_000_000, family="value")
BYTESIZE = facts("number", section=True, low=7, high=8, family="value")
PARITY = facts("choice", section=True, options=PARITIES, family="value")
STOPBITS = facts("number", section=True, low=1, high=2, family="value")

# the port's problem by the errno behind a failure; the first match wins, so EBUSY beats the others. EPERM is the
# refusal of a device the container may not open (a hidraw node that appeared after Home Assistant started)
ERRNO_KINDS: tuple[tuple[int, LinkError], ...] = (
    (errno.EBUSY, LinkError.PORT_BUSY), (errno.EADDRINUSE, LinkError.PORT_BUSY),
    (errno.ENOENT, LinkError.PORT_MISSING), (errno.EACCES, LinkError.PORT_ACCESS),
    (errno.EPERM, LinkError.PORT_ACCESS))


@dataclass(frozen=True, slots=True, kw_only=True)
class PortLink(Link):
    """A link to a port: a device of this host, or a URL the transport opens. Its endpoint is the port, so the links
    that name one port share its endpoint record, whatever speaks on it."""

    port: str = field(metadata=facts("serial_port"))

    @property
    def endpoint(self) -> str:
        if not self.port:
            raise ValueError(f"a {self.transport} link needs a port")
        return self.port


class ByteConnector[L: Link](Connector[L]):
    """The connector of a byte link: its port is a `shell.carrier.CodecPort`, which carries any engine that has
    frames."""

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None


def port_error(err: OSError) -> PortError:
    """The PortError an OSError means: the port's problem by its errno, else a failed connection."""
    return PortError(next((kind for code, kind in ERRNO_KINDS if code == err.errno), LinkError.CONNECTION))


async def stable_port(port: str, host: Host, field: str, error: str) -> str:
    """A port a probe may read: a URL passes; a device path of this host must be present (else LinkRefused on `field`
    with `error`) and a USB adapter is stored as its by-id alias, which survives a replug."""
    if "://" in port:
        return port
    if not await host.serial_present(port):
        raise LinkRefused(field, error)
    return await host.serial_by_id(port)


async def discard_input(reader: asyncio.StreamReader) -> None:
    """Drop what the reader already holds: a late reply to an earlier request must not answer the next one. A read
    returns buffered bytes without suspending and the first suspension ends it (`timeout(0)`); `b""` is the end of the
    stream, which never suspends, so it raises ConnectionResetError instead of looping."""
    try:
        async with asyncio.timeout(0):
            while True:
                if not await reader.read(4096):
                    raise ConnectionResetError("the far end closed the stream")
    except TimeoutError:
        return


async def read_frame(reader: asyncio.StreamReader, size: Callable[[bytes], int | None], head: bytes = b"") -> bytes:
    """One frame: byte by byte, from `head` on, until `size` knows its length, then the rest."""
    while (total := size(head)) is None:
        head += await reader.readexactly(1)
    return head + await reader.readexactly(max(0, total - len(head)))


# ---------------------------------------------------------------- the shared byte stream of the stream links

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
        endpoint's epoch (shell/port.py) and opens it again."""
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
        """The port opened with `link`; a failure as the PortError it means: an OSError by its errno, else
        CONNECTION (a connect timeout, a URL serialx cannot use, a line setting the far end refuses, a serial proxy
        of Home Assistant that is not ready yet)."""
        try:
            return await self._opener(link)
        except PortError:
            raise
        except OSError as err:
            raise port_error(err) from err
        except Exception as err:                     # the opener's own failure: the port could not be had
            raise PortError(LinkError.CONNECTION) from err

    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None], timing: LinkTiming) -> bytes:
        """Send one request and return its reply, whose end `size` finds, within the link timeout; a port that is
        closed, or that its far end closed or lost, is opened again first."""
        opened = self._open
        if opened is None or opened[1].is_closing():
            assert self._link is not None            # an exchange runs inside a holder's `open` context
            await self.close()
            opened = self._open = await self._connect(self._link)
        reader, writer = opened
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
async def stream_port[L: Link](opener: Opener[L], link: L, engine: Engine, host: Host,
                               timing: LinkTiming) -> AsyncGenerator[Port]:
    """The port of the link's stream, held for the context and shared with every other holder of it: one stream per
    transport and endpoint for the process, opened by `opener` at the first exchange. PortError CONFLICT when another
    holder has another link (other line settings)."""
    frames = engine.frames
    assert frames is not None                    # V1: a family lists only transports that carry its engine
    stream = host.shared(f"{link.transport}:{link.endpoint}", partial(SharedStream, opener))
    stream.join(host.holder, link)
    try:
        yield CodecPort(StreamCarrier(stream, timing), frames, 0)      # neither text protocol has an address
    finally:
        await stream.async_leave(host.holder)
