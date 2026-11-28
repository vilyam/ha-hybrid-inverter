"""Number controls: a writable numeric setting at the control level; bounds are the guard's (DEVELOPING §5.4, §8.4)."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import InverterCoordinator
from .core.canon import UNRECORDED
from .core.entities import number_bounds
from .core.specs import EntitySpec
from .core.types import Platform
from .entity import InverterEntity, platform_entities
from .runtime import InverterConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: InverterConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the entry's number controls."""
    async_add_entities(platform_entities(entry, Platform.NUMBER, InverterNumber))


class InverterNumber(InverterEntity, NumberEntity):
    """A number control in box mode; its value is always the read one, never an optimistic one."""

    _unrecorded_attributes = UNRECORDED[Platform.NUMBER]
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: InverterCoordinator, spec: EntitySpec, *, serial: str, device: DeviceInfo) -> None:
        """Take the device class and unit from the spec."""
        super().__init__(coordinator, spec, serial=serial, device=device)
        self._attr_device_class = spec.device_class
        self._attr_native_unit_of_measurement = spec.unit

    @property
    def native_value(self) -> float | None:
        """The read value."""
        found = self._value()
        return None if found is None else float(found)

    @property
    def native_min_value(self) -> float:
        """The lowest value the guard admits now."""
        return self._bounds()[0]

    @property
    def native_max_value(self) -> float:
        """The highest value the guard admits now."""
        return self._bounds()[1]

    @property
    def native_step(self) -> float:
        """The setting's step."""
        return self._bounds()[2]

    async def async_set_native_value(self, value: float) -> None:
        """Write the value; a refusal or a failed write raises its translated error."""
        await self.coordinator.runtime.async_write_entity(self.spec, value, self._context)

    def _bounds(self) -> tuple[float, float, float]:
        return number_bounds(self.spec, self.coordinator.data, self.coordinator.runtime.ctx)
