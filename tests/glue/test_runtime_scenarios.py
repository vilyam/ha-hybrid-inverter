"""The runtime scenarios on the stub kernel, the cases only the stubs can stage, and the stubs' semantics.

The scenario table (`scenarios_runtime.SCENARIOS`) runs here on the kernel and the runtime stubs, and in CI on real
Home Assistant (tests/ha). The last section checks each stub semantic the glue relies on against the Home Assistant
2026.11.2 lines it cites.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from modbus_connection.mock import MockModbusUnit

import custom_components.hybrid_inverter as package
from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter import ha_port
from custom_components.hybrid_inverter.const import DOMAIN, STORE_KEY
from custom_components.hybrid_inverter.core.canon import UNRECORDED
from custom_components.hybrid_inverter.core.state import Refusal, WriteResult
from custom_components.hybrid_inverter.core.types import (ActionKind, Actor, ControlLevel, Platform, RefusalReason,
                                                          RejectMeaning, Verdict)
from custom_components.hybrid_inverter.runtime import (export_folder, live_runtime, raise_for,
                                                       resolve_actor)
from tests.support.transports import TRANSPORTS
from tests.glue import scenarios_runtime as sc
from tests.glue import stubs_runtime as stubs
from tests.glue import stubs_kernel
from tests.support.fake_clock import FakeClock
from tests.support.links import serial_link
from custom_components.hybrid_inverter.core.types import LinkTiming

PACKAGE_LOGGER = "custom_components.hybrid_inverter"


class StubHarness:
    """The scenario harness on the stub kernel: its own config folder, the runtime on a fake clock."""

    def __init__(self, hass: stubs_kernel.HomeAssistant, clock: FakeClock) -> None:
        """Bind the instance and the clock the runtime is patched to use."""
        self.hass, self.clock = hass, clock

    def unit(self, link: Link) -> MockModbusUnit:
        """The device behind a link: the stub modbus connection of its endpoint, its unit id."""
        return stubs.mock_connection(self.hass, TRANSPORTS[link.transport].params(link)).for_unit(link.device_id)

    def _store_path(self, entry_id: str) -> Path:
        return Path(self.hass.config.path(stubs.STORAGE_DIR, STORE_KEY.format(entry_id=entry_id)))

    async def async_add(self, data: Mapping[str, Any], options: Mapping[str, Any], *, unique_id: str, title: str,
                        store: Mapping[str, Any] | str | None = None) -> ConfigEntry:
        """Add and set up a kernel entry; `store` (an envelope, or raw text) is written to its Store file first."""
        entry = stubs_kernel.ConfigEntry(domain=DOMAIN, title=title, data=data, options=options, unique_id=unique_id)
        if store is not None:
            path = self._store_path(entry.entry_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(store if isinstance(store, str) else json.dumps(store), encoding="utf-8")
        await self.hass.config_entries.async_add(entry)
        await sc.settle(self)
        return entry

    def stored(self, entry_id: str) -> dict[str, Any] | None:
        """The Store file's data, or None."""
        path = self._store_path(entry_id)
        return json.loads(path.read_text(encoding="utf-8"))["data"] if path.is_file() else None

    async def async_user(self, *, admin: bool, system: bool = False) -> str:
        """A new kernel user."""
        return self.hass.auth.add_user("person", is_admin=admin, system_generated=system).id

    async def async_call(self, entity_id: str, service: str, data: Mapping[str, Any], *, user_id: str | None) -> None:
        """An entity service call as HA makes it: the call's context on the entity, then its method."""
        entity: Any = stubs.platform_entities(self.hass)[entity_id]
        entity.async_set_context(Context(user_id=user_id))
        if service == "select_option":
            await entity.async_select_option(data["option"])
        elif service == "set_value":
            await entity.async_set_value(data["value"])
        else:
            await getattr(entity, f"async_{service}")()

    async def async_stop(self, *, stage_1_timeout: float | None = None) -> None:
        """Stop the instance; a test may shorten stage 1."""
        if stage_1_timeout is not None:
            self.hass.STOPPING_STAGE_SHUTDOWN_TIMEOUT = stage_1_timeout
        await self.hass.async_stop()


@pytest.fixture
async def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[StubHarness]:
    """A kernel instance; the runtime's clock is a fake one; HA is stopped at the end."""
    clock = FakeClock()
    monkeypatch.setattr(package, "SystemClock", lambda tz: clock)
    harness = StubHarness(stubs_kernel.HomeAssistant(tmp_path), clock)
    yield harness
    if harness.hass.state is CoreState.running:
        await harness.hass.async_stop()


@pytest.fixture(autouse=True)
def no_errors_logged(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """No error of the package is logged: a state HA would reject, a failing listener or a shell bug fails the test."""
    with caplog.at_level(logging.WARNING):
        yield
    errors = [r for r in caplog.records if r.name.startswith(PACKAGE_LOGGER) and r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]


@pytest.mark.parametrize("name", sorted(sc.SCENARIOS))
async def test_scenario(name: str, h: StubHarness) -> None:
    """Every scenario of the table, on the stubs."""
    await sc.SCENARIOS[name](h)


def test_ci_runs_every_scenario() -> None:
    """Every scenario of the table is run by a tests/ha module too (one table, two Home Assistants)."""
    ci = " ".join(path.read_text(encoding="utf-8") for path in (sc.ROOT / "tests" / "ha").glob("test_*.py"))
    assert not [name for name in sc.SCENARIOS if f"sc.{name}(" not in ci]


# ================================================================ cases only the stubs stage

async def test_a_corrupt_store_starts_fresh_with_no_issue_of_ours(h: StubHarness) -> None:
    """HA moves a corrupt Store aside and raises its own repair; the entry starts at 0 with no issue of ours."""
    found = sc.plan("smg_m1")
    h.unit(found.link).load_raw(sc.registers("smg_m1"))
    entry = await h.async_add(found.data, found.options, unique_id=found.unique_id, title=found.title,
                              store="{not json")
    assert entry.state is ConfigEntryState.LOADED
    assert sc.state(h, entry, Platform.SENSOR, "grid_import_energy").state == "0.0"
    assert not sc.issues(h, entry)
    assert any(key[0] == "homeassistant" for key in ir.async_get(h.hass).issues)


async def test_a_reducer_log_line_names_its_entry(h: StubHarness, caplog: pytest.LogCaptureFixture) -> None:
    """With several inverters on one bus, each developer line says whose it is: the entry's title first."""
    entry, _ = await sc.ready(h, "smg_m2")
    caplog.clear()
    entry.runtime_data.coordinator.log("warning", "link_down", {"error": "timeout", "session": 3})
    assert [r.getMessage() for r in caplog.records if r.name == f"{PACKAGE_LOGGER}.coordinator"] == [
        f"{entry.title}: link_down {{'error': 'timeout', 'session': 3}}"]


async def test_a_newer_store_logs_a_warning(h: StubHarness, caplog: pytest.LogCaptureFixture) -> None:
    """The newer-version case is ours to log: a warning, and a fresh start."""
    await sc.store_of_a_newer_major_version_starts_fresh(h)
    assert any(r.levelno == logging.WARNING and r.name == f"{PACKAGE_LOGGER}.store" for r in caplog.records)


@pytest.mark.parametrize(("change", "key"), [
    ({"data": {"transport": "carrier_pigeon"}}, "invalid_entry"),
    ({"unique_id": ""}, "invalid_entry"),
    ({"data": {"profile_id": "a_model_no_catalogue_has"}}, "profile_missing"),
])
async def test_setup_errors_are_translated(h: StubHarness, change: dict[str, Any], key: str) -> None:
    """Damaged data or a pin the catalogue lacks: SETUP_ERROR with our translated reason."""
    found = sc.plan("smg_m1")
    entry = await h.async_add({**found.data, **change.get("data", {})}, found.options,
                              unique_id=change.get("unique_id", found.unique_id), title=found.title)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert (entry.error_reason_translation_domain, entry.error_reason_translation_key) == (DOMAIN, key)


async def test_a_damaged_catalogue_fails_setup_translated(h: StubHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    """A profile file that does not build: catalogue_invalid."""
    from custom_components.hybrid_inverter.core.profile import CatalogueError

    def broken(_: Path) -> dict[str, Any]:
        raise CatalogueError(("families/x.json: V1 not readable as JSON",))

    monkeypatch.setattr("custom_components.hybrid_inverter.runtime.read_profile_documents", broken)
    found = sc.plan("smg_m1")
    entry = await h.async_add(found.data, found.options, unique_id=found.unique_id, title=found.title)
    assert entry.error_reason_translation_key == "catalogue_invalid"


async def test_other_line_settings_on_a_held_port_conflict(h: StubHarness) -> None:
    """A second entry on a held port with another speed: link_settings_conflict (HA's device_in_use)."""
    await sc.add(h, "smg_m1")
    other = sc.plan("smg_m2", link=serial_link(2, port=sc.PORT, baudrate=19200))
    entry = await h.async_add(other.data, other.options, unique_id=other.unique_id, title=other.title)
    assert entry.error_reason_translation_key == "link_settings_conflict"
    record = ha_port.endpoint_record(h.hass, other.link)
    assert len(record.holders) == 1                   # the failed setup left the endpoint


async def test_endpoint_holders_and_probe_timing(h: StubHarness) -> None:
    """The first holder's timing wins; a probe uses it while held, else its own; the last unload clears it."""
    entry, found = await sc.add(h, "smg_m1")
    record = ha_port.endpoint_record(h.hass, found.link)
    assert record.holders == {entry.entry_id} and record.timing == LinkTiming(1.5, 0.15)
    assert ha_port.probe_timing(record, LinkTiming(2.0, 0.25)) == LinkTiming(1.5, 0.15)
    await h.hass.config_entries.async_unload(entry.entry_id)
    assert not record.holders and record.timing is None
    assert ha_port.probe_timing(record, LinkTiming(2.0, 0.25)) == LinkTiming(2.0, 0.25)
    async with ha_port.probe_host(h.hass).modbus_unit(TRANSPORTS[found.link.transport].params(found.link),
                                                      found.link.device_id) as unit:
        assert unit is h.unit(found.link)


async def test_serial_port_helpers(h: StubHarness, tmp_path: Path) -> None:
    """A present local path is present; a missing one is not; a non-USB path is its own canonical form."""
    path = tmp_path / "ttyS9"
    path.write_text("")
    assert await ha_port.async_port_present(h.hass, str(path))
    assert not await ha_port.async_port_present(h.hass, str(tmp_path / "missing"))
    assert await ha_port.async_canonical_port(h.hass, str(path)) == str(path)
    assert await ha_port.async_canonical_port(h.hass, "/dev/ttyUSB99") == "/dev/ttyUSB99"


async def test_actions_run_through_the_runtime(h: StubHarness) -> None:
    """Refresh, re-probe, export, reset and unlock reach the shell; export writes the folder removal deletes."""
    entry, _ = await sc.ready(h, "smg_m1")
    runtime = sc.rt(entry)
    refreshed = await sc.run_until(h, runtime.async_run_action(ActionKind.REFRESH_SETTINGS))
    assert refreshed.outcome == "ok"
    assert (await sc.run_until(h, runtime.async_run_action(ActionKind.REPROBE_IDENTITY))).outcome == "same"
    exported = await runtime.async_run_action(ActionKind.EXPORT_SETTINGS)
    assert exported.outcome == "ok"
    document = json.loads(Path(exported.placeholders["path"]).read_text(encoding="utf-8"))
    assert document["serial"] == "…" + entry.unique_id[-4:] and document["settings"]
    reset = await runtime.async_run_action(ActionKind.RESET_ENERGY, counters=frozenset({"grid_import_energy"}))
    assert (reset.outcome, dict(reset.placeholders)) == ("ok", {"count": "1"})
    unlocked = await runtime.async_run_action(ActionKind.UNLOCK_SETTING, key="output_source_priority",
                                              actor=Actor.ADMIN)
    assert unlocked.outcome == "ok"
    folder = export_folder(h.hass, entry.entry_id)
    await h.hass.config_entries.async_remove(entry.entry_id)
    await sc.settle(h)
    assert not folder.exists() and h.stored(entry.entry_id) is None


async def test_reprobe_names_a_newer_profile(h: StubHarness) -> None:
    """A family-view entry whose identity the catalogue now resolves to a model: newer_profile, with its id."""
    found = sc.plan("smg_m1")
    pinned = {**found.data, "profile_id": found.data["family_id"]}
    h.unit(found.link).load_raw(sc.registers("smg_m1"))
    entry = await h.async_add(pinned, found.options, unique_id=found.unique_id, title=found.title)
    await sc.poll(h, entry, times=2)
    result = await sc.run_until(h, sc.rt(entry).async_run_action(ActionKind.REPROBE_IDENTITY))
    assert (result.outcome, dict(result.placeholders)) == ("newer_profile", {"profile": found.profile.id})


async def test_actions_after_the_latch_are_not_loaded(h: StubHarness) -> None:
    """Once quiesce has latched every action answers not_loaded."""
    entry, _ = await sc.ready(h, "smg_m1")
    runtime = sc.rt(entry)
    await runtime.shell.async_quiesce(1.0)
    for action in ActionKind:
        assert (await runtime.async_run_action(action, key="x")).outcome == "not_loaded"
    assert live_runtime(entry) is runtime                  # still LOADED: HA's state, not the shell's latch


async def test_resolve_actor(h: StubHarness) -> None:
    """No user, or a system-generated one: SYSTEM; an admin: ADMIN; another user, or one HA no longer knows: USER."""
    admin, user = h.hass.auth.add_user("a", is_admin=True), h.hass.auth.add_user("u", is_admin=False)
    supervisor = h.hass.auth.add_user("Supervisor", is_admin=True, system_generated=True)  # what add-ons act as
    assert await resolve_actor(h.hass, None) == (Actor.SYSTEM, None)
    assert await resolve_actor(h.hass, Context()) == (Actor.SYSTEM, None)
    assert await resolve_actor(h.hass, Context(user_id=admin.id)) == (Actor.ADMIN, admin.id)
    assert await resolve_actor(h.hass, Context(user_id=user.id)) == (Actor.USER, user.id)
    assert await resolve_actor(h.hass, Context(user_id="gone")) == (Actor.USER, "gone")
    assert await resolve_actor(h.hass, Context(user_id=supervisor.id)) == (Actor.SYSTEM, supervisor.id)


def _result(verdict: Verdict, **fields: Any) -> WriteResult:
    instant = FakeClock().now()
    values = dict(request_id="r", key="output_source_priority", verdict=verdict, refusal=None, reject_meaning=None,
                  exception_code=None, old=0, requested=2, final=0, started=instant, finished=instant)
    return WriteResult(**{**values, **fields})


def test_raise_for_maps_every_verdict() -> None:
    """Confirmed and skipped return; a refusal is a ServiceValidationError; the rest are HomeAssistantError."""
    profile = sc.catalogue().models["anj_4000w_24v_p1"]
    for verdict in (Verdict.CONFIRMED, Verdict.SKIPPED):
        raise_for(_result(verdict), profile)
    with pytest.raises(ServiceValidationError) as refused:
        raise_for(_result(Verdict.REFUSED, refusal=Refusal(RefusalReason.LOCKED, placeholders={"program": "01"})),
                  profile)
    assert (refused.value.translation_key, refused.value.translation_placeholders) == ("refused_locked",
                                                                                      {"program": "01"})
    with pytest.raises(HomeAssistantError) as mismatch:
        raise_for(_result(Verdict.MISMATCH), profile)
    assert mismatch.value.translation_key == "write_mismatch"
    assert mismatch.value.translation_placeholders == {"requested": "SBU", "final": "UTI", "program": "01"}
    with pytest.raises(HomeAssistantError) as rejected:
        raise_for(_result(Verdict.REJECTED, reject_meaning=RejectMeaning.READ_ONLY, exception_code=1), profile)
    assert rejected.value.translation_key == "write_rejected_read_only"
    for verdict in (Verdict.UNCONFIRMED, Verdict.CANCELLED):
        with pytest.raises(HomeAssistantError) as other:
            raise_for(_result(verdict, final=None), profile)
        assert other.value.translation_domain == DOMAIN and other.value.translation_key == f"write_{verdict}"


async def test_every_platform_class_declares_its_unrecorded_attributes(h: StubHarness) -> None:
    """Each platform class's combined unrecorded set covers every spec of its platform (DEVELOPING §5.6)."""
    entry, _ = await sc.ready(h, level=ControlLevel.EXPERT)
    for entity in stubs.platform_entities(h.hass).values():
        spec = entity.spec  # type: ignore[attr-defined]
        assert UNRECORDED[spec.platform] <= type(entity).combined_unrecorded_attributes


# ================================================================ the stubs against the HA lines they cite

async def test_stub_store_delay_keeps_the_earlier_timer_and_writes_later(tmp_path: Path) -> None:
    """HA:helpers/storage.py L533-571: a later delayed save keeps the timer and moves the write to the later time."""
    hass = stubs_kernel.HomeAssistant(tmp_path)
    store = stubs.Store(hass, 1, "probe")
    store.async_delay_save(lambda: {"n": 1}, 0.05)
    first = store._delay_handle
    store.async_delay_save(lambda: {"n": 2}, 0.2)
    assert store._delay_handle is first and store._next_write_time > first.when()
    await asyncio.sleep(0.1)
    await hass.async_block_till_done()
    assert not os.path.exists(store.path)
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()
    assert json.loads(Path(store.path).read_text())["data"] == {"n": 2}


async def test_stub_store_versions_and_corruption(tmp_path: Path) -> None:
    """L369-515: corrupt JSON is moved aside and gives None; a newer major version raises."""
    hass = stubs_kernel.HomeAssistant(tmp_path)
    store = stubs.Store(hass, 1, "probe")
    Path(store.path).parent.mkdir(parents=True)
    Path(store.path).write_text("{")
    assert await store.async_load() is None and not os.path.exists(store.path)
    assert any(name.startswith("probe.corrupt.") for name in os.listdir(Path(store.path).parent))
    Path(store.path).write_text(json.dumps({"version": 2, "key": "probe", "data": {}}))
    with pytest.raises(stubs_kernel.UnsupportedStorageVersionError):
        await store.async_load()


async def test_stub_store_defers_to_the_final_write_while_stopping(tmp_path: Path) -> None:
    """L517-531, L617-620: a save while stopping is written at the final write."""
    hass = stubs_kernel.HomeAssistant(tmp_path)
    store = stubs.Store(hass, 1, "probe")
    hass.set_state(CoreState.stopping)
    await store.async_save({"n": 1})
    assert not os.path.exists(store.path)
    hass.bus.async_fire_internal(stubs_kernel.EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert json.loads(Path(store.path).read_text())["data"] == {"n": 1}


async def test_stub_coordinator_rearms_on_set_updated_data_and_notifies_once(tmp_path: Path) -> None:
    """HA:helpers/update_coordinator.py L435-652: set_updated_data re-arms; a refresh finishes, then notifies once."""
    hass = stubs_kernel.HomeAssistant(tmp_path)
    order: list[str] = []

    class Probe(stubs.DataUpdateCoordinator[int]):
        async def _async_update_data(self) -> int:
            return 1

        def _async_refresh_finished(self) -> None:
            order.append("finished")

    coordinator = Probe(hass, logging.getLogger("probe"), config_entry=None, name="probe",
                        update_interval=timedelta(seconds=60))
    coordinator.async_add_listener(lambda: order.append("listener"))
    first = coordinator._unsub_refresh
    coordinator.async_set_updated_data(2)
    assert coordinator._unsub_refresh is not first
    await coordinator.async_refresh()
    assert order == ["listener", "finished", "listener"]


def test_stub_registry_keeps_deleted_entities(tmp_path: Path) -> None:
    """HA:helpers/entity_registry.py L1685-1708, L1812-1858: a re-created entity takes back its id, name, options."""
    hass = stubs_kernel.HomeAssistant(tmp_path)
    registry = stubs.entity_registry(hass)
    found = registry.async_get_or_create("select", DOMAIN, "u1", suggested_object_id="x")
    registry.async_update_entity(found.entity_id, new_entity_id="select.mine", name="Mine", options={"a": {"b": 1}})
    registry.async_remove("select.mine")
    assert registry.async_get("select.mine") is None
    back = registry.async_get_or_create("select", DOMAIN, "u1", suggested_object_id="x")
    assert (back.entity_id, back.name, dict(back.options)) == ("select.mine", "Mine", {"a": {"b": 1}})


def test_stub_issue_refresh_deletes_what_it_did_not_touch(tmp_path: Path) -> None:
    """HA:helpers/issue_registry.py L144-238, L457-490: issues of the scope not created again are deleted."""
    hass = stubs_kernel.HomeAssistant(tmp_path)
    entry = stubs_kernel.ConfigEntry(domain=DOMAIN)
    hass.config_entries._entries[entry.entry_id] = entry
    for issue_id in ("a", "b"):
        ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id, is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="k")
    with ir.async_refresh_issues(hass, DOMAIN, config_entry_id=entry.entry_id):
        ir.async_create_issue(hass, DOMAIN, "a", config_entry_id=entry.entry_id, is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="k")
    assert set(ir.async_get(hass).issues) == {(DOMAIN, "a")}
    with pytest.raises(HomeAssistantError):
        ir.async_create_issue(hass, DOMAIN, "c", config_entry_id="unknown", is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="k")


def test_stub_modbus_binds_exactly_the_two_names() -> None:
    """HA:components/modbus/__init__.py L8-20: the package binds async_get_unit and async_get_temporary_unit."""
    import homeassistant.components.modbus as modbus
    assert {name for name in vars(modbus) if not name.startswith("_")} == {"async_get_unit",
                                                                          "async_get_temporary_unit"}


def test_stub_sensor_refuses_what_ha_refuses() -> None:
    """HA:components/sensor/entity.py L528-667: options without enum, a naive timestamp, a non-number with a unit."""
    from homeassistant.components.sensor import SensorEntity

    def sensor(**attrs: Any) -> Any:
        entity = SensorEntity()
        for name, value in attrs.items():
            setattr(entity, f"_attr_{name}", value)
        return entity

    with pytest.raises(ValueError):
        _ = sensor(options=["a"], native_value="a").state
    with pytest.raises(ValueError):
        _ = sensor(device_class="enum", options=["a"], native_value="b").state
    with pytest.raises(ValueError):
        _ = sensor(device_class="timestamp", native_value=1.0).state
    with pytest.raises(ValueError):
        _ = sensor(native_unit_of_measurement="V", native_value="high").state
    assert sensor(device_class="enum", options=["a"], native_value="a").state == "a"


def test_setup_error_class_is_translated() -> None:
    """A setup error carries our domain and key (INV16)."""
    from custom_components.hybrid_inverter.runtime import ha_error
    error = ha_error(ConfigEntryError, "invalid_entry")
    assert (error.translation_domain, error.translation_key) == (DOMAIN, "invalid_entry") and str(error)


def test_registry_reconcile_is_exactly_the_wanted_set(tmp_path: Path) -> None:
    """Setup removes the entry's registry entries it no longer provides, and only those (DEVELOPING §5.8)."""
    from custom_components.hybrid_inverter.registry import async_reconcile_entities
    hass = stubs_kernel.HomeAssistant(tmp_path)
    entry = stubs_kernel.ConfigEntry(domain=DOMAIN)
    registry = er.async_get(hass)
    for platform, unique_id in (("sensor", "s_a"), ("number", "s_b"), ("select", "s_b")):
        registry.async_get_or_create(platform, DOMAIN, unique_id, suggested_object_id=unique_id, config_entry=entry)
    assert async_reconcile_entities(hass, entry, frozenset({("sensor", "s_a"), ("select", "s_b")})) == 1
    assert {(e.domain, e.unique_id) for e in er.async_entries_for_config_entry(registry, entry.entry_id)} == {
        ("sensor", "s_a"), ("select", "s_b")}
