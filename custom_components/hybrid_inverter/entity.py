"""The spec-driven entity: every view is a pure function of the coordinator's snapshot (DEVELOPING §5, INV9, INV11).

No entity defines an add or remove hook: the coordinator entity subscribes itself, and the event entities fire
their snapshot's events when the coordinator notifies them.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import InverterCoordinator
from .core.entities import attributes, is_available, value
from .core.specs import EntitySpec
from .core.types import Category, Platform, Value
from .runtime import InverterConfigEntry

_CATEGORIES: Mapping[Category, EntityCategory | None] = {
    Category.PRIMARY: None, Category.CONFIG: EntityCategory.CONFIG, Category.DIAGNOSTIC: EntityCategory.DIAGNOSTIC}


class InverterEntity(CoordinatorEntity[InverterCoordinator]):
    """One entity of an inverter, as its spec describes it."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: InverterCoordinator, spec: EntitySpec, *, serial: str, device: DeviceInfo) -> None:
        """Name, identify and classify the entity from its spec; the device is the entry's inverter."""
        super().__init__(coordinator)
        self.spec = spec
        self._attr_unique_id = f"{serial}_{spec.key}"
        self._attr_translation_key = spec.key
        self._attr_device_info = device
        self._attr_entity_category = _CATEGORIES[spec.category]
        self._attr_entity_registry_enabled_default = spec.enabled_default

    @property
    def available(self) -> bool:
        """Available while the spec's availability rule holds on the snapshot."""
        return is_available(self.spec, self.coordinator.data, self.coordinator.runtime.ctx)

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """The spec's attributes on the snapshot: values and slugs only."""
        return attributes(self.spec, self.coordinator.data, self.coordinator.runtime.ctx)

    def _value(self) -> Value:
        """The spec's value on the snapshot."""
        return value(self.spec, self.coordinator.data, self.coordinator.runtime.ctx)


def platform_entities[E: InverterEntity](entry: InverterConfigEntry, platform: Platform, cls: type[E]) -> list[E]:
    """The entry's entities of one platform: one per spec of that platform."""
    rt = entry.runtime_data
    return [cls(rt.coordinator, spec, serial=rt.ctx.serial, device=rt.device_info)
            for spec in rt.specs if spec.platform == platform]
