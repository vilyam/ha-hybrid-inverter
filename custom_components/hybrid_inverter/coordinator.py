"""The coordinator: HA's poll timer drives the shell, and it is the shell's effect sink (DEVELOPING §3.9, §7.5, INV17).

A poll's snapshot reaches the listeners through the coordinator's own refresh; a snapshot the shell commits outside
a poll is published by assigning the data and notifying the listeners, which never re-arms the poll timer. After
every refresh and every publish the repair issues are reconciled with the snapshot (INV5), until quiesce latches
(INV19).
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN
from .core.i18n import entity_name
from .core.issues import desired_issues
from .core.persist import Persisted
from .core.state import Snapshot
from .core.types import Platform

if TYPE_CHECKING:
    from .runtime import InverterConfigEntry, InverterRuntime

_LOGGER = logging.getLogger(__name__)
_LEVELS = logging.getLevelNamesMapping()
_SETTING = "setting"                # the placeholder that names a setting (rendered from our own translations)


class InverterCoordinator(DataUpdateCoordinator[Snapshot]):
    """One entry's poll timer and effect sink (implements shell.device.EffectSink)."""

    config_entry: InverterConfigEntry

    def __init__(self, hass: HomeAssistant, entry: InverterConfigEntry, *, update_interval: timedelta) -> None:
        """Poll every `update_interval`, counted from the end of the previous poll."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=update_interval)

    @property
    def runtime(self) -> InverterRuntime:
        """The entry's runtime (set before the first refresh)."""
        return self.config_entry.runtime_data

    async def _async_update_data(self) -> Snapshot:
        """One poll cycle of the shell; it never raises, so a silent device only shows in the snapshot."""
        return await self.runtime.shell.async_poll_cycle()

    @callback
    def _async_refresh_finished(self) -> None:
        """Reconcile the repair issues after a poll; nothing once quiesce has latched."""
        self._async_reconcile()

    @callback
    def publish(self, snapshot: Snapshot) -> None:
        """Publish a snapshot committed outside a poll: data, listeners, issues; never a timer re-arm."""
        if self.runtime.shell.closing:
            return
        self.data = snapshot
        self.async_update_listeners()
        self._async_reconcile()

    def log(self, level: str, code: str, params: Mapping[str, Any]) -> None:
        """Log a reducer's developer-facing line by its code, after the entry's title (several inverters log)."""
        _LOGGER.log(_LEVELS.get(level.upper(), logging.INFO), "%s: %s %s", self.config_entry.title, code, dict(params))

    def save(self, data_func: Callable[[], Persisted]) -> None:
        """Save the state with a 0-s delayed save."""
        self.runtime.persistence.save(data_func)

    @callback
    def _async_reconcile(self) -> None:
        """Make the entry's issues exactly the desired ones of the current snapshot (DEVELOPING §11, INV5)."""
        rt = self.runtime
        if rt.shell.closing:
            return
        entry_id, snap = self.config_entry.entry_id, self.data
        states, desired = desired_issues(snap, rt.issue_states, rt.ctx, entry_id, snap.at)
        rt.issue_states = dict(states)
        with ir.async_refresh_issues(self.hass, DOMAIN, config_entry_id=entry_id):
            for spec in desired:
                ir.async_create_issue(self.hass, DOMAIN, spec.issue_id, config_entry_id=entry_id,
                                      data=dict(spec.data) or None, is_fixable=spec.fixable, is_persistent=False,
                                      severity=ir.IssueSeverity(spec.severity), translation_key=spec.translation_key,
                                      translation_placeholders=self._labelled(spec.placeholders))

    def _labelled(self, placeholders: Mapping[str, str]) -> dict[str, str]:
        """The issue's values, a setting key replaced by its name in HA's language (DEVELOPING §11, §12.4)."""
        found = dict(placeholders)
        if (key := found.get(_SETTING)) is not None:
            names = translation.async_get_cached_translations(self.hass, self.hass.config.language, "entity", DOMAIN)
            found[_SETTING] = names.get(f"component.{DOMAIN}.{entity_name(Platform.SENSOR, key)}", key)
        return found
