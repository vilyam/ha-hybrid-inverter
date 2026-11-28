"""Switch controls: a writable on/off setting at the control level (DEVELOPING §5.4)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .core.canon import UNRECORDED
from .core.types import Platform
from .entity import InverterEntity, platform_entities
from .runtime import InverterConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: InverterConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the entry's switch controls."""
    async_add_entities(platform_entities(entry, Platform.SWITCH, InverterSwitch))


class InverterSwitch(InverterEntity, SwitchEntity):
    """A switch control; its state is always the read one."""

    _unrecorded_attributes = UNRECORDED[Platform.SWITCH]

    @property
    def is_on(self) -> bool | None:
        """On, off, or unknown."""
        found = self._value()
        return None if found is None else bool(found)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Write on; a refusal or a failed write raises its translated error."""
        await self.coordinator.runtime.async_write_entity(self.spec, True, self._context)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Write off; a refusal or a failed write raises its translated error."""
        await self.coordinator.runtime.async_write_entity(self.spec, False, self._context)
