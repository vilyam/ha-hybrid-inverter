"""Select controls: a writable enum setting at the control level; the options are the whole enum (DEVELOPING §5.4)."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import InverterCoordinator
from .core.canon import UNRECORDED
from .core.entities import select_options
from .core.specs import EntitySpec
from .core.types import Platform
from .entity import InverterEntity, platform_entities
from .runtime import InverterConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: InverterConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the entry's select controls."""
    async_add_entities(platform_entities(entry, Platform.SELECT, InverterSelect))


class InverterSelect(InverterEntity, SelectEntity):
    """A select control; a current value outside the writable subset still shows."""

    _unrecorded_attributes = UNRECORDED[Platform.SELECT]

    def __init__(self, coordinator: InverterCoordinator, spec: EntitySpec, *, serial: str, device: DeviceInfo) -> None:
        """Offer every slug of the setting's enum."""
        super().__init__(coordinator, spec, serial=serial, device=device)
        self._attr_options = list(select_options(spec, coordinator.runtime.ctx.profile))

    @property
    def current_option(self) -> str | None:
        """The read value's slug."""
        found = self._value()
        return None if found is None else str(found)

    async def async_select_option(self, option: str) -> None:
        """Write the option; a refusal or a failed write raises its translated error."""
        await self.coordinator.runtime.async_write_entity(self.spec, option, self._context)
