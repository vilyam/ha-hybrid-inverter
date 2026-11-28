"""The fix flow of a locked setting (DEVELOPING §6.14, §11): unlock it once the owner has checked the inverter display.

Home Assistant's confirm step shows the issue's own texts and values; the submit unlocks the setting through the
entry's live runtime. The other issues are informational and have no fix flow.
"""
from __future__ import annotations

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant

from .core.types import ActionKind, Outcome
from .runtime import live_runtime


class UnlockRepairFlow(ConfirmRepairFlow):
    """Unlock one setting: P1 with a loaded runtime, P2 without; closing (P3) leaves the lock and the issue."""

    def __init__(self, entry_id: str, key: str) -> None:
        """The entry and the setting of the `setting_locked` issue."""
        self._entry_id = entry_id
        self._key = key

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Show the issue's confirm form; the submit unlocks the setting, or says the entry is not loaded."""
        if user_input is None:
            return await super().async_step_confirm(None)
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        runtime = None if entry is None else live_runtime(entry)
        result = None if runtime is None else await runtime.async_run_action(ActionKind.UNLOCK_SETTING,
                                                                             key=self._key)
        if result is None or result.outcome == Outcome.NOT_LOADED:
            return self.async_abort(reason=Outcome.NOT_LOADED)
        return self.async_create_entry(data={})


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str,
                                data: dict[str, str | int | float | None] | None) -> RepairsFlow:
    """The fix flow of a `setting_locked` issue, from its data: the entry id and the setting key."""
    return UnlockRepairFlow(str(data["entry_id"]), str(data["key"]))
