"""The forms, the probe and the server-side texts that the flows share (DEVELOPING §3.9, §10.1–§10.3, §12.4).

A transport form is its link's fields, rendered here, the section fields in a collapsed `link` section; the
transport reads the values back (`Transport.from_form`) and a link shows itself (`Link.form_values`). The probe only
reads: the identity group of each family in probe order, over a port the link's transport opens for it with the
endpoint's link timing, under R-SEQ on the endpoint record, until one family reads a valid identity; `core.flow`
decides.
`FlowTexts` builds the texts Home Assistant cannot render from a key alone (a status block, a table, a label inside
a value) from our own translations in the owner's language; everything else is a value.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import tzinfo
from functools import partial
from typing import Any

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
from .core.blocks import plan as plan_reads, plausible
from .core.effects import PortError, TxFailed, TxOk, TxResult
from .core.entities import control_platform
from .core.entry import link_timing
from .core.flow import ProbeOutcome, probe_outcome
from .core.guard import decode_setting
from .core.i18n import (NO_VALUE, RISK, SETTING_NAME, SETTING_NOTE, STATUS_LABEL, SUPPORT_LEVEL, VERIFICATION,
                        entity_attr_name, entity_attr_state, entity_name, entity_state, flow_error, fmt_local_datetime,
                        fmt_local_time, fmt_number, fmt_setting, lcd_program, selector_option, step_field)
from .core.identity import classify
from .core.keys import OPT_CONTROL_LEVEL, OPT_GRID_WINDOW
from .core.profile import Catalogue, Profile, SettingSpec
from .core.specs import block_fresh
from .core.state import (Budget, Ctx, DeviceState, EffectiveOptions, IdentityReading, LinkKind, LockKind, ReadingKind,
                         WriteRecord)
from .core.transport import SECTION, Field, Link, Transport
from .core.types import Instant, LinkError, Platform, Risk
from .extensions import EXTENSIONS
from .shell.clock import SystemClock
from .shell.connect import Connector
from .shell.port import EndpointRecord, run_sequence

_CATEGORIES = ("config", "entity", "exceptions", "issues", "options", "selector")
_YES, _NO = "✓", "✗"
_LINK = "link"
_CHOICES = (OPT_CONTROL_LEVEL, OPT_GRID_WINDOW)          # the options of the consent pages with labelled values


# ----------------------------------------------------------------------------------------------- transport forms

def _integer(low: int, high: int) -> Any:
    """A whole number from `low` to `high`, typed in a box."""
    box = NumberSelector(NumberSelectorConfig(min=low, max=high, step=1, mode=NumberSelectorMode.BOX))
    return probatio.All(box, probatio.Coerce(int))


def _required(name: str, suggested: Mapping[str, Any], default: Any = None) -> probatio.Required:
    """A required field that shows the suggested value, else the default."""
    value = suggested.get(name, default)
    return probatio.Required(name) if value is None else probatio.Required(name, default=value)


def _optional(name: str, suggested: Mapping[str, Any]) -> probatio.Optional:
    """An optional field that shows the suggested value."""
    value = suggested.get(name)
    return probatio.Optional(name) if value is None else probatio.Optional(name, default=value)


def _rendered(name: str, field: Field, values: Mapping[str, Any], defaults: Mapping[str, Any],
              hints: Sequence[str] | None = None) -> dict[Any, Any]:
    """One field of a transport's form as a selector (DEVELOPING §10.1); the address field of a transport that
    searches gets `hints`, the addresses its search found (none in Reconfigure, which never searches), as a list
    that still takes a typed one."""
    key = _optional(name, values) if field.optional else _required(name, values, defaults.get(name))
    if hints is not None:
        return {key: SelectSelector(SelectSelectorConfig(options=list(hints), custom_value=True,
                                                         mode=SelectSelectorMode.DROPDOWN))}
    if field.kind == "serial_port":
        return {key: SerialPortSelector()}
    if field.kind == "host":
        return {key: TextSelector()}
    if field.kind == "choice":
        return {key: SelectSelector(SelectSelectorConfig(options=list(field.options.values()), translation_key=name,
                                                         mode=SelectSelectorMode.DROPDOWN))}
    return {key: _integer(field.low, field.high)}


def transport_schema(transport: Connector[Any], suggested: Mapping[str, Any] | None,
                     defaults: Mapping[str, Any], hints: Sequence[str] = ()) -> probatio.Schema:
    """The form of one transport, prefilled with `suggested` (form values), else with `defaults` (the fields its
    families agree on, `Transport.defaults`); its section fields in a collapsed `link` section. `hints`, the addresses
    a search found, are offered on the address field of a transport that searches, and a single one is that field's
    default."""
    values = dict(suggested or {})
    inside = values.get(SECTION) or {}
    address = transport.address_field
    if len(hints) == 1:
        defaults = {**defaults, address: hints[0]}
    shown: dict[Any, Any] = {}
    section_fields: dict[Any, Any] = {}
    for name, field in transport.link.fields():
        if field.section:
            section_fields.update(_rendered(name, field, inside, defaults))
        else:
            offered = hints if transport.searches and name == address else None
            shown.update(_rendered(name, field, values, defaults, offered))
    if section_fields:
        shown[probatio.Required(SECTION)] = section(probatio.Schema(section_fields), {"collapsed": True})
    return probatio.Schema(shown)


def error_placeholders(link: Link | None, code: int | None, transport: Transport[Any]) -> dict[str, str]:
    """The values the `config.error` texts name: every transport's link field (empty unless the link has it), the
    exception code, and an example address for the field the transport's form asks."""
    blank = {name: "" for other in EXTENSIONS.transports.values() for name, _ in other.link.fields()}
    own = link.placeholders() if link is not None else {}
    return {**blank, **own, "code": "" if code is None else str(code), "example_url": transport.example}


# ----------------------------------------------------------------------------------------------- the probe

async def _read_identity(hass: HomeAssistant, link: Link, family: Profile, record: EndpointRecord,
                         clock: SystemClock) -> tuple[tuple[TxResult, ...], IdentityReading | None]:
    """One family's identity group over a port its transport opens for the probe, read only; the reading once every
    block answered."""
    engine = EXTENSIONS.engines[family.engine]
    plan = plan_reads(family, tuple(block.key for block in family.identity.blocks))
    timing = ha_port.probe_timing(record, link_timing(family, link.transport))
    async with AsyncExitStack() as stack:
        try:
            port = await stack.enter_async_context(
                EXTENSIONS.transport_of(link).open(link, engine, ha_port.probe_host(hass), timing))
        except PortError as err:      # the port could not be had: open with other line settings, say
            first = plan[0]
            return (TxFailed(first.key, first.request, err.kind, err.code, clock.now(), 0.0),), None
        quiet_s = family.timing.quiet(timing.timeout_s)
        results = await run_sequence(port, plan, clock, quiet_s=quiet_s, endpoint=record,
                                     plausible=partial(plausible, family))
    replies = {result.key: result.response for result in results if isinstance(result, TxOk)}
    return results, classify(replies, family) if len(replies) == len(plan) else None


async def async_probe(hass: HomeAssistant, link: Link, catalogue: Catalogue, configured_serials: frozenset[str],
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
    return probe_outcome(found, catalogue, EXTENSIONS.transport_of(link), configured_serials)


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

    def diagnosis(self, error: LinkError, link: Link) -> str:
        """The `config.error` text that explains a failed read of a loaded entry, with its values."""
        transport = EXTENSIONS.transport_of(link)
        path = flow_error(transport.diagnose(error, frame_seen=True))
        return self.get(path).format(**error_placeholders(link, None, transport))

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
