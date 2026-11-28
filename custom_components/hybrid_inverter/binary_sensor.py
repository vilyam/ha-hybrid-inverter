"""Binary sensors: link, grid, fault, warning and the profile's flags (DEVELOPING §5.1 step 7)."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import InverterCoordinator
from .core.canon import UNRECORDED
from .core.specs import EntitySpec
from .core.types import Platform
from .entity import InverterEntity, platform_entities
from .runtime import InverterConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: InverterConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the entry's binary sensors."""
    async_add_entities(platform_entities(entry, Platform.BINARY_SENSOR, InverterBinarySensor))


class InverterBinarySensor(InverterEntity, BinarySensorEntity):
    """A binary sensor; None (unknown) while its source is not known."""

    _unrecorded_attributes = UNRECORDED[Platform.BINARY_SENSOR]

    def __init__(self, coordinator: InverterCoordinator, spec: EntitySpec, *, serial: str, device: DeviceInfo) -> None:
        """Take the device class from the spec."""
        super().__init__(coordinator, spec, serial=serial, device=device)
        self._attr_device_class = spec.device_class

    @property
    def is_on(self) -> bool | None:
        """On, off, or unknown."""
        found = self._value()
        return None if found is None else bool(found)
