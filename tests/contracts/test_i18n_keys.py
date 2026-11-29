"""Translation keys: the builders' patterns, the step variants, locale-neutral formatters and STATIC_KEYS."""
from __future__ import annotations

import locale
import re
from datetime import datetime, timedelta, timezone
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core import i18n, keys, tables
from custom_components.hybrid_inverter.core.i18n import STATIC_KEYS as NEUTRAL_KEYS, extension_keys
from custom_components.hybrid_inverter.core.profile import EnumMap, SettingSpec
from custom_components.hybrid_inverter.core.state import ActionResult, Refusal, WriteResult
from custom_components.hybrid_inverter.core.types import (ActionKind, ControlLevel, FlowError, Instant, IssueKind,
                                                          Kind, LinkDownCause, LockReason, Platform, RefusalReason,
                                                          RejectMeaning, SupportLevel, Verdict)
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.extensions import TRANSPORTS as SHIPPED

# the keys the shipped integration renders: the engine- and transport-neutral ones and each transport's own
STATIC_KEYS = NEUTRAL_KEYS | extension_keys(SHIPPED.values())

# hassfest's translation-key pattern (script/hassfest/translations.py)
RE_TRANSLATION_KEY = re.compile(r"^(?!.+[_-]{2})(?![_-])[a-z0-9-_]+(?<![_-])$")
AT = Instant(0.0, 0.0)


def result(verdict: Verdict, *, refusal: Refusal | None = None, meaning: RejectMeaning | None = None) -> WriteResult:
    """A write result with the given verdict."""
    return WriteResult(request_id="r1", key="output_source_priority", verdict=verdict, refusal=refusal,
                       reject_meaning=meaning, exception_code=None, old=None, requested=1, final=None,
                       started=AT, finished=AT)


# ---------------------------------------------------------------- builders

def test_entity_keys() -> None:
    assert i18n.entity_name(Platform.BINARY_SENSOR, "grid") == "entity.binary_sensor.grid.name"
    assert i18n.entity_state(Platform.SENSOR, "mode", "off_grid") == "entity.sensor.mode.state.off_grid"
    assert (i18n.entity_attr_state(Platform.NUMBER, "back_to_battery_voltage", "special", "full")
            == "entity.number.back_to_battery_voltage.state_attributes.special.state.full")
    assert (i18n.entity_attr_state(Platform.EVENT, "grid_event", "event_type", "lost")
            == "entity.event.grid_event.state_attributes.event_type.state.lost")


@pytest.mark.parametrize("refusal, key", [
    (Refusal(RefusalReason.BUSY), "refused_busy"),
    (Refusal(RefusalReason.RATE_DAILY, placeholders=MappingProxyType({"limit": "20"})), "refused_rate_daily"),
    (Refusal(RefusalReason.RULE, "soc_order"), "refused_rule_soc_order"),
    (Refusal(RefusalReason.MODE, "standby_only"), "refused_mode_standby_only"),
])
def test_exception_key(refusal: Refusal, key: str) -> None:
    assert i18n.exception_key(refusal) == key


@pytest.mark.parametrize("reason", [RefusalReason.RULE, RefusalReason.MODE])
def test_a_rule_refusal_names_its_rule(reason: RefusalReason) -> None:
    with pytest.raises(ValueError):
        i18n.exception_key(Refusal(reason))


@pytest.mark.parametrize("res, key", [
    (result(Verdict.CONFIRMED), None),
    (result(Verdict.SKIPPED), None),
    (result(Verdict.REFUSED, refusal=Refusal(RefusalReason.LOCKED)), "refused_locked"),
    (result(Verdict.REJECTED, meaning=RejectMeaning.READ_ONLY), "write_rejected_read_only"),
    (result(Verdict.REJECTED, meaning=RejectMeaning.VALUE), "write_rejected_value"),
    (result(Verdict.MISMATCH), "write_mismatch"),
    (result(Verdict.UNCONFIRMED), "write_unconfirmed"),
    (result(Verdict.CANCELLED), "write_cancelled"),
])
def test_verdict_key(res: WriteResult, key: str | None) -> None:
    assert i18n.verdict_key(res) == key


@pytest.mark.parametrize("res", [result(Verdict.REFUSED),
                                 result(Verdict.REJECTED, meaning=RejectMeaning.UNCERTAIN),
                                 result(Verdict.REJECTED)])
def test_verdict_key_refuses_an_impossible_result(res: WriteResult) -> None:
    with pytest.raises(ValueError):
        i18n.verdict_key(res)


def test_outcome_key() -> None:
    assert i18n.outcome_key(ActionResult(ActionKind.UNLOCK_SETTING, "ok", {})) == "outcome_unlock_setting_ok"
    assert (i18n.outcome_key(ActionResult(ActionKind.REPROBE_IDENTITY, "newer_profile", {"profile": "x"}))
            == "outcome_reprobe_identity_newer_profile")
    with pytest.raises(ValueError):
        i18n.outcome_key(ActionResult(ActionKind.RESET_ENERGY, "failed", {}))


def test_issue_key() -> None:
    assert i18n.issue_key(IssueKind.LINK_DOWN, LinkDownCause.NO_ANSWER) == "link_down_no_answer"
    assert i18n.issue_key(IssueKind.LINK_DOWN, "identity_unreadable") == "link_down_identity_unreadable"
    assert i18n.issue_key(IssueKind.SETTING_LOCKED, LockReason.REJECTED) == "setting_locked_rejected"
    assert i18n.issue_key(IssueKind.IDENTITY_CHANGED) == "identity_changed"
    assert i18n.issue_key(IssueKind.WRITE_BUDGET_EXHAUSTED) == "write_budget_exhausted"
    for kind, variant in ((IssueKind.LINK_DOWN, None), (IssueKind.SETTING_LOCKED, "busy"),
                          (IssueKind.IDENTITY_CHANGED, "no_answer")):
        with pytest.raises(ValueError):
            i18n.issue_key(kind, variant)


def test_flow_error_key() -> None:
    assert [i18n.flow_error_key(e) for e in FlowError] == [e.value for e in FlowError]


INIT_VARIANTS = {"init_unloaded", "init_unsupported", "init_read_only", "init_monitor", "init_owner", "init_expert"}


@pytest.mark.parametrize("level, support, variant", [
    (ControlLevel.OWNER, None, "init_unloaded"),
    (ControlLevel.MONITOR, SupportLevel.UNSUPPORTED, "init_unsupported"),
    (ControlLevel.EXPERT, SupportLevel.MONITOR, "init_read_only"),
    (ControlLevel.MONITOR, SupportLevel.EXPERIMENTAL, "init_read_only"),
    (ControlLevel.MONITOR, SupportLevel.FULL, "init_monitor"),
    (ControlLevel.OWNER, SupportLevel.FULL, "init_owner"),
    (ControlLevel.EXPERT, SupportLevel.FULL, "init_expert"),
])
def test_options_variant(level: ControlLevel, support: SupportLevel | None, variant: str) -> None:
    assert i18n.options_variant(level, support) == variant


def test_options_variant_gives_the_six_variants() -> None:
    assert {i18n.options_variant(lv, s) for lv in ControlLevel for s in (None, *SupportLevel)} == INIT_VARIANTS


def test_confirm_and_consent_variants() -> None:
    assert [i18n.confirm_variant(s) for s in (SupportLevel.FULL, SupportLevel.MONITOR, SupportLevel.EXPERIMENTAL)] == [
        "confirm_full", "confirm_monitor", "confirm_experimental"]
    with pytest.raises(ValueError):
        i18n.confirm_variant(SupportLevel.UNSUPPORTED)
    assert [i18n.consent_variant(p) for p in ("control", "grid", "write_limits")] == [
        "consent_control", "consent_grid", "consent_write_limits"]
    for page in ("battery", "polling", "warnings", "status"):
        with pytest.raises(ValueError):
            i18n.consent_variant(page)


# ---------------------------------------------------------------- formatters

NUMBERS = [((28.8, 1), "28.8"), ((28.800000000000004, 1), "28.8"), ((1234567.891, 2), "1234567.89"),
           ((3, 0), "3"), ((0.0, 2), "0.00"), ((-0.04, 1), "0.0"), ((-1.26, 1), "-1.3"), ((-10.0, 0), "-10")]


def _numbers() -> list[str]:
    return [i18n.fmt_number(*args) for args, _ in NUMBERS]


def test_fmt_number() -> None:
    assert _numbers() == [text for _, text in NUMBERS]


def test_formatters_ignore_the_process_locale() -> None:
    expected = _numbers()
    saved = locale.setlocale(locale.LC_ALL)
    try:
        for name in ("de_DE.UTF-8", "uk_UA.UTF-8", "fr_FR.UTF-8"):
            try:
                locale.setlocale(locale.LC_ALL, name)
            except locale.Error:
                continue
            assert _numbers() == expected, name
            assert i18n.fmt_local_time(0.0, timezone.utc) == "00:00", name
    finally:
        locale.setlocale(locale.LC_ALL, saved)


def test_fmt_local_time_uses_the_given_zone() -> None:
    wall = datetime(2026, 11, 27, 12, 5, tzinfo=timezone.utc).timestamp()
    assert i18n.fmt_local_time(wall, timezone.utc) == "12:05"
    assert i18n.fmt_local_time(wall, timezone(timedelta(hours=2))) == "14:05"
    assert i18n.fmt_local_time(wall, timezone(timedelta(hours=-5, minutes=-30))) == "06:35"


def test_fmt_local_datetime_shows_the_local_day_too() -> None:
    """A write-log record may be days old: its day and month come with the time, in the given zone."""
    wall = datetime(2026, 11, 27, 23, 5, tzinfo=timezone.utc).timestamp()
    assert i18n.fmt_local_datetime(wall, timezone.utc) == "27.11 23:05"
    assert i18n.fmt_local_datetime(wall, timezone(timedelta(hours=2))) == "28.11 01:05"


PRIORITY = EnumMap("output_source_priority", ((0, "uti"), (2, "sbu"), (3, "plain")),
                   MappingProxyType({"uti": "UTI", "sbu": "SBU"}))
ENUMS = MappingProxyType({"output_source_priority": PRIORITY})


@pytest.mark.parametrize("spec, raw, text", [
    (SettingSpec("bulk_charge_voltage", Reg(324), "config", Kind.NUMBER, scale=0.1), 288, "28.8"),
    (SettingSpec("max_charge_current", Reg(332), "config", Kind.NUMBER, scale=0.1), 300, "30.0"),
    (SettingSpec("soc_cutoff", Reg(343), "config", Kind.NUMBER), 20, "20"),
    (SettingSpec("x", Reg(1), "config", Kind.NUMBER, scale=0.01), 1234, "12.34"),
    (SettingSpec("x", Reg(1), "config", Kind.NUMBER, scale=10.0), 23, "230"),
    (SettingSpec("output_source_priority", Reg(301), "config", Kind.ENUM, enum="output_source_priority"), 2, "SBU"),
    (SettingSpec("output_source_priority", Reg(301), "config", Kind.ENUM, enum="output_source_priority"), 3, "3"),
    (SettingSpec("output_source_priority", Reg(301), "config", Kind.ENUM, enum="output_source_priority"), 9, "9"),
    (SettingSpec("x", Reg(1), "config", Kind.BOOL, enum="missing"), 1, "1"),
])
def test_fmt_setting(spec: SettingSpec, raw: int, text: str) -> None:
    assert i18n.fmt_setting(spec, raw, ENUMS) == text


# ---------------------------------------------------------------- STATIC_KEYS

TRANSPORTS = ("serial", "rtu_over_tcp", "modbus_tcp")
OUTCOMES = {"refresh_settings": ("ok", "failed", "not_loaded"),
            "reprobe_identity": ("same", "suspect", "newer_profile", "failed", "not_loaded"),
            "export_settings": ("ok", "failed", "not_loaded"), "unlock_setting": ("ok", "not_loaded"),
            "reset_energy": ("ok", "not_loaded")}
LOCKED = [f"issues.setting_locked_{r}" for r in LockReason]

# every non-terminal state of the flow tables -> the paths it renders (None: a result step, which renders nothing)
RENDERED = {
    "CONFIG_FLOW": {
        "user": ["config.step.user", *(f"config.step.user.menu_options.{t}" for t in TRANSPORTS)],
        "form": [f"config.step.{t}" for t in TRANSPORTS],
        "probe": ["config.step.probe", "config.progress.probe"],
        "probe_result": None,
        "confirm": ["config.step.confirm_full", "config.step.confirm_monitor", "config.step.confirm_experimental"],
        "unsupported": ["config.step.unsupported", "config.step.unsupported.menu_options.add_for_diagnostics",
                        "config.step.unsupported.menu_options.finish"],
    },
    "RECONFIGURE_FLOW": {
        "r_user": ["config.step.reconfigure", *(f"config.step.reconfigure.menu_options.{t}" for t in TRANSPORTS)],
        "r_form": [f"config.step.{t}" for t in TRANSPORTS],
        "r_probe": ["config.step.r_probe", "config.progress.probe"],
        "r_result": None,
    },
    "OPTIONS_FLOW": {
        "init": [f"options.step.{v}" for v in sorted(INIT_VARIANTS)],
        "advanced": ["options.step.advanced"],
        "actions": ["options.step.actions"],
        "page": [f"options.step.{p}" for p in keys.PAGES],
        "consent": ["options.step.consent_control", "options.step.consent_grid", "options.step.consent_write_limits"],
        "info": ["options.step.status", "options.step.write_log", "options.step.notifications"],
        "unlock_pick": ["options.step.unlock_pick"],
        "unlock_confirm": ["options.step.unlock_confirm"],
        "reset_energy": ["options.step.reset_energy"],
        "action_progress": ["options.step.action_progress",
                            *(f"options.progress.{a}" for a in ("refresh_settings", "reprobe_identity",
                                                                "export_settings"))],
        "action_result": None,
    },
    "REPAIR_FLOW": {"confirm": [f"{key}.fix_flow.step.confirm" for key in LOCKED]},
}
# terminal states that render an abort of ours
ABORTS = {
    "CONFIG_FLOW": {"abort_already_configured": ["config.abort.already_configured"],
                    "abort_unsupported": ["config.abort.unsupported"]},
    "RECONFIGURE_FLOW": {"r_abort_other": ["config.abort.different_inverter"],
                         "r_abort_unsupported": ["config.abort.unsupported"]},
    "OPTIONS_FLOW": {"outcome": [f"options.abort.outcome_{a}_{o}" for a, outs in OUTCOMES.items() for o in outs]},
    "REPAIR_FLOW": {"not_loaded": [f"{key}.fix_flow.abort.not_loaded" for key in LOCKED]},
}


@pytest.mark.parametrize("name", list(RENDERED))
def test_static_keys_cover_every_rendered_flow_step(name: str) -> None:
    m = getattr(tables, name)
    assert set(RENDERED[name]) == {s for s in m.states if s not in m.terminal}, "a flow state has no expectation"
    for s, paths in RENDERED[name].items():
        if paths is None:
            assert m.kinds[s] == "result"
            assert not {k for k in STATIC_KEYS if k.endswith(f".step.{s}") or f".step.{s}." in k}, s
        else:
            assert set(paths) <= STATIC_KEYS, (s, set(paths) - STATIC_KEYS)
    for s, paths in ABORTS[name].items():
        assert s in m.terminal and set(paths) <= STATIC_KEYS, s


def test_static_keys_cover_errors_issues_selectors_and_exceptions() -> None:
    options_errors = {FlowError.CONSENT_REQUIRED, FlowError.NO_COUNTERS, FlowError.INVALID_WINDOW}
    assert {k for k in STATIC_KEYS if k.startswith("config.error.")} == {
        f"config.error.{e}" for e in FlowError if e not in options_errors} | {
        f"config.error.{e}" for transport in SHIPPED.values() for e in transport.errors}
    assert not {k for k in NEUTRAL_KEYS if k.startswith(("config.step.user.menu_options", "selector.parity"))}
    assert {k for k in STATIC_KEYS if k.startswith("options.error.")} == {f"options.error.{e}" for e in options_errors}
    assert {"config.abort.already_configured", "device.inverter.name", "title"} <= STATIC_KEYS
    assert "config.abort.already_in_progress" not in STATIC_KEYS       # Home Assistant's own text
    issues = {f"issues.{i18n.issue_key(k, v)}" for k in IssueKind
              for v in ({IssueKind.LINK_DOWN: LinkDownCause, IssueKind.SETTING_LOCKED: LockReason}.get(k) or (None,))}
    assert len(issues) == 5 + 3 + 4 and issues <= STATIC_KEYS        # link_down and setting_locked variants, 4 plain
    assert {"selector.control_level.options.expert", "selector.battery_power_source.options.voltage_x_current",
            "selector.grid_window.options.custom", "selector.parity.options.none", "selector.parity.options.even",
            "selector.parity.options.odd"} <= STATIC_KEYS
    for r in RefusalReason:
        key = f"exceptions.refused_{r}.message"
        assert (key in STATIC_KEYS) is (r not in (RefusalReason.RULE, RefusalReason.MODE)), r
    assert {f"exceptions.{k}.message" for k in ("write_mismatch", "write_unconfirmed", "write_cancelled",
                                                "write_rejected_read_only", "write_rejected_bad_address",
                                                "write_rejected_value", "write_rejected_mode", "invalid_entry",
                                                "catalogue_invalid", "profile_missing", "link_settings_conflict")} \
        <= STATIC_KEYS


def test_static_keys_are_hassfest_keys() -> None:
    for path in STATIC_KEYS:
        assert all(RE_TRANSLATION_KEY.match(part) for part in path.split(".")), path


def test_static_keys_name_no_result_step() -> None:
    for step in ("probe_result", "r_result", "action_result"):
        assert not any(f".{step}" in k for k in STATIC_KEYS), step
