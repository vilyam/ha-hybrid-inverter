"""Publish timing on real Home Assistant (INV17, INV19; HA:helpers/update_coordinator.py L435-652) (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_publish_never_moves_the_poll_timer(harness: test_setup.HAHarness) -> None:
    """A write's publish leaves HA's poll timer as it was; listeners run once per poll and once per publish."""
    await sc.publish_never_moves_the_poll_timer(harness)


async def test_publish_after_the_latch_does_nothing(harness: test_setup.HAHarness) -> None:
    """Once quiesce has latched, a publish changes neither the data nor the issues."""
    await sc.publish_after_the_latch_does_nothing(harness)
