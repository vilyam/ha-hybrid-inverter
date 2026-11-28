"""Reconfigure on real Home Assistant (CI): the RECONFIGURE_FLOW scenarios of the flow table."""
from __future__ import annotations

import pytest

from tests.glue import scenarios_flows as sc
from tests.ha.test_config_flow import HaBench, flow_bench, hass_config_dir

__all__ = ["flow_bench", "hass_config_dir"]  # the shared bench fixtures


@pytest.mark.parametrize("name", sc.names("R"))
async def test_reconfigure(name: str, flow_bench: HaBench, caplog: pytest.LogCaptureFixture) -> None:
    """Every RECONFIGURE_FLOW scenario, on Home Assistant."""
    await sc.run_checked(name, flow_bench, caplog)
