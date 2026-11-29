"""The Home Assistant side of the transports (DEVELOPING §2.4, §3.9): `HaHost`, the `shell.connect.Host` they open
ports through, our endpoint records and their holders, and the opening of an entry's port.

The names this module binds from Home Assistant's modbus, network and usb packages are the packages' own
(HA:components/modbus/__init__.py L8-20); tests patch them, and `async_port_present` and `async_canonical_port`,
here by dotted path. One endpoint record per endpoint lives for the HA process; while a loaded entry holds the
endpoint, its link timing is the one every entry and probe there uses (DEVELOPING §7.3, INV14).
"""
from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from functools import partial
from itertools import count
from typing import Any, cast

from homeassistant.components.modbus import async_get_temporary_unit, async_get_unit
from homeassistant.components.network import async_get_source_ip
from homeassistant.components.usb import async_is_serial_port_present, get_serial_by_id
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .const import DOMAIN
from .core.effects import Port, PortError
from .core.engine import Engine
from .core.transport import Link, Transport
from .core.types import LinkError
from .extensions import EXTENSIONS
from .runtime import ha_error
from .shell.connect import Connector
from .shell.port import EndpointRecord

_ENDPOINTS = "endpoints"                          # hass.data[DOMAIN][_ENDPOINTS][endpoint key]
_SHARED = "shared"                                # hass.data[DOMAIN][_SHARED][key]: Host.shared
_PROBES = count(1)                                # one holder name per flow probe
_USB_TTY = re.compile(r"^/dev/tty(USB|ACM)[0-9]+$")   # canonicalised to their /dev/serial/by-id alias


@asynccontextmanager
async def _entry_unit(hass: HomeAssistant, entry: ConfigEntry, params: Any, device_id: int) -> AsyncIterator[Any]:
    """An entry's unit on the shared connection (no I/O); Home Assistant releases it when the entry unloads."""
    yield async_get_unit(hass, entry, params, device_id)


class HaHost:
    """shell.connect.Host over Home Assistant, for one holder: an entry (what it opens is kept until it unloads) or
    a probe (for its reads)."""

    def __init__(self, hass: HomeAssistant, holder: str, entry: ConfigEntry | None = None) -> None:
        self._hass, self._holder, self._entry = hass, holder, entry

    @property
    def holder(self) -> str:
        return self._holder

    def modbus_unit(self, params: Any, device_id: int) -> AbstractAsyncContextManager[Any]:
        if self._entry is None:
            return async_get_temporary_unit(self._hass, params, device_id)
        return _entry_unit(self._hass, self._entry, params, device_id)

    async def source_address(self, target: str | None) -> str:
        """Our address as a collector reaches it: the source address towards it, else the local network's."""
        return await (async_get_source_ip(self._hass, target_ip=target) if target
                      else async_get_source_ip(self._hass))

    def shared[T](self, key: str, make: Callable[[], T]) -> T:
        found = self._hass.data.setdefault(DOMAIN, {}).setdefault(_SHARED, {})
        if key not in found:
            found[key] = make()
        return cast(T, found[key])

    async def serial_present(self, path: str) -> bool:
        return await async_port_present(self._hass, path)

    async def serial_by_id(self, path: str) -> str:
        return await async_canonical_port(self._hass, path)


def entry_host(hass: HomeAssistant, entry: ConfigEntry) -> HaHost:
    """The host of a loaded entry."""
    return HaHost(hass, entry.entry_id, entry)


def probe_host(hass: HomeAssistant) -> HaHost:
    """The host of one flow probe, under a name of its own."""
    return HaHost(hass, f"probe-{next(_PROBES)}")


def transport_of(link: Link) -> Transport:
    """The registered transport a link belongs to."""
    return EXTENSIONS.transports[link.transport]


def connector_of(link: Link) -> Connector:
    """The I/O side of a link's transport: every registered transport implements both (DEVELOPING §2.4)."""
    found = transport_of(link)
    assert isinstance(found, Connector), found.kind
    return found


async def async_open_port(hass: HomeAssistant, entry: ConfigEntry, link: Link, engine: Engine,
                          timing: tuple[float, float]) -> Port:
    """The entry's port, opened by its transport and held until the entry unloads; ConfigEntryError when the
    endpoint is open with other settings."""
    stack = AsyncExitStack()
    try:
        port = await stack.enter_async_context(connector_of(link).open(link, engine, entry_host(hass, entry), timing))
    except PortError as err:
        await stack.aclose()
        if err.kind == LinkError.CONFLICT:                        # open with other line settings
            raise ha_error(ConfigEntryError, "link_settings_conflict") from err
        raise
    entry.async_on_unload(stack.aclose)
    return port


def endpoint_record(hass: HomeAssistant, link: Link) -> EndpointRecord:
    """The link's endpoint record, created on first use and kept for the HA process (it survives reloads)."""
    records = hass.data.setdefault(DOMAIN, {}).setdefault(_ENDPOINTS, {})
    key = link.endpoint
    if key not in records:
        records[key] = EndpointRecord()
    return records[key]


def hold_endpoint(hass: HomeAssistant, entry: ConfigEntry, link: Link,
                  own: tuple[float, float]) -> tuple[EndpointRecord, tuple[float, float]]:
    """Join the endpoint's holders; the first holder's timing wins, and the last one's unload clears it."""
    record = endpoint_record(hass, link)
    if not record.holders:
        record.timing = own
    record.holders.add(entry.entry_id)
    entry.async_on_unload(partial(_release, record, entry.entry_id))
    return record, record.timing or own


def probe_timing(record: EndpointRecord, own: tuple[float, float]) -> tuple[float, float]:
    """The timing a probe uses on an endpoint: its holders', else its own family's (never stored)."""
    return record.timing or own


async def async_canonical_port(hass: HomeAssistant, path: str) -> str:
    """A USB serial port as its stable /dev/serial/by-id alias, when it has one; any other path as given."""
    if not _USB_TTY.match(path):
        return path
    return await hass.async_add_executor_job(get_serial_by_id, path)


async def async_port_present(hass: HomeAssistant, path: str) -> bool:
    """Whether a serial port is present now (a local path is checked on disk)."""
    return await async_is_serial_port_present(hass, path)


def _release(record: EndpointRecord, entry_id: str) -> None:
    """Leave the endpoint's holders; the last one clears its timing."""
    record.holders.discard(entry_id)
    if not record.holders:
        record.timing = None
