"""Registry reconciliation (DEVELOPING §5.8, INV20): at setup the entry keeps exactly the entities its specs provide."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er


@callback
def async_reconcile_entities(hass: HomeAssistant, entry: ConfigEntry, wanted: frozenset[tuple[str, str]]) -> int:
    """Remove the entry's registry entries whose (domain, unique_id) is not wanted; return how many went."""
    # a removed entry keeps its entity_id, name and options in HA's deleted-entity memory, so a later entry with the
    # same (domain, platform, unique_id) takes them back (HA:helpers/entity_registry.py L1685-1708, L1812-1858)
    registry = er.async_get(hass)
    stale = [found.entity_id for found in er.async_entries_for_config_entry(registry, entry.entry_id)
             if (found.domain, found.unique_id) not in wanted]
    for entity_id in stale:
        registry.async_remove(entity_id)
    return len(stale)
