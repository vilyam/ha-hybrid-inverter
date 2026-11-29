"""The runtime stubs of the glue tests: the Home Assistant modules the runtime glue imports, as thin mirrors.

``tests/glue/conftest.py`` installs ``MODULES`` after the kernel, only without a real Home Assistant. Each semantic the
glue relies on mirrors Home Assistant 2026.11.2 and cites it as ``HA:<file> L<lines>``; everything else is a plain
container. Defined here: ``homeassistant.util.uuid``, ``.helpers.storage`` (the Store), ``.helpers.update_coordinator``,
``.helpers.entity``, ``.helpers.entity_platform`` (with the entity platform, plugged into the kernel's platform
driver), ``.helpers.entity_registry``, ``.helpers.device_registry``, ``.helpers.issue_registry``,
``.helpers.translation``, the six entity platforms, ``.components.modbus``, ``.components.usb`` and
``.components.network``. Deliberate
simplifications: a refresh has no debouncer; the modbus stub keeps one in-memory connection per endpoint for the
life of the instance (a device keeps its registers across reloads), while it counts holds and raises
``device_in_use`` as Home Assistant does; entity ids are ``<platform>.inverter_<key>`` with Home Assistant's ``_2``
suffixes. The state machine is attached to an instance on first use (``states``).
"""
from __future__ import annotations

import asyncio
import dataclasses
import importlib
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from types import MappingProxyType
from typing import Any, Protocol

from modbus_connection import ModbusSerialParams, ModbusTcpParams
from modbus_connection.mock import MockModbusConnection, MockModbusUnit

from tests.glue import stubs_kernel as k
from tests.support.stubkit import ROOT, module

_LOGGER = logging.getLogger(__name__)
STATE_UNAVAILABLE, STATE_UNKNOWN, STATE_ON, STATE_OFF = "unavailable", "unknown", "on", "off"
FLOAT_PRECISION = abs(math.floor(math.log10(abs(sys.float_info.epsilon)))) - 1     # HA:helpers/entity.py L82
CONTEXT_RECENT_TIME_SECONDS = 5                                                    # HA:helpers/entity.py L87
_REGISTRIES = {"entity": "stub_entity_registry", "device": "stub_device_registry", "issue": "stub_issue_registry"}


# =============================================================== homeassistant.util.uuid

def random_uuid_hex() -> str:
    """A random UUID as hex (HA:util/uuid.py)."""
    return uuid.uuid4().hex


# =============================================================== the state machine (hass.states)

@dataclasses.dataclass(slots=True)
class State:
    """A written entity state."""

    entity_id: str
    state: str
    attributes: Mapping[str, Any]
    context: k.Context
    last_changed: datetime


class StateMachine:
    """`hass.states`: the states the entities wrote; a change fires state_changed."""

    def __init__(self, hass: k.HomeAssistant) -> None:
        """Start empty."""
        self._hass = hass
        self._states: dict[str, State] = {}

    def get(self, entity_id: str) -> State | None:
        """The entity's state, or None."""
        return self._states.get(entity_id)

    def async_all(self, domain: str | None = None) -> list[State]:
        """Every state, of one domain when given."""
        return [s for s in self._states.values() if domain is None or s.entity_id.startswith(f"{domain}.")]

    def async_set(self, entity_id: str, state: str, attributes: Mapping[str, Any], context: k.Context | None) -> None:
        """Write a state; an unchanged one keeps last_changed, a changed one fires state_changed."""
        old = self._states.get(entity_id)
        attrs = MappingProxyType(dict(attributes))
        if old is not None and old.state == state and dict(old.attributes) == dict(attrs):
            return
        new = State(entity_id, state, attrs, context or k.Context(), datetime.now(UTC))
        self._states[entity_id] = new
        self._hass.bus.async_fire_internal("state_changed", {"entity_id": entity_id, "old_state": old,
                                                             "new_state": new}, new.context)

    def async_remove(self, entity_id: str) -> None:
        """Remove a state."""
        self._states.pop(entity_id, None)


def states(hass: k.HomeAssistant) -> StateMachine:
    """The instance's state machine, attached on first use."""
    if not isinstance(getattr(hass, "states", None), StateMachine):
        hass.states = StateMachine(hass)  # type: ignore[attr-defined]
    return hass.states  # type: ignore[attr-defined,no-any-return]


def _registry[R](hass: k.HomeAssistant, kind: str, factory: Callable[[k.HomeAssistant], R]) -> R:
    """A per-instance registry singleton (HA:helpers/singleton.py)."""
    if (found := hass.data.get(_REGISTRIES[kind])) is None:
        found = hass.data[_REGISTRIES[kind]] = factory(hass)
    return found  # type: ignore[no-any-return]


# =============================================================== homeassistant.helpers.storage

STORAGE_DIR = ".storage"


class Store[T]:
    """A versioned JSON file under `.storage` (HA:helpers/storage.py L292-672)."""

    def __init__(self, hass: k.HomeAssistant, version: int, key: str, private: bool = False, *,
                 atomic_writes: bool = False, encoder: Any = None, max_readable_version: int | None = None,
                 minor_version: int = 1, read_only: bool = False, serialize_in_event_loop: bool = True) -> None:
        """Keep the versions and the key; nothing is read yet."""
        self.version, self.minor_version, self.key, self.hass = version, minor_version, key, hass
        self._max_readable_version = version if max_readable_version is None else max_readable_version
        self._data: dict[str, Any] | None = None
        self._delay_handle: asyncio.TimerHandle | None = None
        self._unsub_final_write_listener: Callable[[], None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_write_time = 0.0
        self.atomic_writes = atomic_writes

    @property
    def path(self) -> str:
        """The file's path."""
        return self.hass.config.path(STORAGE_DIR, self.key)

    async def async_load(self) -> T | None:
        """The stored data: a pending write first; corrupt JSON is moved aside and gives None (L369-515)."""
        if self._data is not None:
            data = dict(self._data)
            if "data_func" in data:
                data["data"] = data.pop("data_func")()
            data = json.loads(json.dumps(data))
        else:
            try:
                text = await self.hass.async_add_executor_job(self._read)
            except json.JSONDecodeError as err:
                isotime = datetime.now(UTC).isoformat()
                corrupt = f"{self.path}.corrupt.{isotime}"
                await self.hass.async_add_executor_job(os.rename, self.path, corrupt)
                _LOGGER.error("Unrecoverable error decoding storage %s; saved as %s: %s", self.key, corrupt, err)
                async_create_issue(self.hass, k.HOMEASSISTANT_DOMAIN, f"storage_corruption_{self.key}_{isotime}",
                                   is_fixable=True, is_persistent=True, severity=IssueSeverity.CRITICAL,
                                   translation_key="storage_corruption")
                return None
            if not text:
                return None
            data = text
        data.setdefault("minor_version", 1)
        if data["version"] == self.version and data["minor_version"] == self.minor_version:
            return data["data"]  # type: ignore[no-any-return]
        if data["version"] > self._max_readable_version:
            raise k.UnsupportedStorageVersionError(self.key, data["version"], self._max_readable_version)
        if data["version"] != self.version:
            raise NotImplementedError("the stub Store migrates minor versions only")
        stored = data["data"]
        await self.async_save(stored)
        return stored  # type: ignore[no-any-return]

    def _read(self) -> dict[str, Any] | None:
        try:
            with open(self.path, encoding="utf-8") as handle:
                return json.load(handle)  # type: ignore[no-any-return]
        except FileNotFoundError:
            return None

    async def async_save(self, data: T) -> None:
        """Save now; while HA is stopping the write waits for the final write (L517-531)."""
        self._data = {"version": self.version, "minor_version": self.minor_version, "key": self.key, "data": data}
        if self.hass.state is k.CoreState.stopping:
            self._async_ensure_final_write_listener()
            return
        await self._async_handle_write_data()

    @k.callback
    def async_delay_save(self, data_func: Callable[[], T], delay: float = 0) -> None:
        """Save later: an earlier timer is kept and the write moves to the later time (L533-571)."""
        self._data = {"version": self.version, "minor_version": self.minor_version, "key": self.key,
                      "data_func": data_func}
        next_when = self.hass.loop.time() + delay
        if self._delay_handle and self._delay_handle.when() < next_when:
            self._next_write_time = next_when
            return
        self._async_cleanup_delay_listener()
        self._async_ensure_final_write_listener()
        if self.hass.state is k.CoreState.stopping:
            return
        self._async_reschedule_delayed_write(next_when)

    def _async_reschedule_delayed_write(self, when: float) -> None:
        self._delay_handle = self.hass.loop.call_at(when, self._async_schedule_callback_delayed_write)

    def _async_schedule_callback_delayed_write(self) -> None:
        if self.hass.loop.time() < self._next_write_time:     # the timer fired before a later save's time
            self._async_reschedule_delayed_write(self._next_write_time)
            return
        self.hass.async_create_task_internal(self._async_callback_delayed_write(), eager_start=True)

    def _async_ensure_final_write_listener(self) -> None:
        if self._unsub_final_write_listener is None:
            self._unsub_final_write_listener = self.hass.bus.async_listen_once(
                k.EVENT_HOMEASSISTANT_FINAL_WRITE, self._async_callback_final_write)

    def _async_cleanup_final_write_listener(self) -> None:
        if self._unsub_final_write_listener is not None:
            self._unsub_final_write_listener()
            self._unsub_final_write_listener = None

    def _async_cleanup_delay_listener(self) -> None:
        if self._delay_handle is not None:
            self._delay_handle.cancel()
            self._delay_handle = None

    async def _async_callback_delayed_write(self) -> None:
        if self.hass.state is k.CoreState.stopping:
            self._async_ensure_final_write_listener()
            return
        await self._async_handle_write_data()

    async def _async_callback_final_write(self, _event: k.Event) -> None:
        """HA's final write flushes a pending save (L617-620)."""
        self._unsub_final_write_listener = None
        await self._async_handle_write_data()

    async def _async_handle_write_data(self) -> None:
        """Write the pending data once; `data_func` runs at write time (L622-643)."""
        async with self._write_lock:
            self._async_cleanup_delay_listener()
            self._async_cleanup_final_write_listener()
            if self._data is None:
                return
            data, self._data = self._data, None
            if "data_func" in data:
                data["data"] = data.pop("data_func")()
            await self.hass.async_add_executor_job(self._write, json.dumps(data, indent=2))

    def _write(self, text: str) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(text)

    async def async_remove(self) -> None:
        """Drop a pending write and delete the file (L664-674)."""
        self._data = None
        self._async_cleanup_delay_listener()
        self._async_cleanup_final_write_listener()
        async with self._write_lock:
            await self.hass.async_add_executor_job(partial(_unlink, self.path))


def _unlink(path: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(path)


# =============================================================== homeassistant.helpers.entity

class Entity:
    """The entity base: `_attr_*` properties, the context, the state write (HA:helpers/entity.py)."""

    entity_id: str = None  # type: ignore[assignment]
    hass: k.HomeAssistant = None  # type: ignore[assignment]
    platform: Any = None
    registry_entry: RegistryEntry | None = None
    _context: k.Context | None = None
    _context_set: float | None = None
    _on_remove: list[Callable[[], None]] | None = None
    _entity_component_unrecorded_attributes: frozenset[str] = frozenset()
    _unrecorded_attributes: frozenset[str] = frozenset()
    _attr_available = True
    _attr_device_info: Any = None
    _attr_should_poll = True
    _attr_unique_id: str | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Combine the unrecorded attributes once per class (L593-600, L639-644)."""
        super().__init_subclass__(**kwargs)
        cls.combined_unrecorded_attributes = cls._entity_component_unrecorded_attributes | cls._unrecorded_attributes

    def _attr(self, name: str, default: Any = None) -> Any:
        return getattr(self, f"_attr_{name}", default)

    @property
    def unique_id(self) -> str | None:
        """The unique id."""
        return self._attr_unique_id

    @property
    def has_entity_name(self) -> bool:
        """True: the name describes the entity alone."""
        return bool(self._attr("has_entity_name", False))

    @property
    def translation_key(self) -> str | None:
        """The translation key."""
        return self._attr("translation_key")

    @property
    def device_info(self) -> Any:
        """The device of the entity."""
        return self._attr_device_info

    @property
    def device_class(self) -> str | None:
        """The device class."""
        return self._attr("device_class")

    @property
    def entity_category(self) -> Any:
        """The entity category."""
        return self._attr("entity_category")

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Enabled when first registered."""
        return bool(self._attr("entity_registry_enabled_default", True))

    @property
    def unit_of_measurement(self) -> str | None:
        """The unit."""
        return self._attr("unit_of_measurement")

    @property
    def available(self) -> bool:
        """Available."""
        return self._attr_available

    @property
    def state(self) -> Any:
        """The state."""
        return self._attr("state", STATE_UNKNOWN)

    @property
    def capability_attributes(self) -> Mapping[str, Any] | None:
        """Attributes that explain the capabilities (registered with the entity)."""
        return None

    @property
    def state_attributes(self) -> Mapping[str, Any] | None:
        """The platform's own attributes."""
        return None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """The integration's attributes."""
        return self._attr("extra_state_attributes")

    @property
    def enabled(self) -> bool:
        """Not disabled in the registry."""
        return self.registry_entry is None or not self.registry_entry.disabled

    @k.callback
    def async_set_context(self, context: k.Context) -> None:
        """Set the context the entity operates under (L1012-1015)."""
        self._context = context
        self._context_set = time.time()

    @k.callback
    def async_on_remove(self, func: Callable[[], None]) -> None:
        """Run `func` when the entity is removed."""
        if self._on_remove is None:
            self._on_remove = []
        self._on_remove.append(func)

    async def async_internal_added_to_hass(self) -> None:
        """The platform's own add step."""

    async def async_added_to_hass(self) -> None:
        """Run when the entity is added."""

    async def async_will_remove_from_hass(self) -> None:
        """Run before the entity is removed."""

    def _stringify_state(self, available: bool) -> str:
        """The state as text: unavailable, unknown, a float at machine precision (L1105-1118)."""
        if not available:
            return STATE_UNAVAILABLE
        if (state := self.state) is None:
            return STATE_UNKNOWN
        if isinstance(state, float):
            return f"{state:.{FLOAT_PRECISION}}"
        return str(state)

    @k.callback
    def async_write_ha_state(self) -> None:
        """Write the state; the extra attributes only while available; a context only while recent (L1093-1345)."""
        attr = dict(self.capability_attributes or {})
        available = self.available
        state = self._stringify_state(available)
        if available:
            attr |= self.state_attributes or {}
            attr |= self.extra_state_attributes or {}
        if (unit := self.unit_of_measurement) is not None:
            attr["unit_of_measurement"] = unit
        if (device_class := self.device_class) is not None:
            attr["device_class"] = str(device_class)
        if self._context_set is not None and time.time() - self._context_set > CONTEXT_RECENT_TIME_SECONDS:
            self._context, self._context_set = None, None
        states(self.hass).async_set(self.entity_id, state, attr, self._context)

    async def async_remove(self) -> None:
        """Remove the entity and its state."""
        while self._on_remove:
            self._on_remove.pop()()
        await self.async_will_remove_from_hass()
        states(self.hass).async_remove(self.entity_id)


class ToggleEntity(Entity):
    """An entity that is on or off."""

    @property
    def is_on(self) -> bool | None:
        """On, off or unknown."""
        return self._attr("is_on")

    @property
    def state(self) -> str | None:
        """on, off or None (L1932-1936)."""
        if (is_on := self.is_on) is None:
            return None
        return STATE_ON if is_on else STATE_OFF


# =============================================================== homeassistant.helpers.update_coordinator

class UpdateFailed(k.HomeAssistantError):
    """An update failed."""


class DataUpdateCoordinator[T]:
    """One timer, one refresh, many listeners (HA:helpers/update_coordinator.py L71-655; no debouncer)."""

    def __init__(self, hass: k.HomeAssistant, logger: logging.Logger, *, config_entry: Any = k.UNDEFINED, name: str,
                 update_interval: timedelta | None = None, update_method: Callable[[], Any] | None = None,
                 setup_method: Callable[[], Any] | None = None, request_refresh_debouncer: Any = None,
                 always_update: bool = True) -> None:
        """Keep the interval; the entry's unload shuts the coordinator down (L88-155)."""
        self.hass, self.logger, self.name, self.update_method = hass, logger, name, update_method
        self.update_interval = update_interval
        self.config_entry = k.current_entry.get() if config_entry is k.UNDEFINED else config_entry
        self.always_update = always_update
        self.data: T = None  # type: ignore[assignment]
        self._microsecond = 0.05
        self._listeners: dict[int, tuple[Callable[[], None], Any]] = {}
        self._last_listener_id = 0
        self._unsub_refresh: Callable[[], None] | None = None
        self.refresh_handle: asyncio.TimerHandle | None = None    # the stub's handle to the timer, for the tests
        self._shutdown_requested = False
        self.last_update_success = True
        self.last_exception: BaseException | None = None
        if self.config_entry:
            self.config_entry.async_on_unload(self.async_shutdown)

    @k.callback
    def async_add_listener(self, update_callback: Callable[[], None], context: Any = None) -> Callable[[], None]:
        """Listen; the first listener starts the timer (L178-191)."""
        schedule_refresh = not self._listeners
        self._last_listener_id += 1
        self._listeners[self._last_listener_id] = (update_callback, context)
        if schedule_refresh:
            self._schedule_refresh()
        return partial(self._remove_listener, self._last_listener_id)

    def _remove_listener(self, listener_id: int) -> None:
        self._listeners.pop(listener_id)
        if not self._listeners:
            self._async_unsub_refresh()

    @k.callback
    def async_update_listeners(self) -> None:
        """Call every listener; an error is logged (L205-214)."""
        for update_callback, _ in list(self._listeners.values()):
            try:
                update_callback()
            except Exception:
                self.logger.exception("Unexpected error updating listener %s for %s", id(update_callback), self.name)

    async def async_shutdown(self) -> None:
        """Cancel the timer and ignore later refreshes."""
        self._shutdown_requested = True
        self._async_unsub_refresh()

    def _async_unsub_refresh(self) -> None:
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

    @property
    def _update_interval_seconds(self) -> float | None:
        return None if self.update_interval is None else self.update_interval.total_seconds()

    @k.callback
    def _schedule_refresh(self) -> None:
        """Arm the timer one interval after now: the next poll counts from the end of this one (L260-295)."""
        if self._update_interval_seconds is None:
            return
        if self.config_entry and self.config_entry.pref_disable_polling:
            return
        self._async_unsub_refresh()
        loop = self.hass.loop
        handle = loop.call_at(int(loop.time()) + self._microsecond + self._update_interval_seconds,
                              self._wrap_handle_refresh_interval)
        self._unsub_refresh, self.refresh_handle = handle.cancel, handle

    @k.callback
    def _wrap_handle_refresh_interval(self) -> None:
        """The timer fired: refresh in a background task of the entry (L297-311)."""
        if self.config_entry:
            self.config_entry.async_create_background_task(self.hass, self._handle_refresh_interval(),
                                                           name=f"{self.name} refresh", eager_start=True)
        else:
            self.hass.async_create_background_task(self._handle_refresh_interval(), f"{self.name} refresh")

    async def _handle_refresh_interval(self, _now: datetime | None = None) -> None:
        self._unsub_refresh = None
        await self._async_refresh(log_failures=True, scheduled=True)

    async def async_request_refresh(self) -> None:
        """Refresh now (the stub has no debouncer)."""
        await self._async_refresh()

    async def _async_update_data(self) -> T:
        if self.update_method is None:
            raise NotImplementedError("Update method not implemented")
        return await self.update_method()  # type: ignore[no-any-return]

    async def async_config_entry_first_refresh(self) -> None:
        """The first refresh of a setting-up entry; a failure is ConfigEntryNotReady (L332-372)."""
        if self.config_entry is None or self.config_entry.state is not k.ConfigEntryState.SETUP_IN_PROGRESS:
            raise k.ConfigEntryError("first refresh outside the entry's setup")
        await self._async_refresh(log_failures=False, raise_on_auth_failed=True, raise_on_entry_error=True)
        if not self.last_update_success:
            raise k.ConfigEntryNotReady() from self.last_exception

    async def async_refresh(self) -> None:
        """Refresh now and log errors."""
        await self._async_refresh(log_failures=True)

    async def _async_refresh(self, log_failures: bool = True, raise_on_auth_failed: bool = False,
                             scheduled: bool = False, raise_on_entry_error: bool = False) -> None:
        """Fetch; re-arm the timer after the fetch; refresh_finished, then the listeners once (L435-614)."""
        self._async_unsub_refresh()
        if self._shutdown_requested or (scheduled and self.hass.is_stopping):
            return
        previous_update_success, previous_data = self.last_update_success, self.data
        try:
            self.data = await self._async_update_data()
        except asyncio.CancelledError as err:
            self.last_exception, self.last_update_success = err, False
            if (task := asyncio.current_task()) and task.cancelling() > 0:
                raise
        except (k.ConfigEntryError, k.ConfigEntryAuthFailed) as err:
            self.last_exception, self.last_update_success = err, False
            if raise_on_entry_error or raise_on_auth_failed:
                raise
        except Exception as err:
            self.last_exception, self.last_update_success = err, False
            self.logger.exception("Unexpected error fetching %s data", self.name)
        else:
            self.last_update_success = True
        finally:
            if self._listeners and not self.hass.is_stopping:
                self._schedule_refresh()
        self._async_refresh_finished()
        if not self.last_update_success and not previous_update_success:
            return
        if self.always_update or self.last_update_success != previous_update_success or previous_data != self.data:
            self.async_update_listeners()

    @k.callback
    def _async_refresh_finished(self) -> None:
        """A refresh finished, before the listeners run; for subclasses (L616-623)."""

    @k.callback
    def async_set_updated_data(self, data: T) -> None:
        """Set the data, re-arm the timer, notify (L634-652)."""
        self._async_unsub_refresh()
        self.data = data
        self.last_update_success = True
        if self._listeners:
            self._schedule_refresh()
        self.async_update_listeners()


class BaseCoordinatorEntity[C](Entity):
    """An entity fed by a coordinator (L665-704)."""

    def __init__(self, coordinator: C, context: Any = None) -> None:
        """Keep the coordinator."""
        self.coordinator = coordinator
        self.coordinator_context = context

    @property
    def should_poll(self) -> bool:
        """Never polled: the coordinator notifies."""
        return False

    async def async_added_to_hass(self) -> None:
        """Listen to the coordinator."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(  # type: ignore[attr-defined]
            self._handle_coordinator_update, self.coordinator_context))

    @k.callback
    def _handle_coordinator_update(self) -> None:
        """Write the state."""
        self.async_write_ha_state()


class CoordinatorEntity[C](BaseCoordinatorEntity[C]):
    """Available while the last update succeeded (L706-740)."""

    @property
    def available(self) -> bool:
        """Available while the last update succeeded."""
        return bool(self.coordinator.last_update_success)  # type: ignore[attr-defined]


# =============================================================== homeassistant.helpers.device_registry

@dataclasses.dataclass(kw_only=True)
class DeviceInfo:
    """Entity device information (HA:helpers/device_registry.py L282-312: keyword fields, dict-style access)."""

    configuration_url: str | None = None
    identifiers: set[tuple[str, str]] = dataclasses.field(default_factory=set)
    manufacturer: str | None = None
    model: str | None = None
    model_id: str | None = None
    name: str | None = None
    serial_number: str | None = None
    sw_version: str | None = None
    hw_version: str | None = None
    translation_key: str | None = None
    translation_placeholders: Mapping[str, str] | None = None

    def __getitem__(self, key: str) -> Any:
        """Dict-style read of a field."""
        return getattr(self, key)


@dataclasses.dataclass(slots=True)
class DeviceEntry:
    """A registered device."""

    id: str
    config_entries: set[str]
    identifiers: set[tuple[str, str]]
    manufacturer: str | None
    model: str | None
    model_id: str | None
    serial_number: str | None
    sw_version: str | None
    translation_key: str | None


class DeviceRegistry:
    """The devices, by identifiers."""

    def __init__(self, hass: k.HomeAssistant) -> None:
        """Start empty; a removed config entry leaves its devices."""
        self.devices: dict[str, DeviceEntry] = {}
        hass.config_entries.removal_hooks.append(self._remove_config_entry)

    def async_get_or_create(self, *, config_entry_id: str, identifiers: set[tuple[str, str]], **info: Any) -> DeviceEntry:
        """The device with these identifiers, created or updated."""
        found = next((d for d in self.devices.values()
                      if config_entry_id in d.config_entries and d.identifiers & set(identifiers)), None)
        fields = {name: info.get(name) for name in ("manufacturer", "model", "model_id", "serial_number", "sw_version",
                                                     "translation_key")}
        if found is None:
            found = DeviceEntry(uuid.uuid4().hex, {config_entry_id}, set(identifiers), **fields)
        else:
            found = dataclasses.replace(found, config_entries=found.config_entries | {config_entry_id}, **fields)
        self.devices[found.id] = found
        return found

    def async_get_device_by_identifier(self, identifier: tuple[str, str], config_entry_id: str) -> DeviceEntry | None:
        """The device of this config entry that has the identifier."""
        return next((d for d in self.devices.values()
                     if config_entry_id in d.config_entries and identifier in d.identifiers), None)

    def _remove_config_entry(self, entry: k.ConfigEntry) -> None:
        for device in [d for d in self.devices.values() if d.config_entries == {entry.entry_id}]:
            del self.devices[device.id]


def device_registry(hass: k.HomeAssistant) -> DeviceRegistry:
    """The instance's device registry."""
    return _registry(hass, "device", DeviceRegistry)


# =============================================================== homeassistant.helpers.entity_registry

class RegistryEntryDisabler(StrEnum):
    """Who disabled an entity."""

    CONFIG_ENTRY = "config_entry"
    DEVICE = "device"
    HASS = "hass"
    INTEGRATION = "integration"
    USER = "user"


@dataclasses.dataclass(slots=True)
class RegistryEntry:
    """A registered entity; `domain` is the entity's platform, `platform` the integration."""

    entity_id: str
    unique_id: str
    platform: str
    config_entry_id: str | None = None
    device_id: str | None = None
    disabled_by: RegistryEntryDisabler | None = None
    name: str | None = None
    options: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    translation_key: str | None = None
    entity_category: Any = None
    id: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def domain(self) -> str:
        """The entity's platform."""
        return self.entity_id.partition(".")[0]

    @property
    def disabled(self) -> bool:
        """Disabled by anyone."""
        return self.disabled_by is not None


@dataclasses.dataclass(slots=True)
class DeletedRegistryEntry:
    """What a removed entity leaves behind (HA:helpers/entity_registry.py L1812-1858)."""

    entity_id: str
    unique_id: str
    platform: str
    config_entry_id: str | None
    disabled_by: RegistryEntryDisabler | None
    id: str
    name: str | None
    options: Mapping[str, Any]


class EntityRegistry:
    """The entities, with the deleted-entity memory that gives a re-created entity its old id, name and options."""

    def __init__(self, hass: k.HomeAssistant) -> None:
        """Start empty; a removed config entry takes its entities with it."""
        self.hass = hass
        self.entities: dict[str, RegistryEntry] = {}
        self.deleted_entities: dict[tuple[str, str, str], DeletedRegistryEntry] = {}
        hass.config_entries.removal_hooks.append(self._remove_config_entry)

    def async_get(self, entity_id: str) -> RegistryEntry | None:
        """The entry of an entity id."""
        return self.entities.get(entity_id)

    def async_get_entity_id(self, domain: str, platform: str, unique_id: str) -> str | None:
        """The entity id of (domain, platform, unique_id)."""
        return next((e.entity_id for e in self.entities.values()
                     if (e.domain, e.platform, e.unique_id) == (domain, platform, unique_id)), None)

    def _free_entity_id(self, entity_id: str) -> str:
        found, n = entity_id, 2
        while found in self.entities:
            found, n = f"{entity_id}_{n}", n + 1
        return found

    def async_get_or_create(self, domain: str, platform: str, unique_id: str, *, suggested_object_id: str,
                            config_entry: k.ConfigEntry | None = None, device_id: str | None = None,
                            disabled_by: RegistryEntryDisabler | None = None, translation_key: str | None = None,
                            entity_category: Any = None) -> RegistryEntry:
        """The entity, created or updated; a deleted one comes back with its id, name and options (L1602-1720)."""
        if (entity_id := self.async_get_entity_id(domain, platform, unique_id)) is not None:
            found = dataclasses.replace(self.entities[entity_id], device_id=device_id, translation_key=translation_key,
                                        entity_category=entity_category)
            self.entities[entity_id] = found
            return found
        deleted = self.deleted_entities.pop((domain, platform, unique_id), None)
        if deleted is not None and deleted.entity_id not in self.entities:
            entity_id, name, options, registry_id = deleted.entity_id, deleted.name, deleted.options, deleted.id
            disabled_by = deleted.disabled_by
        else:
            entity_id = self._free_entity_id(f"{domain}.{suggested_object_id}")
            name, options, registry_id = None, {}, uuid.uuid4().hex
        found = RegistryEntry(entity_id, unique_id, platform, None if config_entry is None else config_entry.entry_id,
                              device_id, disabled_by, name, options, translation_key, entity_category, registry_id)
        self.entities[entity_id] = found
        return found

    def async_remove(self, entity_id: str) -> None:
        """Remove an entity; its id, name and options are kept in the deleted-entity memory (L1812-1858)."""
        if (entity := self.entities.pop(entity_id, None)) is None:
            return
        self.deleted_entities[(entity.domain, entity.platform, entity.unique_id)] = DeletedRegistryEntry(
            entity_id, entity.unique_id, entity.platform, entity.config_entry_id, entity.disabled_by, entity.id,
            entity.name, entity.options)

    def async_update_entity(self, entity_id: str, *, new_entity_id: str | None = None, name: Any = k.UNDEFINED,
                            disabled_by: Any = k.UNDEFINED, options: Any = k.UNDEFINED) -> RegistryEntry:
        """Change an entity's id, name, options or disabled flag; an added entity follows a new id."""
        old = self.entities.pop(entity_id)
        changes = {key: value for key, value in (("name", name), ("disabled_by", disabled_by), ("options", options))
                   if value is not k.UNDEFINED}
        new = dataclasses.replace(old, entity_id=new_entity_id or entity_id, **changes)
        self.entities[new.entity_id] = new
        if new.entity_id != entity_id:
            _entity_renamed(self.hass, entity_id, new.entity_id)
        return new

    def _remove_config_entry(self, entry: k.ConfigEntry) -> None:
        for entity_id in [e.entity_id for e in self.entities.values() if e.config_entry_id == entry.entry_id]:
            del self.entities[entity_id]


def entity_registry(hass: k.HomeAssistant) -> EntityRegistry:
    """The instance's entity registry (HA:helpers/entity_registry.py L2763-2767)."""
    return _registry(hass, "entity", EntityRegistry)


def async_entries_for_config_entry(registry: EntityRegistry, config_entry_id: str) -> list[RegistryEntry]:
    """The entries of a config entry (L2840-2844)."""
    return [e for e in registry.entities.values() if e.config_entry_id == config_entry_id]


# =============================================================== homeassistant.helpers.issue_registry

class IssueSeverity(StrEnum):
    """Issue severities (HA:helpers/issue_registry.py L50-56)."""

    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"


@dataclasses.dataclass(frozen=True, slots=True)
class IssueEntry:
    """A repair issue."""

    domain: str
    issue_id: str
    config_entry_id: str | None
    data: Mapping[str, Any] | None
    is_fixable: bool
    is_persistent: bool
    severity: IssueSeverity
    translation_key: str
    translation_placeholders: Mapping[str, str] | None


class IssuesRefresh:
    """A refresh of a set of issues: the ones not created, updated or deleted meanwhile go at the end (L144-238)."""

    def __init__(self, registry: IssueRegistry, keys: set[tuple[str, str]]) -> None:
        """Mark the set untouched."""
        self._registry, self.untouched = registry, set(keys)
        registry.refreshes.append(self)

    def __enter__(self) -> IssuesRefresh:
        """Enter the refresh."""
        return self

    def __exit__(self, exc_type: Any, *_: Any) -> None:
        """Finish (delete the untouched issues), or cancel on an exception."""
        self._registry.refreshes.remove(self)
        if exc_type is None:
            for domain, issue_id in sorted(self.untouched):
                self._registry.async_delete(domain, issue_id)


class IssueRegistry:
    """The repair issues by (domain, issue id)."""

    def __init__(self, hass: k.HomeAssistant) -> None:
        """Start empty."""
        self.hass = hass
        self.issues: dict[tuple[str, str], IssueEntry] = {}
        self.refreshes: list[IssuesRefresh] = []

    def _touch(self, key: tuple[str, str]) -> None:
        for refresh in self.refreshes:
            refresh.untouched.discard(key)

    def async_get_issue(self, domain: str, issue_id: str) -> IssueEntry | None:
        """An issue, or None."""
        return self.issues.get((domain, issue_id))

    def async_get_or_create(self, domain: str, issue_id: str, *, config_entry_id: str | None = None,
                            data: Mapping[str, Any] | None = None, is_fixable: bool, is_persistent: bool,
                            severity: IssueSeverity, translation_key: str,
                            translation_placeholders: Mapping[str, str] | None = None) -> IssueEntry:
        """Create or replace an issue; its config entry must exist (L267-350)."""
        if config_entry_id is not None and self.hass.config_entries.async_get_entry(config_entry_id) is None:
            raise k.HomeAssistantError(f"Can't link issue to unknown config entry {config_entry_id}")
        self._touch((domain, issue_id))
        found = IssueEntry(domain, issue_id, config_entry_id, data, is_fixable, is_persistent, IssueSeverity(severity),
                           translation_key, translation_placeholders)
        self.issues[(domain, issue_id)] = found
        return found

    def async_delete(self, domain: str, issue_id: str) -> None:
        """Delete an issue; a missing one is no error (L352-379)."""
        self._touch((domain, issue_id))
        self.issues.pop((domain, issue_id), None)

    def async_refresh_issues(self, domain: str, *, issue_id_pattern: str | None = None,
                             issue_ids: Iterable[str] | None = None,
                             config_entry_id: str | None = None) -> IssuesRefresh:
        """Begin a refresh of the domain's issues, narrowed down to a config entry (L457-490)."""
        keys = {key for key, issue in self.issues.items() if key[0] == domain
                and (issue_ids is None or key[1] in set(issue_ids))
                and (issue_id_pattern is None or re.match(issue_id_pattern, key[1]))
                and (config_entry_id is None or issue.config_entry_id == config_entry_id)}
        return IssuesRefresh(self, keys)


def issue_registry(hass: k.HomeAssistant) -> IssueRegistry:
    """The instance's issue registry."""
    return _registry(hass, "issue", IssueRegistry)


@k.callback
def async_create_issue(hass: k.HomeAssistant, domain: str, issue_id: str, *, config_entry_id: str | None = None,
                       data: Mapping[str, Any] | None = None, is_fixable: bool, is_persistent: bool = False,
                       severity: IssueSeverity, translation_key: str,
                       translation_placeholders: Mapping[str, str] | None = None, **_: Any) -> None:
    """Create or replace an issue (L593-632)."""
    issue_registry(hass).async_get_or_create(
        domain, issue_id, config_entry_id=config_entry_id, data=data, is_fixable=is_fixable,
        is_persistent=is_persistent, severity=severity, translation_key=translation_key,
        translation_placeholders=translation_placeholders)


@k.callback
def async_delete_issue(hass: k.HomeAssistant, domain: str, issue_id: str) -> None:
    """Delete an issue (L674-687)."""
    issue_registry(hass).async_delete(domain, issue_id)


@k.callback
def async_refresh_issues(hass: k.HomeAssistant, domain: str, *, issue_id_pattern: str | None = None,
                         issue_ids: Iterable[str] | None = None, config_entry_id: str | None = None) -> IssuesRefresh:
    """Begin a refresh of a set of issues (L701-729)."""
    return issue_registry(hass).async_refresh_issues(domain, issue_id_pattern=issue_id_pattern, issue_ids=issue_ids,
                                                     config_entry_id=config_entry_id)


# =============================================================== homeassistant.helpers.translation

_TRANSLATIONS = "stub_translations"


def _flatten(prefix: str, tree: Mapping[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    for key, item in tree.items():
        found.update(_flatten(f"{prefix}{key}.", item) if isinstance(item, Mapping) else {f"{prefix}{key}": item})
    return found


def _translations(domain: str, language: str) -> dict[str, Any]:
    """An integration's translations in `language` over English (HA:helpers/translation.py L88-170)."""
    folder = ROOT / "custom_components" / domain / "translations"
    merged: dict[str, Any] = {}
    for name in dict.fromkeys(("en", language)):
        with suppress(OSError, ValueError):
            merged = _merge(merged, json.loads((folder / f"{name}.json").read_text(encoding="utf-8")))
    return merged


def _merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, item in over.items():
        out[key] = _merge(out[key], item) if isinstance(item, Mapping) and isinstance(out.get(key), Mapping) else item
    return out


async def async_get_translations(hass: k.HomeAssistant, language: str, category: str,
                                 integrations: Iterable[str] | None = None, config_flow: bool | None = None
                                 ) -> dict[str, str]:
    """Load and cache `component.<domain>.<category>.…` of the integrations (L377-399)."""
    cache = hass.data.setdefault(_TRANSLATIONS, {})
    found: dict[str, str] = {}
    for domain in integrations or ():
        loaded = await hass.async_add_executor_job(_translations, domain, language)
        cache[(language, category, domain)] = _flatten(f"component.{domain}.{category}.", loaded.get(category, {}))
        found.update(cache[(language, category, domain)])
    return found


@k.callback
def async_get_cached_translations(hass: k.HomeAssistant, language: str, category: str,
                                  integration: str | None = None) -> dict[str, str]:
    """The cached translations of an integration (L414-430)."""
    return dict(hass.data.get(_TRANSLATIONS, {}).get((language, category, integration), {}))


# =============================================================== the entity platforms

def _parse(enum: type[StrEnum], value: Any) -> Any:
    try:
        return enum(value)
    except ValueError:
        return None


class SensorDeviceClass(StrEnum):
    """The sensor device classes the glue names, and the non-numeric ones the checks need."""

    DATE = "date"
    ENUM = "enum"
    TIMESTAMP = "timestamp"
    UPTIME = "uptime"


class SensorStateClass(StrEnum):
    """Sensor state classes."""

    MEASUREMENT = "measurement"
    TOTAL = "total"
    TOTAL_INCREASING = "total_increasing"


_NON_NUMERIC = frozenset({SensorDeviceClass.DATE, SensorDeviceClass.ENUM, SensorDeviceClass.TIMESTAMP,
                          SensorDeviceClass.UPTIME})


class SensorEntity(Entity):
    """A sensor whose state is checked as HA checks it (HA:components/sensor/entity.py L116-667)."""

    _attr_native_value: Any = None

    @property
    def native_value(self) -> Any:
        """The value."""
        return self._attr_native_value

    @property
    def options(self) -> list[str] | None:
        """The enum options."""
        return self._attr("options")

    @property
    def state_class(self) -> str | None:
        """The state class."""
        return self._attr("state_class")

    @property
    def native_unit_of_measurement(self) -> str | None:
        """The unit."""
        return self._attr("native_unit_of_measurement")

    @property
    def unit_of_measurement(self) -> str | None:
        """The unit."""
        return self.native_unit_of_measurement

    @property
    def suggested_display_precision(self) -> int | None:
        """The display precision."""
        return self._attr("suggested_display_precision")

    @property
    def capability_attributes(self) -> Mapping[str, Any] | None:
        """The state class, else the options (L303-311)."""
        if state_class := self.state_class:
            return {"state_class": state_class}
        if options := self.options:
            return {"options": options}
        return None

    async def async_internal_added_to_hass(self) -> None:
        """A sensor may not be a config entity (L230-238)."""
        if str(self.entity_category) == "config":
            raise k.HomeAssistantError(f"Entity {self.entity_id} cannot be added as the entity category is config")

    @property
    def state(self) -> Any:
        """The value as HA would accept it, or ValueError (L528-667)."""
        unit, value = self.native_unit_of_measurement, self.native_value
        device_class, state_class = _parse(SensorDeviceClass, self.device_class), self.state_class
        if device_class in _NON_NUMERIC and unit:
            raise ValueError(f"Sensor {self.entity_id} has a unit but the non-numeric device class {device_class}")
        if value is None:
            return None
        if device_class is SensorDeviceClass.TIMESTAMP:
            if not isinstance(value, datetime) or value.tzinfo is None:
                raise ValueError(f"Invalid datetime: {self.entity_id} provides state {value!r}")
            return value.astimezone(UTC).isoformat(timespec="seconds")
        if (options := self.options) is not None or str(self.device_class) == SensorDeviceClass.ENUM:
            if str(self.device_class) != SensorDeviceClass.ENUM:
                raise ValueError(f"Sensor {self.entity_id} is providing enum options without the enum device class")
            if options and value not in options:
                raise ValueError(f"Sensor {self.entity_id} provides state value {value!r} outside its options")
            return value
        numeric = (device_class is not None or state_class is not None or unit is not None
                   or self.suggested_display_precision is not None)
        if numeric and (isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value)):
            raise ValueError(f"Sensor {self.entity_id} must have a finite number, not {value!r}")
        return value


class BinarySensorEntity(Entity):
    """A binary sensor."""

    @property
    def is_on(self) -> bool | None:
        """On, off or unknown."""
        return self._attr("is_on")

    @property
    def state(self) -> str | None:
        """on, off or None (HA:components/binary_sensor/entity.py L68-74)."""
        if (is_on := self.is_on) is None:
            return None
        return STATE_ON if is_on else STATE_OFF


class NumberMode(StrEnum):
    """Number modes (HA:components/number/const.py L110-115)."""

    AUTO = "auto"
    BOX = "box"
    SLIDER = "slider"


class NumberEntity(Entity):
    """A number; the set-value service checks the range first (HA:components/number/entity.py)."""

    @property
    def native_value(self) -> float | None:
        """The value."""
        return self._attr("native_value")

    @property
    def native_min_value(self) -> float:
        """The minimum."""
        return float(self._attr("native_min_value", 0.0))

    @property
    def native_max_value(self) -> float:
        """The maximum."""
        return float(self._attr("native_max_value", 100.0))

    @property
    def native_step(self) -> float | None:
        """The step."""
        return self._attr("native_step")

    @property
    def mode(self) -> NumberMode:
        """The mode."""
        return self._attr("mode", NumberMode.AUTO)  # type: ignore[no-any-return]

    @property
    def unit_of_measurement(self) -> str | None:
        """The unit."""
        return self._attr("native_unit_of_measurement")

    @property
    def capability_attributes(self) -> Mapping[str, Any]:
        """min, max, step and mode (L145-161)."""
        return {"min": self.native_min_value, "max": self.native_max_value, "step": self.native_step,
                "mode": self.mode}

    @property
    def state(self) -> float | None:
        """The value."""
        return self.native_value

    async def async_set_native_value(self, value: float) -> None:
        """Set the value."""
        raise NotImplementedError

    async def async_set_value(self, value: float) -> None:
        """The set-value service: a value outside min..max is refused before the entity sees it."""
        if not self.native_min_value <= value <= self.native_max_value:
            raise k.ServiceValidationError(translation_domain="number", translation_key="out_of_range")
        await self.async_set_native_value(value)


class SelectEntity(Entity):
    """A select."""

    @property
    def options(self) -> list[str]:
        """The options."""
        return list(self._attr("options", []))

    @property
    def current_option(self) -> str | None:
        """The current option."""
        return self._attr("current_option")

    @property
    def capability_attributes(self) -> Mapping[str, Any]:
        """The options (HA:components/select/entity.py L38-44)."""
        return {"options": self.options}

    @property
    def state(self) -> str | None:
        """The current option, None outside the options (L46-54)."""
        current = self.current_option
        return current if current is not None and current in self.options else None

    async def async_select_option(self, option: str) -> None:
        """Select an option."""
        raise NotImplementedError


class SwitchEntity(ToggleEntity):
    """A switch."""


class EventEntity(Entity):
    """An event entity: its state is the time of the last event (HA:components/event/entity.py L62-213)."""

    _entity_component_unrecorded_attributes = frozenset({"event_types"})
    _last_triggered: datetime | None = None
    _last_type: str | None = None
    _last_attributes: Mapping[str, Any] | None = None

    @property
    def event_types(self) -> list[str]:
        """The possible event types."""
        return list(self._attr("event_types", []))

    def _trigger_event(self, event_type: str, event_attributes: dict[str, Any] | None = None) -> None:
        """Record an event; an unknown type raises; times strictly increase (L102-119)."""
        if event_type not in self.event_types:
            raise ValueError(f"Invalid event type {event_type} for {self.entity_id}")
        triggered = datetime.now(UTC)
        if (last := self._last_triggered) is not None:
            triggered = max(triggered, last + timedelta(milliseconds=1))
        self._last_triggered, self._last_type, self._last_attributes = triggered, event_type, event_attributes

    @property
    def capability_attributes(self) -> Mapping[str, Any]:
        """The event types."""
        return {"event_types": self.event_types}

    @property
    def state(self) -> str | None:
        """The time of the last event."""
        return None if self._last_triggered is None else self._last_triggered.isoformat(timespec="milliseconds")

    @property
    def state_attributes(self) -> Mapping[str, Any]:
        """The last event's type and attributes."""
        return {"event_type": self._last_type, **(self._last_attributes or {})}


# =============================================================== homeassistant.helpers.entity_platform

class AddConfigEntryEntitiesCallback(Protocol):
    """The add-entities callback of a config entry's platform."""

    def __call__(self, new_entities: Iterable[Entity], update_before_add: bool = False) -> None:
        """Add the entities."""


_ENTITIES = "stub_platform_entities"


def platform_entities(hass: k.HomeAssistant) -> dict[str, Entity]:
    """The entities the platforms added, by entity id."""
    return hass.data.setdefault(_ENTITIES, {})  # type: ignore[no-any-return]


def _entity_renamed(hass: k.HomeAssistant, old: str, new: str) -> None:
    """A renamed entity is removed and added again under its new id, as HA re-adds it."""
    if (entity := platform_entities(hass).pop(old, None)) is not None:
        hass.async_create_task(_async_readd(hass, entity, new))


async def _async_readd(hass: k.HomeAssistant, entity: Entity, new: str) -> None:
    await entity.async_remove()
    entity.entity_id, entity.registry_entry = new, entity_registry(hass).async_get(new)
    await entity.async_added_to_hass()
    platform_entities(hass)[new] = entity
    entity.async_write_ha_state()


class EntityPlatformDriver(k.PlatformDriver):
    """Forwarded platforms: register each entity and its device, add the enabled ones (HA:helpers/entity_platform.py)."""

    async def async_setup(self, hass: k.HomeAssistant, entry: k.ConfigEntry, platform: str) -> None:
        """Run the platform's setup, then add what it gave, as HA waits for the adds of a platform setup."""
        platform_module = importlib.import_module(f"{k._component(entry.domain).__name__}.{platform}")
        added: list[Entity] = []

        def add_entities(entities: Iterable[Entity], update_before_add: bool = False) -> None:
            """Collect the platform's entities."""
            added.extend(entities)

        await platform_module.async_setup_entry(hass, entry, add_entities)
        for entity in added:
            await self._async_add(hass, entry, platform, entity)

    async def _async_add(self, hass: k.HomeAssistant, entry: k.ConfigEntry, platform: str, entity: Entity) -> None:
        device = device_registry(hass).async_get_or_create(config_entry_id=entry.entry_id,
                                                           **dataclasses.asdict(entity.device_info))
        found = entity_registry(hass).async_get_or_create(
            platform, entry.domain, str(entity.unique_id), suggested_object_id=f"inverter_{entity.translation_key}",
            config_entry=entry, device_id=device.id, translation_key=entity.translation_key,
            entity_category=entity.entity_category,
            disabled_by=None if entity.entity_registry_enabled_default else RegistryEntryDisabler.INTEGRATION)
        entity.hass, entity.registry_entry, entity.entity_id = hass, found, found.entity_id
        entity.platform = MappingProxyType({"domain": platform, "platform_name": entry.domain,
                                            "config_entry": entry.entry_id})
        if found.disabled:                       # a disabled entity is registered, not added
            return
        await entity.async_internal_added_to_hass()
        await entity.async_added_to_hass()
        platform_entities(hass)[entity.entity_id] = entity
        entity.async_write_ha_state()

    async def async_unload(self, hass: k.HomeAssistant, entry: k.ConfigEntry, platform: str) -> bool:
        """Remove the platform's entities of the entry."""
        for entity_id, entity in list(platform_entities(hass).items()):
            if entity.entity_id.startswith(f"{platform}.") and entity.platform["config_entry"] == entry.entry_id:
                del platform_entities(hass)[entity_id]
                await entity.async_remove()
        return True


k.set_platform_driver(EntityPlatformDriver())


# =============================================================== homeassistant.components.modbus

_CONNECTIONS = "stub_modbus_connections"


@dataclasses.dataclass(slots=True)
class _Shared:
    """A connection and its holds (HA:components/modbus/connection.py L62-79)."""

    params: ModbusSerialParams | ModbusTcpParams
    connection: MockModbusConnection
    units: dict[str, set[int]] = dataclasses.field(default_factory=dict)
    transient: int = 0


def _canonical(params: Any) -> Any:
    """RTU over a socket is one link, however it is spelt (L40-58)."""
    if not isinstance(params, ModbusTcpParams) or params.framer not in ("rtu", "ascii"):
        return params
    host = f"[{params.host}]" if ":" in params.host else params.host
    return ModbusSerialParams(device=f"socket://{host}:{params.port}", framer=params.framer, baudrate=115200)


def mock_connection(hass: k.HomeAssistant, params: Any) -> MockModbusConnection:
    """The in-memory connection of an endpoint (the stub keeps it, so a device keeps its registers)."""
    params = _canonical(params)
    shared = hass.data.setdefault(_CONNECTIONS, {})
    if params.endpoint not in shared:
        shared[params.endpoint] = _Shared(params, MockModbusConnection())
    return shared[params.endpoint].connection  # type: ignore[no-any-return]


def _async_acquire(hass: k.HomeAssistant, params: Any, entry_id: str | None,
                   unit_id: int) -> tuple[MockModbusConnection, Callable[[], Any]]:
    """Hold the connection; other line settings on a held endpoint are device_in_use (L107-165)."""
    params = _canonical(params)
    mock_connection(hass, params)
    shared: _Shared = hass.data[_CONNECTIONS][params.endpoint]
    if shared.params != params and (shared.units or shared.transient):
        raise k.HomeAssistantError(translation_domain="modbus", translation_key="device_in_use",
                                   translation_placeholders={"endpoint": str(params.endpoint)})
    shared.params = params
    if entry_id is None:
        shared.transient += 1
    else:
        shared.units.setdefault(entry_id, set()).add(unit_id)

    async def release() -> None:
        """Give up the hold; the last one disconnects."""
        if entry_id is None:
            shared.transient -= 1
        elif (held := shared.units.get(entry_id)) is not None:
            held.discard(unit_id)
            if not held:
                del shared.units[entry_id]
        if not shared.units and not shared.transient:
            await shared.connection.disconnect()

    return shared.connection, release


@k.callback
def async_get_unit(hass: k.HomeAssistant, entry: k.ConfigEntry, params: Any, unit_id: int) -> MockModbusUnit:
    """A unit on the endpoint's shared connection, released at the entry's unload (L167-186)."""
    connection, release = _async_acquire(hass, params, entry.entry_id, unit_id)
    entry.async_on_unload(release)
    return connection.for_unit(unit_id)


@asynccontextmanager
async def async_get_temporary_unit(hass: k.HomeAssistant, params: Any, unit_id: int) -> AsyncIterator[MockModbusUnit]:
    """A unit held for the context: a flow's probe (L188-208)."""
    connection, release = _async_acquire(hass, params, None, unit_id)
    try:
        yield connection.for_unit(unit_id)
    finally:
        await release()


# =============================================================== homeassistant.components.usb

async def async_is_serial_port_present(hass: k.HomeAssistant, device_path: str) -> bool:
    """A local path is present when it exists; no scanner contributes URLs here (HA:components/usb/__init__.py L125-134)."""
    if "://" not in device_path:
        return await hass.async_add_executor_job(os.path.exists, device_path)
    return False


def get_serial_by_id(dev_path: str) -> str:
    """The /dev/serial/by-id link of a device, or the path (L206-215)."""
    by_id = "/dev/serial/by-id"
    if not os.path.isdir(by_id):
        return dev_path
    for path in (e.path for e in os.scandir(by_id) if e.is_symlink()):
        if os.path.realpath(path) == dev_path:
            return path
    return dev_path


# =============================================================== homeassistant.components.network

async def async_get_source_ip(hass: k.HomeAssistant, target_ip: str | None = None) -> str:
    """The source address towards `target_ip` (HA:components/network/__init__.py L75-104): the loopback here, where a
    test's collector dials in from the same host."""
    return "127.0.0.1"


# =============================================================== the modules

def _package(name: str, **attrs: object) -> Any:
    mod = module(name, **attrs)
    mod.__path__ = []
    return mod


MODULES = (
    module("homeassistant.util.uuid", random_uuid_hex=random_uuid_hex),
    module("homeassistant.helpers.storage", Store=Store, STORAGE_DIR=STORAGE_DIR),
    module("homeassistant.helpers.entity", Entity=Entity, ToggleEntity=ToggleEntity,
           CONTEXT_RECENT_TIME_SECONDS=CONTEXT_RECENT_TIME_SECONDS),
    module("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=DataUpdateCoordinator,
           CoordinatorEntity=CoordinatorEntity, BaseCoordinatorEntity=BaseCoordinatorEntity, UpdateFailed=UpdateFailed),
    module("homeassistant.helpers.device_registry", DeviceInfo=DeviceInfo, DeviceEntry=DeviceEntry,
           DeviceRegistry=DeviceRegistry, async_get=device_registry),
    module("homeassistant.helpers.entity_registry", EntityRegistry=EntityRegistry, RegistryEntry=RegistryEntry,
           RegistryEntryDisabler=RegistryEntryDisabler, DeletedRegistryEntry=DeletedRegistryEntry,
           async_get=entity_registry, async_entries_for_config_entry=async_entries_for_config_entry),
    module("homeassistant.helpers.issue_registry", IssueRegistry=IssueRegistry, IssueEntry=IssueEntry,
           IssueSeverity=IssueSeverity, IssuesRefresh=IssuesRefresh, async_get=issue_registry,
           async_create_issue=async_create_issue, async_delete_issue=async_delete_issue,
           async_refresh_issues=async_refresh_issues),
    module("homeassistant.helpers.translation", async_get_translations=async_get_translations,
           async_get_cached_translations=async_get_cached_translations),
    module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=AddConfigEntryEntitiesCallback),
    _package("homeassistant.components.sensor", SensorEntity=SensorEntity, SensorDeviceClass=SensorDeviceClass,
             SensorStateClass=SensorStateClass),
    _package("homeassistant.components.binary_sensor", BinarySensorEntity=BinarySensorEntity),
    _package("homeassistant.components.number", NumberEntity=NumberEntity, NumberMode=NumberMode),
    _package("homeassistant.components.select", SelectEntity=SelectEntity),
    _package("homeassistant.components.switch", SwitchEntity=SwitchEntity),
    _package("homeassistant.components.event", EventEntity=EventEntity),
    _package("homeassistant.components.modbus", async_get_unit=async_get_unit,
             async_get_temporary_unit=async_get_temporary_unit),
    _package("homeassistant.components.usb", async_is_serial_port_present=async_is_serial_port_present,
             get_serial_by_id=get_serial_by_id),
    _package("homeassistant.components.network", async_get_source_ip=async_get_source_ip),
)
