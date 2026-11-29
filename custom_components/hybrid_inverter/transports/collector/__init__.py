"""The vendor's Wi-Fi collector (beta; DEVELOPING §7.8): Home Assistant listens on a TCP port, tells the collector to
dial in, and sends the engine's frames through it (`link.py`, `frame.py`).

It carries any engine that has frames on a byte link (`Engine.frames`). One listener per port serves one collector,
kept for the Home Assistant process (`Host.shared`); an entry and its flow probes hold it while they use it.
"""
from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import ClassVar

from ...core.effects import Port
from ...core.engine import Engine
from ...core.transport import Link, facts
from ...core.types import LinkError
from ...shell.carrier import CodecPort
from ...shell.connect import Connector, Host
from ..common import EXAMPLE_HOST, RTU_UNIT, TCP_PORT
from .link import CONNECT_WAIT_S, CollectorCarrier, CollectorListener


@dataclass(frozen=True, slots=True, kw_only=True)
class CollectorLink(Link):
    """A collector that dials the listener port `tcp_port`; `host` is its address, None for a broadcast."""

    transport: ClassVar[str] = "collector"
    tcp_port: int = field(metadata=TCP_PORT)
    host: str | None = field(metadata=facts("host", optional=True))
    device_id: int = field(metadata=RTU_UNIT)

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
    example = EXAMPLE_HOST

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    @asynccontextmanager
    async def open(self, link: CollectorLink, engine: Engine, host: Host,
                   timing: tuple[float, float]) -> AsyncGenerator[Port]:
        """The listener on the link's port is held for the context, shared with every other holder of it."""
        frames = engine.frames
        assert frames is not None                    # V1: a family lists only transports that carry its engine
        line = host.shared(f"collector:{link.tcp_port}", partial(CollectorListener, link.tcp_port, host.source_address))
        line.join(host.holder)
        try:
            yield CodecPort(CollectorCarrier(line, link.device_id, link.host, timing), frames, link.device_id)
        finally:
            await line.async_leave(host.holder)
