"""Entry and device diagnostics (DEVELOPING §13): every section of the core's builder, redacted by its one policy.

A loaded entry adds a fresh raw dump, read through its own shell under the device lock, and its endpoint record; a
block of the dump that got neither a reply nor a refusal, which the core's `raw` section has no label for, is listed
with its link error in `raw_failed` instead. An entry without a runtime gives its entry data and stored identity, with
no I/O.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from .core.diagnostics import build_diagnostics, plain, private_fields, redact
from .extensions import EXTENSIONS
from .core.effects import PortError, TxFailed, TxResult
from .core.issues import IssueSpec, desired_issues
from .core.state import EntryView
from .core.types import LinkError
from .ha_port import endpoint_record
from .runtime import InverterConfigEntry, InverterRuntime, entry_view, live_runtime


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: InverterConfigEntry) -> dict[str, Any]:
    """The entry's diagnostics."""
    return await _async_diagnostics(hass, entry)


async def async_get_device_diagnostics(hass: HomeAssistant, entry: InverterConfigEntry,
                                       device: DeviceEntry) -> dict[str, Any]:
    """The inverter's diagnostics: one device per entry, so the entry's."""
    return await _async_diagnostics(hass, entry)


async def _async_diagnostics(hass: HomeAssistant, entry: InverterConfigEntry) -> dict[str, Any]:
    view = entry_view(entry)
    rt = live_runtime(entry)
    raw: dict[str, TxResult] | None = None
    failed: dict[str, str] = {}
    error: str | None = None
    if rt is None or view is None:
        found = build_diagnostics(None, view, entry.data, entry.options, None, None, (), None)
    else:
        try:
            dump = await rt.shell.async_raw_dump()
        except PortError as err:
            error = str(err.kind)
        else:
            failed = _unanswered(dump)
            raw = {key: result for key, result in dump.items() if key not in failed}
        found = build_diagnostics(rt.shell.snapshot, view, entry.data, entry.options, raw, rt.ctx, _issues(rt, entry),
                                  _endpoint(hass, view))
    found = redact(found, private_fields(EXTENSIONS.transports.values()))
    found["entry"] = {"version": entry.version, "minor_version": entry.minor_version, **found["entry"]}
    if failed:
        found["raw_failed"] = failed
    if error is not None:
        found["read_error"] = error
    return found


def _unanswered(dump: Mapping[str, TxResult]) -> dict[str, str]:
    """The link error of each block of the raw dump that got neither a reply nor a refusal (a silent block)."""
    return {key: str(result.error) for key, result in dump.items()
            if isinstance(result, TxFailed) and result.error != LinkError.REJECTED}


def _issues(rt: InverterRuntime, entry: InverterConfigEntry) -> tuple[IssueSpec, ...]:
    """The desired issue specs of the current snapshot (the debounce states are left as they are)."""
    snap = rt.shell.snapshot
    return desired_issues(snap, rt.issue_states, rt.ctx, entry.entry_id, snap.at)[1]


def _endpoint(hass: HomeAssistant, view: EntryView) -> dict[str, Any]:
    """The endpoint record as values: the quiet gap, the session epoch, the last reply, the timing, the holders."""
    record = endpoint_record(hass, view.link)
    return {"quiet_until_mono": record.quiet_until_mono, "epoch": record.epoch,
            "last_reply_mono": record.last_reply_mono,
            "timing": plain(record.timing), "holders": len(record.holders)}
