"""The single place where translation keys are spelled: key builders, step variants and value formatters.

Builders return what Home Assistant takes for each kind of text: entity keys as translation-file paths,
exception, issue, error and abort keys as the bare key. Formatters render values only, never prose.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Any, Literal

from . import keys
from .blocks import scale_places
from .profile import EnumMap, SettingSpec
from .state import ActionResult, Refusal, WriteResult
from .types import (ActionKind, BatterySource, ControlLevel, FlowError, GridWindow, IssueKind, LinkDownCause, Note,
                    LockReason, Outcome, Platform, RefusalReason, RejectMeaning, Risk, SupportLevel,
                    Verdict)

if TYPE_CHECKING:
    from .transport import Transport

NO_VALUE = "—"          # a value the inverter never gave, or a label we have none for: a placeholder value, never prose
_RULE_REASONS = (RefusalReason.RULE, RefusalReason.MODE)
_WRITE_VERDICTS = (Verdict.MISMATCH, Verdict.UNCONFIRMED, Verdict.CANCELLED)
_REJECTED_MEANINGS = (RejectMeaning.READ_ONLY, RejectMeaning.BAD_ADDRESS, RejectMeaning.VALUE, RejectMeaning.MODE)
_OUTCOMES: Mapping[ActionKind, tuple[Outcome, ...]] = {
    ActionKind.REFRESH_SETTINGS: (Outcome.OK, Outcome.FAILED, Outcome.NOT_LOADED),
    ActionKind.REPROBE_IDENTITY: (Outcome.SAME, Outcome.SUSPECT, Outcome.NEWER_PROFILE, Outcome.FAILED,
                                  Outcome.NOT_LOADED),
    ActionKind.EXPORT_SETTINGS: (Outcome.OK, Outcome.FAILED, Outcome.NOT_LOADED),
    ActionKind.UNLOCK_SETTING: (Outcome.OK, Outcome.NOT_LOADED),
    ActionKind.RESET_ENERGY: (Outcome.OK, Outcome.NOT_LOADED),
}
_TASK_ACTIONS = (ActionKind.REFRESH_SETTINGS, ActionKind.REPROBE_IDENTITY, ActionKind.EXPORT_SETTINGS)
_ISSUE_VARIANTS: Mapping[IssueKind, tuple[str, ...]] = {
    IssueKind.LINK_DOWN: tuple(LinkDownCause), IssueKind.SETTING_LOCKED: tuple(LockReason)}
_CONSENT_PAGES = (keys.PAGE_CONTROL, keys.PAGE_GRID, keys.PAGE_WRITE_LIMITS)   # the pages whose changes raise a risk
_OPTIONS_ERRORS = (FlowError.CONSENT_REQUIRED, FlowError.NO_COUNTERS, FlowError.INVALID_WINDOW)
# our config aborts; Home Assistant words `already_in_progress` itself (its own translation domain)
ABORT_ALREADY_CONFIGURED, ABORT_UNSUPPORTED, ABORT_DIFFERENT_INVERTER = (
    "already_configured", "unsupported", "different_inverter")
_CONFIG_ABORTS = (ABORT_ALREADY_CONFIGURED, ABORT_UNSUPPORTED, ABORT_DIFFERENT_INVERTER)
# the setup's own errors (exceptions.<key>.message, raised as ConfigEntryError)
SETUP_INVALID_ENTRY, SETUP_CATALOGUE_INVALID, SETUP_PROFILE_MISSING, SETUP_LINK_CONFLICT = (
    "invalid_entry", "catalogue_invalid", "profile_missing", "link_settings_conflict")
_SETUP_ERRORS = (SETUP_INVALID_ENTRY, SETUP_CATALOGUE_INVALID, SETUP_PROFILE_MISSING, SETUP_LINK_CONFLICT)
PROBE_PROGRESS = "probe"                                     # the progress action of `probe` and `r_probe`
UNSUPPORTED_MENU = ("add_for_diagnostics", "finish")         # the `unsupported` step's menu
DEVICE_KEY = "inverter"                                      # the device's translation key: device.inverter.name
_TRANSPORT_MENUS = ("user", "reconfigure")                   # the config flow's steps that list the transports
# the label sets: selectors' options, and the labels of the texts the flows render server-side (§12.4)
STATUS_LABEL, SETTING_NOTE, RISK, VERIFICATION = "status_label", "setting_note", "risk", "verification"
SUPPORT_LEVEL, WHAT_TO_SEND = "support_level", "what_to_send"
SETTING_NAME, WARNING_BIT, ENERGY_COUNTER = "setting_name", "warning_bit", "energy_counter"   # from the catalogue
_SELECTORS: Mapping[str, tuple[str, ...]] = {
    keys.OPT_CONTROL_LEVEL: tuple(ControlLevel),
    keys.OPT_BATTERY_POWER_SOURCE: tuple(BatterySource),
    keys.OPT_GRID_WINDOW: tuple(GridWindow),
    STATUS_LABEL: ("blocks_fresh", "profile", "version", "digest", "serial", "sources"),   # the status page's labels
    SETTING_NOTE: tuple(Note),                              # the consent page's facts about a setting
    RISK: tuple(Risk),                                      # the consent page: one sentence per risk
    VERIFICATION: ("verified", "not_verified"),
    SUPPORT_LEVEL: tuple(SupportLevel),                     # the status page's first line
    WHAT_TO_SEND: tuple(s for s in SupportLevel if s != SupportLevel.FULL),   # a read-only entry's request
}


def lcd_program(spec: SettingSpec) -> str:
    """The setting's program number on the inverter's display, or «—» when the model names none: the one way every
    text, attribute and placeholder shows it."""
    return spec.write.lcd_program if spec.write is not None and spec.write.lcd_program else NO_VALUE


def entity_name(platform: Platform, key: str) -> str:
    """Return `entity.<platform>.<key>.name`."""
    return f"entity.{platform}.{key}.name"


def entity_state(platform: Platform, key: str, slug: str) -> str:
    """Return `entity.<platform>.<key>.state.<slug>`."""
    return f"entity.{platform}.{key}.state.{slug}"


def entity_attr_state(platform: Platform, key: str, attr: str, slug: str) -> str:
    """Return `entity.<platform>.<key>.state_attributes.<attr>.state.<slug>` (event types: attr `event_type`)."""
    return f"entity.{platform}.{key}.state_attributes.{attr}.state.{slug}"


def entity_attr_name(platform: Platform, key: str, attr: str) -> str:
    """Return `entity.<platform>.<key>.state_attributes.<attr>.name`."""
    return f"entity.{platform}.{key}.state_attributes.{attr}.name"


def selector_option(label_set: str, value: str) -> str:
    """Return `selector.<label_set>.options.<value>`: a selector's option, or a label of a server-rendered text."""
    return f"selector.{label_set}.options.{value}"


def step_field(flow: Literal["config", "options"], step: str, field: str) -> str:
    """Return `<flow>.step.<step>.data.<field>`: a form field's label."""
    return f"{flow}.step.{step}.data.{field}"


def exception_message(key: str) -> str:
    """Return `exceptions.<key>.message`."""
    return f"exceptions.{key}.message"


def exception_key(refusal: Refusal) -> str:
    """Return `refused_<reason>`; RULE gives `refused_rule_<rule id>` and MODE `refused_mode_<rule id>`."""
    if refusal.reason in _RULE_REASONS:
        if not refusal.rule_id:
            raise ValueError(f"a {refusal.reason} refusal must name its rule")
        return f"refused_{refusal.reason}_{refusal.rule_id}"
    return f"refused_{refusal.reason}"


def _write_key(verdict: Verdict) -> str:
    return f"write_{verdict}"


def _rejected_key(meaning: RejectMeaning) -> str:
    return f"write_rejected_{meaning}"


def verdict_key(result: WriteResult) -> str | None:
    """Return the exception key of a verdict: None for CONFIRMED and SKIPPED, the refusal's key for REFUSED."""
    if result.verdict in (Verdict.CONFIRMED, Verdict.SKIPPED):
        return None
    if result.verdict == Verdict.REFUSED:
        if result.refusal is None:
            raise ValueError("a refused result must carry its refusal")
        return exception_key(result.refusal)
    if result.verdict == Verdict.REJECTED:
        if result.reject_meaning not in _REJECTED_MEANINGS:
            raise ValueError(f"a rejected result cannot mean {result.reject_meaning}")
        return _rejected_key(RejectMeaning(result.reject_meaning))
    return _write_key(result.verdict)


def _outcome(action: ActionKind, outcome: Outcome) -> str:
    if outcome not in _OUTCOMES[action]:
        raise ValueError(f"{action} has no outcome {outcome}")
    return f"outcome_{action}_{outcome}"


def outcome_key(result: ActionResult) -> str:
    """Return `outcome_<action>_<outcome>`, an `options.abort` key."""
    return _outcome(result.action, result.outcome)


def issue_key(kind: IssueKind, variant: str | None = None) -> str:
    """Return the issue's translation key: `link_down_<cause>`, `setting_locked_<reason>`, or the kind itself."""
    variants = _ISSUE_VARIANTS.get(kind, ())
    if variant is None and not variants:
        return str(kind)
    if variant not in variants:
        raise ValueError(f"{kind} has no variant {variant}")
    return f"{kind}_{variant}"


def flow_error_key(err: FlowError | str) -> str:
    """Return the key of `config.error.<key>` or `options.error.<key>` (a FlowError, or a transport's own)."""
    return str(err)


def flow_error(err: FlowError | str) -> str:
    """Return the path of a flow error's text: `options.error.<key>` for the options' own, else `config.error.<key>`."""
    return f"{'options' if err in _OPTIONS_ERRORS else 'config'}.error.{flow_error_key(err)}"


def options_variant(level: ControlLevel, support: SupportLevel | None) -> str:
    """Return the `init` step variant: init_unloaded (no runtime), init_unsupported, init_read_only or init_<level>."""
    if support is None:
        return "init_unloaded"
    if support == SupportLevel.UNSUPPORTED:
        return "init_unsupported"
    if support != SupportLevel.FULL:
        return "init_read_only"
    return f"init_{ControlLevel(level)}"


def confirm_variant(support: SupportLevel) -> str:
    """Return the confirm step variant: confirm_full, confirm_monitor or confirm_experimental."""
    if support == SupportLevel.UNSUPPORTED:
        raise ValueError("an unsupported identity has no confirm step")
    return f"confirm_{SupportLevel(support)}"


def consent_variant(page: str) -> str:
    """Return `consent_<page>`, for the pages whose changes can raise a risk (control, grid, write_limits)."""
    if page not in _CONSENT_PAGES:
        raise ValueError(f"the page {page} has no consent step")
    return f"consent_{page}"


def fmt_number(value: float, precision: int) -> str:
    """Render a number with `precision` decimals: '.' as the separator, no grouping, never '-0'."""
    text = f"{value:.{precision}f}"
    return text[1:] if text.startswith("-") and not text.strip("-0.") else text


def fmt_local_time(wall: float, tz: tzinfo) -> str:
    """Render a wall stamp as the local time `HH:MM` in `tz` (a time within the next 24 h)."""
    return datetime.fromtimestamp(wall, tz).strftime("%H:%M")


def fmt_local_datetime(wall: float, tz: tzinfo) -> str:
    """Render a wall stamp as the local day and time `DD.MM HH:MM` in `tz` (a record that may be days old)."""
    return datetime.fromtimestamp(wall, tz).strftime("%d.%m %H:%M")


def fmt_setting(spec: SettingSpec, raw: int | None, enums: Mapping[str, EnumMap]) -> str:
    """Render a setting's raw value as the owner reads it: an enum's display code, else its number; «—» for none."""
    if raw is None:
        return NO_VALUE
    if spec.enum is not None:
        table = enums.get(spec.enum)
        slug = table.slug(raw) if table is not None else None
        code = table.lcd.get(slug) if table is not None and slug is not None else None
        return code or str(raw)
    return fmt_number(raw * spec.scale, scale_places(spec.scale))


def _static_keys() -> frozenset[str]:
    config_steps = ("user", "probe", "unsupported", "reconfigure", "r_probe",
                    *(confirm_variant(s) for s in SupportLevel if s != SupportLevel.UNSUPPORTED))
    config_menus = {"unsupported": UNSUPPORTED_MENU}
    init_variants = {options_variant(level, support) for level in ControlLevel for support in (None, *SupportLevel)}
    option_steps = (*sorted(init_variants), "advanced", "actions", *keys.PAGES, *map(consent_variant, _CONSENT_PAGES),
                    "status", "write_log", "notifications", "unlock_pick", "unlock_confirm", "reset_energy",
                    "action_progress")
    issues = [issue_key(kind, variant) for kind in IssueKind for variant in (_ISSUE_VARIANTS.get(kind) or (None,))]
    exceptions = [*(exception_key(Refusal(r)) for r in RefusalReason if r not in _RULE_REASONS),
                  *map(_write_key, _WRITE_VERDICTS), *map(_rejected_key, _REJECTED_MEANINGS), *_SETUP_ERRORS]
    paths = [
        "title", f"device.{DEVICE_KEY}.name",
        *(f"config.step.{step}" for step in config_steps),
        *(f"config.step.{menu}.menu_options.{option}" for menu, options in config_menus.items() for option in options),
        f"config.progress.{PROBE_PROGRESS}",
        *map(flow_error, FlowError),
        *(f"config.abort.{reason}" for reason in _CONFIG_ABORTS),
        *(f"options.step.{step}" for step in option_steps),
        *(f"options.progress.{action}" for action in _TASK_ACTIONS),
        *(f"options.abort.{_outcome(a, o)}" for a, outcomes in _OUTCOMES.items() for o in outcomes),
        *(f"issues.{key}" for key in issues),
        *(f"issues.{issue_key(IssueKind.SETTING_LOCKED, r)}.fix_flow.{leaf}"
          for r in LockReason for leaf in ("step.confirm", "abort.not_loaded")),
        *(selector_option(name, value) for name, values in _SELECTORS.items() for value in values),
        *map(exception_message, exceptions),
    ]
    return frozenset(paths)


# every rendered flow step, error, abort, progress, issue, selector, device and static exception key, as a
# translation-file path that must exist in both languages (a step or an issue: a subtree; the rest: a leaf).
# Result steps render nothing and are absent; profile-dependent keys come from the catalogue, and each transport's
# from the transport (`extension_keys`).
STATIC_KEYS: frozenset[str] = _static_keys()


def extension_keys(transports: Iterable[Transport[Any]]) -> frozenset[str]:
    """The translation paths the registered transports need: each one's form step and menu entries, its errors and
    its choices' options."""
    return frozenset(path for transport in transports for path in (
        f"config.step.{transport.kind}",
        *(f"config.step.{menu}.menu_options.{transport.kind}" for menu in _TRANSPORT_MENUS),
        *map(flow_error, transport.errors),
        *(selector_option(name, option) for name, field in transport.link.fields()
          for option in field.options.values())))
