"""Event entities: grid, fault, warning and setting changes, fired as their snapshot is published (DEVELOPING §9.8)."""
from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import Context, HomeAssistant, callback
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
    """Add the entry's event entities."""
    async_add_entities(platform_entities(entry, Platform.EVENT, InverterEvent))


class InverterEvent(InverterEntity, EventEntity):
    """An event entity: the events of its key in each new snapshot, once per snapshot; nothing is queued."""

    _unrecorded_attributes = UNRECORDED[Platform.EVENT]

    def __init__(self, coordinator: InverterCoordinator, spec: EntitySpec, *, serial: str, device: DeviceInfo) -> None:
        """Declare the spec's event types; the snapshot the entity is created on has fired already."""
        super().__init__(coordinator, spec, serial=serial, device=device)
        self._attr_event_types = list(spec.event_types or ())
        self._fired_seq = coordinator.data.state.seq

    @callback
    def _handle_coordinator_update(self) -> None:
        """Fire the new snapshot's events of this key, each under the context of the user behind it."""
        snap = self.coordinator.data
        if snap.state.seq == self._fired_seq:
            return
        self._fired_seq = snap.state.seq
        for event in snap.events:
            if event.entity_key == self.spec.key:
                self.async_set_context(Context(user_id=event.context_user_id))
                self._trigger_event(event.event_type, dict(event.attributes))
                self.async_write_ha_state()
