"""The entry's Store (DEVELOPING §9.6): 0-s delayed saves while it runs, one awaited final save at unload and stop."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import STORE_KEY
from .core.persist import STORE_MINOR, STORE_VERSION, Persisted

_LOGGER = logging.getLogger(__name__)


class StatePersistence:
    """The single source of truth for energy, the grid record, locks, the budget and the write log of one entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Open the entry's Store (HA:helpers/storage.py L295-345)."""
        self._store: Store[Persisted] = Store(hass, STORE_VERSION, STORE_KEY.format(entry_id=entry_id),
                                              minor_version=STORE_MINOR, atomic_writes=True)

    async def async_load(self) -> Any:
        """The stored content, or None: missing, corrupt (HA moves it aside), newer or unreadable; never raises."""
        try:
            return await self._store.async_load()
        except HomeAssistantError as err:      # UnsupportedStorageVersionError included (HA:helpers/storage.py L490-494)
            _LOGGER.warning("Starting from a fresh state: %s cannot be read (%s)", self._store.key, err)
            return None

    def save(self, data_func: Callable[[], Persisted]) -> None:
        """Save with HA's 0-s delayed save; `data_func` builds the content when the write runs."""
        self._store.async_delay_save(data_func, 0)

    async def async_save_final(self, data: Persisted) -> None:
        """The runtime's last save, awaited (unload and the stop job)."""
        await self._store.async_save(data)

    async def async_remove(self) -> None:
        """Delete the Store file (the entry is removed)."""
        await self._store.async_remove()
