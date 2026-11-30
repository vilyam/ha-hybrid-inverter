"""The runtime scenario table: one set of scenarios, run on the stub kernel locally and on real HA in CI.

A scenario takes a `Harness`: Home Assistant, the runtime's fake clock, the in-memory device behind a link, the
entry's Store, users and service calls, the few things that differ between the stubs and pytest-homeassistant.
Everything else goes through Home Assistant's own API (the state machine, the registries, the config entry manager),
so the stubs and real HA answer the same questions. The inverters are the register fixtures, identified and resolved
by the core exactly as the config flow does it; time moves only when a scenario advances the fake clock.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from modbus_connection import ModbusTimeoutError
from modbus_connection.mock import MockModbusUnit

from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter import diagnostics
from custom_components.hybrid_inverter.const import DOMAIN
from custom_components.hybrid_inverter.core.canon import SERIAL
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, profile_of
from custom_components.hybrid_inverter.core.entities import build_specs, wanted_registry
from custom_components.hybrid_inverter.core.entry import entry_data
from custom_components.hybrid_inverter.core.guard import writable_keys
from custom_components.hybrid_inverter.core.i18n import STATIC_KEYS
from custom_components.hybrid_inverter.core.identity import classify, resolve
from custom_components.hybrid_inverter.core.keys import OPT_CONTROL_LEVEL, OPT_LIVE_INTERVAL_S
from custom_components.hybrid_inverter.core.options import defaults
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile
from custom_components.hybrid_inverter.core.state import Identity, InstallFacts, ReadingKind
from custom_components.hybrid_inverter.core.types import ControlLevel, Platform, SupportLevel
from custom_components.hybrid_inverter.runtime import InverterRuntime, ha_error, live_runtime
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from tests.support.fake_clock import FakeClock
from tests.support.links import rtu_over_tcp_link, serial_link

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
PROFILES = ROOT / "custom_components" / "hybrid_inverter" / "profiles"
PORT = "/dev/ttyUSB7"
CONTROLS = (Platform.NUMBER, Platform.SELECT, Platform.SWITCH)
PRIORITY = "output_source_priority"          # Model 2: a verified select of the control tier


class Harness(Protocol):
    """What a scenario needs from its Home Assistant."""

    hass: Any
    clock: FakeClock

    def unit(self, link: Link) -> MockModbusUnit:
        """The in-memory device behind a link (its unit id on its endpoint)."""

    async def async_add(self, data: Mapping[str, Any], options: Mapping[str, Any], *, unique_id: str, title: str,
                        store: Mapping[str, Any] | None = None) -> ConfigEntry:
        """Add an entry of our domain and set it up; `store` is a Store envelope put in place first."""

    def stored(self, entry_id: str) -> dict[str, Any] | None:
        """The entry's Store content (the envelope's data), or None."""

    async def async_user(self, *, admin: bool, system: bool = False) -> str:
        """A new user's id; `system`: a system-generated one, as HA makes the Supervisor's (add-ons act as it)."""

    async def async_call(self, entity_id: str, service: str, data: Mapping[str, Any], *, user_id: str | None) -> None:
        """Call an entity service as the user (None: an automation)."""

    async def async_stop(self, *, stage_1_timeout: float | None = None) -> None:
        """Stop Home Assistant, optionally with a shorter stage-1 timeout."""


@cache
def catalogue() -> Catalogue:
    """The shipped catalogue."""
    return build_catalogue(read_profile_documents(PROFILES), EXTENSIONS)


def registers(fixture: str) -> dict[str, dict[str, int]]:
    """A register fixture as MockModbusUnit.load_raw takes it."""
    return json.loads((FIXTURES / f"{fixture}.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def identify(fixture: str) -> tuple[str, Identity]:
    """The fixture's family and identity, read through each family's identity plan in probe order."""
    regs = {int(a): v for a, v in registers(fixture)["holding"].items()}
    for family in sorted(catalogue().families.values(), key=lambda p: p.probe_order):
        reading = classify({b.key: tuple(regs.get(b.start + i, 0) for i in range(b.count))
                            for b in family.identity.blocks}, family)
        if reading.kind == ReadingKind.VALID and reading.identity is not None:
            return family.id, reading.identity
    raise AssertionError(f"{fixture} has no valid identity")


@dataclass(frozen=True)
class Plan:
    """An entry as the config flow creates it."""

    fixture: str
    data: dict[str, Any]
    options: dict[str, Any]
    unique_id: str
    title: str
    link: Link
    profile: Profile


def plan(fixture: str, *, link: Link | None = None, level: ControlLevel = ControlLevel.MONITOR,
         has_pv: bool = False, for_diagnostics: bool = False, **options: Any) -> Plan:
    """The entry of a fixture: its pins, identity and every option, explicitly (INV21)."""
    family_id, identity = identify(fixture)
    profile_id = None if for_diagnostics else resolve(identity, catalogue(), family_id).profile_id
    profile = profile_of(catalogue(), profile_id or family_id)
    assert profile is not None
    link = link or serial_link(1, port=PORT)
    facts = InstallFacts(has_pv)
    stored = {**defaults(profile, facts), OPT_CONTROL_LEVEL: str(level), **options}
    return Plan(fixture, entry_data(link, identity, family_id, profile_id, facts), stored,
                identity.serial,
                profile.naming.model, link, profile)


async def add(h: Harness, fixture: str, **kwargs: Any) -> tuple[ConfigEntry, Plan]:
    """Load the fixture into its device and add its entry."""
    found = plan(fixture, **kwargs)
    h.unit(found.link).load_raw(registers(fixture))
    entry = await h.async_add(found.data, found.options, unique_id=found.unique_id, title=found.title)
    return entry, found


def rt(entry: ConfigEntry) -> InverterRuntime:
    """The entry's live runtime."""
    runtime = live_runtime(entry)
    assert runtime is not None, entry.state
    return runtime


async def settle(h: Harness) -> None:
    """Let the scheduled callbacks and the tasks they start run."""
    for _ in range(3):
        await asyncio.sleep(0)
        await h.hass.async_block_till_done()


async def poll(h: Harness, entry: ConfigEntry, *, times: int = 1, seconds: float | None = None) -> None:
    """Advance the clock by the live interval and run what HA's poll timer runs when it fires, `times` times."""
    coordinator = rt(entry).coordinator
    for _ in range(times):
        h.clock.advance(rt(entry).ctx.options.live_interval_s if seconds is None else seconds)
        if coordinator._unsub_refresh is not None:          # the timer fires now: it is spent
            coordinator._unsub_refresh()
        await coordinator._handle_refresh_interval()
        await settle(h)


async def run_until(h: Harness, awaitable: Awaitable[Any], *, step_s: float = 0.5, limit_s: float = 120.0) -> Any:
    """Run `awaitable` while the fake clock moves on; its result, or the error it raised."""
    task = asyncio.ensure_future(awaitable)
    moved = 0.0
    while not task.done() and moved < limit_s:
        await h.clock.run_for(step_s)
        moved += step_s
    assert task.done(), f"still running after {limit_s} s of fake time"
    return task.exception() or task.result()


def entity_id(h: Harness, entry: ConfigEntry, platform: str, key: str) -> str | None:
    """The entity id of one of the entry's specs."""
    return er.async_get(h.hass).async_get_entity_id(str(platform), DOMAIN, f"{entry.unique_id}_{key}")


def state(h: Harness, entry: ConfigEntry, platform: str, key: str) -> Any:
    """The state of one of the entry's entities, or None."""
    found = entity_id(h, entry, platform, key)
    return None if found is None else h.hass.states.get(found)


def registered(h: Harness, entry: ConfigEntry) -> set[tuple[str, str]]:
    """The entry's (platform, unique_id) in the entity registry."""
    registry = er.async_get(h.hass)
    return {(e.domain, e.unique_id) for e in er.async_entries_for_config_entry(registry, entry.entry_id)}


def issues(h: Harness, entry: ConfigEntry) -> dict[str, Any]:
    """Our domain's issues of the entry, by issue id."""
    return {issue_id: issue for (domain, issue_id), issue in ir.async_get(h.hass).issues.items()
            if domain == DOMAIN and issue.config_entry_id == entry.entry_id}


async def ready(h: Harness, fixture: str = "smg_m2", **kwargs: Any) -> tuple[ConfigEntry, Plan]:
    """An entry whose identity is confirmed and every block read (a few polls)."""
    entry, found = await add(h, fixture, **kwargs)
    await poll(h, entry, times=4)
    return entry, found


async def set_level(h: Harness, entry: ConfigEntry, level: ControlLevel, **options: Any) -> ConfigEntry:
    """Save the control level (what the options flow's control page saves) and reload, as OptionsFlowWithReload does."""
    h.hass.config_entries.async_update_entry(entry, options={**entry.options, OPT_CONTROL_LEVEL: str(level), **options})
    await h.hass.config_entries.async_reload(entry.entry_id)
    await settle(h)
    return entry


async def write_select(h: Harness, entry: ConfigEntry, key: str, option: str, *, user_id: str | None) -> Any:
    """Select an option of a control entity, the clock running; None, or the error the call raised."""
    target = entity_id(h, entry, Platform.SELECT, key)
    assert target is not None, key
    return await run_until(h, h.async_call(target, "select_option", {"option": option}, user_id=user_id))


# ================================================================ setup

async def setup_with_a_silent_device(h: Harness) -> None:
    """LOADED; link off and available; live values unavailable; energy available; link_down only after 10 min."""
    found = plan("smg_m1")
    h.unit(found.link).fail_requests(ModbusTimeoutError())
    entry = await h.async_add(found.data, found.options, unique_id=found.unique_id, title=found.title)
    assert entry.state is ConfigEntryState.LOADED
    assert state(h, entry, Platform.BINARY_SENSOR, "link").state == "off"
    assert state(h, entry, Platform.SENSOR, "battery_soc").state == "unavailable"
    assert state(h, entry, Platform.SENSOR, "grid_import_energy").state == "0.0"
    issue_id = f"link_down_{entry.entry_id}"
    started = h.clock.mono
    while h.clock.mono - started < 595:
        await poll(h, entry)
        assert issue_id not in issues(h, entry), h.clock.mono - started
    await poll(h, entry, times=3)
    assert issues(h, entry)[issue_id].translation_key == "link_down_no_answer"


async def _setup_entities(h: Harness, fixture: str, has_pv: bool) -> tuple[ConfigEntry, Plan]:
    entry, found = await ready(h, fixture, has_pv=has_pv)
    specs = build_specs(found.profile, rt(entry).ctx.support, ControlLevel.MONITOR, InstallFacts(has_pv))
    assert registered(h, entry) == wanted_registry(specs, found.unique_id)
    shown = {spec.key for spec in specs if state(h, entry, spec.platform, spec.key) is not None}
    assert shown == {spec.key for spec in specs if spec.enabled_default}
    assert len(shown) == (24 if has_pv else 22)
    device = dr.async_get(h.hass).async_get_device_by_identifier((DOMAIN, found.unique_id), entry.entry_id)
    assert device is not None and device.serial_number == found.unique_id
    return entry, found


async def setup_on_smg_m1(h: Harness) -> None:
    """Entities per DEVELOPING §5.1, the default-enabled set, the device; live values read."""
    entry, _ = await _setup_entities(h, "smg_m1", has_pv=True)
    assert state(h, entry, Platform.SENSOR, "battery_soc").state not in ("unavailable", "unknown")
    assert state(h, entry, Platform.BINARY_SENSOR, "link").state == "on"
    assert not issues(h, entry)


async def setup_on_cvte_6k5(h: Harness) -> None:
    """The CVTE entry raises experimental_model and has no control entity at any level."""
    entry, found = await _setup_entities(h, "cvte_6k5", has_pv=False)
    assert set(issues(h, entry)) == {f"experimental_model_{entry.entry_id}"}
    for level in (ControlLevel.OWNER, ControlLevel.EXPERT):
        await set_level(h, entry, level)
        assert not {p for p, _ in registered(h, entry)} & set(CONTROLS), level


async def entry_added_for_diagnostics(h: Harness) -> None:
    """Diagnostics-only: `link` only, the identity group polled, unsupported_model, a raw dump of every block."""
    entry, found = await add(h, "smg_m1", for_diagnostics=True)
    await poll(h, entry, times=2)
    assert registered(h, entry) == {(Platform.BINARY_SENSOR, f"{found.unique_id}_link")}
    assert set(issues(h, entry)) == {f"unsupported_model_{entry.entry_id}"}
    unit = h.unit(found.link)
    identity = {(b.start, b.count) for b in found.profile.identity.blocks}
    unit.read_events.clear()
    await poll(h, entry)
    assert {(e.address, e.count) for e in unit.read_events} == identity
    dumped = await diagnostics.async_get_config_entry_diagnostics(h.hass, entry)
    profile = found.profile
    assert set(dumped["raw"]) == {b.key for b in (*profile.identity.blocks, *profile.blocks, *profile.probe_blocks)}


# ================================================================ a shared endpoint

async def endpoint_timing_follows_its_holders(h: Harness) -> None:
    """One timing per endpoint: the first holder's; an SMG entry deleted, the CVTE entry left runs CVTE's timing."""
    smg, first = await add(h, "smg_m1")
    assert h.unit(first.link).required_timeout == 1.5
    cvte, second = await add(h, "cvte_6k5", link=serial_link(2, port=PORT))
    assert h.unit(second.link).required_timeout == 1.5          # the holder's timing, not its own
    await h.hass.config_entries.async_remove(smg.entry_id)
    await settle(h)
    await h.hass.config_entries.async_reload(cvte.entry_id)
    await settle(h)
    assert h.unit(second.link).required_timeout == 2.0
    assert h.unit(second.link).message_spacing == second.profile.timing.message_spacing_s
    await h.hass.config_entries.async_remove(cvte.entry_id)
    await settle(h)
    _, third = await add(h, "smg_m2", link=serial_link(3, port=PORT))
    assert h.unit(third.link).required_timeout == 1.5           # a deleted entry's timing never outlives it


async def dead_unit_on_a_live_bus_is_never_recycled(h: Harness) -> None:
    """Unit 2 is silent while unit 1 answers on the same port: unit 2's link goes down and is never recycled."""
    live, _ = await add(h, "smg_m1")
    dead_link = serial_link(2, port=PORT)
    found = plan("smg_m2", link=dead_link)
    h.unit(dead_link).fail_requests(ModbusTimeoutError())
    dead = await h.async_add(found.data, found.options, unique_id=found.unique_id, title=found.title)
    for _ in range(80):                                   # 400 s: past LINK's 300-s silence rule
        await poll(h, live)
        await poll(h, dead, seconds=0)
    link = rt(dead).coordinator.data.state.link
    assert link.kind == "down" and link.last_recycle_mono is None


# ================================================================ control entities (tests/ha/test_control_entities.py)

def _controls(h: Harness, entry: ConfigEntry) -> set[tuple[str, str]]:
    return {(p, u) for p, u in registered(h, entry) if p in set(map(str, CONTROLS))}


async def control_entities_follow_the_level(h: Harness) -> None:
    """Model 2: none at monitor, the four verified at owner, twenty at expert; lowered and raised again, they return."""
    entry, found = await ready(h)
    assert not _controls(h, entry)
    await set_level(h, entry, ControlLevel.OWNER)
    owner = writable_keys(found.profile, SupportLevel.FULL, ControlLevel.OWNER)
    assert {u.removeprefix(f"{found.unique_id}_") for _, u in _controls(h, entry)} == owner and len(owner) == 4
    await set_level(h, entry, ControlLevel.EXPERT)
    assert len(_controls(h, entry)) == 20
    old = entity_id(h, entry, Platform.SELECT, PRIORITY)
    renamed = f"select.{DOMAIN}_priority_renamed"
    er.async_get(h.hass).async_update_entity(old, new_entity_id=renamed, name="Priority")
    await settle(h)
    await set_level(h, entry, ControlLevel.MONITOR)
    assert not _controls(h, entry)
    await set_level(h, entry, ControlLevel.EXPERT)
    back = er.async_get(h.hass).async_get(renamed)
    assert back is not None and back.name == "Priority" and back.unique_id == f"{found.unique_id}_{PRIORITY}"


async def writes_are_admitted_by_actor(h: Harness) -> None:
    """An admin's write is confirmed; a user's is refused with our translation; an automation's needs the option."""
    entry, _ = await ready(h, level=ControlLevel.OWNER)
    await poll(h, entry)
    admin, user = await h.async_user(admin=True), await h.async_user(admin=False)
    assert await write_select(h, entry, PRIORITY, "sbu", user_id=admin) is None
    await poll(h, entry)
    assert state(h, entry, Platform.SELECT, PRIORITY).state == "sbu"
    refused = await write_select(h, entry, PRIORITY, "sol", user_id=user)
    assert type(refused).__name__ == "ServiceValidationError"
    assert (refused.translation_domain, refused.translation_key) == (DOMAIN, "refused_actor")
    automation = await write_select(h, entry, PRIORITY, "sol", user_id=None)
    assert (automation.translation_domain, automation.translation_key) == (DOMAIN, "refused_automations_off")
    add_on = await write_select(h, entry, PRIORITY, "sol", user_id=await h.async_user(admin=True, system=True))
    assert (add_on.translation_domain, add_on.translation_key) == (DOMAIN, "refused_automations_off")


# ================================================================ rename (tests/ha/test_rename.py)

async def rename_every_entity_kind(h: Harness) -> None:
    """Every entity kind renamed: its id changes in place; the energy total stays exactly the same."""
    entry, found = await ready(h, level=ControlLevel.EXPERT)
    await poll(h, entry, times=12)                          # a minute of energy
    energy = state(h, entry, Platform.SENSOR, "grid_import_energy").state
    specs = build_specs(found.profile, SupportLevel.FULL, ControlLevel.EXPERT, InstallFacts(False))
    kinds = {spec.platform: spec.key for spec in reversed(specs) if spec.enabled_default}
    assert set(kinds) == set(Platform), kinds
    kinds[Platform.SENSOR] = "grid_import_energy"
    registry = er.async_get(h.hass)
    for platform, key in kinds.items():
        old, new = entity_id(h, entry, platform, key), f"{platform}.renamed_{key}"
        registry.async_update_entity(old, new_entity_id=new)
        await settle(h)
        assert entity_id(h, entry, platform, key) == new
        assert h.hass.states.get(new) is not None and h.hass.states.get(old) is None, new
    assert h.hass.states.get("sensor.renamed_grid_import_energy").state == energy


# ================================================================ unload and stop during a write

async def _write_in_flight(h: Harness, entry: ConfigEntry) -> asyncio.Future[Any]:
    """An admin's write that has sent its FC16 and waits for the read-back (the fake clock does not move)."""
    admin = await h.async_user(admin=True)
    target = entity_id(h, entry, Platform.SELECT, PRIORITY)
    call = asyncio.ensure_future(h.async_call(target, "select_option", {"option": "sbu"}, user_id=admin))
    for _ in range(20):
        await asyncio.sleep(0)
    assert rt(entry).shell.write_active and not call.done()
    return call


async def unload_during_a_write(h: Harness) -> None:
    """A reload drains the write to its one verdict, saves it, and the entry is LOADED again."""
    entry, _ = await ready(h, level=ControlLevel.OWNER)
    call = await _write_in_flight(h, entry)
    reload = asyncio.ensure_future(h.hass.config_entries.async_reload(entry.entry_id))
    assert await run_until(h, call) is None
    assert await run_until(h, reload) is True
    await settle(h)
    assert entry.state is ConfigEntryState.LOADED
    log = h.stored(entry.entry_id)["write_log"]
    assert [r["verdict"] for r in log] == ["confirmed"]


async def stop_during_a_write(h: Harness) -> None:
    """HA stop: the stage-1 job drains the write and its verdict is in the saved Store."""
    entry, _ = await ready(h, level=ControlLevel.OWNER)
    call = await _write_in_flight(h, entry)
    assert await run_until(h, h.async_stop()) is None
    assert call.done()
    assert [r["verdict"] for r in h.stored(entry.entry_id)["write_log"]] == ["confirmed"]


async def stop_with_the_job_blocked(h: Harness) -> None:
    """Stage 1 times out mid-write: stage 2 cancels it, UNCONFIRMED + lock, written at HA's final write. The
    service call hears that verdict, unless HA's close stage cancels the call first (HA:core.py L1278-1297)."""
    entry, _ = await ready(h, level=ControlLevel.OWNER)
    call = await _write_in_flight(h, entry)
    await h.async_stop(stage_1_timeout=0.05)       # the fake clock stands still: the read-back never comes
    await settle(h)
    assert call.done()
    if not call.cancelled():                       # HA cancels a service call still running at its close stage
        error = call.exception()
        assert (error.translation_domain, error.translation_key) == (DOMAIN, "write_unconfirmed")
    stored = h.stored(entry.entry_id)
    assert stored["locks"][PRIORITY]["reason"] == "unconfirmed"
    assert [r["verdict"] for r in stored["write_log"]] == ["unconfirmed"]
    assert await h.hass.config_entries.async_unload(entry.entry_id)   # a later unload never raises
    assert entry.state is ConfigEntryState.NOT_LOADED and h.stored(entry.entry_id)["locks"][PRIORITY]


# ================================================================ the Store (tests/ha/test_store_semantics.py)

async def store_of_a_newer_major_version_starts_fresh(h: Harness) -> None:
    """A Store written by a newer major version: totals at 0, a warning, no issue of ours."""
    found = plan("smg_m1")
    h.unit(found.link).load_raw(registers("smg_m1"))
    envelope = {"version": 2, "minor_version": 1, "key": "", "data": {"saved_at": 1.0}}
    entry = await h.async_add(found.data, found.options, unique_id=found.unique_id, title=found.title,
                              store=envelope)
    assert entry.state is ConfigEntryState.LOADED
    assert state(h, entry, Platform.SENSOR, "grid_import_energy").state == "0.0"
    assert not issues(h, entry)


async def energy_reaches_the_store_every_minute(h: Harness) -> None:
    """With a poll every 5 s, energy reaches the Store at least once per 65 s."""
    entry, _ = await ready(h, "smg_m1")
    saves: list[float] = []
    for _ in range(40):                                 # 200 s
        await poll(h, entry)
        stamp = (h.stored(entry.entry_id) or {}).get("saved_at")
        if stamp is not None and (not saves or stamp != saves[-1]):
            saves.append(stamp)
    assert len(saves) >= 3 and max(b - a for a, b in zip(saves, saves[1:])) <= 65.0


async def lock_is_saved_right_after_its_verdict(h: Harness) -> None:
    """A write the inverter does not keep: MISMATCH, and the lock is in the Store at once."""
    entry, found = await ready(h, level=ControlLevel.OWNER)
    unit = h.unit(found.link)
    address = found.profile.settings[PRIORITY].at.address
    old = unit.holding[address]
    unit.on_write(lambda event: unit.holding.__setitem__(address, old))
    admin = await h.async_user(admin=True)
    error = await write_select(h, entry, PRIORITY, "sbu", user_id=admin)
    assert (error.translation_domain, error.translation_key) == (DOMAIN, "write_mismatch")
    await settle(h)
    assert h.stored(entry.entry_id)["locks"][PRIORITY]["reason"] == "mismatch"
    issue = issues(h, entry)[f"setting_locked_{entry.entry_id}_{PRIORITY}"]
    names = await translation.async_get_translations(h.hass, h.hass.config.language, "entity", {DOMAIN})
    name = names[f"component.{DOMAIN}.entity.{Platform.SENSOR}.{PRIORITY}.name"]
    assert issue.translation_placeholders["setting"] == name != PRIORITY        # a name, never the key


async def first_write_after_a_reload_keeps_the_spacing(h: Harness) -> None:
    """The write spacing survives a reload: the next FC16 waits for it."""
    entry, found = await ready(h, level=ControlLevel.OWNER)
    admin = await h.async_user(admin=True)
    unit, sent = h.unit(found.link), []
    unit.on_write(lambda event: sent.append(h.clock.mono))
    assert await write_select(h, entry, PRIORITY, "sbu", user_id=admin) is None
    await h.hass.config_entries.async_reload(entry.entry_id)
    await settle(h)
    await poll(h, entry, seconds=0.1)
    assert await write_select(h, entry, "charger_source_priority", "oso", user_id=admin) is None
    assert len(sent) == 2 and sent[1] - sent[0] >= found.profile.timing.write_spacing_s


# ================================================================ events (tests/ha/test_events.py)

def _grid_raw(found: Plan, unit: MockModbusUnit, volts: float) -> None:
    channel = found.profile.channels[found.profile.grid.voltage]
    unit.holding[channel.at.address] = round(volts / channel.scale)


def _fired(h: Harness, entity: str | None) -> list[str]:
    """The event types the event entity fires from now on."""
    seen: list[str] = []

    @callback
    def listener(event: Any) -> None:
        if event.data["entity_id"] == entity and event.data["new_state"] is not None:
            if (fired := event.data["new_state"].attributes.get("event_type")) is not None:
                seen.append(fired)

    h.hass.bus.async_listen("state_changed", listener)
    return seen


async def grid_events_fire_once_per_transition(h: Harness) -> None:
    """The first poll fires nothing; an outage and its return fire lost and restored once each."""
    entry, found = await add(h, "smg_m1")
    seen = _fired(h, entity_id(h, entry, Platform.EVENT, "grid_event"))
    await poll(h, entry, times=3)
    assert seen == []
    unit = h.unit(found.link)
    _grid_raw(found, unit, 0.0)
    await poll(h, entry, times=4)
    _grid_raw(found, unit, 230.0)
    await poll(h, entry, times=12)
    assert seen == ["lost", "restored"]


async def events_fire_while_ha_starts(h: Harness) -> None:
    """An event produced while HA is starting fires at once: nothing is queued."""
    entry, found = await ready(h, "smg_m1")
    seen = _fired(h, entity_id(h, entry, Platform.EVENT, "grid_event"))
    h.hass.set_state(CoreState.starting)
    _grid_raw(found, h.unit(found.link), 0.0)
    await poll(h, entry, times=4)
    assert seen == ["lost"]
    h.hass.set_state(CoreState.running)


async def setting_change_names_the_caller(h: Harness) -> None:
    """setting_change fires once per admitted write, under the caller's context, once however often HA notifies."""
    entry, _ = await ready(h, level=ControlLevel.OWNER)
    seen = _fired(h, entity_id(h, entry, Platform.EVENT, "setting_change"))
    admin = await h.async_user(admin=True)
    assert await write_select(h, entry, PRIORITY, "sbu", user_id=admin) is None
    fired = state(h, entry, Platform.EVENT, "setting_change")
    assert fired.attributes["event_type"] == "confirmed" and fired.attributes["setting"] == PRIORITY
    assert fired.context.user_id == admin
    rt(entry).coordinator.async_update_listeners()          # the same snapshot again fires nothing
    await poll(h, entry)
    assert seen == ["confirmed"]


async def publish_after_the_latch_does_nothing(h: Harness) -> None:
    """Once quiesce has latched, a publish changes neither the data nor the issues (INV19)."""
    entry, _ = await ready(h, "smg_m1")
    runtime = rt(entry)
    shown, before = runtime.coordinator.data, dict(ir.async_get(h.hass).issues)
    await runtime.shell.async_quiesce(1.0)
    later = await runtime.shell.async_poll_cycle()
    runtime.coordinator.publish(replace(later, events=()))
    assert runtime.coordinator.data is shown and dict(ir.async_get(h.hass).issues) == before


# ================================================================ publish timing (tests/ha/test_publish_timing.py)

def _timer(entry: ConfigEntry) -> asyncio.TimerHandle:
    """The poll timer's handle (behind the coordinator's cancel)."""
    return rt(entry).coordinator._unsub_refresh.__self__  # type: ignore[union-attr]


async def publish_never_moves_the_poll_timer(h: Harness) -> None:
    """Interval 60 s and a write ending mid-interval: the next poll stays where it was; listeners run once per poll."""
    entry, _ = await ready(h, level=ControlLevel.OWNER, **{OPT_LIVE_INTERVAL_S: 60})
    coordinator = rt(entry).coordinator
    calls: list[int] = []
    original = coordinator.async_update_listeners
    coordinator.async_update_listeners = lambda: (calls.append(1), original())[1]   # type: ignore[method-assign]
    armed = _timer(entry)
    admin = await h.async_user(admin=True)
    assert await write_select(h, entry, PRIORITY, "sbu", user_id=admin) is None
    assert _timer(entry) is armed and not armed.cancelled() and len(calls) == 1
    await poll(h, entry)
    assert len(calls) == 2 and _timer(entry) is not armed
    assert _timer(entry).when() - h.hass.loop.time() > 59


# ================================================================ stale runtime (tests/ha/test_stale_runtime.py)

def _gate_reads(unit: MockModbusUnit) -> asyncio.Event:
    """Make the unit's next reads wait until the returned event is set."""
    gate, read = asyncio.Event(), unit.read_holding_registers

    async def gated(address: int, count: int) -> list[int]:
        await gate.wait()
        return await read(address, count)

    unit.read_holding_registers = gated  # type: ignore[method-assign]
    return gate


async def _latch(h: Harness, entry: ConfigEntry, runtime: InverterRuntime) -> asyncio.Future[Any]:
    """Start the entry's unload and wait until quiesce has latched."""
    unload = asyncio.ensure_future(h.hass.config_entries.async_unload(entry.entry_id))
    for _ in range(50):
        if runtime.shell.closing:
            return unload
        await asyncio.sleep(0)
    raise AssertionError("quiesce never latched")


async def _nothing_after_the_final_save(h: Harness, entry: ConfigEntry) -> None:
    """The Store and the issues stay as the final save and the latch left them, however long the clock runs."""
    final, before = h.stored(entry.entry_id), dict(ir.async_get(h.hass).issues)
    await h.clock.run_for(120)
    await settle(h)
    assert h.stored(entry.entry_id) == final and dict(ir.async_get(h.hass).issues) == before
    assert entry.state is ConfigEntryState.NOT_LOADED and live_runtime(entry) is None


async def unload_with_a_poll_mid_request(h: Harness) -> None:
    """A poll on the wire at the unload: no Store write after the final one, no issue reconcile after the latch."""
    entry, found = await ready(h, "smg_m1")
    runtime = rt(entry)
    gate = _gate_reads(h.unit(found.link))
    h.clock.advance(5)
    polling = asyncio.ensure_future(runtime.coordinator._handle_refresh_interval())
    await asyncio.sleep(0)
    unload = await _latch(h, entry, runtime)
    gate.set()
    done = await run_until(h, asyncio.gather(polling, unload))
    assert not isinstance(done, BaseException), done
    await _nothing_after_the_final_save(h, entry)


async def unload_with_a_poll_queued_behind_a_write(h: Harness) -> None:
    """A poll waiting for the device lock at the latch returns the last snapshot; nothing is saved after the final."""
    entry, found = await ready(h, level=ControlLevel.OWNER)
    runtime = rt(entry)
    call = await _write_in_flight(h, entry)
    queued = asyncio.ensure_future(runtime.coordinator._handle_refresh_interval())
    await asyncio.sleep(0)
    unload = await _latch(h, entry, runtime)
    reads = len(h.unit(found.link).read_events)
    done = await run_until(h, asyncio.gather(call, queued, unload))
    assert not isinstance(done, BaseException), done
    assert len(h.unit(found.link).read_events) - reads <= found.profile.timing.readback_attempts   # the write's only
    await _nothing_after_the_final_save(h, entry)


async def flow_steps_reach_the_current_runtime(h: Harness) -> None:
    """After a reload a flow reaches the new runtime; after an unload it gets none (not_loaded)."""
    entry, _ = await ready(h, "smg_m1")
    first = live_runtime(entry)
    await h.hass.config_entries.async_reload(entry.entry_id)
    await settle(h)
    assert live_runtime(entry) is not None and live_runtime(entry) is not first
    await h.hass.config_entries.async_unload(entry.entry_id)
    assert live_runtime(entry) is None


# ================================================================ diagnostics (tests/ha/test_diagnostics.py)

async def diagnostics_redact_and_show_the_endpoint(h: Harness) -> None:
    """The serial masked everywhere, the host hidden, the raw dump read, the endpoint record's values."""
    link = rtu_over_tcp_link(1, host="gateway.example", tcp_port=8899)
    entry, found = await ready(h, "smg_m1", link=link)
    dumped = await diagnostics.async_get_config_entry_diagnostics(h.hass, entry)
    text = json.dumps(dumped)
    assert found.unique_id not in text and "gateway.example" not in text
    assert dumped["entry"]["version"] == 1 and dumped["entry"]["data"]["host"] == "**REDACTED**"
    endpoint = dumped["link"]["endpoint"]
    assert endpoint["holders"] == 1 and endpoint["timing"] == {"timeout_s": 2.5,
                                                               "spacing_s": found.profile.timing.message_spacing_s}
    assert endpoint["epoch"] >= 1 and "quiet_until_mono" in endpoint
    assert set(dumped["raw"]) >= {b.key for b in found.profile.blocks}
    assert dumped["raw"][found.profile.identity.fields[SERIAL].block] == "**REDACTED**"     # the serial's block


async def diagnostics_list_a_silent_block_beside_the_raw_dump(h: Harness) -> None:
    """A block that times out is listed in `raw_failed` with its link error; the raw dump goes on past it."""
    entry, found = await ready(h, "smg_m1")
    profile = found.profile
    silent = profile.probe_blocks[0]                              # its registers lie in no other block
    h.unit(found.link).fail_read(silent.start, ModbusTimeoutError())
    dumped = await run_until(h, diagnostics.async_get_config_entry_diagnostics(h.hass, entry))
    assert dumped["raw_failed"] == {silent.key: "timeout"} and "read_error" not in dumped
    every = {b.key for b in (*profile.identity.blocks, *profile.blocks, *profile.probe_blocks)}
    assert set(dumped["raw"]) == every - {silent.key}


# ================================================================ translations at runtime

async def translations_render_at_runtime(h: Harness) -> None:
    """State overrides, event types and exceptions come from our files; every glue error renders a message."""
    await ready(h, "smg_m1")
    entity = await translation.async_get_translations(h.hass, "en", "entity", {DOMAIN})
    assert entity[f"component.{DOMAIN}.entity.binary_sensor.grid.state.on"]
    assert entity[f"component.{DOMAIN}.entity.event.grid_event.state_attributes.event_type.state.lost"]
    errors = await translation.async_get_translations(h.hass, "en", "exceptions", {DOMAIN})
    keys = [path.split(".")[1] for path in STATIC_KEYS if path.startswith("exceptions.")]
    assert keys and all(errors.get(f"component.{DOMAIN}.exceptions.{key}.message") for key in keys)
    for key in keys:
        message = str(ha_error(ConfigEntryError, key))
        assert message and message != key, key


SCENARIOS: Mapping[str, Callable[[Harness], Awaitable[None]]] = {
    scenario.__name__: scenario for scenario in (
        setup_with_a_silent_device, setup_on_smg_m1, setup_on_cvte_6k5, entry_added_for_diagnostics,
        endpoint_timing_follows_its_holders, dead_unit_on_a_live_bus_is_never_recycled,
        control_entities_follow_the_level, writes_are_admitted_by_actor, rename_every_entity_kind,
        unload_during_a_write, stop_during_a_write, stop_with_the_job_blocked,
        store_of_a_newer_major_version_starts_fresh, energy_reaches_the_store_every_minute,
        lock_is_saved_right_after_its_verdict, first_write_after_a_reload_keeps_the_spacing,
        grid_events_fire_once_per_transition, events_fire_while_ha_starts, setting_change_names_the_caller,
        publish_after_the_latch_does_nothing, publish_never_moves_the_poll_timer,
        unload_with_a_poll_mid_request, unload_with_a_poll_queued_behind_a_write,
        flow_steps_reach_the_current_runtime, diagnostics_redact_and_show_the_endpoint,
        diagnostics_list_a_silent_block_beside_the_raw_dump, translations_render_at_runtime)
}
