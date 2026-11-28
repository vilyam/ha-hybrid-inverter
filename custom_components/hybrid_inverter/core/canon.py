"""The canonical vocabulary: what every canonical key is to Home Assistant (DEVELOPING §5.2).

A family maps its registers to these keys; units, classes, display precision, platform and category come from here,
never from a profile. The default-enabled flag comes from here too, for every profile (the conformance kit holds
each profile to it); a PV key stays disabled without panels. A family may add extension keys (marked
`extension: true` in its document, absent here), named in its phrasebook and disabled by default. Setting keys
carry the sensor of the setting: an ENUM or BOOL setting is an enum sensor whatever its numeric unit here, and the
control entity's platform follows the setting's kind. `pv` marks the keys that are PV inputs.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .types import Category, Platform


@dataclass(frozen=True, slots=True)
class Canon:
    """One canonical key: its platform, category, unit, device and state class, display precision and default."""

    key: str
    platform: Platform
    category: Category
    unit: str | None
    device_class: str | None
    state_class: str | None
    precision: int | None
    enabled_default: bool
    pv: bool = False


type _Row = tuple[str, str | None, str | None, int | None, bool]     # key, unit, device class, precision, enabled

_MEASUREMENT = "measurement"
_TOTAL = "total_increasing"
_ENUM = "enum"
_NUMERIC_SETTINGS: tuple[_Row, ...] = (
    ("rated_output_voltage", "V", "voltage", 0, False), ("rated_output_frequency", "Hz", "frequency", 0, False),
    ("bulk_charge_voltage", "V", "voltage", 1, False), ("float_charge_voltage", "V", "voltage", 1, False),
    ("back_to_battery_voltage", "V", "voltage", 1, False), ("back_to_grid_voltage", "V", "voltage", 1, False),
    ("low_dc_cutoff_voltage", "V", "voltage", 1, False), ("max_charge_current", "A", "current", 0, False),
    ("max_ac_charge_current", "A", "current", 0, False), ("max_discharge_current", "A", "current", 0, False),
    ("soc_back_to_grid", "%", None, 0, False), ("soc_back_to_battery", "%", None, 0, False),
    ("soc_cutoff", "%", None, 0, False),
)
_ENUM_SETTINGS = ("ac_input_range", "output_source_priority", "charger_source_priority", "parallel_mode",
                  "battery_type", "buzzer_mode", "lcd_backlight", "lcd_auto_return", "overload_restart",
                  "over_temperature_restart", "turn_on_mode", "remote_switch", "lithium_auto_activation")
_ENUM_SETTINGS_ON = ("output_source_priority", "charger_source_priority")   # they decide what `mode` shows
_COUNTERS = (("grid_import_energy", True), ("grid_export_energy", False), ("output_energy", True),
             ("charger_energy", False), ("pv_energy", True), ("battery_charge_energy", True),
             ("battery_discharge_energy", True))


def _group(platform: Platform, category: Category, state_class: str | None, rows: Iterable[_Row], *,
           pv: bool = False) -> dict[str, Canon]:
    return {key: Canon(key, platform, category, unit, device_class, state_class, precision, enabled, pv)
            for key, unit, device_class, precision, enabled in rows}


def _measurements(category: Category, rows: Iterable[_Row], *, pv: bool = False) -> dict[str, Canon]:
    return _group(Platform.SENSOR, category, _MEASUREMENT, rows, pv=pv)


def daily_key(counter: str) -> str:
    """The key of an energy counter's daily counterpart."""
    return f"{counter}_today"


def _energy() -> dict[str, Canon]:
    totals = _group(Platform.SENSOR, Category.PRIMARY, _TOTAL,
                    ((key, "kWh", "energy", 3, enabled) for key, enabled in _COUNTERS if key != "pv_energy"))
    daily = _group(Platform.SENSOR, Category.PRIMARY, _TOTAL,
                   ((daily_key(key), "kWh", "energy", 3, False) for key, _ in _COUNTERS if key != "pv_energy"))
    pv = _group(Platform.SENSOR, Category.PRIMARY, _TOTAL,
                (("pv_energy", "kWh", "energy", 3, True), (daily_key("pv_energy"), "kWh", "energy", 3, False)), pv=True)
    return {**totals, **daily, **pv}


_VOCABULARY: dict[str, Canon] = {
    **_group(Platform.SENSOR, Category.PRIMARY, None, (("mode", None, _ENUM, None, True),)),
    **_measurements(Category.PRIMARY, (
        ("grid_voltage", "V", "voltage", 1, False), ("grid_current", "A", "current", 1, False),
        ("grid_frequency", "Hz", "frequency", 1, False), ("grid_power", "W", "power", 0, True),
        ("output_voltage", "V", "voltage", 1, False), ("output_current", "A", "current", 1, False),
        ("output_frequency", "Hz", "frequency", 1, False), ("output_power", "W", "power", 0, True),
        ("output_apparent_power", "VA", "apparent_power", 0, False), ("output_load", "%", None, 0, False),
        ("battery_voltage", "V", "voltage", 1, True), ("battery_current", "A", "current", 1, False),
        ("battery_average_current", "A", "current", 1, False), ("battery_power", "W", "power", 0, False),
        ("battery_soc", "%", "battery", 0, True), ("bms_soc", "%", "battery", 0, False),
        ("battery_temperature", "°C", "temperature", 0, False),
        ("charger_current", "A", "current", 1, False), ("charger_power", "W", "power", 0, False),
        ("battery_charge_power", "W", "power", 0, True), ("battery_discharge_power", "W", "power", 0, True),
        ("grid_import_power", "W", "power", 0, False), ("grid_export_power", "W", "power", 0, False))),
    **_measurements(Category.PRIMARY, (
        ("pv_power", "W", "power", 0, True), ("pv1_power", "W", "power", 0, False),
        ("pv_voltage", "V", "voltage", 1, False), ("pv_current", "A", "current", 1, False),
        ("pv2_voltage", "V", "voltage", 1, False),
        ("pv2_current", "A", "current", 1, False), ("pv2_power", "W", "power", 0, False),
        ("pv_charging_power", "W", "power", 0, False), ("pv_charging_current", "A", "current", 1, False)), pv=True),
    **_measurements(Category.DIAGNOSTIC, (
        ("inverter_voltage", "V", "voltage", 1, False), ("inverter_current", "A", "current", 1, False),
        ("inverter_frequency", "Hz", "frequency", 1, False), ("inverter_power", "W", "power", 0, False),
        ("inverter_temperature", "°C", "temperature", 0, False),
        ("dcdc_temperature", "°C", "temperature", 0, False), ("charger_temperature", "°C", "temperature", 0, False),
        ("ambient_temperature", "°C", "temperature", 0, False))),
    **_measurements(Category.DIAGNOSTIC, (("pv_temperature", "°C", "temperature", 0, False),), pv=True),
    **_group(Platform.SENSOR, Category.PRIMARY, None, (("charge_stage", None, _ENUM, None, False),
                                                       ("grid_since", None, "timestamp", None, True))),
    **_group(Platform.SENSOR, Category.DIAGNOSTIC, None, _NUMERIC_SETTINGS),
    **_group(Platform.SENSOR, Category.DIAGNOSTIC, None, ((key, None, _ENUM, None, key in _ENUM_SETTINGS_ON)
                                                           for key in _ENUM_SETTINGS)),
    **_group(Platform.SENSOR, Category.DIAGNOSTIC, None, (("faults", None, _ENUM, None, True),
                                                          ("warnings", None, _ENUM, None, True))),
    **_energy(),
    **_group(Platform.BINARY_SENSOR, Category.DIAGNOSTIC, None, (("link", None, "connectivity", None, True),)),
    **_group(Platform.BINARY_SENSOR, Category.PRIMARY, None, (
        ("grid", None, "power", None, True), ("fault", None, "problem", None, True),
        ("warning", None, "problem", None, True), ("on_battery", None, None, None, False))),
    **_group(Platform.EVENT, Category.PRIMARY, None, (
        ("grid_event", None, None, None, True), ("fault_event", None, None, None, True),
        ("warning_event", None, None, None, False), ("setting_change", None, None, None, True))),
}

CANON: Mapping[str, Canon] = MappingProxyType(_VOCABULARY)

# the identity vocabulary: the only field names an identity plan uses. The serial is the entry's unique id; the
# model code and the register-map variant identify the map; the rated power sizes the spike guard (§9.4). The
# confirm step shows each one (or «—» when a family has none), so a family maps what it reads to these names.
SERIAL, MODEL_CODE, VARIANT, RATED_POWER = "serial", "model_code", "variant", "rated_power_w"
IDENTITY_FIELDS: tuple[str, ...] = (SERIAL, MODEL_CODE, VARIANT, RATED_POWER)

# the attributes no platform records in history: the summaries' lists (their state already records the first
# active bit) and the control entities' static metadata; every other attribute is recorded
_CONTROL_STATIC = frozenset({"verified", "lcd_program"})
UNRECORDED: Mapping[Platform, frozenset[str]] = MappingProxyType({
    Platform.SENSOR: frozenset({"active", "count", "muted"}),
    Platform.BINARY_SENSOR: frozenset(),
    Platform.NUMBER: _CONTROL_STATIC,
    Platform.SELECT: _CONTROL_STATIC,
    Platform.SWITCH: _CONTROL_STATIC,
    Platform.EVENT: frozenset(),
})
