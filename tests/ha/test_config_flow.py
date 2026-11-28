"""The config flow on real Home Assistant (CI): the CONFIG_FLOW scenarios of tests/glue/scenarios_flows.py.

This module also holds the bench the four flow modules of tests/ha share: pytest-homeassistant's instance (custom
integrations enabled by its `hass` fixture) on a temporary config folder, `MockConfigEntry` entries from
`entry_factory`, the Store through `hass_storage`, and Home Assistant's own repairs flow manager.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.hybrid_inverter.const import STORE_KEY
from custom_components.hybrid_inverter.core.persist import STORE_MINOR, STORE_VERSION
from tests.glue import scenarios_flows as sc


class HaBench:
    """The scenario bench on Home Assistant."""

    def __init__(self, hass: HomeAssistant, storage: dict[str, Any], entries: Callable[..., ConfigEntry],
                 modbus: sc.FakeModbus, ports: sc.Ports) -> None:
        """Bind the instance, its mocked storage, the entry factory and the host."""
        self.hass, self.modbus, self.ports = hass, modbus, ports
        self._storage, self._entries = storage, entries
        self.taken: list[str] = []
        self.expected_errors: list[str] = []

    async def async_add(self, plan: sc.Plan, *, store: Mapping[str, Any] | None = None) -> ConfigEntry:
        """Add a MockConfigEntry and set it up; `store` goes into its Store first."""
        entry = self._entries(data=plan.data, options=plan.options, unique_id=plan.unique_id, title=plan.title)
        entry.add_to_hass(self.hass)
        if store is not None:
            key = STORE_KEY.format(entry_id=entry.entry_id)
            self._storage[key] = {"version": STORE_VERSION, "minor_version": STORE_MINOR, "key": key,
                                  "data": dict(store)}
        await self.hass.config_entries.async_setup(entry.entry_id)
        await sc.settle(self)
        return entry

    def repairs(self) -> Any:
        """Home Assistant's repairs flow manager."""
        return repairs_flow_manager(self.hass)


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """A temporary config folder: an export action writes under it."""
    return hass_tmp_config_dir


@pytest.fixture
async def flow_bench(hass: HomeAssistant, hass_storage: dict[str, Any],
                     entry_factory: Callable[..., ConfigEntry]) -> AsyncIterator[HaBench]:
    """The bench, with the repairs integration set up and the in-memory host behind ha_port."""
    assert await async_setup_component(hass, "repairs", {})
    modbus, ports = sc.new_host()
    with sc.patched(modbus, ports):
        yield HaBench(hass, hass_storage, entry_factory, modbus, ports)


@pytest.mark.parametrize("name", sc.names("F"))
async def test_config_flow(name: str, flow_bench: HaBench, caplog: pytest.LogCaptureFixture) -> None:
    """Every CONFIG_FLOW scenario, on Home Assistant."""
    await sc.run_checked(name, flow_bench, caplog)
