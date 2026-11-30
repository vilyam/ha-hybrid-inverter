"""Diagnostics on real HA (DEVELOPING §13) (CI): redaction, the raw dump, the endpoint record, the download."""
from __future__ import annotations

from typing import Any

from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry

from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_diagnostics_redact_and_show_the_endpoint(harness: test_setup.HAHarness) -> None:
    """The serial masked, the host hidden, the raw dump read under the device lock, the endpoint's values."""
    await sc.diagnostics_redact_and_show_the_endpoint(harness)


async def test_diagnostics_list_a_silent_block_beside_the_raw_dump(harness: test_setup.HAHarness) -> None:
    """A block that times out is listed in raw_failed with its link error; the raw dump goes on past it."""
    await sc.diagnostics_list_a_silent_block_beside_the_raw_dump(harness)


async def test_the_download_serves_the_redacted_file(harness: test_setup.HAHarness, hass_client: Any) -> None:
    """HA's diagnostics download finds our platform and serves the redacted sections."""
    entry, found = await sc.ready(harness, "smg_m1")
    data = await get_diagnostics_for_config_entry(harness.hass, hass_client, entry)
    assert {"entry", "profile", "identity", "link", "blocks", "values", "writes", "raw"} <= set(data)
    assert found.unique_id not in str(data)
