"""Rename safety on real Home Assistant (DEVELOPING §5.9): every entity kind renamed in place, energy unchanged (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_rename_every_entity_kind(harness: test_setup.HAHarness) -> None:
    """The entity_id changes in place and the energy total stays exactly the same (==)."""
    await sc.rename_every_entity_kind(harness)
