"""The Store on real Home Assistant (DEVELOPING §9.6) (CI).

A corrupt Store file is staged on the stubs only: hass_storage holds envelopes, not file text.
"""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_store_of_a_newer_major_version_starts_fresh(harness: test_setup.HAHarness) -> None:
    """A newer major version: totals at 0, a warning, no issue of ours."""
    await sc.store_of_a_newer_major_version_starts_fresh(harness)


async def test_energy_reaches_the_store_every_minute(harness: test_setup.HAHarness) -> None:
    """With a poll every 5 s, energy reaches the Store at least once per 65 s."""
    await sc.energy_reaches_the_store_every_minute(harness)


async def test_lock_is_saved_right_after_its_verdict(harness: test_setup.HAHarness) -> None:
    """MISMATCH: the lock is in the Store at once, and its repair is raised."""
    await sc.lock_is_saved_right_after_its_verdict(harness)


async def test_first_write_after_a_reload_keeps_the_spacing(harness: test_setup.HAHarness) -> None:
    """The write spacing survives a reload."""
    await sc.first_write_after_a_reload_keeps_the_spacing(harness)
