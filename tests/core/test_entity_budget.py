"""The default-enabled entity set of a fresh install (DEVELOPING §5.3): 22 entities, 24 with PV, for a profile that maps
every source of the set (every shipped one); a profile that lacks a source enables the rest."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import entities
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import InstallFacts
from custom_components.hybrid_inverter.core.types import ControlLevel, Platform, SupportLevel
from custom_components.hybrid_inverter.shell import catalogue_files

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
STATUS = {("sensor", "mode"), ("binary_sensor", "grid"), ("binary_sensor", "link"), ("binary_sensor", "fault"),
          ("binary_sensor", "warning"), ("sensor", "battery_soc"), ("sensor", "battery_voltage"),
          ("sensor", "battery_charge_power"),
          ("sensor", "battery_discharge_power"), ("sensor", "output_power"), ("sensor", "grid_power"),
          ("sensor", "grid_since")}
ENERGY = {("sensor", "grid_import_energy"), ("sensor", "output_energy"), ("sensor", "battery_charge_energy"),
          ("sensor", "battery_discharge_energy")}
EVENTS_AND_SUMMARIES = {("event", "grid_event"), ("event", "fault_event"), ("sensor", "faults"), ("sensor", "warnings")}
SETTINGS = {("sensor", "output_source_priority"), ("sensor", "charger_source_priority")}
PV = {("sensor", "pv_power"), ("sensor", "pv_energy")}
FRESH_INSTALL = STATUS | ENERGY | EVENTS_AND_SUMMARIES | SETTINGS


def shipped() -> list[Profile]:
    """Every shipped model and family view."""
    catalogue = catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PROFILES), EXTENSIONS)
    return [*catalogue.families.values(), *catalogue.models.values()]


def support_of(profile: Profile) -> SupportLevel:
    """A model's declared support; a family view's usual resolution (SMG variants 1/11, any CVTE reading)."""
    return profile.support or profile.identity.fallbacks[0].support


def enabled(profile: Profile, level: ControlLevel, has_pv: bool) -> set[tuple[str, str]]:
    """(platform, key) of every entity enabled by default."""
    specs = entities.build_specs(profile, support_of(profile), level, InstallFacts(has_pv=has_pv))
    return {(str(s.platform), s.key) for s in specs if s.enabled_default}


def test_the_sets_are_those_of_developing_5_3() -> None:
    """12 status, 4 energy, 4 events and summaries, 2 settings, 2 PV entities."""
    assert (len(STATUS), len(ENERGY), len(EVENTS_AND_SUMMARIES), len(SETTINGS), len(PV)) == (12, 4, 4, 2, 2)
    assert len(FRESH_INSTALL) == 22 and len(FRESH_INSTALL | PV) == 24


def provided(profile: Profile) -> set[tuple[str, str]]:
    """(platform, key) of every entity the profile has at the monitor level with PV."""
    specs = entities.build_specs(profile, support_of(profile), ControlLevel.MONITOR, InstallFacts(has_pv=True))
    return {(str(s.platform), s.key) for s in specs}


@pytest.mark.parametrize("profile", shipped(), ids=lambda p: p.id)
def test_a_fresh_install_enables_exactly_the_default_set(profile: Profile) -> None:
    """At the monitor level: the set without PV and with it, as far as the profile has those entities; no control
    entity. A shipped profile has them all."""
    has = provided(profile)
    assert enabled(profile, ControlLevel.MONITOR, False) == FRESH_INSTALL & has
    assert enabled(profile, ControlLevel.MONITOR, True) == (FRESH_INSTALL | PV) & has
    specs = entities.build_specs(profile, support_of(profile), ControlLevel.MONITOR, InstallFacts(has_pv=True))
    assert not any(s.write for s in specs)


def test_a_family_without_a_warning_word_enables_the_rest() -> None:
    """The set follows the data: without a warning word, its sensor, summary and binary sensor are absent."""
    profile = next(p for p in shipped() if p.id == "cvte_3ku_v1")
    without = replace(profile, status=tuple(word for word in profile.status if word.key != "warning"),
                      warnings_without_pv=frozenset())
    assert enabled(without, ControlLevel.MONITOR, True) == (FRESH_INSTALL | PV) - {
        ("sensor", "warnings"), ("binary_sensor", "warning")}


@pytest.mark.parametrize("profile", shipped(), ids=lambda p: p.id)
def test_a_level_raise_adds_only_its_enabled_control_entities(profile: Profile) -> None:
    """At owner and expert the default set (as far as the profile has it) grows by the control entities and
    setting_change, enabled once they exist."""
    has = provided(profile)
    for level in (ControlLevel.OWNER, ControlLevel.EXPERT):
        specs = entities.build_specs(profile, support_of(profile), level, InstallFacts(has_pv=True))
        controls = {(str(s.platform), s.key) for s in specs if s.write}
        event = {("event", "setting_change")} if controls else set()
        assert enabled(profile, level, True) == ((FRESH_INSTALL | PV) & has) | controls | event
        assert all(Platform(platform) in (Platform.NUMBER, Platform.SELECT, Platform.SWITCH)
                   for platform, _ in controls)
