"""Stale runtimes on real Home Assistant (INV19; DEVELOPING §7.4, §7.5) (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_unload_with_a_poll_mid_request(harness: test_setup.HAHarness) -> None:
    """A poll on the wire at the unload: no Store write after the final one, no reconcile after the latch."""
    await sc.unload_with_a_poll_mid_request(harness)


async def test_unload_with_a_poll_queued_behind_a_write(harness: test_setup.HAHarness) -> None:
    """A poll queued behind a write at the latch returns the last snapshot; nothing is saved after the final."""
    await sc.unload_with_a_poll_queued_behind_a_write(harness)


async def test_flow_steps_reach_the_current_runtime(harness: test_setup.HAHarness) -> None:
    """After a reload a flow reaches the new runtime; after an unload, none."""
    await sc.flow_steps_reach_the_current_runtime(harness)
