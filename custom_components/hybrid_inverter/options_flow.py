"""The options hub (DEVELOPING §6.13, §10.3): a menu under the summary line, settings pages, consent, info, actions.

A settings page ends with `async_create_entry`, so Home Assistant saves the options and reloads the entry only when
they changed (`OptionsFlowWithReload`); an action runs inside the flow and ends with a translated outcome, without a
reload. Every step reads the stored options and the live runtime afresh; the variant, its menus and the profile are
those the hub was opened with (a profile is fixed by the entry's pin).
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from functools import partialmethod
from types import MappingProxyType
from typing import Any
from urllib.parse import quote

import probatio
from homeassistant import data_entry_flow
from homeassistant.config_entries import ConfigFlowResult, OptionsFlowWithReload
from homeassistant.helpers.selector import (BooleanSelector, NumberSelector, NumberSelectorConfig,
                                            NumberSelectorMode, SelectSelector, SelectSelectorConfig)
from homeassistant.loader import async_get_integration

from .const import DOMAIN, REPOSITORY
from .core.guard import automation_writable, writable_keys
from .core.i18n import (ENERGY_COUNTER, NO_VALUE, SETTING_NAME, WARNING_BIT, WHAT_TO_SEND, consent_variant,
                        exception_message, flow_error_key, lcd_program, options_variant, outcome_key, step_field)
from .core.keys import (OPT_ALLOW_AUTOMATIONS, OPT_BATTERY_DEADBAND_W, OPT_BATTERY_POWER_INVERTED,
                        OPT_BATTERY_POWER_SOURCE, OPT_CHARGE_CURRENT_MAX_A, OPT_CHARGE_VOLTAGE_MAX_V,
                        OPT_CONTROL_LEVEL, OPT_GRID_LOSS_SAMPLES, OPT_GRID_RESTORE_AFTER_S, OPT_GRID_WINDOW,
                        OPT_GRID_WINDOW_MAX_V, OPT_GRID_WINDOW_MIN_V, OPT_IGNORED_WARNINGS, OPT_LIVE_INTERVAL_S,
                        OPT_SETTINGS_INTERVAL_S, OPT_WRITE_DAILY_LIMIT, OPT_WRITE_MIN_INTERVAL_S, PAGE_BATTERY,
                        PAGE_CONTROL, PAGE_GRID, PAGE_KEYS, PAGE_POLLING, PAGE_WARNINGS, PAGE_WRITE_LIMITS)
from .core.grid import window
from .core.options import (INTEGERS, MENUS, RANGES, apply_page, effective, page_schema_data, risk_change, summary,
                           validate_page)
from .core.profile import Profile
from .core.state import ActionResult, DeviceState, LockKind, LockState
from .core.types import ActionKind, ControlLevel, FlowError, GridWindow, LinkError, Outcome, SupportLevel
from .flow_forms import FlowTexts, async_flow_texts
from .runtime import InverterRuntime, live_runtime, read_entry

_LOGGER = logging.getLogger(__name__)
_TICK, _SETTING, _COUNTERS = "i_understand", "setting", "counters"           # form fields that are no options
_ERROR, _DIAGNOSIS = "error", "diagnosis"
_UNLESS_MONITOR = {"field": OPT_CONTROL_LEVEL, "operator": "not_eq", "value": str(ControlLevel.MONITOR)}
_IF_CUSTOM = {"field": OPT_GRID_WINDOW, "value": str(GridWindow.CUSTOM)}
_BLUEPRINTS = ("grid_outage_notify", "fault_notify", "low_soc_during_outage", "link_lost_notify")
_MY_IMPORT = "https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url="
_LOG_ROWS = 10


def _number(key: str, unit: str | None = None) -> Any:
    """An option's number box over the range `options.effective` clamps it to: whole numbers, else in tenths."""
    low, high, integer = *RANGES[key], key in INTEGERS
    config = NumberSelectorConfig(min=low, step=1 if integer else 0.1, mode=NumberSelectorMode.BOX)
    config.update({"max": high} if math.isfinite(high) else {})
    config.update({"unit_of_measurement": unit} if unit else {})
    return probatio.All(NumberSelector(config), probatio.Coerce(int)) if integer else NumberSelector(config)


def _select(options: Any, label_set: str, *, multiple: bool = False) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=[str(option) for option in options], multiple=multiple,
                                               translation_key=label_set))


def _page_schema(page: str, profile: Profile) -> probatio.Schema:
    """A settings page: each option with its selector and range (DEVELOPING §10.4); a hidden field omits its value."""
    required, shown = probatio.Required, data_entry_flow.Optional
    if page == PAGE_CONTROL:
        return probatio.Schema({required(OPT_CONTROL_LEVEL): _select(ControlLevel, OPT_CONTROL_LEVEL),
                                shown(OPT_ALLOW_AUTOMATIONS, visible=_UNLESS_MONITOR): BooleanSelector()})
    if page == PAGE_BATTERY:
        sources = (spec.kind for spec in profile.energy.battery)
        return probatio.Schema({required(OPT_BATTERY_POWER_SOURCE): _select(sources, OPT_BATTERY_POWER_SOURCE),
                                required(OPT_BATTERY_POWER_INVERTED): BooleanSelector(),
                                required(OPT_BATTERY_DEADBAND_W): _number(OPT_BATTERY_DEADBAND_W, "W")})
    if page == PAGE_GRID:
        return probatio.Schema({
            required(OPT_GRID_WINDOW): _select(GridWindow, OPT_GRID_WINDOW),
            shown(OPT_GRID_WINDOW_MIN_V, visible=_IF_CUSTOM): _number(OPT_GRID_WINDOW_MIN_V, "V"),
            shown(OPT_GRID_WINDOW_MAX_V, visible=_IF_CUSTOM): _number(OPT_GRID_WINDOW_MAX_V, "V"),
            required(OPT_GRID_LOSS_SAMPLES): _number(OPT_GRID_LOSS_SAMPLES),
            required(OPT_GRID_RESTORE_AFTER_S): _number(OPT_GRID_RESTORE_AFTER_S, "s")})
    if page == PAGE_POLLING:
        return probatio.Schema({required(OPT_LIVE_INTERVAL_S): _number(OPT_LIVE_INTERVAL_S, "s"),
                                required(OPT_SETTINGS_INTERVAL_S): _number(OPT_SETTINGS_INTERVAL_S, "s")})
    if page == PAGE_WRITE_LIMITS:
        return probatio.Schema({required(OPT_WRITE_MIN_INTERVAL_S): _number(OPT_WRITE_MIN_INTERVAL_S, "s"),
                                required(OPT_WRITE_DAILY_LIMIT): _number(OPT_WRITE_DAILY_LIMIT),
                                shown(OPT_CHARGE_VOLTAGE_MAX_V): _number(OPT_CHARGE_VOLTAGE_MAX_V, "V"),
                                shown(OPT_CHARGE_CURRENT_MAX_A): _number(OPT_CHARGE_CURRENT_MAX_A, "A")})
    return probatio.Schema({shown(OPT_IGNORED_WARNINGS): _select(profile.warning_bits, WARNING_BIT, multiple=True)})


def _notification_links(release: str) -> dict[str, str]:
    """The blueprints' My import links and the example dashboard of a release tag (no URL in a text)."""
    files = f"https://github.com/{REPOSITORY}/blob/{release}"
    links = {f"{name}_url": _MY_IMPORT + quote(f"{files}/blueprints/automation/{DOMAIN}/{name}.yaml", safe="")
             for name in _BLUEPRINTS}
    return {**links, "dashboard_url": f"{files}/examples/dashboard.yaml"}


class InverterOptionsFlow(OptionsFlowWithReload):
    """The options hub of one entry: O1-O35 of `core/tables.py`."""

    _variant: str           # set by init, with the menus it offers
    _support: SupportLevel  # set by init while a runtime is loaded: only then does init offer pages and actions
    _profile: Profile

    def __init__(self) -> None:
        """Start with nothing pending."""
        self._page = ""                                   # the page whose submission waits for consent
        self._proposed: dict[str, Any] = {}               # that submission
        self._unlock = ""                                 # the setting chosen to unlock
        self._action = ActionKind.REFRESH_SETTINGS        # the running task action
        self._task: asyncio.Task[tuple[str, dict[str, str]]] | None = None

    def _runtime(self) -> InverterRuntime | None:
        return live_runtime(self.config_entry)

    def _state(self) -> DeviceState | None:
        runtime = self._runtime()
        return None if runtime is None else runtime.shell.snapshot.state

    # ----- the hub and its menus (O1-O11)
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The hub: the variant's menu under the summary line (numbers and codes only)."""
        runtime = self._runtime()
        if runtime is None:
            self._variant, placeholders = options_variant(ControlLevel.MONITOR, None), {}
        else:
            self._support, self._profile = runtime.ctx.support, runtime.ctx.profile
            self._variant = options_variant(runtime.ctx.options.control, runtime.ctx.support)
            placeholders = summary(runtime.shell.snapshot, runtime.ctx, runtime.clock.now())
        return self.async_show_menu(step_id=self._variant, menu_options=list(MENUS[self._variant]["init"]),
                                    description_placeholders=placeholders)

    # the step ids of the variants (a menu refresh re-runs the shown step) and `back` (O7, O11) are the hub too
    async_step_init_unloaded = async_step_init_unsupported = async_step_init_read_only = async_step_init
    async_step_init_monitor = async_step_init_owner = async_step_init_expert = async_step_back = async_step_init

    async def async_step_advanced(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The advanced menu (O5-O7)."""
        return self.async_show_menu(step_id="advanced", menu_options=list(MENUS[self._variant]["advanced"]))

    async def async_step_actions(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The actions menu (O8-O11)."""
        return self.async_show_menu(step_id="actions", menu_options=list(MENUS[self._variant]["actions"]))

    # ----- the settings pages (O12-O14)
    async def _settings(self, page: str, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show a page; save it (O14), ask for consent first (O13), or show its field errors (O12)."""
        stored = self.config_entry.options
        if user_input is None:
            return await self._page_form(page, page_schema_data(page, stored, self._profile))
        if errors := validate_page(page, user_input):
            return await self._page_form(page, user_input, errors)
        proposed = apply_page(stored, page, user_input)
        if risk_change(page, effective(stored, self._profile), effective(proposed, self._profile), self._profile):
            self._page, self._proposed = page, dict(user_input)
            return await self._consent_form()
        return self.async_create_entry(data=proposed)

    # one step per page of keys.PAGES; HA passes the submitted values
    async_step_control = partialmethod(_settings, PAGE_CONTROL)
    async_step_battery = partialmethod(_settings, PAGE_BATTERY)
    async_step_grid = partialmethod(_settings, PAGE_GRID)
    async_step_polling = partialmethod(_settings, PAGE_POLLING)
    async_step_write_limits = partialmethod(_settings, PAGE_WRITE_LIMITS)
    async_step_warnings = partialmethod(_settings, PAGE_WARNINGS)

    async def _page_form(self, page: str, values: Mapping[str, Any],
                         errors: dict[str, str] | None = None) -> ConfigFlowResult:
        schema = self.add_suggested_values_to_schema(_page_schema(page, self._profile), values)
        return self.async_show_form(step_id=page, data_schema=schema, errors=errors,
                                    description_placeholders=await self._page_info(page))

    async def _page_info(self, page: str) -> dict[str, str]:
        """The read-only values a page shows, with their source."""
        profile, runtime, texts = self._profile, self._runtime(), await async_flow_texts(self.hass)
        if page == PAGE_CONTROL:
            return {f"{level}_count": str(len(writable_keys(profile, self._support, level)))
                    for level in (ControlLevel.OWNER, ControlLevel.EXPERT)}
        if page == PAGE_BATTERY:
            spec = profile.energy.default_source
            return {"default_source": texts.option(OPT_BATTERY_POWER_SOURCE, spec.kind),
                    "default_deadband_w": texts.number(spec.deadband_w)}
        if page == PAGE_GRID:
            options = effective(self.config_entry.options, profile) if runtime is None else runtime.ctx.options
            state = self._state()
            low, high = window({} if state is None else state.settings, profile, options)
            source = GridWindow.AUTO if options.grid_window_v is None else GridWindow.CUSTOM
            return {"window_min_v": texts.number(low), "window_max_v": texts.number(high),
                    "window_source": texts.option(OPT_GRID_WINDOW, source)}
        if page == PAGE_POLLING:
            ctx = None if runtime is None else runtime.ctx
            return {"profile": profile.id, "max_gap_s": NO_VALUE if ctx is None else texts.number(ctx.max_gap_s),
                    "link_timeout_s": NO_VALUE if ctx is None else texts.number(ctx.link_timeout_s)}
        if page == PAGE_WRITE_LIMITS:
            table = "" if runtime is None else texts.budget(runtime.shell.snapshot.state.budget, runtime.ctx.options,
                                                            runtime.ctx.tz, runtime.clock.now())
            return {"write_spacing_s": texts.number(profile.timing.write_spacing_s),
                    "charge_ranges": texts.charge_ranges(profile), "budget_table": table}
        return {}

    # ----- consent (O15-O16)
    async def async_step_consent_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Consent to a riskier page: without the tick it asks again (O15), with it the page saves as O14 (O16)."""
        if user_input is None:
            return await self._consent_form()
        if not user_input.get(_TICK):
            return await self._consent_form({_TICK: flow_error_key(FlowError.CONSENT_REQUIRED)})
        return self.async_create_entry(data=apply_page(self.config_entry.options, self._page, self._proposed))

    # the consent of each page that can raise a risk (i18n.consent_variant) is that one step
    async_step_consent_grid = async_step_consent_write_limits = async_step_consent_control

    async def _consent_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        schema = probatio.Schema({probatio.Required(_TICK, default=False): BooleanSelector()})
        return self.async_show_form(step_id=consent_variant(self._page), data_schema=schema, errors=errors,
                                    description_placeholders=await self._consent_info())

    async def _consent_info(self) -> dict[str, str]:
        """What changes, current → proposed; for the control level also what becomes writable, and its risks."""
        page, profile, texts = self._page, self._profile, await async_flow_texts(self.hass)
        stored = self.config_entry.options
        proposed = apply_page(stored, page, self._proposed)
        lines = texts.changes(page, PAGE_KEYS[page], page_schema_data(page, stored, profile),
                              page_schema_data(page, proposed, profile))
        if page != PAGE_CONTROL:
            return {"changes": "\n".join(lines)}
        old, new = effective(stored, profile), effective(proposed, profile)
        now_writable = writable_keys(profile, self._support, new.control)
        gained = sorted(now_writable - writable_keys(profile, self._support, old.control))
        automated = sorted(key for key in now_writable if automation_writable(profile.settings[key])) \
            if new.allow_automations and not old.allow_automations else []
        if automated:
            label = texts.get(step_field("options", PAGE_CONTROL, OPT_ALLOW_AUTOMATIONS))
            lines.append(f"- {label}: {', '.join(texts.setting(key) for key in automated)}")
        risks = texts.risks(profile.settings[key].write.risk for key in {*gained, *automated})
        return {"changes": "\n".join([*lines, *texts.writable(profile, gained, self._state())]), "risks": risks}

    # ----- the info pages (O2, O6, O17)
    async def async_step_status(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Support, link, profile, verification and locks; what to send for a model we cannot serve yet."""
        if user_input is not None:
            return await self.async_step_init()
        return self._info("status", {"status": self._status(await async_flow_texts(self.hass))})

    async def async_step_write_log(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The last ten writes: local time · setting · old → new · verdict."""
        if user_input is not None:
            return await self.async_step_init()
        runtime, texts = self._runtime(), await async_flow_texts(self.hass)
        log = NO_VALUE if runtime is None else texts.log(
            runtime.ctx.profile, reversed(runtime.shell.snapshot.state.write_log[-_LOG_ROWS:]), runtime.ctx.tz)
        return self._info("write_log", {"log": log})

    async def async_step_notifications(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The blueprints to import and the example dashboard, as the installed version has them (its release tag)."""
        if user_input is not None:
            return await self.async_step_init()
        integration = await async_get_integration(self.hass, DOMAIN)       # the tag is the manifest's version
        return self._info("notifications", _notification_links(str(integration.version)))

    def _info(self, step_id: str, placeholders: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(step_id=step_id, data_schema=probatio.Schema({}),
                                    description_placeholders=placeholders)

    def _status(self, texts: FlowTexts) -> str:
        """A loaded entry's status block; without a runtime, the setup error and what to do."""
        entry, runtime = self.config_entry, self._runtime()
        if runtime is None:
            ours = entry.error_reason_translation_domain == DOMAIN and entry.error_reason_translation_key
            return texts.get(exception_message(ours)) if ours else (entry.reason or NO_VALUE)
        lines = texts.status(runtime.ctx, runtime.shell.snapshot.state, runtime.clock.now())
        if runtime.ctx.support != SupportLevel.FULL:
            lines += ["", texts.option(WHAT_TO_SEND, runtime.ctx.support)]
        return "\n".join(lines)

    # ----- unlock a setting (O8, O18-O20)
    async def async_step_unlock_setting(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The locked settings to choose from (O8)."""
        return await self.async_step_unlock_pick()

    async def async_step_unlock_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose a locked setting (O19); one that is not locked (any more) leads back to the hub (O18)."""
        locked = self._locked()
        if user_input is None:
            fields = {probatio.Required(_SETTING): _select(sorted(locked), SETTING_NAME)} if locked else {}
            return self.async_show_form(step_id="unlock_pick", data_schema=probatio.Schema(fields),
                                        description_placeholders={"locked": str(len(locked))})
        if user_input.get(_SETTING) not in locked:
            return await self.async_step_init()
        self._unlock = user_input[_SETTING]
        return await self._unlock_form()

    async def async_step_unlock_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What happened and which program to check; the submit unlocks the setting (O20)."""
        if user_input is None:
            return await self._unlock_form()
        runtime = self._runtime()
        result = (await runtime.async_run_action(ActionKind.UNLOCK_SETTING, key=self._unlock) if runtime
                  else ActionResult.not_loaded(ActionKind.UNLOCK_SETTING))
        return await self._outcome(result)

    def _locked(self) -> dict[str, LockState]:
        state = self._state()
        return {} if state is None else {key: lock for key, lock in state.locks.items() if lock.kind == LockKind.LOCKED}

    async def _unlock_form(self) -> ConfigFlowResult:
        profile, key, texts = self._profile, self._unlock, await async_flow_texts(self.hass)
        spec, lock = profile.settings[key], self._locked().get(key)
        placeholders = {"setting": texts.setting(key), "program": lcd_program(spec),
                        "reason": NO_VALUE if lock is None else texts.lock_reason(profile, key, str(lock.reason)),
                        "requested": texts.setting_value(spec, None if lock is None else lock.requested, profile),
                        "observed": texts.setting_value(spec, None if lock is None else lock.observed, profile)}
        return self.async_show_form(step_id="unlock_confirm", data_schema=probatio.Schema({}),
                                    description_placeholders=placeholders)

    # ----- reset energy (O9, O21-O22)
    async def async_step_reset_energy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose counters and tick (O21); then reset them through the live runtime (O22)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            counters = frozenset(user_input.get(_COUNTERS) or ())
            if not counters:
                errors[_COUNTERS] = flow_error_key(FlowError.NO_COUNTERS)
            if not user_input.get(_TICK):
                errors[_TICK] = flow_error_key(FlowError.CONSENT_REQUIRED)
            if not errors:
                runtime = self._runtime()
                result = (await runtime.async_run_action(ActionKind.RESET_ENERGY, counters=counters) if runtime
                          else ActionResult.not_loaded(ActionKind.RESET_ENERGY))
                return await self._outcome(result)
        keys = (counter.key for counter in self._profile.energy.counters)
        schema = probatio.Schema({probatio.Optional(_COUNTERS, default=list): _select(keys, ENERGY_COUNTER,
                                                                                         multiple=True),
                                  probatio.Required(_TICK, default=False): BooleanSelector()})
        return self.async_show_form(step_id="reset_energy", data_schema=schema, errors=errors or None)

    # ----- the task actions (O10, O23-O24)
    async def _start(self, action: ActionKind, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A task action picked in the menu: it runs in the progress step (O10)."""
        self._action, self._task = action, None
        return await self.async_step_action_progress()

    # one step per task action of the actions menu (refresh_settings, reprobe_identity, export_settings)
    async_step_refresh_settings = partialmethod(_start, ActionKind.REFRESH_SETTINGS)
    async_step_reprobe_identity = partialmethod(_start, ActionKind.REPROBE_IDENTITY)
    async_step_export_settings = partialmethod(_start, ActionKind.EXPORT_SETTINGS)

    async def async_step_action_progress(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The action runs as the progress task; when it is done the flow moves on to its result (O23)."""
        if self._task is None:
            self._task = self.hass.async_create_task(self._run(self._action), f"{DOMAIN} {self._action}",
                                                     eager_start=False)
        if not self._task.done():
            return self.async_show_progress(step_id="action_progress", progress_action=str(self._action),
                                            progress_task=self._task)
        return self.async_show_progress_done(next_step_id="action_result")

    async def async_step_action_result(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The outcome of the task action, with its values (O24)."""
        reason, placeholders = self._task.result()
        return self.async_abort(reason=reason, description_placeholders=placeholders)

    async def _run(self, action: ActionKind) -> tuple[str, dict[str, str]]:
        """The task: the action through the live runtime, then its outcome key and placeholders."""
        runtime = self._runtime()
        try:
            result = await runtime.async_run_action(action) if runtime else ActionResult.not_loaded(action)
        except Exception:         # a bug behind the action: the owner reads `failed`, the log has the cause
            _LOGGER.exception("The %s action failed", action)
            result = ActionResult(action, Outcome.FAILED, MappingProxyType({_ERROR: str(LinkError.UNKNOWN)}))
        return outcome_key(result), await self._placeholders(result)

    async def _outcome(self, result: ActionResult) -> ConfigFlowResult:
        return self.async_abort(reason=outcome_key(result), description_placeholders=await self._placeholders(result))

    async def _placeholders(self, result: ActionResult) -> dict[str, str]:
        """An outcome's values with the labels in the owner's words: the setting's name, the diagnosis text."""
        values, texts = dict(result.placeholders), await async_flow_texts(self.hass)
        if _SETTING in values:
            values[_SETTING] = texts.setting(values[_SETTING])
        if _ERROR in values:
            entry = self.config_entry
            link = read_entry(entry).link
            values[_DIAGNOSIS] = texts.diagnosis(LinkError(values.pop(_ERROR)), link)
        return values
