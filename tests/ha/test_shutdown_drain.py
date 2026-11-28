"""HA stop during a write on real Home Assistant (DEVELOPING §7.4, §7.5; HA:core.py L1210-1268) (CI)."""
from __future__ import annotations

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_stop_during_a_write(harness: test_setup.HAHarness) -> None:
    """The stage-1 job drains the write; its verdict is in the saved Store."""
    await sc.stop_during_a_write(harness)


async def test_stop_with_the_job_blocked(harness: test_setup.HAHarness) -> None:
    """Stage 1 times out: stage 2 cancels the write, UNCONFIRMED + lock, written at HA's final write."""
    await sc.stop_with_the_job_blocked(harness)
