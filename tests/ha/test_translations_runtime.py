"""Translations at runtime on real Home Assistant (INV10, INV16; DEVELOPING §12.4) (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_translations_render_at_runtime(harness: test_setup.HAHarness) -> None:
    """State overrides, event types and exceptions come from our files; every glue error renders a message."""
    await sc.translations_render_at_runtime(harness)
