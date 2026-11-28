"""The Home Assistant modules the flows import beyond the kernel: selectors, repairs and server-side translations.

Each class mirrors Home Assistant 2026.11.2 where the flows rely on it and cites it as ``HA:<file> L<lines>``:
- ``homeassistant.helpers.selector``: the config validation and the value validation of the five selectors the
  forms use (HA:helpers/selector.py L60-90, L148-166, L557-577, L1473-1546, L1949-2047, L2257-2310);
- ``homeassistant.components.repairs``: ``RepairsFlow`` (HA:components/repairs/models.py L36-108),
  ``ConfirmRepairFlow`` (init goes to confirm, which shows the issue's placeholders; HA:components/repairs/
  issue_handler.py L17-42) and the flow manager (a fixable issue only, the integration's ``repairs`` platform or
  ``ConfirmRepairFlow``, ``flow.data`` from the issue, the issue deleted unless the flow aborts; L45-113);
- ``homeassistant.helpers.translation.async_get_translations``: our own files flattened under
  ``component.<domain>.<category>.``, English first with the language on top (HA:helpers/translation.py L35-46,
  L231-286, L345-400). It is defined here only when ``stubs_runtime.py`` did not define it already;
- ``homeassistant.loader.async_get_integration``: the integration's manifest version (HA:loader.py L1102-1107,
  L1517-1527).

The repairs stubs read the issue registry of ``stubs_runtime.py`` when a flow runs.
"""
from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from typing import Any

import probatio

from tests.glue.stubs_kernel import FlowHandler, FlowManager, FlowResultType, UnknownStep
from tests.support.stubkit import ROOT, module

# =============================================================== homeassistant.helpers.selector


def make_selector_config_schema(schema_dict: dict[Any, Any] | None = None) -> probatio.Schema:
    """A selector's config schema: `read_only` and the selector's own keys; None reads as {} (L148-166)."""
    return probatio.Schema(probatio.All(lambda value: {} if value is None else value,
                                        {probatio.Optional("read_only"): bool, **(schema_dict or {})}))


class Selector:
    """A selector: its validated config, compared by type and config (L60-90)."""

    CONFIG_SCHEMA: Callable[[Any], Any]
    selector_type: str

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        """Validate the config."""
        self.config = self.CONFIG_SCHEMA(config)

    def __eq__(self, other: object) -> bool:
        """Equal selectors have the same type and config."""
        if not isinstance(other, Selector):
            return NotImplemented
        return self.selector_type == other.selector_type and self.config == other.config

    def serialize(self) -> dict[str, Any]:
        """The selector as the frontend receives it."""
        return {"selector": {self.selector_type: self.config}}


class BooleanSelector(Selector):
    """A boolean (L557-577)."""

    selector_type = "boolean"
    CONFIG_SCHEMA = make_selector_config_schema()

    def __call__(self, data: Any) -> bool:
        """Coerce to bool."""
        return probatio.Coerce(bool)(data)


class NumberSelectorMode(StrEnum):
    """How a number is entered."""

    BOX = "box"
    SLIDER = "slider"


def _validate_slider(data: dict[str, Any]) -> dict[str, Any]:
    if "mode" not in data:
        data["mode"] = "slider" if "min" in data and "max" in data else "box"
    if data["mode"] == "slider" and not ("min" in data and "max" in data):
        raise probatio.Invalid("min and max are required in slider mode")
    return data


class NumberSelector(Selector):
    """A number within its bounds; the value is a float (L1473-1546)."""

    selector_type = "number"
    CONFIG_SCHEMA = probatio.All(make_selector_config_schema({
        probatio.Optional("min"): probatio.Coerce(float), probatio.Optional("max"): probatio.Coerce(float),
        probatio.Optional("step", default=1): probatio.Any("any", probatio.All(probatio.Coerce(float),
                                                                               probatio.Range(min=1e-3))),
        probatio.Optional("unit_of_measurement"): str,
        probatio.Optional("mode"): probatio.All(probatio.Coerce(NumberSelectorMode), lambda value: value.value),
        probatio.Optional("translation_key"): str}), _validate_slider)

    def __call__(self, data: Any) -> float:
        """Coerce to float and check the bounds."""
        value: float = probatio.Coerce(float)(data)
        if "min" in self.config and value < self.config["min"]:
            raise probatio.Invalid(f"Value {value} is too small")
        if "max" in self.config and value > self.config["max"]:
            raise probatio.Invalid(f"Value {value} is too large")
        return value


class SelectSelectorMode(StrEnum):
    """How the options are shown."""

    LIST = "list"
    DROPDOWN = "dropdown"


_SELECT_OPTION = probatio.Schema({probatio.Required("value"): str, probatio.Required("label"): str})


class SelectSelector(Selector):
    """One option, or a list of them with `multiple` (L1949-2020)."""

    selector_type = "select"
    CONFIG_SCHEMA = make_selector_config_schema({
        probatio.Required("options"): probatio.All(probatio.Any([str], [_SELECT_OPTION])),
        probatio.Optional("multiple", default=False): bool, probatio.Optional("custom_value", default=False): bool,
        probatio.Optional("mode"): probatio.All(probatio.Coerce(SelectSelectorMode), lambda value: value.value),
        probatio.Optional("translation_key"): str, probatio.Optional("sort", default=False): bool})

    def __call__(self, data: Any) -> Any:
        """A known option (or any text with `custom_value`); a list of them with `multiple`."""
        options = [option if isinstance(option, str) else option["value"] for option in self.config["options"]]
        parent: Any = probatio.In(options)
        if self.config["custom_value"]:
            parent = probatio.Any(parent, str)
        if not self.config["multiple"]:
            return parent(probatio.Schema(str)(data))
        if not isinstance(data, list):
            raise probatio.Invalid("Value should be a list")
        return [parent(probatio.Schema(str)(value)) for value in data]


class SerialPortSelector(Selector):
    """A serial port: any path or URL as text (L2022-2047)."""

    selector_type = "serial_port"
    CONFIG_SCHEMA = make_selector_config_schema({probatio.Optional("extra_recommended_domains"): [str]})

    def __call__(self, data: Any) -> str:
        """A string."""
        return probatio.Schema(str)(data)


class TextSelectorType(StrEnum):
    """The input type of a text field."""

    TEXT = "text"
    PASSWORD = "password"
    URL = "url"


class TextSelector(Selector):
    """A text (L2257-2310)."""

    selector_type = "text"
    CONFIG_SCHEMA = make_selector_config_schema({
        probatio.Optional("multiline", default=False): bool, probatio.Optional("prefix"): str,
        probatio.Optional("suffix"): str,
        probatio.Optional("type"): probatio.All(probatio.Coerce(TextSelectorType), lambda value: value.value),
        probatio.Optional("autocomplete"): str, probatio.Optional("multiple", default=False): bool})

    def __call__(self, data: Any) -> str | list[str]:
        """A string, or a list of them with `multiple`."""
        if not self.config["multiple"]:
            return probatio.Schema(str)(data)
        if not isinstance(data, list):
            raise probatio.Invalid("Value should be a list")
        return [probatio.Schema(str)(value) for value in data]


# the config dicts are TypedDicts in HA: plain dicts at run time
NumberSelectorConfig = SelectSelectorConfig = SerialPortSelectorConfig = dict
TextSelectorConfig = BooleanSelectorConfig = dict

# =============================================================== homeassistant.components.repairs

REPAIRS = "repairs"


class RepairsFlow(FlowHandler):
    """A fix flow; its issue id comes from the context (HA:components/repairs/models.py L36-64)."""

    data: dict[str, str | int | float | None] | None = None

    @property
    def issue_id(self) -> str:
        """The issue this flow fixes."""
        return self.context["issue_id"]


class ConfirmRepairFlow(RepairsFlow):
    """A fix flow without side effects: init goes to confirm, which shows the issue's placeholders (L17-42)."""

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> dict[str, Any]:
        """The first step is the confirm step."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> dict[str, Any]:
        """Create an empty entry on submit; otherwise the form with the issue's placeholders."""
        if user_input is not None:
            return self.async_create_entry(data={})
        from homeassistant.helpers import issue_registry as ir    # stubs_runtime.py; installed before any flow runs

        issue = ir.async_get(self.hass).async_get_issue(self.handler, self.issue_id)
        return self.async_show_form(step_id="confirm", data_schema=probatio.Schema({}),
                                    description_placeholders=None if issue is None else issue.translation_placeholders)


class RepairsFlowManager(FlowManager):
    """The fix flows of fixable issues (HA:components/repairs/issue_handler.py L45-113)."""

    async def async_init(self, handler: str, *, context: dict[str, Any] | None = None,
                         data: Any = None) -> dict[str, Any]:
        """Start a fix flow; the issue id travels in the context and in the init data."""
        context = dict(context or {})
        if "issue_id" in context:
            data = {**(data or {}), "issue_id": context["issue_id"]}
        return await super().async_init(handler, context=context, data=data)

    async def async_create_flow(self, handler_key: str, *, context: dict[str, Any] | None = None,
                                data: Any = None) -> FlowHandler:
        """The integration's fix flow of a fixable issue, else ConfirmRepairFlow; its data is the issue's."""
        from homeassistant.helpers import issue_registry as ir

        issue_id = (context or {})["issue_id"]
        issue = ir.async_get(self.hass).async_get_issue(handler_key, issue_id)
        if issue is None or not issue.is_fixable:
            raise UnknownStep(f"issue id {issue_id} is {'not found' if issue is None else 'not fixable'}")
        try:
            platform = importlib.import_module(f"custom_components.{handler_key}.repairs")
        except ModuleNotFoundError:
            flow: RepairsFlow = ConfirmRepairFlow()
        else:
            flow = await platform.async_create_fix_flow(self.hass, issue_id, issue.data)
        flow.data = issue.data
        return flow

    async def async_finish_flow(self, flow: FlowHandler, result: dict[str, Any]) -> dict[str, Any]:
        """A finished fix deletes its issue; an abort leaves it."""
        from homeassistant.helpers import issue_registry as ir

        if result.get("type") is not FlowResultType.ABORT:
            ir.async_delete_issue(self.hass, flow.handler, flow.context["issue_id"])
        return result


def repairs_flow_manager(hass: Any) -> RepairsFlowManager:
    """The repairs flow manager of `hass` (one per instance)."""
    data = hass.data.setdefault(REPAIRS, {})
    if "flow_manager" not in data:
        data["flow_manager"] = RepairsFlowManager(hass)
    return data["flow_manager"]


# =============================================================== homeassistant.helpers.translation

def _flatten(prefix: str, data: Mapping[str, Any]) -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, Mapping):
            flat.update(_flatten(f"{prefix}{key}.", value))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _strings(domain: str, language: str) -> Mapping[str, Any]:
    path = ROOT / "custom_components" / domain / "translations" / f"{language}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


async def async_get_translations(hass: Any, language: str, category: str, integrations: Iterable[str] | None = None,
                                 config_flow: bool | None = None) -> dict[str, str]:
    """The category's strings of the integrations, flattened; English first, the language on top."""
    found: dict[str, str] = {}
    for domain in integrations or ():
        for lang in dict.fromkeys(("en", language)):
            strings = _strings(domain, lang).get(category)
            if isinstance(strings, Mapping):
                found.update(_flatten(f"component.{domain}.{category}.", strings))
    return found


# =============================================================== homeassistant.loader


class Integration:
    """A custom integration as the loader reads it: its manifest and the manifest's version (L1102-1107)."""

    def __init__(self, domain: str) -> None:
        """Read the integration's manifest."""
        path = ROOT / "custom_components" / domain / "manifest.json"
        self.domain, self.manifest = domain, json.loads(path.read_text(encoding="utf-8"))

    @property
    def version(self) -> str | None:
        """The manifest's version (HA wraps it in an AwesomeVersion, whose text is the same)."""
        return self.manifest.get("version")


async def async_get_integration(hass: Any, domain: str) -> Integration:
    """The integration of a domain (L1517-1527)."""
    return Integration(domain)


# =============================================================== the stub modules

_SELECTORS = module("homeassistant.helpers.selector", Selector=Selector, BooleanSelector=BooleanSelector,
                    BooleanSelectorConfig=BooleanSelectorConfig, NumberSelector=NumberSelector,
                    NumberSelectorConfig=NumberSelectorConfig, NumberSelectorMode=NumberSelectorMode,
                    SelectSelector=SelectSelector, SelectSelectorConfig=SelectSelectorConfig,
                    SelectSelectorMode=SelectSelectorMode, SerialPortSelector=SerialPortSelector,
                    SerialPortSelectorConfig=SerialPortSelectorConfig, TextSelector=TextSelector,
                    TextSelectorConfig=TextSelectorConfig, TextSelectorType=TextSelectorType,
                    make_selector_config_schema=make_selector_config_schema)
_REPAIRS = module("homeassistant.components.repairs", DOMAIN=REPAIRS, RepairsFlow=RepairsFlow,
                  ConfirmRepairFlow=ConfirmRepairFlow, RepairsFlowManager=RepairsFlowManager,
                  RepairsFlowResult=dict, RepairsFlowContext=dict, repairs_flow_manager=repairs_flow_manager)
_LOADER = module("homeassistant.loader", Integration=Integration, async_get_integration=async_get_integration)
_TRANSLATION = "homeassistant.helpers.translation"

MODULES = (_SELECTORS, _REPAIRS, _LOADER, *(() if _TRANSLATION in sys.modules else (
    module(_TRANSLATION, async_get_translations=async_get_translations),)))
