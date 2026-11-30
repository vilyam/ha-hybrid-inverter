"""The entry options (DEVELOPING §10.3, §10.4): defaults, the clamped effective view, pages, consent and hub menus.

Every option is stored when the entry is created (INV21). A settings page writes every key of its page and nothing
else rewrites a stored option: `effective` clamps an out-of-range value for the runtime without storing it. The
ranges are those of the selectors; the one cross-field rule is the custom grid window.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from .budget import writes_today
from .i18n import NO_VALUE, flow_error_key, fmt_number, options_variant
from .keys import (OPT_ALLOW_AUTOMATIONS, OPT_BATTERY_DEADBAND_W, OPT_BATTERY_POWER_INVERTED, OPT_BATTERY_POWER_SOURCE,
                   OPT_CHARGE_CURRENT_MAX_A, OPT_CHARGE_VOLTAGE_MAX_V, OPT_CONTROL_LEVEL, OPT_GRID_LOSS_SAMPLES,
                   OPT_GRID_RESTORE_AFTER_S, OPT_GRID_WINDOW, OPT_GRID_WINDOW_MAX_V, OPT_GRID_WINDOW_MIN_V,
                   OPT_IGNORED_WARNINGS, OPT_LIVE_INTERVAL_S, OPT_SETTINGS_INTERVAL_S, OPT_WRITE_DAILY_LIMIT,
                   OPT_WRITE_MIN_INTERVAL_S, PAGE_BATTERY, PAGE_CONTROL, PAGE_GRID, PAGE_KEYS, PAGE_POLLING,
                   PAGE_WARNINGS, PAGE_WRITE_LIMITS)
from .profile import Profile
from .state import Ctx, DeviceState, EffectiveOptions, InstallFacts, LockKind, Snapshot
from .types import ActionKind, BatterySource, Cadence, ControlLevel, FlowError, GridWindow, Instant, SupportLevel

# option key -> (min, max): the selectors' ranges, which `effective` clamps to (DEVELOPING §10.4)
RANGES: Mapping[str, tuple[float, float]] = MappingProxyType({
    OPT_BATTERY_DEADBAND_W: (0, 100), OPT_CHARGE_VOLTAGE_MAX_V: (0, math.inf), OPT_CHARGE_CURRENT_MAX_A: (0, math.inf),
    OPT_GRID_WINDOW_MIN_V: (50, 300), OPT_GRID_WINDOW_MAX_V: (50, 300), OPT_GRID_LOSS_SAMPLES: (1, 5),
    OPT_GRID_RESTORE_AFTER_S: (10, 600), OPT_LIVE_INTERVAL_S: (3, 60), OPT_SETTINGS_INTERVAL_S: (30, 3600),
    OPT_WRITE_MIN_INTERVAL_S: (60, 86_400), OPT_WRITE_DAILY_LIMIT: (1, 50)})
INTEGERS = frozenset({OPT_GRID_LOSS_SAMPLES, OPT_LIVE_INTERVAL_S, OPT_SETTINGS_INTERVAL_S, OPT_WRITE_MIN_INTERVAL_S,
                      OPT_WRITE_DAILY_LIMIT})        # whole numbers: the boxes step by 1, `effective` rounds
_EMPTY_ALLOWED = frozenset({OPT_GRID_WINDOW_MIN_V, OPT_GRID_WINDOW_MAX_V, OPT_CHARGE_VOLTAGE_MAX_V,
                            OPT_CHARGE_CURRENT_MAX_A})
_BOOLS = frozenset({OPT_ALLOW_AUTOMATIONS, OPT_BATTERY_POWER_INVERTED})
# what a key the form hid or left empty is saved as (HA omits both from the submitted data)
_RESET: Mapping[str, Any] = MappingProxyType({
    OPT_ALLOW_AUTOMATIONS: False, OPT_BATTERY_POWER_INVERTED: False, OPT_IGNORED_WARNINGS: (),
    **{key: None for key in _EMPTY_ALLOWED}})
_LEVELS = tuple(ControlLevel)                     # in the order of their power
_WITH_PV = InstallFacts(has_pv=True)              # the fallback for a missing option: nothing muted


def _choices(key: str, profile: Profile) -> tuple[str, ...]:
    """The values a choice option may take: the profile's own battery sources and warning bits."""
    if key == OPT_CONTROL_LEVEL:
        return tuple(ControlLevel)
    if key == OPT_GRID_WINDOW:
        return tuple(GridWindow)
    if key == OPT_BATTERY_POWER_SOURCE:
        return tuple(spec.kind for spec in profile.energy.battery)
    return profile.warning_bits


def defaults(profile: Profile, facts: InstallFacts) -> dict[str, Any]:
    """Every option with its value for a new entry (INV21): safe defaults, the family's data and the facts."""
    energy, hardware = profile.energy, profile.hardware
    deadband = energy.default_source.deadband_w
    return {
        OPT_CONTROL_LEVEL: str(ControlLevel.MONITOR), OPT_ALLOW_AUTOMATIONS: False,
        OPT_BATTERY_POWER_SOURCE: str(energy.default_battery), OPT_BATTERY_POWER_INVERTED: False,
        OPT_BATTERY_DEADBAND_W: deadband,
        OPT_CHARGE_VOLTAGE_MAX_V: None if hardware is None else round(1.2 * hardware.battery_nominal_v, 1),
        OPT_CHARGE_CURRENT_MAX_A: None,
        OPT_GRID_WINDOW: str(GridWindow.AUTO), OPT_GRID_WINDOW_MIN_V: None, OPT_GRID_WINDOW_MAX_V: None,
        OPT_GRID_LOSS_SAMPLES: profile.grid.loss_samples, OPT_GRID_RESTORE_AFTER_S: profile.grid.restore_after_s,
        OPT_LIVE_INTERVAL_S: 5, OPT_SETTINGS_INTERVAL_S: 60, OPT_WRITE_MIN_INTERVAL_S: 60, OPT_WRITE_DAILY_LIMIT: 20,
        OPT_IGNORED_WARNINGS: [] if facts.has_pv else sorted(profile.warnings_without_pv),
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _clean(key: str, value: Any, default: Any, profile: Profile) -> Any:
    """A stored value as the runtime may use it: clamped to its range, a known choice, else the default."""
    if key in RANGES:
        number = _number(value)
        if number is None:
            return None if key in _EMPTY_ALLOWED else default
        low, high = RANGES[key]
        clamped = min(max(number, low), high)
        return round(clamped) if key in INTEGERS else clamped
    if key in _BOOLS:
        return value if isinstance(value, bool) else default
    if key == OPT_IGNORED_WARNINGS:
        known = _choices(key, profile)
        return [bit for bit in value if bit in known] if isinstance(value, list | tuple) else default
    return value if value in _choices(key, profile) else default


def _cleaned(stored: Mapping[str, Any], profile: Profile) -> dict[str, Any]:
    base = defaults(profile, _WITH_PV)
    return {key: _clean(key, stored.get(key, default), default, profile) for key, default in base.items()}


def effective(stored: Mapping[str, Any], profile: Profile) -> EffectiveOptions:
    """The options of one runtime: parsed and clamped, never written back; a custom window needs min < max."""
    o = _cleaned(stored, profile)
    low, high = o[OPT_GRID_WINDOW_MIN_V], o[OPT_GRID_WINDOW_MAX_V]
    custom = o[OPT_GRID_WINDOW] == GridWindow.CUSTOM and low is not None and high is not None and low < high
    return EffectiveOptions(
        control=ControlLevel(o[OPT_CONTROL_LEVEL]), allow_automations=o[OPT_ALLOW_AUTOMATIONS],
        live_interval_s=o[OPT_LIVE_INTERVAL_S], settings_interval_s=o[OPT_SETTINGS_INTERVAL_S],
        write_min_interval_s=o[OPT_WRITE_MIN_INTERVAL_S], write_daily_limit=o[OPT_WRITE_DAILY_LIMIT],
        battery_source=BatterySource(o[OPT_BATTERY_POWER_SOURCE]), battery_inverted=o[OPT_BATTERY_POWER_INVERTED],
        deadband_w=o[OPT_BATTERY_DEADBAND_W], charge_voltage_max_v=o[OPT_CHARGE_VOLTAGE_MAX_V],
        charge_current_max_a=o[OPT_CHARGE_CURRENT_MAX_A], grid_window_v=(low, high) if custom else None,
        loss_samples=o[OPT_GRID_LOSS_SAMPLES], restore_after_s=o[OPT_GRID_RESTORE_AFTER_S],
        ignored_warnings=frozenset(o[OPT_IGNORED_WARNINGS]))


def page_schema_data(page: str, stored: Mapping[str, Any], profile: Profile) -> dict[str, Any]:
    """The suggested values of a page's form: its stored options as the runtime uses them; empty ones absent."""
    o = _cleaned(stored, profile)
    return {key: o[key] for key in PAGE_KEYS[page] if o[key] is not None}


def validate_page(page: str, user_input: Mapping[str, Any]) -> dict[str, str]:
    """Field errors of a page: a custom grid window needs both bounds, min below max; every range is the selector's."""
    if page != PAGE_GRID or user_input.get(OPT_GRID_WINDOW) != GridWindow.CUSTOM:
        return {}
    low, high = _number(user_input.get(OPT_GRID_WINDOW_MIN_V)), _number(user_input.get(OPT_GRID_WINDOW_MAX_V))
    error = flow_error_key(FlowError.INVALID_WINDOW)
    if low is None:
        return {OPT_GRID_WINDOW_MIN_V: error}
    if high is None or low >= high:
        return {OPT_GRID_WINDOW_MAX_V: error}
    return {}


def _submitted(key: str, user_input: Mapping[str, Any], stored: Mapping[str, Any]) -> Any:
    found = user_input.get(key)
    found = _RESET.get(key, stored.get(key)) if found is None else found
    return list(found) if isinstance(found, tuple) else found


def apply_page(stored: Mapping[str, Any], page: str, user_input: Mapping[str, Any]) -> dict[str, Any]:
    """The options after a page's submission: the stored ones with every key of the page, an omitted one reset."""
    return {**stored, **{key: _submitted(key, user_input, stored) for key in PAGE_KEYS[page]}}


def _loosened(old: float | None, new: float | None) -> bool:
    """A cap raised or removed."""
    return old is not None and (new is None or new > old)


def _reaches_out(window: tuple[float, float], reference: tuple[float, float]) -> bool:
    return window[0] < reference[0] or window[1] > reference[1]


def _wider(old: tuple[float, float] | None, new: tuple[float, float] | None, profile: Profile) -> bool:
    """A custom window that reaches outside the automatic one, and outside the custom window it replaces."""
    automatic = profile.grid.windows_v[profile.grid.unknown_window]
    return new is not None and _reaches_out(new, automatic) and (old is None or _reaches_out(new, old))


def risk_change(page: str, old: EffectiveOptions, new: EffectiveOptions, profile: Profile) -> bool:
    """Whether a page's change needs the owner's consent (DEVELOPING §6.13 `raises_risk`)."""
    if page == PAGE_CONTROL:
        return (_LEVELS.index(new.control) > _LEVELS.index(old.control)
                or new.allow_automations and not old.allow_automations)
    if page == PAGE_WRITE_LIMITS:
        return (new.write_min_interval_s < old.write_min_interval_s or new.write_daily_limit > old.write_daily_limit
                or _loosened(old.charge_voltage_max_v, new.charge_voltage_max_v)
                or _loosened(old.charge_current_max_a, new.charge_current_max_a))
    if page == PAGE_GRID:
        return _wider(old.grid_window_v, new.grid_window_v, profile)
    return False


def _reading_age(state: DeviceState, ctx: Ctx, now: Instant) -> str:
    """Seconds since the latest good read of a live block (a failed poll reads nothing); «—» before the first."""
    live = [read.ok_mono for block in ctx.profile.blocks if block.cadence == Cadence.LIVE
            and (read := state.blocks.get(block.key)) is not None and read.ok_mono is not None]
    return NO_VALUE if not live else fmt_number(max(0.0, now.mono - max(live)), 0)


def summary(snap: Snapshot | None, ctx: Ctx | None, now: Instant) -> dict[str, str]:
    """The hub's summary line: numbers and codes only (the writes sent in the last 24 h); nothing without a runtime."""
    if snap is None or ctx is None:
        return {}
    state = snap.state
    locked = sum(1 for lock in state.locks.values() if lock.kind == LockKind.LOCKED)
    return {"writes_today": str(writes_today(state.budget, now)), "daily_limit": str(ctx.options.write_daily_limit),
            "locks": str(locked), "age_s": _reading_age(state, ctx, now), "profile": ctx.profile.id}


_INIT, _ACTIONS, _ADVANCED = "init", "actions", "advanced"
_STATUS, _WRITE_LOG, _NOTIFICATIONS, _BACK = "status", "write_log", "notifications", "back"
_READ_ACTIONS = (ActionKind.REFRESH_SETTINGS, ActionKind.REPROBE_IDENTITY, ActionKind.EXPORT_SETTINGS,
                 ActionKind.RESET_ENERGY)
_FULL: Mapping[str, tuple[str, ...]] = MappingProxyType({
    _INIT: (_STATUS, PAGE_CONTROL, PAGE_BATTERY, PAGE_GRID, _ACTIONS, _ADVANCED),
    _ACTIONS: (*map(str, ActionKind), _BACK),
    _ADVANCED: (PAGE_POLLING, PAGE_WRITE_LIMITS, PAGE_WARNINGS, _WRITE_LOG, _NOTIFICATIONS, _BACK)})

# options variant -> menu step (init, actions, advanced) -> its options: a variant offers what its entry can use
MENUS: Mapping[str, Mapping[str, tuple[str, ...]]] = MappingProxyType({
    options_variant(ControlLevel.MONITOR, None): MappingProxyType({_INIT: (_STATUS,)}),
    options_variant(ControlLevel.MONITOR, SupportLevel.UNSUPPORTED): MappingProxyType({
        _INIT: (_STATUS, _ACTIONS), _ACTIONS: (str(ActionKind.REPROBE_IDENTITY), _BACK)}),
    options_variant(ControlLevel.MONITOR, SupportLevel.MONITOR): MappingProxyType({
        _INIT: (_STATUS, PAGE_BATTERY, PAGE_GRID, _ACTIONS, _ADVANCED),
        _ACTIONS: (*map(str, _READ_ACTIONS), _BACK),
        _ADVANCED: (PAGE_POLLING, PAGE_WARNINGS, _NOTIFICATIONS, _BACK)}),
    **{options_variant(level, SupportLevel.FULL): _FULL for level in ControlLevel},
})
