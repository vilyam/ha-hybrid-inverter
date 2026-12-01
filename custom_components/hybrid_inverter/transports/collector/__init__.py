"""The vendor's Wi-Fi collector (beta; DEVELOPING §7.8): Home Assistant listens on a TCP port, tells the collector to
dial in, and sends the engine's frames through it (`link.py`, `frame.py`).

It carries any engine that has frames on a byte link (`Engine.frames`). One listener per port serves one collector,
kept for the Home Assistant process (`Host.shared`); an entry and its flow probes hold it while they use it, and a
setup search holds it while it lists the collectors that dial in.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from ipaddress import IPv4Address
from types import MappingProxyType
from typing import Any, ClassVar, cast

from ...core.effects import Port, PortError
from ...core.engine import Engine
from ...core.transport import EntryError, Link, facts
from ...core.types import LinkError, LinkTiming, is_int
from ...shell.carrier import CodecPort
from ...shell.connect import Connector, Host
from ..common import RTU_UNIT, TCP_PORT
from .link import CONNECT_WAIT_S, SEARCH_S, CollectorCarrier, CollectorListener


@dataclass(frozen=True, slots=True, kw_only=True)
class CollectorLink(Link):
    """The collector at the IPv4 address `host`, which dials the listener port `tcp_port`."""

    transport: ClassVar[str] = "collector"
    tcp_port: int = field(metadata=TCP_PORT)
    host: str = field(metadata=facts("host"))
    device_id: int = field(metadata=RTU_UNIT)

    def __post_init__(self) -> None:
        """Its address is one a collector can have: its command and the listener's check need an IPv4 address of one
        device, so a name, an IPv6 literal, a broadcast, multicast or loopback address is refused (EntryError, a
        ValueError: the form's `invalid_address`, an unusable entry)."""
        try:
            address = IPv4Address(self.host)
        except ValueError as err:
            raise EntryError(f"not an IPv4 address: {self.host!r}") from err
        if address.is_unspecified or address.is_loopback or address.is_multicast or address.is_reserved:
            raise EntryError(f"no collector's address: {self.host!r}")

    @property
    def endpoint(self) -> str:
        return f"collector://:{self.tcp_port}"       # one collector per listener port


class Collector(Connector[CollectorLink]):
    """The inverter's own Wi-Fi collector, which dials Home Assistant."""

    link = CollectorLink
    diagnoses = MappingProxyType({
        LinkError.TIMEOUT: "no_answer_collector", LinkError.CONNECTION: "cannot_connect_collector",
        LinkError.CLOSED: "cannot_connect_collector", LinkError.PORT_MISSING: "cannot_connect_collector",
        LinkError.PORT_ACCESS: "collector_port_busy", LinkError.PORT_BUSY: "collector_port_busy",
        LinkError.PROTOCOL: "garbled_collector", LinkError.IMPLAUSIBLE: "garbled_collector"})
    silent = "no_modbus_collector"
    opening_s = CONNECT_WAIT_S                       # a request waits for the collector to dial in and be told apart
    searches = True
    example = "192.168.1.50"

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    @asynccontextmanager
    async def open(self, link: CollectorLink, engine: Engine, host: Host, timing: LinkTiming) -> AsyncGenerator[Port]:
        """The listener on the link's port is held for the context, shared with every other holder of it."""
        frames = engine.frames
        assert frames is not None                    # V1: a family lists only transports that carry its engine
        line = _listener(host, link.tcp_port)
        line.join(host.holder, link.host)
        try:
            yield CodecPort(CollectorCarrier(line, link.device_id, link.host, timing), frames, link.device_id)
        finally:
            await line.async_leave(host.holder)

    async def discover(self, host: Host, defaults: Mapping[str, Any]) -> tuple[str, ...]:
        """The collectors that dial the form's default listener port during a search (DEVELOPING §7.8); none when the
        families give no port or the port cannot be had (the probe then says why)."""
        port = defaults.get("tcp_port")
        if not is_int(port):                         # the families agree on no port
            return ()
        line = _listener(host, cast("int", port))
        line.join(host.holder, None)
        try:
            return await line.search(SEARCH_S)
        except PortError:
            return ()
        finally:
            await line.async_leave(host.holder)


def _listener(host: Host, port: int) -> CollectorListener:
    """The process's listener on `port`, shared by everything that uses it."""
    return host.shared(f"collector:{port}", partial(CollectorListener, port, host.source_address))
