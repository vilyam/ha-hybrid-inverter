"""The vendor's Wi-Fi collector (beta; DEVELOPING §7.8): Home Assistant listens on a TCP port, tells the collector to
dial in, and sends the engine's frames through it (`link.py`, `frame.py`).

It carries any engine that has frames on a byte link (`Engine.frames`). One listener per port serves one collector,
kept for the Home Assistant process (`Host.shared`); an entry and its flow probes hold it while they use it.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar

from ...core.effects import Port
from ...core.engine import Engine
from ...core.keys import DATA_TRANSPORT
from ...core.profile import LinkDefaults
from ...core.transport import Field, Link, Transport
from ...core.types import LinkError
from ...shell.carrier import CodecPort
from ...shell.connect import Connector, Host
from ..fields import (DEVICE_ID, EXAMPLE_HOST, HOST, LINK_SECTION, RTU_UNITS, TCP_PORT, TCP_PORTS, diagnosis, get,
                      host, number)
from .link import CONNECT_WAIT_S, CollectorCarrier, CollectorListener


@dataclass(frozen=True, slots=True)
class CollectorLink(Link):
    """A collector that dials the listener port `tcp_port`; `host` is its address, None for a broadcast."""

    transport: ClassVar[str] = "collector"
    device_id: int
    tcp_port: int | None = None
    host: str | None = None

    @property
    def endpoint(self) -> str:
        if self.tcp_port is None:
            raise ValueError("a collector link needs a listener port")
        return f"collector://:{self.tcp_port}"       # one collector per listener port


class Collector(Transport, Connector):
    """The inverter's own Wi-Fi collector, which dials Home Assistant."""

    kind = "collector"
    fields = (Field(TCP_PORT, "number", low=TCP_PORTS[0], high=TCP_PORTS[1]), Field(HOST, "host", optional=True),
              Field(DEVICE_ID, "number", section=True, low=RTU_UNITS[0], high=RTU_UNITS[1]))
    address_field = HOST
    errors = frozenset({"cannot_connect_collector", "no_answer_collector", "no_modbus_collector",
                        "garbled_collector", "collector_port_busy"})
    defaults_fields = {DEVICE_ID: "int"}
    takes_port = True
    opening_s = CONNECT_WAIT_S                       # a request waits for the collector to dial in and be told apart
    example = EXAMPLE_HOST
    _OWN = {LinkError.TIMEOUT: "no_answer_collector", LinkError.CONNECTION: "cannot_connect_collector",
            LinkError.CLOSED: "cannot_connect_collector", LinkError.PORT_MISSING: "cannot_connect_collector",
            LinkError.PORT_ACCESS: "collector_port_busy", LinkError.PORT_BUSY: "collector_port_busy",
            LinkError.PROTOCOL: "garbled_collector", LinkError.IMPLAUSIBLE: "garbled_collector"}

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    def parse(self, data: Mapping[str, Any]) -> CollectorLink:
        address = get(data, HOST, (str, type(None)))             # optional: without it, a broadcast
        return CollectorLink(number(data, DEVICE_ID, *RTU_UNITS), tcp_port=number(data, TCP_PORT, *TCP_PORTS),
                             host=address or None)

    def data(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, CollectorLink)
        return {DATA_TRANSPORT: self.kind, DEVICE_ID: link.device_id, HOST: link.host, TCP_PORT: link.tcp_port}

    def from_form(self, values: Mapping[str, Any]) -> CollectorLink:
        typed = (values.get(HOST) or "").strip()
        return CollectorLink(values[LINK_SECTION][DEVICE_ID], tcp_port=values[TCP_PORT],
                             host=host(typed) if typed else None)

    def form_values(self, link: Link) -> dict[str, Any]:
        assert isinstance(link, CollectorLink)
        return {HOST: link.host, TCP_PORT: link.tcp_port, LINK_SECTION: {DEVICE_ID: link.device_id}}

    def diagnose(self, error: LinkError, *, frame_seen: bool) -> str:
        return diagnosis(self._OWN, "no_modbus_collector", error, frame_seen=frame_seen)

    def accepts(self, defaults: LinkDefaults) -> bool:
        unit = defaults.values.get(DEVICE_ID)
        return Transport.accepts(self, defaults) and isinstance(unit, int) and RTU_UNITS[0] <= unit <= RTU_UNITS[1]

    def open(self, link: Link, engine: Engine, host_: Host,
             timing: tuple[float, float]) -> AbstractAsyncContextManager[Port]:
        return self._open(link, engine, host_, timing)

    @asynccontextmanager
    async def _open(self, link: Link, engine: Engine, host_: Host,
                    timing: tuple[float, float]) -> AsyncIterator[Port]:
        """The listener on the link's port is held for the context, shared with every other holder of it."""
        assert isinstance(link, CollectorLink) and link.tcp_port is not None and engine.frames is not None
        port = link.tcp_port
        line = host_.shared(f"collector:{port}", partial(CollectorListener, port, host_.source_address))
        line.join(host_.holder)
        try:
            yield CodecPort(CollectorCarrier(line, link.device_id, link.host, timing), engine.frames, link.device_id)
        finally:
            await line.async_leave(host_.holder)
