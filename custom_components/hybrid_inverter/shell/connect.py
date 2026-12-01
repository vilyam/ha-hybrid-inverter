"""The I/O side of a transport (DEVELOPING §2.4): how it opens a port, and what the platform lends it to do so.

A shipped transport is a `Connector`: the core's `Transport` with the I/O on top. It opens ports only through the
`Host` it is handed, so it needs no Home Assistant code: the glue builds one host per holder (an entry, which keeps
what it opens until it unloads, or a probe, for its reads) and injects it.
"""
from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from ..core.transport import Link, Transport

if TYPE_CHECKING:
    from modbus_connection import ModbusSerialParams, ModbusTcpParams, ModbusUnit

    from ..core.effects import Port
    from ..core.engine import Engine
    from ..core.types import LinkTiming


class Host(Protocol):
    """What the platform lends a transport while it opens a port."""

    @property
    def holder(self) -> str:
        """Who holds what this host opens: an entry id, or a probe's own name."""

    def modbus_unit(self, params: ModbusSerialParams | ModbusTcpParams,
                    device_id: int) -> AbstractAsyncContextManager[ModbusUnit]:
        """Home Assistant's shared Modbus unit for modbus_connection's connection parameters, held for the context;
        the library's error when Home Assistant refuses it."""

    async def source_address(self, target: str | None) -> str:
        """Home Assistant's address as `target` reaches it; the local network's without a target."""

    def shared[T](self, key: str, make: Callable[[], T]) -> T:
        """One object per key for the Home Assistant process: made on first use, then kept."""

    async def serial_present(self, path: str) -> bool:
        """Whether a serial port is present now."""

    async def serial_by_id(self, path: str) -> str:
        """A USB serial port's stable /dev/serial/by-id alias, when it has one; any other path as it is."""


class LinkRefused(Exception):
    """A link this host cannot probe: `error` is the flow error key, shown on the form's `field`."""

    def __init__(self, field: str, error: str) -> None:
        super().__init__(f"{field}: {error}")
        self.field, self.error = field, error


class Connector[L: Link](Transport[L]):
    """A transport with its I/O side (DEVELOPING §2.4): every shipped transport subclasses it."""

    # `discover` offers addresses: only then does a setup form call it, and it shows its address field as a list of
    # what it found that also takes a typed address, an empty one when it found nothing and in Reconfigure, which never
    # searches (DEVELOPING §10.1)
    searches: ClassVar[bool] = False

    @abstractmethod
    def open(self, link: L, engine: Engine, host: Host, timing: LinkTiming) -> AbstractAsyncContextManager[Port]:
        """The port to the device at `link` for `engine`'s requests, on the endpoint's link timing, held for the
        context; `core.effects.PortError` when it cannot be opened."""

    async def prepare(self, link: L, host: Host) -> Link:
        """The link a probe reads: checked on this host and made stable; LinkRefused when it cannot be used."""
        return link

    async def discover(self, host: Host, defaults: Mapping[str, Any]) -> tuple[str, ...]:
        """The addresses of devices it finds, on the network or on this host, offered on its setup form's address
        field; called only when it `searches`. `defaults`, the form's defaults, say where to look. None by default."""
        return ()
