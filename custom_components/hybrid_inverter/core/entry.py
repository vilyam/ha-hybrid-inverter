"""The config entry's data (DEVELOPING §10.4) and the runtime context built from it (DEVELOPING §7.3).

`entry.data` stores the link flat (line settings for a serial port, host and port for a gateway), the pins and the
identity as the family read it, the serial included. `parse_entry` reads it back and rejects bad data; it never
migrates (no compatibility code). The context fixes the timing of one runtime: an options change reloads the entry.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import tzinfo
from types import MappingProxyType
from typing import Any

from .canon import SERIAL
from .effects import Engine
from .guard import admission_blocks
from .keys import (DATA_BAUDRATE, DATA_BYTESIZE, DATA_DEVICE_ID, DATA_FAMILY_ID, DATA_HAS_PV, DATA_HOST, DATA_IDENTITY,
                   DATA_PARITY, DATA_PORT, DATA_PROFILE_ID, DATA_STOPBITS, DATA_TCP_PORT, DATA_TRANSPORT)
from .profile import Profile
from .state import LINK_RANGES, PARITIES, Ctx, EffectiveOptions, EntryView, Identity, InstallFacts, LinkSpec, unit_ids
from .types import SupportLevel, TransportKind

_GAP_MARGIN_S = 1.5                    # DEVELOPING §9.3: what the gap allows beyond the poll and the write budgets
# Home Assistant's modbus connection opens a Modbus TCP socket within tmodbus's connect timeout, 10 s, not within the
# request timeout (MC:tmodbus/__init__.py L240-249); a serial port and RTU over TCP open within the request timeout.
# A poll and a write open the link only with their first request: later ones never reconnect (DEVELOPING §7.2).
# A collector dials in after our announce: a request waits for it, and for its protocol to be told apart, up to
# shell.collector.CONNECT_WAIT_S. A framed collector's tunnel trial runs once per collector and unit in a run (§7.8).
_OPEN_S: Mapping[TransportKind, float] = MappingProxyType({TransportKind.MODBUS_TCP: 10.0,
                                                          TransportKind.COLLECTOR: 10.0})


class EntryError(ValueError):
    """The entry data cannot be used: a key is missing or a value has the wrong type or range."""


def _get(data: Mapping[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    if key not in data:
        raise EntryError(f"{key} is missing")
    found = data[key]
    if isinstance(found, bool) and kind is not bool or not isinstance(found, kind):
        raise EntryError(f"{key} has the wrong type: {found!r}")
    return found


def _int(data: Mapping[str, Any], key: str, low: int, high: int) -> int:
    found = _get(data, key, int)
    if not low <= found <= high:
        raise EntryError(f"{key} is outside {low}-{high}: {found}")
    return found


def _text(data: Mapping[str, Any], key: str) -> str:
    found = _get(data, key, str)
    if not found:
        raise EntryError(f"{key} is empty")
    return found


def _link(data: Mapping[str, Any]) -> LinkSpec:
    try:
        transport = TransportKind(_get(data, DATA_TRANSPORT, str))
    except ValueError as err:
        raise EntryError(f"{DATA_TRANSPORT} names no transport") from err
    device_id = _int(data, DATA_DEVICE_ID, *unit_ids(transport))
    if transport == TransportKind.COLLECTOR:      # the collector's address is optional: without it, a broadcast
        host = _get(data, DATA_HOST, (str, type(None)))
        return LinkSpec(transport, device_id, host=host or None, tcp_port=_ranged(data, DATA_TCP_PORT))
    if transport != TransportKind.SERIAL:
        return LinkSpec(transport, device_id, host=_text(data, DATA_HOST), tcp_port=_ranged(data, DATA_TCP_PORT))
    parity = _text(data, DATA_PARITY)
    if parity not in PARITIES:
        raise EntryError(f"{DATA_PARITY} is none of {tuple(PARITIES)}: {parity!r}")
    return LinkSpec(transport, device_id, port=_text(data, DATA_PORT), baudrate=_ranged(data, DATA_BAUDRATE),
                    bytesize=_ranged(data, DATA_BYTESIZE), parity=parity, stopbits=_ranged(data, DATA_STOPBITS))


def _ranged(data: Mapping[str, Any], key: str) -> int:
    return _int(data, key, *LINK_RANGES[key])


def link_defaults(families: Iterable[Profile], transport: TransportKind) -> dict[str, Any]:
    """The transport form's defaults: each link field on which the families that offer the transport agree. A field
    they differ on has none, so the owner types it (the support matrix lists every family's link)."""
    links = [family.link for family in families if transport in family.transports]
    if transport == TransportKind.SERIAL:
        found = {DATA_BAUDRATE: {link.baudrate for link in links}, DATA_BYTESIZE: {link.bytesize for link in links},
                 DATA_PARITY: {link.parity for link in links}, DATA_STOPBITS: {link.stopbits for link in links}}
    else:
        found = {DATA_TCP_PORT: {link.tcp_ports[transport] for link in links if transport in link.tcp_ports}}
    found[DATA_DEVICE_ID] = {link.device_id for link in links}
    return {key: values.pop() for key, values in found.items() if len(values) == 1}


def _identity(data: Mapping[str, Any]) -> Identity:
    """The stored identity split into the serial and the other fields (`fields` never repeats the serial)."""
    stored = _get(data, DATA_IDENTITY, Mapping)
    _text(stored, SERIAL)
    if not all(isinstance(field, int | str) and not isinstance(field, bool) for field in stored.values()):
        raise EntryError(f"{DATA_IDENTITY} holds a value that is no number or text")
    return Identity.of(stored)


def parse_entry(data: Mapping[str, Any], unique_id: str) -> EntryView:
    """Read `entry.data`: the link, the pins, the identity and the facts; unknown keys are ignored."""
    # profile_id is null for an entry added for diagnostics, else a profile id
    profile_id = None if _get(data, DATA_PROFILE_ID, (str, type(None))) is None else _text(data, DATA_PROFILE_ID)
    return EntryView(unique_id, _link(data), _text(data, DATA_FAMILY_ID), profile_id, _identity(data),
                     InstallFacts(_get(data, DATA_HAS_PV, bool)))


def entry_data(link: LinkSpec, identity: Identity, family_id: str, profile_id: str | None,
               facts: InstallFacts) -> dict[str, Any]:
    """`entry.data` of a new or reconfigured entry; the identity holds every field, the serial included."""
    data: dict[str, Any] = {DATA_TRANSPORT: str(link.transport), DATA_DEVICE_ID: link.device_id,
                            DATA_FAMILY_ID: family_id, DATA_PROFILE_ID: profile_id,
                            DATA_IDENTITY: dict(identity.flat()), DATA_HAS_PV: facts.has_pv}
    if link.transport == TransportKind.SERIAL:
        data.update({DATA_PORT: link.port, DATA_BAUDRATE: link.baudrate, DATA_BYTESIZE: link.bytesize,
                     DATA_PARITY: link.parity, DATA_STOPBITS: link.stopbits})
    else:
        data.update({DATA_HOST: link.host, DATA_TCP_PORT: link.tcp_port})
    return data


def link_timing(profile: Profile, transport: TransportKind) -> tuple[float, float]:
    """The family's link timing on a transport: (response timeout plus the transport's allowance, spacing)."""
    return profile.timing.link_timeout(transport), profile.timing.message_spacing_s


def pre_reads(profile: Profile) -> int:
    """The most requests a write's pre-read sends: the blocks its mode rules and rules judge, and its own (§8.3)."""
    return max((len(admission_blocks(profile, key)) for key, spec in profile.settings.items() if spec.write),
               default=1)


def make_ctx(profile: Profile, engine: Engine, support: SupportLevel, view: EntryView, options: EffectiveOptions,
             timing: tuple[float, float], tz: tzinfo) -> Ctx:
    """The context of one runtime on the endpoint's timing: quiet gap, poll and write budgets, the gap (§7.3).

    The write budget is the device lock's hold: every request of the pre-read and the FC16 within the link timeout
    each, then the verification. Both budgets include the time the transport may take to open the link."""
    link_timeout = timing[0]
    own = profile.timing
    opening = _OPEN_S.get(view.link.transport, 0.0)
    poll_budget = opening + link_timeout + own.healthy_cycle_s
    write_budget = opening + (pre_reads(profile) + 1) * link_timeout + own.verify_deadline_s
    return Ctx(profile=profile, engine=engine, support=support, serial=view.unique_id, options=options, tz=tz,
               link_timeout_s=link_timeout, quiet_s=own.quiet(link_timeout), poll_budget_s=poll_budget,
               write_budget_s=write_budget,
               max_gap_s=options.live_interval_s + poll_budget + write_budget + _GAP_MARGIN_S)


def prefill(entries: Iterable[EntryView], port: str) -> LinkSpec | None:
    """The link of an entry on the same serial port: the line settings a new unit on that bus must share."""
    return next((e.link for e in entries if e.link.transport == TransportKind.SERIAL and e.link.port == port), None)
