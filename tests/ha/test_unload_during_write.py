"""Unload during a write on real Home Assistant (DEVELOPING §7.4, §7.5; INV4) (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_unload_during_a_write(harness: test_setup.HAHarness) -> None:
    """Drain, one verdict, the final save awaited, the entry LOADED again; no exception."""
    await sc.unload_during_a_write(harness)
