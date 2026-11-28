"""Events on real Home Assistant (DEVELOPING §9.8) (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_grid_events_fire_once_per_transition(harness: test_setup.HAHarness) -> None:
    """The first poll fires nothing; one event per transition."""
    await sc.grid_events_fire_once_per_transition(harness)


async def test_events_fire_while_ha_starts(harness: test_setup.HAHarness) -> None:
    """An event produced while HA is starting fires at once."""
    await sc.events_fire_while_ha_starts(harness)


async def test_setting_change_names_the_caller(harness: test_setup.HAHarness) -> None:
    """setting_change carries the caller's user in its context, once per write."""
    await sc.setting_change_names_the_caller(harness)
