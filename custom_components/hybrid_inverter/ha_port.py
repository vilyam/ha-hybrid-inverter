"""Home Assistant's shared Modbus unit, our endpoint records and their holders, and the serial-port helpers.

The two names this module binds from HA's modbus package are the package's own (HA:components/modbus/__init__.py
L8-20); tests patch them here by dotted path. One endpoint record per endpoint lives for the HA process; while a
loaded entry holds the endpoint, its link timing is the one every entry and probe there uses (DEVELOPING §7.3, INV14).
"""
from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from itertools import count

from homeassistant.components.modbus import async_get_temporary_unit, async_get_unit
from homeassistant.components.network import async_get_source_ip
from homeassistant.components.usb import async_is_serial_port_present, get_serial_by_id
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from modbus_connection import ModbusUnit

from .const import DOMAIN
from .core.state import LinkSpec, endpoint_key
from .core.types import LinkError, TransportKind
from .runtime import ha_error
from .shell.collector import CollectorListener, CollectorUnit
from .shell.port import EndpointRecord, classify_exception, link_params

_ENDPOINTS = "endpoints"                          # hass.data[DOMAIN][_ENDPOINTS][endpoint_key]
_COLLECTORS = "collectors"                        # hass.data[DOMAIN][_COLLECTORS][listener port]
_PROBES = count(1)                                # one listener user per flow probe
_USB_TTY = re.compile(r"^/dev/tty(USB|ACM)[0-9]+$")   # canonicalised to their /dev/serial/by-id alias


async def _advertise(hass: HomeAssistant, target: str | None) -> str:
    """Our address as a collector reaches it: the source address towards it, else the local network's."""
    return await (async_get_source_ip(hass, target_ip=target) if target else async_get_source_ip(hass))


def collector_line(hass: HomeAssistant, port: int) -> CollectorListener:
    """The collector listener on `port`, created on first use and kept for the HA process (DEVELOPING §7.8)."""
    lines = hass.data.setdefault(DOMAIN, {}).setdefault(_COLLECTORS, {})
    if port not in lines:
        lines[port] = CollectorListener(port, partial(_advertise, hass))
    return lines[port]


def collector_unit(hass: HomeAssistant, entry: ConfigEntry, link: LinkSpec) -> CollectorUnit:
    """An entry's collector unit; it holds the listener until the entry unloads (no I/O)."""
    assert link.tcp_port is not None
    line = collector_line(hass, link.tcp_port)
    line.join(entry.entry_id)
    entry.async_on_unload(partial(line.async_leave, entry.entry_id))
    return CollectorUnit(line, link.device_id, link.host)


def async_acquire(hass: HomeAssistant, entry: ConfigEntry, link: LinkSpec) -> ModbusUnit | CollectorUnit:
    """The entry's unit on the link's shared connection (no I/O; HA releases it at unload)."""
    if link.transport == TransportKind.COLLECTOR:
        return collector_unit(hass, entry, link)
    try:
        return async_get_unit(hass, entry, link_params(link), link.device_id)
    except HomeAssistantError as err:
        if classify_exception(err).kind == LinkError.CONFLICT:      # open with other line settings
            raise ha_error(ConfigEntryError, "link_settings_conflict") from err
        raise


def temporary_unit(hass: HomeAssistant,
                   link: LinkSpec) -> AbstractAsyncContextManager[ModbusUnit | CollectorUnit]:
    """A unit on the link's shared connection for a flow's probe, held for the context."""
    if link.transport == TransportKind.COLLECTOR:
        return temporary_collector(hass, link)
    return async_get_temporary_unit(hass, link_params(link), link.device_id)


@asynccontextmanager
async def temporary_collector(hass: HomeAssistant, link: LinkSpec) -> AsyncIterator[CollectorUnit]:
    """A collector unit for a probe: the listener is held for the context, shared with a loaded entry."""
    assert link.tcp_port is not None
    line, user = collector_line(hass, link.tcp_port), f"probe-{next(_PROBES)}"
    line.join(user)
    try:
        yield CollectorUnit(line, link.device_id, link.host)
    finally:
        await line.async_leave(user)


def endpoint_record(hass: HomeAssistant, link: LinkSpec) -> EndpointRecord:
    """The link's endpoint record, created on first use and kept for the HA process (it survives reloads)."""
    records = hass.data.setdefault(DOMAIN, {}).setdefault(_ENDPOINTS, {})
    key = endpoint_key(link)
    if key not in records:
        records[key] = EndpointRecord()
    return records[key]


def hold_endpoint(hass: HomeAssistant, entry: ConfigEntry, link: LinkSpec,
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
