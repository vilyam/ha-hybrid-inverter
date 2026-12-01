"""The text cable (DEVELOPING §7.9): a serial port of this host, or a converter or proxy that serialx reaches by URL
(`socket://`, `rfc2217://`, `esphome://`, Home Assistant's `esphome-hass://`), carrying any engine with frames as a
byte stream. The kind names no protocol.

serialx locks a port for one opener, and a Reconfigure probes next to the loaded entry (§7.6), so the port is the
shared stream of `common` (`SharedStream`, `StreamCarrier`, `stream_port`) behind `open_serial`, its opener: an entry
and its probes share the one open port, and a holder with other line settings is refused (CONFLICT). serialx is
imported where a port is opened, so the transport's pure side loads without it, as the tools and the profile
validation need.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import ClassVar, Literal

from ..core.effects import Port
from ..core.engine import Engine
from ..core.transport import Link
from ..core.types import LinkError, LinkTiming
from ..shell.connect import Host
from .common import (BAUDRATE, BYTESIZE, EXAMPLE_HOST, PARITY, STOPBITS, ByteConnector, ByteWriter, PortLink,
                     stable_port, stream_port)


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamLink(PortLink):
    """A serial port or a URL serialx opens, with its line settings. Neither text protocol addresses a unit on the
    wire, so the link names none."""

    transport: ClassVar[str] = "serial_stream"
    baudrate: int = field(metadata=BAUDRATE)
    bytesize: Literal[7, 8] = field(metadata=BYTESIZE)
    parity: Literal["N", "E", "O"] = field(metadata=PARITY)
    stopbits: Literal[1, 2] = field(metadata=STOPBITS)


async def open_serial(link: StreamLink) -> tuple[asyncio.StreamReader, ByteWriter]:
    """The link's port, opened by serialx with its line settings (`common.Opener`)."""
    import serialx

    return await serialx.open_serial_connection(link.port, baudrate=link.baudrate, byte_size=link.bytesize,
                                                parity=link.parity, stopbits=link.stopbits)


class SerialStream(ByteConnector[StreamLink]):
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
        return stream_port(open_serial, link, engine, host, timing)
