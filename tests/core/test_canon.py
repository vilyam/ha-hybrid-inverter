"""The canonical vocabulary: every shipped key is canonical or an extension, and every entry is valid for HA."""
from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.canon import CANON, UNRECORDED, Canon
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.entities import build_specs
from custom_components.hybrid_inverter.core.state import InstallFacts
from custom_components.hybrid_inverter.core.types import Category, ControlLevel, Platform, SupportLevel
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
# Home Assistant's units and state classes for the device classes the vocabulary uses
# (HA:components/sensor/const.py DEVICE_CLASS_UNITS L651-760 and DEVICE_CLASS_STATE_CLASSES L819-900, 2026.11.2)
UNITS = {"voltage": {"V"}, "current": {"A"}, "frequency": {"Hz"}, "power": {"W"}, "apparent_power": {"VA"},
         "battery": {"%"}, "temperature": {"°C"}, "energy": {"kWh"}, "enum": {None}, "timestamp": {None}}
STATE_CLASSES = {"voltage": {"measurement", None}, "current": {"measurement", None}, "frequency": {"measurement", None},
                 "power": {"measurement", None}, "apparent_power": {"measurement", None},
                 "battery": {"measurement", None}, "temperature": {"measurement", None},
                 "energy": {"total_increasing"}, "enum": {None}, "timestamp": {None}}
BINARY_CLASSES = {"connectivity", "power", "problem", None}
DEFAULT_ENABLED = {"mode", "grid", "link", "fault", "warning", "battery_soc", "battery_voltage", "battery_charge_power",
                   "battery_discharge_power", "output_power", "grid_power", "grid_since", "grid_import_energy",
                   "output_energy", "battery_charge_energy", "battery_discharge_energy", "grid_event", "fault_event",
                   "faults", "warnings", "output_source_priority", "charger_source_priority", "pv_power", "pv_energy",
                   "setting_change"}


@pytest.fixture(scope="module")
def catalogue():
    """The shipped catalogue."""
    return build_catalogue(read_profile_documents(PROFILES), EXTENSIONS)


def _profiles(catalogue):
    return [*catalogue.families.values(), *catalogue.models.values()]


def test_every_shipped_key_is_canonical_or_an_extension(catalogue) -> None:
    """Channel, setting, counter and flag keys are canonical; the rest are marked extensions and never canonical."""
    for profile in _profiles(catalogue):
        for spec in (*profile.channels.values(), *profile.settings.values()):
            assert (spec.key in CANON) != spec.extension, (profile.id, spec.key)
        for counter in profile.energy.counters:
            assert {counter.key, counter.daily_key} <= CANON.keys(), (profile.id, counter.key)
        assert {flag.key for flag in profile.flags} - {"fault_mode"} <= CANON.keys()


def test_every_canonical_key_is_used(catalogue) -> None:
    """No canonical entry is unused by the shipped profiles and the fixed entities."""
    used = {key for profile in _profiles(catalogue)
            for key in (*profile.channels, *profile.settings, *(f.key for f in profile.flags),
                        *(k for c in profile.energy.counters for k in (c.key, c.daily_key)))}
    fixed = {"faults", "warnings", "battery_charge_power", "battery_discharge_power", "grid_import_power",
             "grid_export_power", "grid_since", "link", "grid", "fault", "warning", "grid_event", "fault_event",
             "warning_event", "setting_change"}
    assert CANON.keys() - used - fixed == set()


@pytest.mark.parametrize("canon", CANON.values(), ids=list(CANON))
def test_units_and_classes_are_valid_for_home_assistant(canon: Canon) -> None:
    """Each entry pairs unit, device class and state class as HA accepts them; enums have neither unit nor class."""
    assert canon.key and canon.key == canon.key.lower()
    if canon.platform == Platform.SENSOR:
        if canon.device_class is None:
            assert canon.unit in ("%", None) and canon.state_class in ("measurement", None), canon
        else:
            assert canon.unit in UNITS[canon.device_class], canon
            assert canon.state_class in STATE_CLASSES[canon.device_class], canon
        numeric = canon.device_class not in ("enum", "timestamp")
        assert (canon.precision is not None) == numeric, canon
    else:
        assert canon.unit is None and canon.state_class is None and canon.precision is None, canon
    if canon.platform == Platform.BINARY_SENSOR:
        assert canon.device_class in BINARY_CLASSES
    if canon.platform == Platform.EVENT:
        assert canon.device_class is None


def test_energy_is_total_increasing_with_three_decimals() -> None:
    """Every energy key is kWh, total_increasing, precision 3."""
    energy = [c for c in CANON.values() if c.device_class == "energy"]
    assert len(energy) == 14
    assert all((c.unit, c.state_class, c.precision) == ("kWh", "total_increasing", 3) for c in energy)


def test_soc_settings_have_no_device_class() -> None:
    """The soc_* settings are % without a device class: a threshold is not a battery level."""
    socs = [c for key, c in CANON.items() if key.startswith("soc_")]
    assert len(socs) == 3 and all(c.unit == "%" and c.device_class is None for c in socs)
    assert CANON["battery_soc"].device_class == "battery"


def test_pv_power_is_the_total_and_marked_pv() -> None:
    """pv_power is the total PV input power; the PV keys carry the PV marker and nothing else does."""
    assert CANON["pv_power"].pv and CANON["pv_power"].enabled_default and CANON["pv_power"].unit == "W"
    assert {key for key, c in CANON.items() if c.pv} == {
        "pv_power", "pv1_power", "pv_voltage", "pv_current", "pv2_voltage", "pv2_current", "pv2_power",
        "pv_charging_power", "pv_charging_current", "pv_temperature", "pv_energy", "pv_energy_today"}


def test_physical_measurements_carry_a_device_class() -> None:
    """Every canonical measurement in °C, W, A or % has the device class HA converts and groups it by."""
    classes = {"°C": {"temperature"}, "W": {"power"}, "A": {"current"}, "%": {"battery", None}}
    for key, c in CANON.items():
        if c.state_class == "measurement" and c.unit in classes:
            assert c.device_class in classes[c.unit], key
    assert {CANON[key].device_class for key in ("ambient_temperature", "charger_temperature", "pv_temperature")} == {
        "temperature"}
    assert (CANON["pv1_power"].device_class, CANON["battery_average_current"].device_class,
            CANON["bms_soc"].device_class) == ("power", "current", "battery")


def test_the_default_enabled_keys() -> None:
    """The default-enabled keys of DEVELOPING §5.3 (plus setting_change, enabled when control entities appear)."""
    assert {key for key, c in CANON.items() if c.enabled_default} == DEFAULT_ENABLED


def test_categories() -> None:
    """Settings sensors, the summaries, link and the inverter internals are diagnostic; nothing is config."""
    diagnostic = {key for key, c in CANON.items() if c.category == Category.DIAGNOSTIC}
    assert {"faults", "warnings", "link", "bulk_charge_voltage", "output_source_priority",
            "inverter_temperature"} <= diagnostic
    assert not diagnostic & {"battery_soc", "grid", "mode", "output_power"}
    assert all(c.category != Category.CONFIG for c in CANON.values())


def test_unrecorded_is_per_platform() -> None:
    """UNRECORDED names a frozen set for every platform."""
    assert set(UNRECORDED) == set(Platform)
    assert all(isinstance(names, frozenset) for names in UNRECORDED.values())
    assert UNRECORDED[Platform.SENSOR] >= {"active", "count"}


def test_unrecorded_names_only_attributes_some_spec_carries(catalogue) -> None:
    """Each platform's UNRECORDED names attributes that specs of that platform really carry: none is stale."""
    carried: dict[str, set[str]] = {}
    for profile in _profiles(catalogue):
        for support in SupportLevel:
            for level in ControlLevel:
                for facts in (InstallFacts(has_pv=False), InstallFacts(has_pv=True)):
                    for spec in build_specs(profile, support, level, facts):
                        carried.setdefault(spec.platform, set()).update(spec.attributes)
    assert all(names <= carried.get(platform, set()) for platform, names in UNRECORDED.items()), carried
