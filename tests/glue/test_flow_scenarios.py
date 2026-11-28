"""The flow scenarios on the stub kernel, the INV24 scan of the flow modules, and the flow stubs' semantics.

The scenario table (`scenarios_flows.SCENARIOS`) runs here on the kernel with the runtime and flow stubs, and in CI on
real Home Assistant (tests/ha). The kernel raises Home Assistant's `ValueError` for a progress step that returns
anything but progress or progress-done, so every scenario also checks that rule.
"""
from __future__ import annotations

import ast
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import probatio
import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import NumberSelector, SelectSelector

from custom_components.hybrid_inverter import flow_forms
from custom_components.hybrid_inverter.const import DOMAIN, STORE_KEY
from custom_components.hybrid_inverter.core import tables
from custom_components.hybrid_inverter.core.persist import STORE_MINOR, STORE_VERSION
from custom_components.hybrid_inverter.core.types import FlowError
from tests.glue import scenarios_flows as sc
from tests.glue import stubs_flows
from tests.glue import stubs_kernel

FLOW_MODULES = ("config_flow.py", "options_flow.py", "flow_forms.py", "repairs.py")
UNLOADS = frozenset({"async_unload", "async_unload_platforms", "async_unload_platforms_or_raise", "async_reload",
                     "async_schedule_reload", "async_remove"})


class KernelBench:
    """The scenario bench on the stub kernel: its own config folder, Store files and the stub repairs manager."""

    def __init__(self, hass: stubs_kernel.HomeAssistant, modbus: sc.FakeModbus, ports: sc.Ports) -> None:
        """Bind the instance and the host."""
        self.hass, self.modbus, self.ports = hass, modbus, ports
        self.taken: list[str] = []
        self.expected_errors: list[str] = []

    async def async_add(self, plan: sc.Plan, *, store: Mapping[str, Any] | None = None) -> ConfigEntry:
        """Add and set up a kernel entry; `store` is written to its Store file first."""
        entry = stubs_kernel.ConfigEntry(domain=DOMAIN, title=plan.title, data=plan.data, options=plan.options,
                                      unique_id=plan.unique_id)
        if store is not None:
            key = STORE_KEY.format(entry_id=entry.entry_id)
            path = Path(self.hass.config.path(".storage", key))
            path.parent.mkdir(parents=True, exist_ok=True)
            envelope = {"version": STORE_VERSION, "minor_version": STORE_MINOR, "key": key, "data": dict(store)}
            path.write_text(json.dumps(envelope), encoding="utf-8")
        await self.hass.config_entries.async_add(entry)
        await sc.settle(self)
        return entry

    def repairs(self) -> stubs_flows.RepairsFlowManager:
        """The stub repairs flow manager of the instance."""
        return stubs_flows.repairs_flow_manager(self.hass)


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncIterator[KernelBench]:
    """A kernel instance with the in-memory host; HA is stopped at the end."""
    modbus, ports = sc.new_host()
    hass = stubs_kernel.HomeAssistant(tmp_path)
    with sc.patched(modbus, ports):
        yield KernelBench(hass, modbus, ports)
        if hass.state is CoreState.running:
            await hass.async_stop()


@pytest.mark.parametrize("name", sorted(sc.SCENARIOS))
async def test_scenario(name: str, bench: KernelBench, caplog: pytest.LogCaptureFixture) -> None:
    """Every scenario of the table, on the stubs: it takes exactly the edges it names, each landing on its target,
    the package logs no error but those the scenario provokes, and no flow text misses its label."""
    await sc.run_checked(name, bench, caplog)


def test_the_table_drives_every_flow_edge() -> None:
    """Every edge of the four flow machines is taken by some scenario, and no scenario names another edge."""
    named = {edge for found in sc.SCENARIOS.values() for edge in found.edges}
    assert named == sc.every_edge()


def test_every_flow_error_is_asserted() -> None:
    """Each FlowError key is asserted by some scenario (config errors at the form, options errors at a page)."""
    tree = ast.parse(Path(sc.__file__).read_text(encoding="utf-8"))
    named = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
             and isinstance(node.value, ast.Name) and node.value.id == "FlowError"}
    assert named == {member.name for member in FlowError}


def test_each_scenario_runs_in_one_ci_module() -> None:
    """The machines' subsets (tests/ha: config, reconfigure, options, repairs) partition the table."""
    subsets = [sc.names(prefix) for prefix in "FROP"]
    assert sorted(name for subset in subsets for name in subset) == sorted(sc.SCENARIOS)


def test_a_missing_label_is_caught() -> None:
    """A flow text whose path our files lack is reported, one that exists is not (a self-test of label_misses)."""
    with sc.label_misses() as misses:
        texts = flow_forms.FlowTexts({f"component.{DOMAIN}.selector.risk.options.none": "x"})
        assert texts.option("risk", "none") == "x"
        assert texts.setting("no_such_setting") == sc.MISSING_LABEL
    assert misses == ["selector.setting_name.options.no_such_setting"]


def test_a_setting_value_reads_as_its_sensor_shows_it() -> None:
    """The consent and unlock pages decode a raw as the setting's sensor does: a slug's label, a special raw's label
    (never a plain number), a number with its unit, «—» for none."""
    english = json.loads((Path(flow_forms.__file__).parent / "translations" / "en.json").read_text(encoding="utf-8"))
    flat = {f"component.{DOMAIN}.{'.'.join(path)}": text for path, text in _leaves(english)}
    texts, profile = flow_forms.FlowTexts(flat), sc.plan("smg_m2").profile
    cutoff = profile.settings["back_to_battery_voltage"]                  # a number whose 0 is `full`
    special = english["entity"]["sensor"]["back_to_battery_voltage"]["state_attributes"]["special"]["state"]
    assert texts.setting_value(cutoff, 0, profile) == special[cutoff.special[0]]
    assert texts.setting_value(cutoff, 270, profile) == "27.0 V"
    priority = profile.settings["output_source_priority"]
    assert texts.setting_value(priority, 2, profile) == english["entity"]["sensor"]["output_source_priority"]["state"][
        profile.enums[priority.enum or ""].slug(2)]
    assert texts.setting_value(priority, None, profile) == "—"


def _leaves(tree: Mapping[str, Any], path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], str]]:
    found: list[tuple[tuple[str, ...], str]] = []
    for key, value in tree.items():
        found += _leaves(value, (*path, key)) if isinstance(value, Mapping) else [((*path, key), value)]
    return found


def test_an_unfilled_placeholder_is_caught() -> None:
    """A text that names a placeholder its result does not pass is reported (a self-test of `unfilled`)."""
    page = {"type": "form", "step_id": "write_limits", "errors": {"base": "unknown"}}
    assert sc.unfilled(tables.OPTIONS_FLOW, page) == {"write_spacing_s", "charge_ranges", "budget_table"}
    filled = {**page, "description_placeholders": {"write_spacing_s": "5", "charge_ranges": "—", "budget_table": ""}}
    assert sc.unfilled(tables.OPTIONS_FLOW, filled) == set()
    assert sc.unfilled(tables.CONFIG_FLOW, {"type": "abort", "reason": "already_configured"}) == set()


# ================================================================ INV24: no flow step unloads an entry

def unloads(tree: ast.AST) -> list[tuple[int, str]]:
    """(line, name) of every call that unloads, reloads or removes an entry."""
    return [(node.lineno, name) for node in ast.walk(tree) if isinstance(node, ast.Call)
            and (name := getattr(node.func, "attr", getattr(node.func, "id", None))) in UNLOADS]


def test_no_flow_module_unloads_an_entry() -> None:
    """The flow modules never call an unload (Reconfigure ends with async_update_reload_and_abort, INV24)."""
    folder = sc.ROOT / "custom_components" / "hybrid_inverter"
    found = [f"{name}:{line}: {call}" for name in FLOW_MODULES
             for line, call in unloads(ast.parse((folder / name).read_text(encoding="utf-8")))]
    assert not found, found


def test_the_scan_catches_an_unload() -> None:
    """A planted unload, reload or await of one is reported (a self-test of the scan above)."""
    assert unloads(ast.parse("async def f(hass, e):\n    await hass.config_entries.async_unload(e)"))
    assert unloads(ast.parse("def f(hass, e):\n    hass.config_entries.async_schedule_reload(e)"))
    assert not unloads(ast.parse("def f(self, e):\n    return self.async_update_reload_and_abort(e)"))


# ================================================================ the flow stubs against Home Assistant's lines

def test_selector_semantics() -> None:
    """Number bounds (HA:helpers/selector.py L1531-1546) and select options, single and multiple (L1996-2020)."""
    number = NumberSelector({"min": 1, "max": 247, "mode": "box"})
    assert number(5) == 5.0 and number.config["step"] == 1
    for bad in (0, 248):
        with pytest.raises(probatio.Invalid):
            number(bad)
    single = SelectSelector({"options": ["none", "even"], "translation_key": "parity"})
    assert single("even") == "even" and single.config["multiple"] is False
    with pytest.raises(probatio.Invalid):
        single("odd")
    multiple = SelectSelector({"options": ["a", "b"], "multiple": True})
    assert multiple(["b"]) == ["b"]
    with pytest.raises(probatio.Invalid):
        multiple("a")


async def test_translations_overlay_the_language_on_english() -> None:
    """English first, the language on top (HA:helpers/translation.py L231-286); flattened under the component."""
    hass = stubs_kernel.HomeAssistant()
    english = await stubs_flows.async_get_translations(hass, "en", "selector", [DOMAIN])
    ukrainian = await stubs_flows.async_get_translations(hass, "uk", "selector", [DOMAIN])
    key = f"component.{DOMAIN}.selector.control_level.options.monitor"
    assert english[key] != ukrainian[key] and set(english) <= set(ukrainian)


async def test_confirm_repair_flow_and_its_manager(bench: KernelBench) -> None:
    """Init goes to confirm, which shows the issue's placeholders (HA:components/repairs/issue_handler.py L17-42);
    the manager refuses an issue that is not fixable and deletes a fixed one (L69-113)."""
    hass, manager = bench.hass, bench.repairs()
    entry, _ = await sc.add(bench, "smg_m2")
    ir.async_create_issue(hass, DOMAIN, "plain", config_entry_id=entry.entry_id, is_fixable=False,
                          severity=ir.IssueSeverity.WARNING, translation_key="unsupported_model")
    with pytest.raises(stubs_kernel.UnknownStep):
        await manager.async_init(DOMAIN, context={"issue_id": "plain"})
    ir.async_create_issue(hass, "other", "fixable", is_fixable=True, severity=ir.IssueSeverity.WARNING,
                          translation_key="fixable", translation_placeholders={"value": "1"})
    result = await manager.async_init("other", context={"issue_id": "fixable"})     # no platform: ConfirmRepairFlow
    assert result["step_id"] == "confirm" and result["description_placeholders"] == {"value": "1"}
    assert (await manager.async_configure(result["flow_id"], {}))["type"] == "create_entry"
    assert ir.async_get(hass).async_get_issue("other", "fixable") is None
