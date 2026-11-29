"""The entry options (DEVELOPING §10.3, §10.4): defaults, clamping, pages, consent, the summary and the hub menus."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import keys, options
from custom_components.hybrid_inverter.core.i18n import options_variant
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, Budget, EffectiveOptions, InstallFacts,
                                                          LockKind, LockState)
from custom_components.hybrid_inverter.core.types import (ActionKind, BatterySource, ControlLevel,
                                                          Instant, LockReason, SupportLevel)
from custom_components.hybrid_inverter.shell import catalogue_files
from tests.support.builders import START, make_ctx, make_snapshot, make_state
from tests.support.mini_profile import MINI_PROFILE

PACKAGE = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter"
EVERY_OPTION = {key for page in keys.PAGES for key in keys.PAGE_KEYS[page]}


@pytest.fixture(scope="module")
def shipped() -> dict[str, Profile]:
    """Every shipped model and family view, by id."""
    catalogue = catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PACKAGE / "profiles"), EXTENSIONS)
    return {**catalogue.families, **catalogue.models}


def stored(profile: Profile = MINI_PROFILE, **over: Any) -> dict[str, Any]:
    """The options of a new entry with PV, with some replaced."""
    return {**options.defaults(profile, InstallFacts(has_pv=True)), **over}


# ---------------------------------------------------------------- defaults (INV21)

def test_defaults_store_every_option_explicitly(shipped: dict[str, Profile]) -> None:
    """Every option of DEVELOPING §10.4 is stored at creation, the empty caps and bounds included, as JSON values."""
    for profile in (*shipped.values(), MINI_PROFILE):
        for facts in (InstallFacts(has_pv=False), InstallFacts(has_pv=True)):
            found = options.defaults(profile, facts)
            assert set(found) == EVERY_OPTION
            assert json.loads(json.dumps(found)) == found
            assert found[keys.OPT_CHARGE_CURRENT_MAX_A] is None
            assert found[keys.OPT_GRID_WINDOW_MIN_V] is None and found[keys.OPT_GRID_WINDOW_MAX_V] is None


def test_the_default_values(shipped: dict[str, Profile]) -> None:
    """Monitor only, automations off, the family's battery source and grid policy, 5/60 s, 60 s and 20 writes."""
    model, cvte = shipped["anj_4000w_24v_p1"], shipped["cvte_3ku_6k5"]
    found = options.defaults(model, InstallFacts(has_pv=True))
    assert found == {
        "control_level": "monitor", "allow_automations": False, "battery_power_source": "battery_power",
        "battery_power_inverted": False, "battery_deadband_w": 20.0, "charge_voltage_max_v": 28.8,
        "charge_current_max_a": None, "grid_window": "auto", "grid_window_min_v": None, "grid_window_max_v": None,
        "grid_loss_samples": 2, "grid_restore_after_s": 30.0, "live_interval_s": 5, "settings_interval_s": 60,
        "write_min_interval_s": 60, "write_daily_limit": 20, "ignored_warnings": []}
    assert repr(found["charge_voltage_max_v"]) == "28.8"                     # not 28.799999999999997
    cvte_defaults = options.defaults(cvte, InstallFacts(has_pv=True))
    assert (cvte_defaults["battery_power_source"], cvte_defaults["battery_deadband_w"],
            cvte_defaults["charge_voltage_max_v"]) == ("voltage_x_current", 0.0, 57.6)
    assert options.defaults(shipped["cvte_3ku_v1"], InstallFacts(has_pv=True))["charge_voltage_max_v"] is None
    grid = replace(MINI_PROFILE.grid, loss_samples=4, restore_after_s=90.0)
    other = options.defaults(replace(MINI_PROFILE, grid=grid), InstallFacts(has_pv=True))
    assert (other["grid_loss_samples"], other["grid_restore_after_s"]) == (4, 90.0)


def test_ignored_warnings_follow_the_pv_fact(shipped: dict[str, Profile]) -> None:
    """Without PV the warnings a missing array always raises are muted from the start; with PV none are."""
    for profile in shipped.values():
        assert options.defaults(profile, InstallFacts(has_pv=False))[keys.OPT_IGNORED_WARNINGS] == sorted(
            profile.warnings_without_pv)
        assert options.defaults(profile, InstallFacts(has_pv=True))[keys.OPT_IGNORED_WARNINGS] == []


# ---------------------------------------------------------------- effective (clamps, never rewrites)

def test_effective_parses_the_defaults() -> None:
    """The defaults give exactly the options a runtime starts with."""
    found = options.effective(stored(), MINI_PROFILE)
    assert found == EffectiveOptions(
        control=ControlLevel.MONITOR, allow_automations=False, live_interval_s=5, settings_interval_s=60,
        write_min_interval_s=60, write_daily_limit=20, battery_source=BatterySource.BATTERY_POWER,
        battery_inverted=False, deadband_w=20.0, charge_voltage_max_v=28.8, charge_current_max_a=None,
        grid_window_v=None, loss_samples=2, restore_after_s=30.0, ignored_warnings=frozenset())
    assert found == make_ctx(MINI_PROFILE).options                         # the builders' defaults agree


def test_effective_clamps_without_rewriting() -> None:
    """Out-of-range values are clamped for the runtime; the stored mapping is left exactly as it was."""
    raw = stored(live_interval_s=300, settings_interval_s=5, write_daily_limit=500, write_min_interval_s=1,
                 grid_loss_samples=0, grid_restore_after_s=10_000, battery_deadband_w=-5, charge_current_max_a=-1,
                 control_level="admin", battery_power_source="solar", grid_window="manual",
                 ignored_warnings=["pv_low_voltage", "no_such_bit"], allow_automations="yes")
    before = dict(raw)
    found = options.effective(raw, MINI_PROFILE)
    assert raw == before
    assert (found.live_interval_s, found.settings_interval_s, found.write_daily_limit, found.write_min_interval_s,
            found.loss_samples, found.restore_after_s, found.deadband_w, found.charge_current_max_a) == (
        60, 30, 50, 60, 1, 600.0, 0.0, 0.0)
    assert (found.control, found.battery_source, found.grid_window_v, found.allow_automations) == (
        ControlLevel.MONITOR, BatterySource.BATTERY_POWER, None, False)
    assert found.ignored_warnings == frozenset({"pv_low_voltage"})


def test_effective_fills_a_missing_option_with_its_default() -> None:
    """A missing key reads as its default (nothing muted, as with PV); floats from a selector become ints."""
    found = options.effective({keys.OPT_LIVE_INTERVAL_S: 10.0}, MINI_PROFILE)
    assert found == replace(options.effective(stored(), MINI_PROFILE), live_interval_s=10)
    assert isinstance(found.live_interval_s, int)


def test_a_custom_window_needs_both_bounds_below_each_other() -> None:
    """The window is the custom one only with both bounds and min < max; bounds clamp to 50-300 V."""
    def window(**over: Any) -> tuple[float, float] | None:
        return options.effective(stored(grid_window="custom", **over), MINI_PROFILE).grid_window_v

    assert window(grid_window_min_v=180, grid_window_max_v=260) == (180.0, 260.0)
    assert window(grid_window_min_v=20, grid_window_max_v=400) == (50.0, 300.0)
    assert window(grid_window_min_v=180) is None and window(grid_window_min_v=260, grid_window_max_v=180) is None
    assert options.effective(stored(grid_window_min_v=180, grid_window_max_v=260), MINI_PROFILE).grid_window_v is None


# ---------------------------------------------------------------- pages

def test_page_keys_partition_the_options_and_the_caps_live_on_write_limits() -> None:
    """Every option is on exactly one page; the charge caps are write limits."""
    pages = [key for page in keys.PAGES for key in keys.PAGE_KEYS[page]]
    assert len(pages) == len(set(pages)) == len(EVERY_OPTION)
    assert {keys.OPT_CHARGE_VOLTAGE_MAX_V, keys.OPT_CHARGE_CURRENT_MAX_A} <= set(
        keys.PAGE_KEYS[keys.PAGE_WRITE_LIMITS])


def test_page_schema_data_suggests_the_values_in_use() -> None:
    """A page's suggested values are its options as the runtime uses them; an empty bound or cap is absent."""
    raw = stored(live_interval_s=300, grid_window="custom", grid_window_min_v=170)
    assert options.page_schema_data(keys.PAGE_POLLING, raw, MINI_PROFILE) == {
        "live_interval_s": 60, "settings_interval_s": 60}
    assert options.page_schema_data(keys.PAGE_GRID, raw, MINI_PROFILE) == {
        "grid_window": "custom", "grid_window_min_v": 170.0, "grid_loss_samples": 2, "grid_restore_after_s": 30.0}
    assert options.page_schema_data(keys.PAGE_WRITE_LIMITS, raw, MINI_PROFILE) == {
        "write_min_interval_s": 60, "write_daily_limit": 20, "charge_voltage_max_v": 28.8}
    for page in keys.PAGES:
        assert set(options.page_schema_data(page, stored(), MINI_PROFILE)) <= set(keys.PAGE_KEYS[page])


def test_validate_page_has_one_cross_field_rule() -> None:
    """A custom grid window without a bound, or with min >= max, is `invalid_window` on a bound; nothing else."""
    def errors(page: str, **data: Any) -> dict[str, str]:
        return options.validate_page(page, data)

    assert errors("grid", grid_window="custom") == {"grid_window_min_v": "invalid_window"}
    assert errors("grid", grid_window="custom", grid_window_min_v=180) == {"grid_window_max_v": "invalid_window"}
    assert errors("grid", grid_window="custom", grid_window_max_v=260) == {"grid_window_min_v": "invalid_window"}
    assert errors("grid", grid_window="custom", grid_window_min_v=260, grid_window_max_v=260) == {
        "grid_window_max_v": "invalid_window"}
    assert errors("grid", grid_window="custom", grid_window_min_v=180, grid_window_max_v=260) == {}
    assert errors("grid", grid_window="auto") == {}
    for page in keys.PAGES:
        assert errors(page, **stored(live_interval_s=1, write_daily_limit=0)) == {}


def test_apply_page_writes_every_key_of_its_page_over_the_options_passed_in() -> None:
    """The page's keys come from the input, an omitted one as its reset value; other options stay as passed."""
    raw = stored(allow_automations=True, control_level="owner", live_interval_s=10, grid_window="custom",
                 grid_window_min_v=180, grid_window_max_v=260, charge_current_max_a=40.0)
    control = options.apply_page(raw, keys.PAGE_CONTROL, {"control_level": "monitor"})   # allow_automations hidden
    assert control == {**raw, "control_level": "monitor", "allow_automations": False}
    grid = options.apply_page(raw, keys.PAGE_GRID, {"grid_window": "auto", "grid_loss_samples": 3,
                                                    "grid_restore_after_s": 60})
    assert grid == {**raw, "grid_window": "auto", "grid_window_min_v": None, "grid_window_max_v": None,
                    "grid_loss_samples": 3, "grid_restore_after_s": 60}
    limits = options.apply_page(raw, keys.PAGE_WRITE_LIMITS, {"write_min_interval_s": 120, "write_daily_limit": 10})
    assert (limits["charge_voltage_max_v"], limits["charge_current_max_a"], limits["live_interval_s"]) == (
        None, None, 10)
    warnings = options.apply_page(stored(ignored_warnings=["pv_low_voltage"]), keys.PAGE_WARNINGS, {})
    assert warnings["ignored_warnings"] == []
    assert raw == stored(allow_automations=True, control_level="owner", live_interval_s=10, grid_window="custom",
                         grid_window_min_v=180, grid_window_max_v=260, charge_current_max_a=40.0)


def test_a_saved_unchanged_page_changes_no_option() -> None:
    """Submitting a page's own values back gives equal options, so OptionsFlowWithReload does not reload."""
    raw = stored(ignored_warnings=["pv_low_voltage"])
    for page in keys.PAGES:
        assert options.apply_page(raw, page, options.page_schema_data(page, raw, MINI_PROFILE)) == raw


# ---------------------------------------------------------------- consent (DEVELOPING §6.13 raises_risk)

def _risk(page: str, old: dict[str, Any], new: dict[str, Any], profile: Profile = MINI_PROFILE) -> bool:
    return options.risk_change(page, options.effective(stored(**old), profile),
                               options.effective(stored(**new), profile), profile)


@pytest.mark.parametrize(("page", "old", "new", "risky"), [
    ("control", {}, {"control_level": "owner"}, True),
    ("control", {"control_level": "owner"}, {"control_level": "expert"}, True),
    ("control", {"control_level": "expert"}, {"control_level": "owner"}, False),
    ("control", {"control_level": "owner"}, {"control_level": "owner", "allow_automations": True}, True),
    ("control", {"control_level": "owner", "allow_automations": True}, {"control_level": "owner"}, False),
    ("write_limits", {}, {"write_min_interval_s": 600}, False),
    ("write_limits", {"write_min_interval_s": 600}, {"write_min_interval_s": 300}, True),
    ("write_limits", {}, {"write_daily_limit": 30}, True),
    ("write_limits", {}, {"write_daily_limit": 10}, False),
    ("write_limits", {}, {"charge_voltage_max_v": 29.2}, True),
    ("write_limits", {}, {"charge_voltage_max_v": 28.0}, False),
    ("write_limits", {}, {"charge_voltage_max_v": None}, True),
    ("write_limits", {}, {"charge_current_max_a": 40.0}, False),
    ("write_limits", {"charge_current_max_a": 40.0}, {"charge_current_max_a": None}, True),
    ("grid", {}, {"grid_window": "custom", "grid_window_min_v": 150, "grid_window_max_v": 280}, True),
    ("grid", {}, {"grid_window": "custom", "grid_window_min_v": 180, "grid_window_max_v": 270}, False),
    ("grid", {"grid_window": "custom", "grid_window_min_v": 150, "grid_window_max_v": 280},
     {"grid_window": "custom", "grid_window_min_v": 160, "grid_window_max_v": 280}, False),
    ("grid", {"grid_window": "custom", "grid_window_min_v": 160, "grid_window_max_v": 280},
     {"grid_window": "custom", "grid_window_min_v": 150, "grid_window_max_v": 280}, True),
    ("grid", {"grid_window": "custom", "grid_window_min_v": 150, "grid_window_max_v": 280}, {}, False),
    ("grid", {}, {"grid_loss_samples": 1, "grid_restore_after_s": 10}, False),
    ("battery", {}, {"battery_power_source": "voltage_x_current", "battery_power_inverted": True}, False),
    ("polling", {}, {"live_interval_s": 3}, False),
    ("warnings", {}, {"ignored_warnings": ["pv_low_voltage"]}, False),
])
def test_risk_change(page: str, old: dict[str, Any], new: dict[str, Any], risky: bool) -> None:
    """A higher level, automations on, writes allowed more often, a cap raised or removed, a wider window."""
    assert _risk(page, old, new) is risky


# ---------------------------------------------------------------- the summary and the menus

def test_summary_holds_numbers_and_codes_only() -> None:
    """The FC16 sends of the last 24 h, the daily limit, locks, the age of the latest good live read, the profile."""
    profile = MINI_PROFILE
    ctx = make_ctx(profile, write_daily_limit=10)
    locks = {**make_state(profile).locks,
             "bulk_charge_voltage": LockState(LockKind.LOCKED, LockReason.MISMATCH, START.wall, 288, 284)}
    budget = Budget((START.wall - 90_000, START.wall - 600, START.wall - 60))
    blocks = {**make_state(profile).blocks, "live": BlockState(BlockKind.WAITING, ok_mono=START.mono - 30.0),
              "pv": BlockState(BlockKind.WAITING, ok_mono=START.mono - 2.0),
              "config": BlockState(BlockKind.WAITING, ok_mono=START.mono + 10.0)}      # a settings read: not live
    snap = make_snapshot(make_state(profile, locks=locks, budget=budget, blocks=blocks))
    now = Instant(START.mono + 12.4, START.wall + 12.4)
    assert options.summary(snap, ctx, now) == {"writes_today": "2", "daily_limit": "10", "locks": "1", "age_s": "14",
                                               "profile": "mini_3000"}
    assert options.summary(make_snapshot(make_state(profile)), ctx, now)["age_s"] == "—"   # never read, polls or not
    assert options.summary(None, None, now) == {} and options.summary(snap, None, now) == {}


def test_every_variant_has_its_menus_and_their_labels() -> None:
    """Six variants; init_unloaded offers status, init_unsupported status and reprobe, read-only no control."""
    variants = {options_variant(level, support) for level in ControlLevel for support in (None, *SupportLevel)}
    assert set(options.MENUS) == variants
    assert dict(options.MENUS["init_unloaded"]) == {"init": ("status",)}
    assert dict(options.MENUS["init_unsupported"]) == {"init": ("status", "actions"),
                                                       "actions": ("reprobe_identity", "back")}
    read_only = options.MENUS["init_read_only"]
    offered = {option for menu in read_only.values() for option in menu}
    assert not offered & {"control", "write_limits", "unlock_setting", "write_log"}
    for level in ControlLevel:
        full = options.MENUS[f"init_{level}"]
        assert full["init"] == ("status", "control", "battery", "grid", "actions", "advanced")
        assert full["actions"] == (*map(str, ActionKind), "back")
        assert full["advanced"] == ("polling", "write_limits", "warnings", "write_log", "notifications", "back")
    for menus in options.MENUS.values():
        assert set(menus) <= {"init", "actions", "advanced"} and "init" in menus
        assert ("actions" in menus) == ("actions" in menus["init"])
        assert ("advanced" in menus) == ("advanced" in menus["init"])


def test_every_menu_option_has_its_label_in_both_languages() -> None:
    """options.step.<step>.menu_options.<option> exists for every option a variant offers (the phrasebooks)."""
    for lang in ("en", "uk"):
        steps = json.loads((PACKAGE / "translations" / f"{lang}.json").read_text(encoding="utf-8"))["options"]["step"]
        for variant, menus in options.MENUS.items():
            for step, offered in menus.items():
                labels = steps[variant if step == "init" else step]["menu_options"]
                assert set(offered) <= set(labels), (lang, variant, step)
