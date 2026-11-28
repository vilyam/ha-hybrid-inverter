"""Control entities on real HA (DEVELOPING §5.4, INV20): levels, the registry's memory, actors and refusals (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_control_entities_follow_the_level(harness: test_setup.HAHarness) -> None:
    """None at monitor, four at owner, twenty at expert; lowered and raised again, they keep their ids and names."""
    await sc.control_entities_follow_the_level(harness)


async def test_writes_are_admitted_by_actor(harness: test_setup.HAHarness) -> None:
    """An admin's write is confirmed; a user's and an automation's are refused with our translations."""
    await sc.writes_are_admitted_by_actor(harness)
