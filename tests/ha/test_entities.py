"""Entities on real Home Assistant: the spec list, the default-enabled set, the device, recorder hygiene (CI)."""
from __future__ import annotations

from homeassistant.helpers.entity_platform import async_get_platforms

from custom_components.hybrid_inverter.const import DOMAIN
from custom_components.hybrid_inverter.core.canon import UNRECORDED
from custom_components.hybrid_inverter.core.types import ControlLevel
from tests.glue import scenarios_runtime as sc
from tests.ha import test_setup

harness, hass_config_dir = test_setup.harness, test_setup.hass_config_dir


async def test_setup_on_smg_m1(harness: test_setup.HAHarness) -> None:
    """Entities per DEVELOPING §5.1, the default-enabled set and the device of Model 1."""
    await sc.setup_on_smg_m1(harness)


async def test_setup_on_cvte_6k5(harness: test_setup.HAHarness) -> None:
    """The CVTE entry: experimental_model, and no control entity at any level."""
    await sc.setup_on_cvte_6k5(harness)


async def test_unrecorded_attributes_cover_every_spec(harness: test_setup.HAHarness) -> None:
    """Each platform class keeps its specs' attributes out of the recorder (HA:helpers/entity.py L593-600)."""
    await sc.ready(harness, level=ControlLevel.EXPERT)
    entities = [entity for platform in async_get_platforms(harness.hass, DOMAIN) for entity in platform.entities.values()]
    assert entities
    for entity in entities:
        combined = getattr(type(entity), "_Entity__combined_unrecorded_attributes")
        assert UNRECORDED[entity.spec.platform] <= combined
