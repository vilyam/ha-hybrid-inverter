"""Entity specs and views (DEVELOPING §5): the spec list, availability, values, attributes, bounds and the registry."""
from __future__ import annotations

import json
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import entities, guard
from custom_components.hybrid_inverter.core.canon import CANON
from custom_components.hybrid_inverter.core.i18n import NO_VALUE
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.specs import (Availability, FromBuiltin, FromChannel, FromEnergy,
                                                          FromFlag, FromSetting, FromStatus)
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, CounterKind, CounterState,
                                                          Ctx, GridPhase, GridState, IdentityKind, InstallFacts,
                                                          LinkKind, LinkState, LockKind, LockState, Snapshot, WriteCtx)
from custom_components.hybrid_inverter.core.types import (Category, ControlLevel, Instant, Kind, LinkError,
                                                          LocalDay, LockReason, Platform, SupportLevel)
from custom_components.hybrid_inverter.shell import catalogue_files
from tests.support.builders import START, fixture_regs, make_ctx, make_snapshot, make_state
from tests.support.fixtures import shipped_ids
from tests.support.mini_profile import MINI_PROFILE, MINI_REGISTERS
from custom_components.hybrid_inverter.core.blocks import decode

PACKAGE = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter"
SHIPPED = shipped_ids()
FACTS = (InstallFacts(has_pv=False), InstallFacts(has_pv=True))
CONTROL_PLATFORMS = {Kind.ENUM: Platform.SELECT, Kind.BOOL: Platform.SWITCH, Kind.NUMBER: Platform.NUMBER}


@pytest.fixture(scope="module")
def shipped() -> dict[str, Profile]:
    """Every shipped model and family view, by id."""
    catalogue = catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PACKAGE / "profiles"), EXTENSIONS)
    return {**catalogue.families, **catalogue.models}


@pytest.fixture(scope="module")
def profiles(shipped: dict[str, Profile]) -> list[Profile]:
    """The shipped profiles and the synthetic one."""
    return [*shipped.values(), MINI_PROFILE]


def every_combination(profiles: list[Profile]):
    """(profile, support, level, facts) for every combination."""
    return product(profiles, SupportLevel, ControlLevel, FACTS)


def natural_support(profile: Profile) -> SupportLevel:
    """A model's declared support; a family view's usual resolution (its first fallback)."""
    return profile.support or profile.identity.fallbacks[0].support


def snapshot_of(profile: Profile, regs: dict[int, int], ctx: Ctx, at: Instant = START, **over: Any) -> Snapshot:
    """A healthy snapshot of a register image: LINK up, identity confirmed, every block read at `at`."""
    blocks = (*profile.identity.blocks, *profile.blocks)
    responses = {b.key: tuple(regs.get(a, 0) for a in range(b.start, b.start + b.count)) for b in blocks}
    decoded = decode(profile, responses)
    base = make_state(profile)
    state = make_state(profile, link=LinkState(LinkKind.UP), identity=replace(base.identity, kind=IdentityKind.CONFIRMED),
                       blocks={b.key: BlockState(BlockKind.WAITING, ok_mono=at.mono) for b in profile.blocks},
                       values=decoded.values, settings=decoded.settings, status=decoded.status, status_baseline=True)
    return make_snapshot(replace(state, **over) if over else state, at)


def spec_of(specs, platform: Platform, key: str):
    """The spec of (platform, key)."""
    return next(s for s in specs if s.platform == platform and s.key == key)


# ---------------------------------------------------------------- the spec list (DEVELOPING §5.1)

def test_build_specs_is_deterministic_with_unique_keys(profiles: list[Profile]) -> None:
    """The same inputs give the same tuple; a key is unique on its platform (a control shares its sensor's key)."""
    for profile, support, level, facts in every_combination(profiles):
        specs = entities.build_specs(profile, support, level, facts)
        assert specs == entities.build_specs(profile, support, level, facts)
        assert len({(s.platform, s.key) for s in specs}) == len(specs), profile.id


def _group(spec) -> int:
    """The step of DEVELOPING §5.1 a spec belongs to."""
    ref = spec.value
    if isinstance(ref, FromChannel):
        return 1
    if isinstance(ref, FromStatus) and ref.summary:
        return 2
    if isinstance(ref, FromSetting):
        return 3 if spec.write is None else 4
    if isinstance(ref, FromEnergy):
        return 5
    if spec.platform == Platform.BINARY_SENSOR:
        return 7
    if isinstance(ref, FromBuiltin):
        return 8 if ref.name == "grid_since" else 6
    return 9


def test_the_order_of_developing_5_1(profiles: list[Profile]) -> None:
    """Channels, summaries, setting sensors, controls, energy, directional powers, binaries, grid_since, events."""
    for profile in profiles:
        specs = entities.build_specs(profile, natural_support(profile), ControlLevel.EXPERT, FACTS[1])
        groups = [_group(s) for s in specs]
        assert groups == sorted(groups), profile.id
        assert [s.key for s in specs if _group(s) == 1] == list(profile.channels)
        assert [s.key for s in specs if _group(s) == 3] == list(profile.settings)
        assert [s.key for s in specs if s.platform == Platform.EVENT][0] == "grid_event"


def test_a_setting_sensor_for_every_setting_at_every_level(profiles: list[Profile]) -> None:
    """Every readable setting has its diagnostic sensor, whatever the support and level (DEVELOPING §5.1)."""
    for profile, support, level, facts in every_combination(profiles):
        if support == SupportLevel.UNSUPPORTED:
            continue
        sensors = [s for s in entities.build_specs(profile, support, level, facts)
                   if s.platform == Platform.SENSOR and isinstance(s.value, FromSetting)]
        assert [s.key for s in sensors] == list(profile.settings)
        assert all(s.category == Category.DIAGNOSTIC and s.write is None for s in sensors)


def test_control_entities_exactly_for_the_writable_keys(profiles: list[Profile]) -> None:
    """Control entities are the writable keys of §8.5, on the platform of their kind, config and enabled."""
    for profile, support, level, facts in every_combination(profiles):
        controls = [s for s in entities.build_specs(profile, support, level, facts) if s.write is not None]
        assert {s.write for s in controls} == guard.writable_keys(profile, support, level), (profile.id, level)
        for s in controls:
            assert s.key == s.write and s.platform == CONTROL_PLATFORMS[profile.settings[s.key].kind]
            assert s.category == Category.CONFIG and s.enabled_default and s.availability == Availability.FRESH


def test_the_level_matrix_on_the_models(shipped: dict[str, Profile]) -> None:
    """Model 1: none at owner, 18 at expert; Model 2: the four verified control settings at owner, 20 at expert."""
    def controls(profile_id: str, level: ControlLevel) -> set[str]:
        specs = entities.build_specs(shipped[profile_id], SupportLevel.FULL, level, FACTS[0])
        return {s.key for s in specs if s.write}

    assert controls("anl_4200t_24l_w", ControlLevel.OWNER) == set()
    assert len(controls("anl_4200t_24l_w", ControlLevel.EXPERT)) == 18
    assert controls("anj_4000w_24v_p1", ControlLevel.OWNER) == {
        "output_source_priority", "charger_source_priority", "soc_back_to_grid", "soc_back_to_battery"}
    assert len(controls("anj_4000w_24v_p1", ControlLevel.EXPERT)) == 20
    assert all(not controls(p, ControlLevel.MONITOR) for p in ("anl_4200t_24l_w", "anj_4000w_24v_p1"))


def test_setting_change_only_with_control_entities(profiles: list[Profile]) -> None:
    """The setting_change event exists exactly when step 4 produced a control entity."""
    for profile, support, level, facts in every_combination(profiles):
        specs = entities.build_specs(profile, support, level, facts)
        has_event = any(s.key == "setting_change" for s in specs)
        assert has_event == any(s.write for s in specs), (profile.id, support, level)


def test_install_facts_change_only_enabled_default(profiles: list[Profile]) -> None:
    """has_pv changes nothing but the default of the PV keys."""
    for profile, support, level, _ in every_combination(profiles):
        without, with_pv = (entities.build_specs(profile, support, level, f) for f in FACTS)
        assert [replace(s, enabled_default=False) for s in without] == [replace(s, enabled_default=False)
                                                                        for s in with_pv]
        changed = {s.key for s, t in zip(without, with_pv, strict=True) if s.enabled_default != t.enabled_default}
        assert changed <= {key for key, canon in CANON.items() if canon.pv}


def test_unsupported_gives_link_only(profiles: list[Profile]) -> None:
    """An entry added for diagnostics has the link entity and nothing else (DEVELOPING §4.6)."""
    for profile, level, facts in product(profiles, ControlLevel, FACTS):
        specs = entities.build_specs(profile, SupportLevel.UNSUPPORTED, level, facts)
        assert [(s.platform, s.key, s.availability) for s in specs] == [
            (Platform.BINARY_SENSOR, "link", Availability.ALWAYS)]


def test_read_only_profiles_never_get_control_entities(shipped: dict[str, Profile]) -> None:
    """A CVTE profile, or any support but FULL, yields no control entity at any level."""
    for profile_id in ("cvte_3ku_v1", "cvte_3ku_6k5"):
        for support, level, facts in product(SupportLevel, ControlLevel, FACTS):
            assert not any(s.write for s in entities.build_specs(shipped[profile_id], support, level, facts))
    for support in (SupportLevel.MONITOR, SupportLevel.EXPERIMENTAL):
        specs = entities.build_specs(shipped["anj_4000w_24v_p1"], support, ControlLevel.EXPERT, FACTS[1])
        assert not any(s.write for s in specs)


def test_extension_keys_have_no_unit_or_class_and_are_disabled(shipped: dict[str, Profile]) -> None:
    """An extension's unit is a translated one (its phrasebook gives it), so its spec carries none; it starts off."""
    for profile in shipped.values():
        extensions = {k for k, c in (*profile.channels.items(), *profile.settings.items()) if c.extension}
        for s in entities.build_specs(profile, natural_support(profile), ControlLevel.MONITOR, FACTS[1]):
            if s.key in extensions and s.options is None:
                assert (s.unit, s.device_class, s.precision, s.enabled_default) == (None, None, None, False), s.key


def test_canonical_shape_and_the_unrecorded_attributes(profiles: list[Profile]) -> None:
    """A numeric canonical key takes canon's unit and classes; an enum sensor has options and no unit."""
    for profile in profiles:
        for s in entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1]):
            if s.platform != Platform.SENSOR:
                continue
            if s.options is not None:
                assert (s.device_class, s.unit, s.state_class) == ("enum", None, None), s.key
            elif s.key in CANON:
                canon = CANON[s.key]
                assert (s.unit, s.device_class, s.state_class, s.precision) == (
                    canon.unit, canon.device_class, canon.state_class, canon.precision), s.key


# ---------------------------------------------------------------- the views

M1_SENSORS = {
    "mode": "mains", "grid_voltage": 221.5, "grid_frequency": 49.97, "grid_power": 279, "output_power": 258,
    "battery_voltage": 27.2, "battery_current": -1.4, "battery_soc": 97, "inverter_temperature": 19,
    "faults": "ok", "warnings": "pv_low_voltage", "output_source_priority": "uti", "ac_input_range": "ups",
    "bulk_charge_voltage": 27.2, "max_ac_charge_current": 55.0, "rated_output_frequency": 50.0, "soc_cutoff": 15,
    "back_to_battery_voltage": None, "max_discharge_current": None, "overload_restart": "on",
    "battery_charge_power": 0.0, "battery_discharge_power": 0.0, "grid_import_power": 279.0, "grid_export_power": 0.0,
    "grid_import_energy": 0.0, "grid_import_energy_today": 0.0, "grid_since": None}
M1_BINARIES = {"link": True, "grid": None, "fault": False, "warning": True, "on_battery": False}
M1_ATTRIBUTES = {
    (Platform.SENSOR, "warnings"): {"active": ("pv_low_voltage",), "count": 1, "muted": ()},
    (Platform.SENSOR, "faults"): {"active": (), "count": 0},
    (Platform.SENSOR, "back_to_battery_voltage"): {"special": "full"},
    (Platform.SENSOR, "max_discharge_current"): {"special": "off"},
    (Platform.SENSOR, "mode"): None, (Platform.SENSOR, "grid_voltage"): None,
    (Platform.BINARY_SENSOR, "link"): {"last_error": None},
    (Platform.SWITCH, "overload_restart"): {"locked": False, "lock_reason": "none", "verified": False,
                                            "lcd_program": "06"},
    (Platform.NUMBER, "back_to_battery_voltage"): {"special": "full", "locked": False, "lock_reason": "none",
                                                   "verified": False, "lcd_program": NO_VALUE},
}


def test_values_of_an_smg_m1_snapshot(shipped: dict[str, Profile]) -> None:
    """Model 1 on the smg_m1 fixture shows the expected states and attributes (frozen from the fixture)."""
    profile = shipped["anl_4200t_24l_w"]
    ctx = make_ctx(profile)
    snap = snapshot_of(profile, fixture_regs("smg_m1"), ctx)
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1])
    sensors = {s.key: s for s in specs if s.platform == Platform.SENSOR}
    assert {key: entities.value(sensors[key], snap, ctx) for key in M1_SENSORS} == M1_SENSORS
    assert {key: entities.value(spec_of(specs, Platform.BINARY_SENSOR, key), snap, ctx)
            for key in M1_BINARIES} == M1_BINARIES
    for (platform, key), expected in M1_ATTRIBUTES.items():
        found = entities.attributes(spec_of(specs, platform, key), snap, ctx)
        assert (None if found is None else dict(found)) == expected, key
    assert entities.value(spec_of(specs, Platform.SWITCH, "overload_restart"), snap, ctx) is True
    assert entities.value(spec_of(specs, Platform.SELECT, "output_source_priority"), snap, ctx) == "uti"


def test_availability_goes_through_block_fresh_only(profiles: list[Profile], monkeypatch: pytest.MonkeyPatch) -> None:
    """FRESH specs follow specs.block_fresh on their block (and a known value); nothing else measures freshness."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    snap = snapshot_of(profile, dict(MINI_REGISTERS), ctx)
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1])
    asked: list[str] = []
    for fresh in (False, True):
        def fake(state, block, at, c, fresh=fresh):
            asked.append(block)
            return fresh
        monkeypatch.setattr(entities, "block_fresh", fake)
        for s in specs:
            if s.availability == Availability.FRESH:
                known = s.write is not None or isinstance(s.value, FromSetting) or entities.value(s, snap, ctx) is not None
                assert entities.is_available(s, snap, ctx) is (fresh and known), s.key
            else:
                assert entities.is_available(s, snap, ctx) is (s.availability != Availability.GRID), s.key
    assert set(asked) == {s.block for s in specs if s.availability == Availability.FRESH}


def test_fresh_needs_identity_link_and_a_recent_read() -> None:
    """Through block_fresh: stale, unverified or link down makes live data unavailable; link and energy stay."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    snap = snapshot_of(profile, dict(MINI_REGISTERS), ctx)
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1])
    voltage, link, energy = (spec_of(specs, Platform.SENSOR, "grid_voltage"),
                             spec_of(specs, Platform.BINARY_SENSOR, "link"),
                             spec_of(specs, Platform.SENSOR, "grid_import_energy"))
    later = Instant(START.mono + ctx.max_gap_s + 1, START.wall + ctx.max_gap_s + 1)
    cases = {"fresh": snap, "stale": Snapshot(snap.state, (), later, snap.day),
             "unverified": make_snapshot(replace(snap.state, identity=replace(snap.state.identity,
                                                                              kind=IdentityKind.UNVERIFIED))),
             "down": make_snapshot(replace(snap.state, link=LinkState(LinkKind.DOWN)))}
    assert {name: entities.is_available(voltage, s, ctx) for name, s in cases.items()} == {
        "fresh": True, "stale": False, "unverified": False, "down": False}
    assert all(entities.is_available(link, s, ctx) and entities.is_available(energy, s, ctx) for s in cases.values())
    assert entities.value(link, cases["down"], ctx) is False


def test_a_control_entity_is_available_iff_its_sensor_is() -> None:
    """A control entity never goes unavailable for a reason of its own (DEVELOPING §5.4)."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    healthy = snapshot_of(profile, dict(MINI_REGISTERS), ctx)
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1])
    stale = Instant(START.mono + 10_000, START.wall + 10_000)
    snaps = [healthy, Snapshot(healthy.state, (), stale, healthy.day),
             make_snapshot(replace(healthy.state, settings=MappingProxyType({}))),
             make_snapshot(replace(healthy.state, link=LinkState(LinkKind.DOWN))),
             make_snapshot(replace(healthy.state, locks=MappingProxyType({
                 key: LockState(LockKind.LOCKED, LockReason.MISMATCH, START.wall, 1, 2) for key in healthy.state.locks})))]
    for control in (s for s in specs if s.write):
        sensor = spec_of(specs, Platform.SENSOR, control.key)
        for snap in snaps:
            assert entities.is_available(control, snap, ctx) == entities.is_available(sensor, snap, ctx), control.key


def test_control_attributes_follow_the_lock_and_the_profile() -> None:
    """locked, lock_reason, verified and lcd_program; a special raw shows `special` with an unknown value."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    locks = {"max_ac_charge_current": LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, START.wall, 300, None)}
    snap = snapshot_of(profile, {**MINI_REGISTERS, 203: 0}, ctx, locks=MappingProxyType(
        {**make_state(profile).locks, **locks}))
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1])
    number = spec_of(specs, Platform.NUMBER, "max_ac_charge_current")
    select = spec_of(specs, Platform.SELECT, "output_source_priority")
    assert dict(entities.attributes(number, snap, ctx)) == {
        "special": "off", "locked": True, "lock_reason": "unconfirmed", "verified": False, "lcd_program": "11"}
    assert entities.value(number, snap, ctx) is None and entities.is_available(number, snap, ctx)
    assert dict(entities.attributes(select, snap, ctx)) == {
        "locked": False, "lock_reason": "none", "verified": True, "lcd_program": "01"}
    bulk = spec_of(specs, Platform.NUMBER, "bulk_charge_voltage")
    assert entities.attributes(bulk, snap, ctx)["lcd_program"] == NO_VALUE          # no program: «—»


def test_control_names_differ_from_sensor_names(profiles: list[Profile]) -> None:
    """A control entity's translated name is not its sensor's, in both languages (the «(задати)» suffix)."""
    for lang in ("en", "uk"):
        tree = json.loads((PACKAGE / "translations" / f"{lang}.json").read_text(encoding="utf-8"))["entity"]
        for profile in profiles[:-1]:
            for s in entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1]):
                if s.write:
                    control, sensor = tree[str(s.platform)][s.key]["name"], tree["sensor"][s.key]["name"]
                    assert control != sensor and control.startswith(sensor), (lang, s.key)


def test_number_bounds_equal_guard_bounds(shipped: dict[str, Profile]) -> None:
    """The number entity shows guard.bounds in engineering units: range ∩ cap ∩ the rules' derived bounds."""
    for profile in (shipped["anl_4200t_24l_w"], shipped["anj_4000w_24v_p1"], MINI_PROFILE):
        regs = dict(MINI_REGISTERS) if profile is MINI_PROFILE else fixture_regs(
            "smg_m1" if profile.id == "anl_4200t_24l_w" else "smg_m2")
        for options in ({}, {"charge_current_max_a": 30.0, "charge_voltage_max_v": 28.0}):
            ctx = make_ctx(profile, **options)
            snap = snapshot_of(profile, regs, ctx)
            for s in entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1]):
                if s.platform != Platform.NUMBER:
                    continue
                low, high, step = guard.bounds(s.key, WriteCtx(snap.state, ctx, snap.at, False, 0), {})
                scale = profile.settings[s.key].scale
                assert entities.number_bounds(s, snap, ctx) == pytest.approx((low * scale, high * scale,
                                                                              step * scale)), s.key


def test_number_bounds_follow_the_cap_and_the_rules() -> None:
    """MINI: the current cap lowers the top; the rule ac_charge_le_total bounds by the total charge current."""
    profile = MINI_PROFILE
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1])
    number = spec_of(specs, Platform.NUMBER, "max_ac_charge_current")
    ctx = make_ctx(profile)
    assert entities.number_bounds(number, snapshot_of(profile, dict(MINI_REGISTERS), ctx), ctx) == (2.0, 40.0, 1.0)
    capped = make_ctx(profile, charge_current_max_a=25.0)
    assert entities.number_bounds(number, snapshot_of(profile, dict(MINI_REGISTERS), capped), capped) == (
        2.0, 25.0, 1.0)
    with pytest.raises(ValueError):
        entities.number_bounds(spec_of(specs, Platform.SELECT, "output_source_priority"),
                               snapshot_of(profile, dict(MINI_REGISTERS), ctx), ctx)


def test_select_options_are_the_full_enum(profiles: list[Profile]) -> None:
    """A select offers the whole enum, the slugs outside the writable subset included (DEVELOPING §5.4)."""
    for profile in profiles:
        for s in entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1]):
            if s.platform == Platform.SELECT:
                table = profile.enums[profile.settings[s.key].enum]
                assert entities.select_options(s, profile) == s.options == tuple(slug for _, slug in table.values)


def test_wanted_registry_covers_every_spec_on_its_platform(profiles: list[Profile]) -> None:
    """Every spec is wanted as (its platform, serial_key); nothing else is."""
    for profile, support, level, facts in every_combination(profiles):
        specs = entities.build_specs(profile, support, level, facts)
        assert entities.wanted_registry(specs, "SN1") == {(str(s.platform), f"SN1_{s.key}") for s in specs}


def test_the_fault_binary_is_on_for_fault_mode_without_a_fault_bit(shipped: dict[str, Profile]) -> None:
    """`fault` is on for mode = fault with no bit set, and for a bit set in any mode."""
    profile = shipped["anl_4200t_24l_w"]
    ctx = make_ctx(profile)
    snap = snapshot_of(profile, fixture_regs("smg_m1"), ctx)
    fault = spec_of(entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1]),
                    Platform.BINARY_SENSOR, "fault")
    in_fault = make_snapshot(replace(snap.state, values=MappingProxyType({**snap.state.values, "mode": "fault"})))
    a_bit = make_snapshot(replace(snap.state, status=MappingProxyType({**snap.state.status, "fault": 1 << 3})))
    assert snap.state.status["fault"] == 0
    assert (entities.value(fault, snap, ctx), entities.value(fault, in_fault, ctx),
            entities.value(fault, a_bit, ctx)) == (False, True, True)


def test_summaries_show_the_first_loud_bit_in_importance_order() -> None:
    """The first active bit in importance order; a muted warning is listed but quiet; an unnamed bit is `other`."""
    profile = MINI_PROFILE                                  # warning bits in order: overload 4, battery_low 9, pv 17
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1])
    summary, binary = spec_of(specs, Platform.SENSOR, "warnings"), spec_of(specs, Platform.BINARY_SENSOR, "warning")

    def show(raw: int, ignored: frozenset[str] = frozenset()):
        ctx = make_ctx(profile, ignored_warnings=ignored)
        snap = snapshot_of(profile, dict(MINI_REGISTERS), ctx, status=MappingProxyType({"warning": raw}))
        return entities.value(summary, snap, ctx), dict(entities.attributes(summary, snap, ctx)), \
            entities.value(binary, snap, ctx)

    assert show(0) == ("ok", {"active": (), "count": 0, "muted": ()}, False)
    assert show(1 << 9 | 1 << 4) == ("overload", {"active": ("overload", "battery_low_voltage"), "count": 2,
                                                  "muted": ()}, True)
    assert show(1 << 17, frozenset({"pv_low_voltage"})) == (
        "ok", {"active": ("pv_low_voltage",), "count": 1, "muted": ("pv_low_voltage",)}, False)
    assert show(1 << 3 | 1 << 17, frozenset({"pv_low_voltage"})) == (
        "other", {"active": ("pv_low_voltage", "bit_3"), "count": 2, "muted": ("pv_low_voltage",)}, True)


def test_one_based_words_name_bits_from_one(shipped: dict[str, Profile]) -> None:
    """A one-based word's bit n is position n - 1; an unnamed bit is listed as bit_<n> in that numbering."""
    profile = shipped["anl_4200t_24l_w"]
    word = next(w for w in profile.status if w.key == "fault")
    first, key = word.bits[0]
    ctx = make_ctx(profile)
    summary = spec_of(entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1]),
                      Platform.SENSOR, "faults")
    named = snapshot_of(profile, fixture_regs("smg_m1"), ctx, status=MappingProxyType({"fault": 1 << (first - 1)}))
    unnamed_bit = next(n for n in range(1, 33) if n not in dict(word.bits))
    unnamed = snapshot_of(profile, fixture_regs("smg_m1"), ctx,
                          status=MappingProxyType({"fault": 1 << (unnamed_bit - 1)}))
    assert entities.value(summary, named, ctx) == key
    assert (entities.value(summary, unnamed, ctx), entities.attributes(summary, unnamed, ctx)["active"]) == (
        "other", (f"bit_{unnamed_bit}",))


def test_energy_is_the_store_total_and_the_day_drops_at_midnight() -> None:
    """Totals come from the state; `_today` is 0 on a later day before any sample, and kept on an earlier one."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    counter = CounterState(CounterKind.PRIMED, total_kwh=12.5, today_kwh=1.25, day_key="2026-11-27")
    state = make_state(profile, energy={**make_state(profile).energy, "grid_import_energy": counter})
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1])
    total, today = spec_of(specs, Platform.SENSOR, "grid_import_energy"), spec_of(
        specs, Platform.SENSOR, "grid_import_energy_today")
    days = {key: Snapshot(state, (), START, LocalDay(key)) for key in ("2026-11-26", "2026-11-27", "2026-11-28")}
    assert {key: entities.value(today, snap, ctx) for key, snap in days.items()} == {
        "2026-11-26": 1.25, "2026-11-27": 1.25, "2026-11-28": 0.0}
    assert all(entities.value(total, snap, ctx) == 12.5 and entities.is_available(total, snap, ctx)
               for snap in days.values())


def test_grid_entities_show_the_phase_and_since() -> None:
    """grid: on while present or losing, off while absent or returning, unavailable while unknown or link down."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    base = snapshot_of(profile, dict(MINI_REGISTERS), ctx)
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1])
    grid, since = spec_of(specs, Platform.BINARY_SENSOR, "grid"), spec_of(specs, Platform.SENSOR, "grid_since")
    for phase, on in ((GridPhase.PRESENT, True), (GridPhase.LOSING, True), (GridPhase.ABSENT, False),
                      (GridPhase.RETURNING, False)):
        snap = make_snapshot(replace(base.state, grid=GridState(phase, since_wall=START.wall - 60)))
        assert (entities.value(grid, snap, ctx), entities.is_available(grid, snap, ctx)) == (on, True)
        assert entities.value(since, snap, ctx) == START.wall - 60
    unknown = make_snapshot(replace(base.state, grid=GridState(GridPhase.UNKNOWN)))
    down = make_snapshot(replace(base.state, grid=GridState(GridPhase.PRESENT), link=LinkState(LinkKind.DOWN)))
    assert not any(entities.is_available(spec, snap, ctx) for spec in (grid, since) for snap in (unknown, down))


def test_link_shows_its_last_error() -> None:
    """link is on while up or degraded and carries the last error's slug."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile)
    link = spec_of(entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1]),
                   Platform.BINARY_SENSOR, "link")
    for kind, on in ((LinkKind.IDLE, False), (LinkKind.UP, True), (LinkKind.DEGRADED, True), (LinkKind.DOWN, False)):
        snap = make_snapshot(make_state(profile, link=LinkState(kind, last_error=LinkError.TIMEOUT)))
        assert entities.value(link, snap, ctx) is on
        assert dict(entities.attributes(link, snap, ctx)) == {"last_error": "timeout"}


def test_directional_powers_and_flags(shipped: dict[str, Profile]) -> None:
    """Charge and discharge from the battery source (sign option and deadband), import and export from grid_power."""
    profile = MINI_PROFILE
    specs = entities.build_specs(profile, SupportLevel.FULL, ControlLevel.MONITOR, FACTS[1])
    names = ("battery_charge_power", "battery_discharge_power", "grid_import_power", "grid_export_power")

    def powers(battery_power: int, grid_power: int, **options: Any) -> tuple[Any, ...]:
        ctx = make_ctx(profile, **options)
        snap = snapshot_of(profile, {**MINI_REGISTERS, 108: battery_power & 0xFFFF, 103: grid_power & 0xFFFF}, ctx)
        return tuple(entities.value(spec_of(specs, Platform.SENSOR, name), snap, ctx) for name in names)

    assert powers(100, 42) == (100.0, 0.0, 42.0, 0.0)
    assert powers(-300, -50) == (0.0, 300.0, 0.0, 50.0)
    assert powers(-300, 0, battery_inverted=True) == (300.0, 0.0, 0.0, 0.0)
    assert powers(15, 0) == (0.0, 0.0, 0.0, 0.0)                 # inside the 20 W deadband
    ctx = make_ctx(profile)
    on_battery = spec_of(specs, Platform.BINARY_SENSOR, "on_battery")
    assert entities.value(on_battery, snapshot_of(profile, {**MINI_REGISTERS, 100: 2}, ctx), ctx) is True
    assert entities.value(on_battery, snapshot_of(profile, dict(MINI_REGISTERS), ctx), ctx) is False
    assert isinstance(spec_of(specs, Platform.BINARY_SENSOR, "on_battery").value, FromFlag)
