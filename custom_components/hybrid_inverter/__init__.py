"""Hybrid Inverter (Local): set up, unload and remove one inverter entry; wiring only (DEVELOPING §7.5).

Why it exists: local, safe-to-write control of inverter families nobody covered (SMG-II class, CVTE 3KU), on
Home Assistant's own shared Modbus connection. A new inverter is a JSON profile, not code (DEVELOPING §0).

Setup never fails for a device reason: an inverter that is off or unreachable loads, and its snapshot says the link
is down. It fails, translated, only for damaged entry data, a damaged catalogue, a profile the catalogue no longer
has, and a port that is open with other line settings.
"""
from __future__ import annotations

import asyncio
import shutil
from datetime import timedelta
from functools import partial

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import Event, HassJob, HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import translation
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PLATFORMS
from .coordinator import InverterCoordinator
from .core.catalogue import profile_of
from .core.entities import build_specs, wanted_registry
from .core.entry import EntryError, link_timing, make_ctx
from .core.i18n import DEVICE_KEY, SETUP_CATALOGUE_INVALID, SETUP_INVALID_ENTRY, SETUP_PROFILE_MISSING
from .core.identity import resolve_pinned
from .core.ops import CORE_OPS
from .core.options import effective
from .core.persist import Persisted, bootstrap, from_json
from .core.profile import Catalogue, CatalogueError, Profile
from .core.state import EntryView
from .core.types import SupportLevel
from .extensions import EXTENSIONS
from .ha_port import async_open_port, hold_endpoint
from .registry import async_reconcile_entities
from .runtime import InverterConfigEntry, InverterRuntime, async_catalogue, export_folder, ha_error, read_entry
from .shell.clock import SystemClock
from .shell.device import DeviceShell
from .store import StatePersistence



async def async_setup_entry(hass: HomeAssistant, entry: InverterConfigEntry) -> None:
    """Set up one inverter: the profile, the endpoint, the shell and its Store, the registry, then the platforms."""
    catalogue = await _async_catalogue(hass)
    view = _view(entry)
    profile, support = _profile(catalogue, view)
    options = effective(entry.options, profile)
    endpoint, timing = hold_endpoint(hass, entry, view.link, link_timing(profile, view.link.transport))
    ctx = make_ctx(profile, support, view, options, timing, dt_util.get_default_time_zone(),
                   EXTENSIONS.transport_of(view.link).opening_s)
    port = await async_open_port(hass, entry, view.link, EXTENSIONS.engines[profile.engine], timing)
    clock = SystemClock(ctx.tz)
    persistence = StatePersistence(hass, entry.entry_id)
    now = clock.now()
    state = bootstrap(from_json(await persistence.async_load()), ctx, view.identity, now, clock.local_day(now.wall))
    specs = build_specs(profile, support, options.control, view.facts)
    async_reconcile_entities(hass, entry, wanted_registry(specs, ctx.serial))       # before the platforms (§5.8)
    await translation.async_get_translations(hass, hass.config.language, "entity", {DOMAIN})   # the issue labels
    coordinator = InverterCoordinator(hass, entry, update_interval=timedelta(seconds=options.live_interval_s))
    shell = DeviceShell(ops=CORE_OPS, ctx=ctx, port=port, clock=clock, sink=coordinator, initial=state,
                        spawn=partial(entry.async_create_background_task, hass), endpoint=endpoint)
    runtime = InverterRuntime(catalogue=catalogue, ctx=ctx, shell=shell, coordinator=coordinator,
                              persistence=persistence, specs=specs, device_info=_device(view, profile),
                              issue_states={}, clock=clock)
    entry.runtime_data = runtime
    await coordinator.async_config_entry_first_refresh()       # never fails: a silent device shows as link down
    entry.async_on_unload(hass.async_add_shutdown_job(HassJob(partial(_async_stop, hass, runtime), f"{DOMAIN} stop")))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: InverterConfigEntry) -> None:
    """Latch and drain the shell, unload the platforms, then the runtime's last save."""
    runtime = entry.runtime_data
    final = await runtime.shell.async_quiesce(runtime.ctx.profile.timing.stop_grace_s)
    try:
        await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    finally:
        await runtime.persistence.async_save_final(final)


async def async_remove_entry(hass: HomeAssistant, entry: InverterConfigEntry) -> None:
    """Delete the entry's Store and its folder of settings exports."""
    await StatePersistence(hass, entry.entry_id).async_remove()
    await hass.async_add_executor_job(partial(shutil.rmtree, export_folder(hass, entry.entry_id), ignore_errors=True))


async def _async_stop(hass: HomeAssistant, runtime: InverterRuntime) -> None:
    """HA stop, stage 1: latch and drain while HA still runs, then the final save (HA:core.py L1210-1226)."""
    try:
        final = await runtime.shell.async_quiesce(runtime.ctx.profile.timing.stop_grace_s)
    except asyncio.CancelledError:
        # the stage timed out: stage 2 cancels what still runs, and HA's final write saves what that commits
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_FINAL_WRITE, partial(_async_final_write, runtime))
        raise
    await runtime.persistence.async_save_final(final)


async def _async_final_write(runtime: InverterRuntime, _event: Event) -> None:
    """Save the runtime's last committed state at HA's final write."""
    await runtime.persistence.async_save_final(_last_state(runtime))


def _last_state(runtime: InverterRuntime) -> Persisted:
    """The Store content of the shell's last committed state."""
    return CORE_OPS.to_persisted(runtime.shell.snapshot.state, runtime.clock.now())


async def _async_catalogue(hass: HomeAssistant) -> Catalogue:
    try:
        return await async_catalogue(hass)
    except CatalogueError as err:
        raise ha_error(ConfigEntryError, SETUP_CATALOGUE_INVALID) from err


def _view(entry: InverterConfigEntry) -> EntryView:
    """The entry's data, parsed; the serial is the entry's unique id."""
    try:
        return read_entry(entry)
    except EntryError as err:
        raise ha_error(ConfigEntryError, SETUP_INVALID_ENTRY) from err


def _profile(catalogue: Catalogue, view: EntryView) -> tuple[Profile, SupportLevel]:
    """The pinned profile and its support; an entry added for diagnostics runs on its family view (DEVELOPING §4.6)."""
    resolution = resolve_pinned(catalogue, view.family_id, view.profile_id, view.identity)
    profile = None if resolution is None else profile_of(catalogue, resolution.profile_id or view.family_id)
    if resolution is None or profile is None:
        raise ha_error(ConfigEntryError, SETUP_PROFILE_MISSING)
    return profile, resolution.support


def _device(view: EntryView, profile: Profile) -> DeviceInfo:
    """The inverter's device card; the profile's names may hold identity placeholders (DEVELOPING §5.7)."""
    naming = profile.naming.filled(view.identity.flat())
    return DeviceInfo(identifiers={(DOMAIN, view.unique_id)}, manufacturer=naming.manufacturer, model=naming.model,
                      model_id=naming.model_id, serial_number=view.unique_id, translation_key=DEVICE_KEY)
