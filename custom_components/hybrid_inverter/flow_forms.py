"""The forms, the probe and the server-side texts that the flows share (DEVELOPING §3.9, §10.1–§10.3, §12.4).

A transport form keeps the line settings and the unit id in a collapsed `link` section, while `entry.data` keeps
them flat, with parity as N, E or O; `form_values` and `link_from_input` translate between the two. The probe only
reads (FC03): the identity group of each family in probe order, over a temporary unit with the endpoint's link
timing, under R-SEQ on the endpoint record, until one family reads a valid identity; `core.flow` decides.
`FlowTexts` builds the texts Home Assistant cannot render from a key alone (a status block, a table, a label inside
a value) from our own translations in the owner's language; everything else is a value.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AsyncExitStack
from datetime import tzinfo
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (NumberSelector, NumberSelectorConfig, NumberSelectorMode, SelectSelector,
                                            SelectSelectorConfig, SelectSelectorMode, SerialPortSelector,
                                            TextSelector)
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from . import ha_port
from .const import DOMAIN
from .core.budget import budget_prune, next_allowed_wall
from .core.canon import CANON
from .core.diagnostics import mask_serial
from .core.effects import PlannedRequest, TxFailed, TxOk, TxResult
from .core.engine import ENGINES
from .core.entities import control_platform
from .core.entry import link_timing
from .core.flow import ProbeOutcome, diagnosis_key, probe_outcome
from .core.guard import decode_setting
from .core.i18n import (NO_VALUE, RISK, SETTING_NAME, SETTING_NOTE, STATUS_LABEL, SUPPORT_LEVEL, VERIFICATION,
                        entity_attr_name, entity_attr_state, entity_name, entity_state, flow_error, fmt_local_datetime,
                        fmt_local_time, fmt_number, fmt_setting, lcd_program, selector_option, step_field)
from .core.identity import classify
from .core.keys import (DATA_BAUDRATE, DATA_BYTESIZE, DATA_DEVICE_ID, DATA_HOST, DATA_PARITY, DATA_PORT,
                        DATA_STOPBITS, DATA_TCP_PORT, OPT_CONTROL_LEVEL, OPT_GRID_WINDOW)
from .core.profile import Catalogue, Profile, SettingSpec
from .core.specs import block_fresh
from .core.state import (LINK_RANGES, PARITIES, Budget, Ctx, DeviceState, EffectiveOptions, IdentityReading,
                         LinkKind, LinkSpec, LockKind, ReadingKind, WriteRecord, socket_url, unit_ids)
from .core.types import Instant, LinkError, Platform, Risk, TransportKind
from .shell.clock import SystemClock
from .shell.port import EndpointRecord, UnitPort, classify_exception, run_sequence

_LINK_SECTION = "link"                                    # the collapsed section of every transport form
_EXAMPLE_HOST = "converter.local"                        # the `{example_url}` of `invalid_address` on a host field
_EXAMPLE_URL = socket_url(_EXAMPLE_HOST, 8899)            # and on the serial port field (RTU over a socket)
_SOCKET_SCHEME = "socket"                                 # a typed socket:// port is RTU over TCP
_STORED_PARITY = {option: stored for stored, option in PARITIES.items()}   # form option (lower case) -> stored
_CATEGORIES = ("config", "entity", "exceptions", "issues", "options", "selector")
_YES, _NO = "✓", "✗"
_LINK = "link"
_CHOICES = (OPT_CONTROL_LEVEL, OPT_GRID_WINDOW)          # the options of the consent pages with labelled values


# ----------------------------------------------------------------------------------------------- transport forms

def _integer(low: int, high: int) -> Any:
    """A whole number from `low` to `high`, typed in a box."""
    box = NumberSelector(NumberSelectorConfig(min=low, max=high, step=1, mode=NumberSelectorMode.BOX))
    return probatio.All(box, probatio.Coerce(int))


def _field(name: str, suggested: Mapping[str, Any], default: Any = None) -> probatio.Required:
    """A required field that shows the suggested value, else the default."""
    value = suggested.get(name, default)
    return probatio.Required(name) if value is None else probatio.Required(name, default=value)


def _number(name: str, values: Mapping[str, Any], defaults: Mapping[str, Any]) -> dict[Any, Any]:
    """A whole-number link field within its limits."""
    return {_field(name, values, defaults.get(name)): _integer(*LINK_RANGES[name])}


def _line_fields(transport: TransportKind, line: Mapping[str, Any], defaults: Mapping[str, Any]) -> dict[Any, Any]:
    """The `link` section: the unit id, and for a serial line its speed and frame format."""
    unit_id = {_field(DATA_DEVICE_ID, line, defaults.get(DATA_DEVICE_ID)): _integer(*unit_ids(transport))}
    if transport != TransportKind.SERIAL:
        return unit_id
    parity = SelectSelector(SelectSelectorConfig(options=list(PARITIES.values()), translation_key=DATA_PARITY,
                                                 mode=SelectSelectorMode.DROPDOWN))
    return {**_number(DATA_BAUDRATE, line, defaults), **unit_id, **_number(DATA_BYTESIZE, line, defaults),
            _field(DATA_PARITY, line, PARITIES.get(defaults.get(DATA_PARITY, ""))): parity,
            **_number(DATA_STOPBITS, line, defaults)}


def transport_schema(transport: TransportKind, suggested: Mapping[str, Any] | None,
                     defaults: Mapping[str, Any]) -> probatio.Schema:
    """The form of one transport, prefilled with `suggested` (nested form values), else with `defaults` (entry data
    keys: the link fields the families agree on, `core.entry.link_defaults`)."""
    values = dict(suggested or {})
    line = section(probatio.Schema(_line_fields(transport, values.get(_LINK_SECTION) or {}, defaults)),
                   {"collapsed": True})
    if transport == TransportKind.SERIAL:
        return probatio.Schema({_field(DATA_PORT, values): SerialPortSelector(),
                                probatio.Required(_LINK_SECTION): line})
    if transport == TransportKind.COLLECTOR:        # the listener port first; the collector's address is optional
        host = values.get(DATA_HOST)
        optional = probatio.Optional(DATA_HOST) if host is None else probatio.Optional(DATA_HOST, default=host)
        return probatio.Schema({**_number(DATA_TCP_PORT, values, defaults), optional: TextSelector(),
                                probatio.Required(_LINK_SECTION): line})
    return probatio.Schema({_field(DATA_HOST, values): TextSelector(), **_number(DATA_TCP_PORT, values, defaults),
                            probatio.Required(_LINK_SECTION): line})


def form_values(link: LinkSpec) -> dict[str, Any]:
    """Entry data to form values: the nested `link` section, with parity as a form option."""
    if link.transport != TransportKind.SERIAL:
        return {DATA_HOST: link.host, DATA_TCP_PORT: link.tcp_port, _LINK_SECTION: {DATA_DEVICE_ID: link.device_id}}
    line = {DATA_BAUDRATE: link.baudrate, DATA_DEVICE_ID: link.device_id, DATA_BYTESIZE: link.bytesize,
            DATA_PARITY: PARITIES[link.parity], DATA_STOPBITS: link.stopbits}
    return {DATA_PORT: link.port, _LINK_SECTION: line}


def _socket_link(url: str, device_id: int) -> LinkSpec:
    """A typed `socket://host:port`: RTU over TCP; ValueError when the URL names no host and port."""
    parts = urlsplit(url)
    low, high = LINK_RANGES[DATA_TCP_PORT]
    if not parts.hostname or not low <= (parts.port or 0) <= high:     # .port raises ValueError for garbage
        raise ValueError(f"not a socket://host:port URL: {url!r}")
    return LinkSpec(TransportKind.RTU_OVER_TCP, device_id, host=parts.hostname, tcp_port=parts.port)


def _host(text: str) -> str:
    """A typed host name or address; ValueError for none, a space, a URL or path, or a `host:port` in one field."""
    host = text.strip()
    if not host or any(char.isspace() for char in host) or "/" in host or host.count(":") == 1:
        raise ValueError(f"not a host name or address: {text!r}")   # two colons or more: an IPv6 literal
    return host


def link_from_input(transport: TransportKind, user_input: Mapping[str, Any]) -> LinkSpec:
    """Form values to a link; a typed socket:// port becomes RTU over TCP (ValueError if it does not parse)."""
    line = user_input[_LINK_SECTION]
    if transport == TransportKind.COLLECTOR:
        typed = (user_input.get(DATA_HOST) or "").strip()
        return LinkSpec(transport, line[DATA_DEVICE_ID], host=_host(typed) if typed else None,
                        tcp_port=user_input[DATA_TCP_PORT])
    if transport != TransportKind.SERIAL:
        return LinkSpec(transport, line[DATA_DEVICE_ID], host=_host(user_input[DATA_HOST]),
                        tcp_port=user_input[DATA_TCP_PORT])
    port = user_input[DATA_PORT].strip()
    if urlsplit(port).scheme.lower() == _SOCKET_SCHEME:
        return _socket_link(port, line[DATA_DEVICE_ID])
    return LinkSpec(transport, line[DATA_DEVICE_ID], port=port, baudrate=line[DATA_BAUDRATE],
                    bytesize=line[DATA_BYTESIZE], parity=_STORED_PARITY[line[DATA_PARITY]],
                    stopbits=line[DATA_STOPBITS])


def error_placeholders(link: LinkSpec | None, code: int | None = None,
                       transport: TransportKind = TransportKind.SERIAL) -> dict[str, str]:
    """The values the `config.error` texts name: the line, the gateway, the exception code, and an example address
    for the field the transport's form asks (a host name, or a serial port's socket URL). The line placeholders are
    named after the data keys, and are empty while no address has parsed (only `invalid_address` shows then)."""
    line = (link.baudrate, link.device_id, link.host, link.tcp_port) if link else (None,) * 4
    shown = {key: "" if value is None else str(value)
             for key, value in zip((DATA_BAUDRATE, DATA_DEVICE_ID, DATA_HOST, DATA_TCP_PORT), line, strict=True)}
    return {**shown, "code": "" if code is None else str(code),
            "example_url": _EXAMPLE_URL if transport == TransportKind.SERIAL else _EXAMPLE_HOST}


# ----------------------------------------------------------------------------------------------- the probe

def _refused(first: PlannedRequest, err: Exception, at: Instant) -> tuple[TxResult, ...]:
    """The one result of a family whose temporary unit HA refused (device_in_use: other line settings)."""
    failure = classify_exception(err)
    return (TxFailed(first.key, first.request, failure.kind, failure.code, at, 0.0),)


async def _read_identity(hass: HomeAssistant, link: LinkSpec, family: Profile, record: EndpointRecord,
                         clock: SystemClock) -> tuple[tuple[TxResult, ...], IdentityReading | None]:
    """One family's identity group over a temporary unit, read only; the reading once every block answered."""
    engine = ENGINES[family.engine]
    plan = engine.plan(family, tuple(block.key for block in family.identity.blocks))
    timeout_s, spacing_s = ha_port.probe_timing(record, link_timing(family, link.transport))
    async with AsyncExitStack() as stack:
        try:
            unit = await stack.enter_async_context(ha_port.temporary_unit(hass, link))
        except Exception as err:      # HA's modbus refused the hold: the port is open with other line settings
            return _refused(plan[0], err, clock.now()), None
        results = await run_sequence(UnitPort(unit, timeout_s=timeout_s, spacing_s=spacing_s), plan, clock,
                                     quiet_s=family.timing.quiet(timeout_s), endpoint=record,
                                     plausible=partial(engine.plausible, family))
    replies = {result.key: result.response for result in results if isinstance(result, TxOk)}
    return results, classify(replies, family, engine) if len(replies) == len(plan) else None


async def async_probe(hass: HomeAssistant, link: LinkSpec, catalogue: Catalogue, configured_serials: frozenset[str],
                      progress: Callable[[float], None]) -> ProbeOutcome:
    """Probe `link` family by family in probe order, reads only, and decide what was found (DEVELOPING §10.1)."""
    families = sorted((f for f in catalogue.families.values() if link.transport in f.transports),
                      key=lambda family: family.probe_order)
    record = ha_port.endpoint_record(hass, link)
    clock = SystemClock(dt_util.get_default_time_zone())
    found: list[tuple[str, tuple[TxResult, ...], IdentityReading | None]] = []
    for done, family in enumerate(families, 1):
        results, reading = await _read_identity(hass, link, family, record, clock)
        found.append((family.id, results, reading))
        progress(done / len(families))
        if reading is not None and reading.kind == ReadingKind.VALID:
            break
    return probe_outcome(found, catalogue, link.transport, configured_serials)


# ----------------------------------------------------------------------------------------------- server-side texts

def _unit(key: str) -> str:
    """The unit of a canonical key, after a space; nothing for a key without one."""
    canon = CANON.get(key)
    return f" {canon.unit}" if canon is not None and canon.unit else ""


class FlowTexts:
    """Our translations in the owner's language, and the flow texts built from them (a missing label is «—»)."""

    def __init__(self, flat: Mapping[str, str]) -> None:
        """Keep the flattened translations of our domain."""
        self._flat = flat

    def get(self, path: str) -> str:
        """The text at a translation-file path."""
        return self._flat.get(f"component.{DOMAIN}.{path}", NO_VALUE)

    def option(self, label_set: str, value: str) -> str:
        """The label of one option of a selector's label set."""
        return self.get(selector_option(label_set, value))

    def setting(self, key: str) -> str:
        """A setting's name."""
        return self.option(SETTING_NAME, key)

    @staticmethod
    def number(value: float) -> str:
        """A number as a value: whole, or with one decimal."""
        return fmt_number(value, 0 if float(value).is_integer() else 1)

    def setting_value(self, spec: SettingSpec, raw: int | None, profile: Profile) -> str:
        """A setting's raw as its sensor shows it (the one decoder, `guard.decode_setting`): a slug's state label, a
        special raw's label, else its number with the unit (an enum raw without a slug: its display code)."""
        if raw is None:
            return NO_VALUE
        value, extra = decode_setting(spec, raw, profile.enums)
        if isinstance(value, str):
            return self.get(entity_state(Platform.SENSOR, spec.key, value))
        if "special" in extra:
            return self.get(entity_attr_state(Platform.SENSOR, spec.key, "special", str(extra["special"])))
        return fmt_setting(spec, raw, profile.enums) + _unit(spec.key)

    def allowed(self, spec: SettingSpec, profile: Profile) -> str:
        """What a write of the setting may set: its static range, or its allowed values."""
        write = spec.write
        if write is not None and write.range is not None:
            low, high = (fmt_setting(spec, raw, profile.enums) for raw in (write.range.min, write.range.max))
            return f"{low}–{high}{_unit(spec.key)}"
        values = write.values if write is not None and write.values else ()
        return ", ".join(self.get(entity_state(Platform.SENSOR, spec.key, slug)) for slug in values)

    def option_value(self, key: str, value: Any) -> str:
        """An option of a consent page as the owner reads it: a choice's label, a tick, a number, «—» for none."""
        if value is None:
            return NO_VALUE
        if isinstance(value, bool):
            return _YES if value else _NO
        if key in _CHOICES:
            return self.option(key, value)
        return self.number(value)

    def changes(self, page: str, keys: Iterable[str], before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
        """One line per option of a page that changes: its field label, current → proposed."""
        return [f"- {self.get(step_field('options', page, key))}: {self.option_value(key, before.get(key))} → "
                f"{self.option_value(key, after.get(key))}" for key in keys if before.get(key) != after.get(key)]

    def diagnosis(self, error: LinkError, link: LinkSpec) -> str:
        """The `config.error` text that explains a failed read of a loaded entry, with its values."""
        path = flow_error(diagnosis_key(error, link.transport, frame_seen=True))
        return self.get(path).format(**error_placeholders(link))

    def lock_reason(self, profile: Profile, key: str, reason: str) -> str:
        """Why a setting is locked, as its control entity says it."""
        spec = profile.settings.get(key)
        if spec is None or spec.write is None:
            return NO_VALUE
        return self.get(entity_attr_state(control_platform(spec.kind), key, "lock_reason", reason))

    def writable(self, profile: Profile, keys: Iterable[str], state: DeviceState | None) -> list[str]:
        """The settings a consent makes writable: name, current value (allowed), LCD program, verification, notes."""
        lines = []
        for key in keys:
            spec = profile.settings[key]
            write = spec.write
            current = self.setting_value(spec, None if state is None else state.settings.get(key), profile)
            label = self.get(entity_attr_name(control_platform(spec.kind), key, "lcd_program"))
            program = f" · {label} {lcd_program(spec)}"
            notes = "".join(f" · {self.option(SETTING_NOTE, note)}" for note in sorted(write.notes))
            lines.append(f"- {self.setting(key)}: {current} ({self.allowed(spec, profile)}){program} · "
                         f"{self.verified(write.verified)}{notes}")
        return lines

    def verified(self, source: str | None) -> str:
        """«verified (source id)», or «not verified on this model»; a source is named by its id, a code."""
        if source is None:
            return self.option(VERIFICATION, "not_verified")
        return f"{self.option(VERIFICATION, 'verified')} ({source})"

    def risks(self, risks: Iterable[Risk]) -> str:
        """One sentence per distinct risk; «no particular risk» only when there is none."""
        real = sorted(set(risks) - {Risk.NONE}) or [Risk.NONE]
        return " ".join(self.option(RISK, risk) for risk in real)

    def status(self, ctx: Ctx, state: DeviceState, now: Instant) -> list[str]:
        """The status page of a loaded entry: support, then labelled values (link, fresh blocks, profile, serial,
        sources), each writable setting's verification and each lock."""
        profile, link = ctx.profile, state.link
        up = link.kind in (LinkKind.UP, LinkKind.DEGRADED)
        shown = self.get(entity_state(Platform.BINARY_SENSOR, _LINK, "on" if up else "off"))
        if not up and link.last_error is not None:
            shown += f" ({self.get(entity_attr_state(Platform.BINARY_SENSOR, _LINK, 'last_error', link.last_error))})"
        fresh = sum(block_fresh(state, key, now, ctx) for key in state.blocks)
        values = {"blocks_fresh": f"{fresh}/{len(state.blocks)}", "profile": profile.id,
                  "version": str(profile.version), "digest": profile.digest[:12], "serial": mask_serial(ctx.serial),
                  "sources": ", ".join(source.id for source in profile.sources) or NO_VALUE}
        return [f"**{self.option(SUPPORT_LEVEL, ctx.support)}**", "",
                f"- {self.get(entity_name(Platform.BINARY_SENSOR, _LINK))}: {shown}",
                *(f"- {self.option(STATUS_LABEL, key)}: {value}" for key, value in values.items()),
                *(f"- {self.setting(spec.key)}: {self.verified(spec.write.verified)}"
                  for spec in profile.settings.values() if spec.write is not None),
                *(f"- {self.setting(key)}: {self.lock_reason(profile, key, str(lock.reason))}"
                  for key, lock in sorted(state.locks.items()) if lock.kind == LockKind.LOCKED)]

    def log(self, profile: Profile, records: Iterable[WriteRecord], tz: tzinfo) -> str:
        """Write records, one per line: local day and time · setting · old → new · verdict."""
        rows = []
        for record in records:
            spec = profile.settings.get(record.key)
            old, new = (NO_VALUE if spec is None else self.setting_value(spec, raw, profile)
                        for raw in (record.old, record.requested))
            verdict = self.get(entity_attr_state(Platform.EVENT, "setting_change", "event_type", record.verdict))
            rows.append(f"- {fmt_local_datetime(record.finished_wall, tz)} · {self.setting(record.key)} · {old} → {new}"
                        f" · {verdict}")
        return "\n".join(rows) or NO_VALUE

    def budget(self, budget: Budget, options: EffectiveOptions, tz: tzinfo, now: Instant) -> str:
        """Each setting written in the last 24 h: its last write → the next allowed one (local HH:MM)."""
        rows = []
        for key, last in sorted(budget_prune(budget, now).last_by_key.items()):
            allowed = next_allowed_wall(budget, key, now, options)
            later = NO_VALUE if allowed is None else fmt_local_time(allowed, tz)
            rows.append(f"- {self.setting(key)}: {fmt_local_time(last, tz)} → {later}")
        return "\n".join(rows)

    def charge_ranges(self, profile: Profile) -> str:
        """The model's ranges of the settings that a charge cap bounds."""
        capped = (spec for spec in profile.settings.values() if spec.write is not None and spec.write.cap)
        return "; ".join(f"{self.setting(spec.key)} {self.allowed(spec, profile)}" for spec in capped) or NO_VALUE


async def async_flow_texts(hass: HomeAssistant) -> FlowTexts:
    """Our translations in Home Assistant's language (the frontend renders everything else)."""
    flat: dict[str, str] = {}
    for category in _CATEGORIES:
        flat.update(await async_get_translations(hass, hass.config.language, category, [DOMAIN]))
    return FlowTexts(flat)
