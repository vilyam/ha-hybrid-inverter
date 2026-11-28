"""Setup scenarios on real Home Assistant (pytest-homeassistant, CI), and the harness every tests/ha module binds.

The scenarios are the table of tests/glue/scenarios_runtime.py, which the stub kernel runs locally. Here they run on
pytest-homeassistant: the device is the conftest's in-memory Modbus connection (`mock_connection`, patched into
ha_port by `mock_get_unit`), the Store is `hass_storage`, and the runtime's clock is a fake one.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from modbus_connection.mock import MockModbusConnection, MockModbusUnit

from custom_components.hybrid_inverter.const import STORE_KEY
from custom_components.hybrid_inverter.core.state import LinkSpec
from tests.glue import scenarios_runtime as sc
from tests.support.fake_clock import FakeClock


class HAHarness:
    """The scenario harness on pytest-homeassistant."""

    def __init__(self, hass: HomeAssistant, clock: FakeClock, connection: MockModbusConnection,
                 entry_factory: Callable[..., Any], storage: dict[str, Any]) -> None:
        """Bind the instance, the runtime's clock, the device connection, the entry factory and the Store mock."""
        self.hass, self.clock = hass, clock
        self._connection, self._entry_factory, self._storage = connection, entry_factory, storage

    def unit(self, link: LinkSpec) -> MockModbusUnit:
        """The device behind a link: the shared mock connection's unit."""
        return self._connection.for_unit(link.device_id)

    async def async_add(self, data: Mapping[str, Any], options: Mapping[str, Any], *, unique_id: str, title: str,
                        store: Mapping[str, Any] | None = None) -> ConfigEntry:
        """Add a MockConfigEntry and set it up; `store` is put into hass_storage first."""
        entry = self._entry_factory(data=dict(data), options=dict(options), unique_id=unique_id, title=title)
        if store is not None:
            key = STORE_KEY.format(entry_id=entry.entry_id)
            self._storage[key] = {**store, "key": key}
        entry.add_to_hass(self.hass)
        await self.hass.config_entries.async_setup(entry.entry_id)
        await sc.settle(self)
        return entry

    def stored(self, entry_id: str) -> dict[str, Any] | None:
        """The entry's Store data in hass_storage, or None."""
        envelope = self._storage.get(STORE_KEY.format(entry_id=entry_id))
        return None if envelope is None else envelope["data"]

    async def async_user(self, *, admin: bool, system: bool = False) -> str:
        """A new user, an administrator or not; `system`: a system-generated one, as the Supervisor's."""
        group_ids = [GROUP_ID_ADMIN if admin else GROUP_ID_USER]
        create = self.hass.auth.async_create_system_user if system else self.hass.auth.async_create_user
        user = await create("person", group_ids=group_ids)
        return user.id

    async def async_call(self, entity_id: str, service: str, data: Mapping[str, Any], *, user_id: str | None) -> None:
        """A blocking entity service call under the user's context."""
        await self.hass.services.async_call(entity_id.partition(".")[0], service, {"entity_id": entity_id, **data},
                                            blocking=True, context=Context(user_id=user_id))

    async def async_stop(self, *, stage_1_timeout: float | None = None) -> None:
        """Stop Home Assistant; a scenario may shorten stage 1 (HA:core.py L113)."""
        with patch("homeassistant.core.STOPPING_STAGE_SHUTDOWN_TIMEOUT", stage_1_timeout or 20):
            await self.hass.async_stop()


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """A configuration folder of the test's own: the settings exports stay in it."""
    return hass_tmp_config_dir


@pytest.fixture
async def harness(hass: HomeAssistant, mock_connection: MockModbusConnection, mock_get_unit: None,
                  entry_factory: Callable[..., Any], hass_storage: dict[str, Any]) -> AsyncIterator[HAHarness]:
    """The harness; the runtime's clock is a fake one."""
    clock = FakeClock()
    with patch("custom_components.hybrid_inverter.SystemClock", return_value=clock):
        yield HAHarness(hass, clock, mock_connection, entry_factory, hass_storage)


async def test_setup_with_a_silent_device(harness: HAHarness) -> None:
    """LOADED; link off; live values unavailable; energy available; link_down after 10 min."""
    await sc.setup_with_a_silent_device(harness)


async def test_entry_added_for_diagnostics(harness: HAHarness) -> None:
    """Diagnostics-only: link only, the identity group polled, unsupported_model, a raw dump of every block."""
    await sc.entry_added_for_diagnostics(harness)


async def test_endpoint_timing_follows_its_holders(harness: HAHarness) -> None:
    """One timing per endpoint while held; a deleted entry's timing never outlives it."""
    await sc.endpoint_timing_follows_its_holders(harness)


async def test_dead_unit_on_a_live_bus_is_never_recycled(harness: HAHarness) -> None:
    """A silent unit next to an answering one: down, never recycled."""
    await sc.dead_unit_on_a_live_bus_is_never_recycled(harness)
