"""Entity specs and their pure views (DEVELOPING §5): which entities exist, and what each one shows.

`build_specs` gives the one spec list that the platforms, the translations, the icons and the golden snapshots read.
A view is a pure function of (spec, Snapshot, Ctx) (INV9): freshness goes through `specs.block_fresh` only, a
setting decodes through `guard.decode_setting` for its sensor and its control entity alike, and a number's bounds
come from `guard.bounds`, so the UI shows exactly what the write guard admits.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

from .canon import CANON
from .i18n import lcd_program
from .energy import battery_power_w
from .guard import bounds, decode_setting, writable_keys
from .profile import Counter, FlagSpec, Profile, SettingSpec, StatusWord
from .specs import (Availability, EntitySpec, FromBuiltin, FromChannel, FromEnergy, FromFlag, FromSetting, FromStatus,
                    ValueRef, block_fresh)
from .state import Ctx, DeviceState, GridPhase, IdentityKind, InstallFacts, LinkKind, LockKind, Snapshot, WriteCtx
from .types import Category, ControlLevel, Kind, Platform, SupportLevel, Value, Verdict

type _Attribute = Value | tuple[str, ...]         # the summaries list their active bits
type _View = tuple[Value, Mapping[str, _Attribute]]

_ENUM = "enum"
_MEASUREMENT = "measurement"
_FAULT, _WARNING = "fault", "warning"             # the two status words (core/profile.py StatusWord)
_FAULT_MODE = "fault_mode"                        # the flag behind the fault binary sensor, no entity of its own
_GRID_POWER = "grid_power"                        # the signed grid channel (+ import) behind the directional powers
_NONE_SLUG = "none"
_OK, _OTHER = "ok", "other"
_CONTROL_ATTRIBUTES = ("locked", "lock_reason", "verified", "lcd_program")
_CONTROL_PLATFORMS = MappingProxyType({Kind.ENUM: Platform.SELECT, Kind.BOOL: Platform.SWITCH,
                                       Kind.NUMBER: Platform.NUMBER})
_STATUS_EVENTS = ("raised", "cleared")
_GRID_ON = {GridPhase.PRESENT: True, GridPhase.LOSING: True, GridPhase.ABSENT: False, GridPhase.RETURNING: False}
_LINK_ON = frozenset({LinkKind.UP, LinkKind.DEGRADED})
_NOTHING: Mapping[str, _Attribute] = MappingProxyType({})


# ---------------------------------------------------------------- the spec list (DEVELOPING §5.1)

def control_platform(kind: Kind) -> Platform:
    """The platform of a writable setting's control entity: a select, a switch or a number."""
    return _CONTROL_PLATFORMS[kind]


def _default(key: str) -> bool:
    """The canonical default-enabled flag; an extension key starts disabled."""
    canon = CANON.get(key)
    return canon is not None and canon.enabled_default


def _enabled(key: str, facts: InstallFacts) -> bool:
    """The canonical default; a PV key only with PV."""
    return _default(key) and (not CANON[key].pv or facts.has_pv)


def _shape(key: str, platform: Platform, options: tuple[str, ...] | None = None,
           extension_state_class: str | None = None) -> dict[str, Any]:
    """Device class, state class, unit, precision and options: an enum sensor's are fixed, the rest are canon's."""
    canon = CANON.get(key)
    if platform == Platform.BINARY_SENSOR:
        return {"device_class": canon.device_class if canon else None}
    if platform != Platform.SENSOR:
        return {}
    if options is not None:
        return {"device_class": _ENUM, "options": options}
    if canon is None:                             # an extension: its unit is a translated one (the phrasebook's)
        return {"state_class": extension_state_class}
    return {"device_class": canon.device_class, "state_class": canon.state_class, "unit": canon.unit,
            "precision": canon.precision}


def _make(key: str, platform: Platform, value: ValueRef | None, availability: Availability, block: str | None, *,
          enabled: bool, category: Category | None = None, attributes: tuple[str, ...] = (),
          **shape: Any) -> EntitySpec:
    canon = CANON.get(key)
    return EntitySpec(key, platform, category or (canon.category if canon else Category.PRIMARY), enabled, value,
                      availability, block, attributes=attributes, **shape)


def _fixed(key: str, platform: Platform, value: ValueRef | None, availability: Availability, block: str | None = None,
           *, options: tuple[str, ...] | None = None, **extra: Any) -> EntitySpec:
    """A spec of a key whose category, default and class come from canon (an extension flag: off, no class)."""
    return _make(key, platform, value, availability, block, enabled=_default(key), **_shape(key, platform, options),
                 **extra)


def _channels(profile: Profile, facts: InstallFacts) -> Iterator[EntitySpec]:
    """An enum channel without a slug for its raw shows None: the snapshot keeps channel values, not raws (§5.5)."""
    for c in profile.channels.values():
        options = profile.enums[c.enum].slugs if c.enum else None
        yield _make(c.key, Platform.SENSOR, FromChannel(c.key), Availability.FRESH, c.block,
                    enabled=_enabled(c.key, facts), **_shape(c.key, Platform.SENSOR, options, _MEASUREMENT))


def summary_key(word: str) -> str:
    """The key of a status word's summary sensor: `faults`, `warnings`."""
    return f"{word}s"


def event_key(word: str) -> str:
    """The key of a status word's event entity: `fault_event`, `warning_event`."""
    return f"{word}_event"


def _summaries(profile: Profile) -> Iterator[EntitySpec]:
    for word in profile.status:
        muted = ("muted",) if word.key == _WARNING else ()
        yield _fixed(summary_key(word.key), Platform.SENSOR, FromStatus(word.key, True), Availability.FRESH, word.block,
                     options=(_OK, *(key for _, key in word.bits), _OTHER), attributes=("active", "count", *muted))


def _extras(s: SettingSpec) -> tuple[str, ...]:
    """The attributes the setting decoder can give: `raw` for an unmapped enum raw, `special` for a special raw."""
    return (*(("raw",) if s.enum else ()), *(("special",) if s.special else ()))


def _settings(profile: Profile, facts: InstallFacts) -> Iterator[EntitySpec]:
    for s in profile.settings.values():
        options = None if s.kind == Kind.NUMBER else profile.enums[s.enum or ""].slugs
        yield _make(s.key, Platform.SENSOR, FromSetting(s.key), Availability.FRESH, s.block,
                    enabled=_enabled(s.key, facts), category=Category.DIAGNOSTIC, attributes=_extras(s),
                    **_shape(s.key, Platform.SENSOR, options))


def _control(s: SettingSpec, profile: Profile) -> EntitySpec:
    """A control entity (DEVELOPING §5.4): config, enabled, on its kind's platform, fresh as the setting sensor."""
    platform = control_platform(s.kind)
    canon = CANON.get(s.key)
    if platform == Platform.SELECT:
        shape: dict[str, Any] = {"options": profile.enums[s.enum or ""].slugs}
    elif platform == Platform.NUMBER and canon is not None:      # a number is never a canonical enum (V4, V5)
        shape = {"device_class": canon.device_class, "unit": canon.unit}
    else:
        shape = {}
    return _make(s.key, platform, FromSetting(s.key), Availability.FRESH, s.block, enabled=True,
                 category=Category.CONFIG, attributes=(*_CONTROL_ATTRIBUTES, *_extras(s)), write=s.key, **shape)


def _energy(counter: Counter, facts: InstallFacts) -> Iterator[EntitySpec]:
    for key, today in ((counter.key, False), (counter.daily_key, True)):
        yield _make(key, Platform.SENSOR, FromEnergy(counter.key, today), Availability.ALWAYS, None,
                    enabled=_enabled(key, facts), **_shape(key, Platform.SENSOR))


def _battery_block(profile: Profile) -> str:
    """The block of the default battery source's first channel: what the battery powers' freshness measures."""
    # V14: the default source is one of the profile's sources, and their keys are channels
    return profile.channels[profile.energy.default_source.channels[0] or ""].block


def _directional(profile: Profile) -> Iterator[EntitySpec]:
    battery, grid = _battery_block(profile), profile.channels.get(_GRID_POWER)
    for name in ("battery_charge_power", "battery_discharge_power"):
        yield _fixed(name, Platform.SENSOR, FromBuiltin(name), Availability.FRESH, battery)
    for name in ("grid_import_power", "grid_export_power") if grid else ():
        yield _fixed(name, Platform.SENSOR, FromBuiltin(name), Availability.FRESH, grid.block)


def _flag(profile: Profile, key: str) -> FlagSpec | None:
    return next((f for f in profile.flags if f.key == key), None)


def _word(profile: Profile, key: str) -> StatusWord | None:
    return next((w for w in profile.status if w.key == key), None)


def _link() -> EntitySpec:
    return _fixed("link", Platform.BINARY_SENSOR, FromBuiltin("link_on"), Availability.ALWAYS,
                  attributes=("last_error",))


def _binaries(profile: Profile) -> Iterator[EntitySpec]:
    yield _link()
    yield _fixed("grid", Platform.BINARY_SENSOR, FromBuiltin("grid_on"), Availability.GRID)
    fault, mode, warning = _word(profile, _FAULT), _flag(profile, _FAULT_MODE), _word(profile, _WARNING)
    if fault is not None or mode is not None:
        block = fault.block if fault is not None else profile.channels[mode.channel].block
        yield _fixed(_FAULT, Platform.BINARY_SENSOR, FromBuiltin("fault_on"), Availability.FRESH, block)
    if warning is not None:
        yield _fixed(_WARNING, Platform.BINARY_SENSOR, FromStatus(_WARNING, False), Availability.FRESH, warning.block)
    for flag in profile.flags:
        if flag.key != _FAULT_MODE:
            yield _fixed(flag.key, Platform.BINARY_SENSOR, FromFlag(flag.key), Availability.FRESH,
                         profile.channels[flag.channel].block)


def _events(profile: Profile, controls: bool) -> Iterator[EntitySpec]:
    yield _fixed("grid_event", Platform.EVENT, None, Availability.ALWAYS, event_types=("lost", "restored"),
                 attributes=("lost_at", "restored_at", "duration_s", "uncertain"))
    for word in profile.status:
        muted = ("muted",) if word.key == _WARNING else ()
        yield _fixed(event_key(word.key), Platform.EVENT, None, Availability.ALWAYS, event_types=_STATUS_EVENTS,
                     attributes=("code", "bit", *muted))
    if controls:
        yield _fixed("setting_change", Platform.EVENT, None, Availability.ALWAYS,
                     event_types=tuple(str(v) for v in Verdict),
                     attributes=("setting", "old", "requested", "final", "reason", "by"))


def build_specs(profile: Profile, support: SupportLevel, level: ControlLevel,
                facts: InstallFacts) -> tuple[EntitySpec, ...]:
    """Every entity of an entry, in the order of DEVELOPING §5.1; an entry added for diagnostics gets `link` only."""
    if support == SupportLevel.UNSUPPORTED:
        return (_link(),)
    writable = writable_keys(profile, support, level)
    controls = [_control(s, profile) for key, s in profile.settings.items() if key in writable]
    return (*_channels(profile, facts), *_summaries(profile), *_settings(profile, facts), *controls,
            *(spec for counter in profile.energy.counters for spec in _energy(counter, facts)),
            *_directional(profile), *_binaries(profile),
            _fixed("grid_since", Platform.SENSOR, FromBuiltin("grid_since"), Availability.GRID),
            *_events(profile, bool(controls)))


# ---------------------------------------------------------------- the views

def _number(value: Value) -> float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _flag_on(profile: Profile, key: str, state: DeviceState) -> bool | None:
    """A flag: on while its enum channel holds the slug; None while the channel is unknown."""
    flag = _flag(profile, key)
    current = None if flag is None else state.values.get(flag.channel)
    return None if current is None else current == flag.slug


def _bits(word: StatusWord, raw: int) -> tuple[list[str], list[str]]:
    """The active bits: named ones in importance order, then `bit_<n>` for unnamed ones in bit order."""
    active = word.active_bits(raw)
    named = dict(word.bits)
    return [key for bit, key in word.bits if bit in active], [f"bit_{bit}" for bit in active if bit not in named]


def _status(ref: FromStatus, snap: Snapshot, ctx: Ctx) -> _View:
    """A summary (the first active bit the owner did not mute, `other`, or `ok`), or the binary 'any active'."""
    word, raw = _word(ctx.profile, ref.word), snap.state.status.get(ref.word)
    if word is None or raw is None:
        return None, _NOTHING
    named, unnamed = _bits(word, raw)
    muted = [key for key in named if key in ctx.options.ignored_warnings] if word.key == _WARNING else []
    loud = [key for key in named if key not in muted]
    if not ref.summary:
        return bool(loud or unnamed), _NOTHING
    active = (*named, *unnamed)
    extra: dict[str, _Attribute] = {"active": active, "count": len(active)}
    if word.key == _WARNING:
        extra["muted"] = tuple(muted)
    return loud[0] if loud else _OTHER if unnamed else _OK, MappingProxyType(extra)


def _setting(spec: EntitySpec, key: str, state: DeviceState, profile: Profile) -> _View:
    """The one setting decoder for sensors and control entities; a switch shows its slug as a bool."""
    raw = state.settings.get(key)
    if raw is None:
        return None, _NOTHING
    shown, extra = decode_setting(profile.settings[key], raw, profile.enums)
    if spec.platform == Platform.SWITCH and shown is not None:
        shown = shown == "on"
    return shown, extra


def _energy_value(ref: FromEnergy, snap: Snapshot) -> float | None:
    """The counter as of the last save, so at most once a minute and what a restart restores; a daily value drops
    to 0 on a later local day, even before a sample (DEVELOPING §9.5)."""
    counter = snap.state.shown_energy.get(ref.counter)
    if counter is None:
        return None
    if not ref.today:
        return counter.total_kwh
    return 0.0 if snap.day.key > counter.day_key else counter.today_kwh


def _battery(sign: int) -> Callable[[Snapshot, Ctx], _View]:
    def power(snap: Snapshot, ctx: Ctx) -> _View:
        p = battery_power_w(snap.state.values, ctx.profile.energy, ctx.options)
        return None if p is None else max(0.0, sign * float(p)), _NOTHING
    return power


def _grid(sign: int) -> Callable[[Snapshot, Ctx], _View]:
    def power(snap: Snapshot, ctx: Ctx) -> _View:
        p = _number(snap.state.values.get(_GRID_POWER))
        return None if p is None else max(0.0, sign * float(p)), _NOTHING
    return power


def _link_on(snap: Snapshot, ctx: Ctx) -> _View:
    link = snap.state.link
    return link.kind in _LINK_ON, MappingProxyType({"last_error": None if link.last_error is None
                                                    else str(link.last_error)})


def _fault_on(snap: Snapshot, ctx: Ctx) -> _View:
    """Any fault bit, or the fault_mode flag; None while neither is known."""
    raw = snap.state.status.get(_FAULT)
    mode = _flag_on(ctx.profile, _FAULT_MODE, snap.state)
    return None if raw is None and mode is None else bool(raw) or mode is True, _NOTHING


_BUILTINS: Mapping[str, Callable[[Snapshot, Ctx], _View]] = MappingProxyType({
    "link_on": _link_on,
    "grid_on": lambda snap, ctx: (_GRID_ON.get(snap.state.grid.kind), _NOTHING),
    "grid_since": lambda snap, ctx: (snap.state.grid.since_wall, _NOTHING),
    "fault_on": _fault_on,
    "battery_charge_power": _battery(1),
    "battery_discharge_power": _battery(-1),
    "grid_import_power": _grid(1),
    "grid_export_power": _grid(-1),
})


def _view(spec: EntitySpec, snap: Snapshot, ctx: Ctx) -> _View:
    """(state, the attributes its source gives) of one spec."""
    ref, state = spec.value, snap.state
    if isinstance(ref, FromChannel):
        held = state.held.get(ref.key)
        return (state.values.get(ref.key) if held is None else held.shown), _NOTHING
    if isinstance(ref, FromSetting):
        return _setting(spec, ref.key, state, ctx.profile)
    if isinstance(ref, FromStatus):
        return _status(ref, snap, ctx)
    if isinstance(ref, FromEnergy):
        total = _energy_value(ref, snap)
        return (total if total is None or spec.precision is None else round(total, spec.precision)), _NOTHING
    if isinstance(ref, FromFlag):
        return _flag_on(ctx.profile, ref.key, state), _NOTHING
    if isinstance(ref, FromBuiltin):
        return _BUILTINS[ref.name](snap, ctx)
    return None, _NOTHING                         # an event entity fires its snapshot's events instead


def value(spec: EntitySpec, snap: Snapshot, ctx: Ctx) -> Value:
    """The entity's state: a number, a slug, a bool, a wall time (grid_since), or None."""
    return _view(spec, snap, ctx)[0]


def _control_attributes(key: str, snap: Snapshot, ctx: Ctx) -> dict[str, _Attribute]:
    """locked, lock_reason (a slug or `none`), verified and lcd_program (its number, or «—») of a control entity."""
    spec = ctx.profile.settings[key]
    write = spec.write
    lock = snap.state.locks.get(key)              # a missing LOCK counts as unlocked
    reason = lock.reason if lock is not None and lock.kind == LockKind.LOCKED else None
    return {"locked": reason is not None, "lock_reason": _NONE_SLUG if reason is None else str(reason),
            "verified": write is not None and write.verified is not None,
            "lcd_program": lcd_program(spec)}


def attributes(spec: EntitySpec, snap: Snapshot, ctx: Ctx) -> Mapping[str, _Attribute] | None:
    """The entity's extra attributes (values and slugs only), or None when it has none to show."""
    found = {**_view(spec, snap, ctx)[1], **(_control_attributes(spec.write, snap, ctx) if spec.write else {})}
    return MappingProxyType(found) if found else None


def _known(spec: EntitySpec, snap: Snapshot, ctx: Ctx) -> bool:
    """FRESH's 'value is not None': a setting counts while its raw is known, so a special raw stays visible."""
    if isinstance(spec.value, FromSetting):
        return snap.state.settings.get(spec.value.key) is not None
    return value(spec, snap, ctx) is not None


def is_available(spec: EntitySpec, snap: Snapshot, ctx: Ctx) -> bool:
    """Availability by the spec's class (specs.Availability); freshness only through `specs.block_fresh`."""
    state = snap.state
    if spec.availability == Availability.FRESH:
        return spec.block is not None and block_fresh(state, spec.block, snap.at, ctx) and _known(spec, snap, ctx)
    if spec.availability == Availability.GRID:
        return (state.identity.kind == IdentityKind.CONFIRMED and state.link.kind != LinkKind.DOWN
                and state.grid.kind != GridPhase.UNKNOWN)
    return True                                   # ALWAYS


def _written(spec: EntitySpec, profile: Profile) -> SettingSpec:
    """The setting a control entity writes."""
    setting = profile.settings.get(spec.write) if spec.write is not None else None
    if setting is None:
        raise ValueError(f"{spec.platform} {spec.key} is no control entity")
    return setting


def number_bounds(spec: EntitySpec, snap: Snapshot, ctx: Ctx) -> tuple[float, float, float]:
    """A number control's (min, max, step) in engineering units: `guard.bounds` on this snapshot (DEVELOPING §8.4)."""
    setting = _written(spec, ctx.profile)
    raws = bounds(setting.key, WriteCtx(snap.state, ctx, snap.at, False, snap.state.epoch_seen), {})
    if raws is None:
        raise ValueError(f"{setting.key} has no numeric range")
    plain = replace(setting, special=MappingProxyType({}))   # a bound is a number of the setting, never a special
    low, high, step = (decode_setting(plain, raw, ctx.profile.enums)[0] for raw in raws)
    return float(low), float(high), float(step)


def select_options(spec: EntitySpec, profile: Profile) -> tuple[str, ...]:
    """A select's options: the setting's whole enum, so a value outside the writable subset still shows."""
    return profile.enums[_written(spec, profile).enum or ""].slugs


def wanted_registry(specs: tuple[EntitySpec, ...], serial: str) -> frozenset[tuple[str, str]]:
    """Every (platform, unique_id) the entry provides; setup removes its other registry entries (DEVELOPING §5.8)."""
    return frozenset((str(spec.platform), f"{serial}_{spec.key}") for spec in specs)
