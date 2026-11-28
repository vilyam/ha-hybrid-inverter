"""Sensors: values, setting sensors, summaries, energy, directional powers and grid_since, by spec (DEVELOPING §5)."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import InverterCoordinator
from .core.canon import UNRECORDED
from .core.specs import EntitySpec
from .core.types import Platform, Value
from .entity import InverterEntity, platform_entities
from .runtime import InverterConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: InverterConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the entry's sensors."""
    async_add_entities(platform_entities(entry, Platform.SENSOR, InverterSensor))


class InverterSensor(InverterEntity, SensorEntity):
    """A sensor; energy totals are plain sensors fed by the Store-backed snapshot (DEVELOPING §9.1)."""

    _unrecorded_attributes = UNRECORDED[Platform.SENSOR]

    def __init__(self, coordinator: InverterCoordinator, spec: EntitySpec, *, serial: str, device: DeviceInfo) -> None:
        """Take the device class, state class, unit, precision and enum options from the spec."""
        super().__init__(coordinator, spec, serial=serial, device=device)
        self._attr_device_class = spec.device_class
        self._attr_state_class = spec.state_class
        self._attr_native_unit_of_measurement = spec.unit
        self._attr_suggested_display_precision = spec.precision
        if spec.options is not None:
            self._attr_options = list(spec.options)

    @property
    def native_value(self) -> Value | datetime:
        """The value; a timestamp sensor turns the snapshot's wall time into an aware datetime."""
        found = self._value()
        if self.spec.device_class == SensorDeviceClass.TIMESTAMP and isinstance(found, int | float):
            return dt_util.utc_from_timestamp(found)
        return found
