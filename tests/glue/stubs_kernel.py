"""The Home Assistant stub kernel of the glue tests: the modules and the lifecycle semantics the glue relies on.

``tests/glue/conftest.py`` installs ``MODULES`` only when no real Home Assistant is installed. Each lifecycle
semantic mirrors Home Assistant 2026.11.2 and cites it as ``HA:<file> L<lines>``; everything else is a plain
container. Deliberate simplifications: no setup-retry timer (SETUP_RETRY is only a state), no migration call (a
version above the handler's is MIGRATION_ERROR; an entry whose config flow is not importable skips the check),
no discovery sources, and forwarded platforms go through a replaceable driver. The runtime stubs may replace
that driver (``set_platform_driver``), register integrations that are not packages under ``custom_components``
(``register_integration``) and add entry-removal hooks (``hass.config_entries.removal_hooks``).
"""
from __future__ import annotations

import asyncio
import copy
import enum
import functools
import importlib
import inspect
import json
import logging
import os
import sys
import tempfile
import uuid
from collections import deque
from collections.abc import Callable, Container, Iterable, Mapping
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from enum import StrEnum
from types import MappingProxyType, ModuleType
from typing import Any

import probatio

from tests.support.stubkit import ROOT, module

_LOGGER = logging.getLogger(__name__)
UNDEFINED: Any = object()

# =============================================================== homeassistant.const

HA_VERSION = "2026.11.2"
MATCH_ALL = "*"
EVENT_HOMEASSISTANT_STARTED = "homeassistant_started"
EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
EVENT_HOMEASSISTANT_FINAL_WRITE = "homeassistant_final_write"
EVENT_HOMEASSISTANT_CLOSE = "homeassistant_close"
_NOT_MATCH_ALL = frozenset({EVENT_HOMEASSISTANT_CLOSE, "state_reported"})   # HA:core.py L165-168


class Platform(StrEnum):
    """Entity platforms."""

    BINARY_SENSOR = "binary_sensor"
    BUTTON = "button"
    EVENT = "event"
    NUMBER = "number"
    SELECT = "select"
    SENSOR = "sensor"
    SWITCH = "switch"


class EntityCategory(StrEnum):
    """Entity categories."""

    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


# =============================================================== homeassistant.exceptions

@functools.cache
def _english(domain: str) -> Mapping[str, Any]:
    path = ROOT / "custom_components" / domain / "translations" / "en.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# the messages of the errors the kernel raises in Home Assistant's own domain (HA:components/homeassistant/strings.json)
_HA_EXCEPTIONS = {"async_setup_entry_failed": "Failed to set up the config entry.",
                  "async_unload_entry_failed": "Failed to unload the config entry.",
                  "unload_platforms_failed": "Failed to unload one or more platforms."}


def exception_message(domain: str, key: str, placeholders: Mapping[str, str] | None) -> str:
    """The English text of `exceptions.<key>.message`, formatted; the key when missing (HA:helpers/translation.py L487-512)."""
    message = (_HA_EXCEPTIONS.get(key) if domain == "homeassistant"
               else _english(domain).get("exceptions", {}).get(key, {}).get("message"))
    if message is None:
        return key
    message = message.rstrip(".")
    if placeholders:
        with suppress(KeyError):
            message = message.format(**placeholders)
    return message


class HomeAssistantError(Exception):
    """Base error; a translation key with a domain and no args generates the message (HA:exceptions.py L33-87)."""

    def __init__(self, *args: object, translation_domain: str | None = None, translation_key: str | None = None,
                 translation_placeholders: dict[str, str] | None = None) -> None:
        """Keep the translation reference; generate the message lazily when no args are given."""
        self.generate_message = not args and bool(translation_key and translation_domain)
        super().__init__(*((translation_key,) if self.generate_message else args))
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders

    def __str__(self) -> str:
        """Return the message, generated from the translation when needed."""
        if not self.generate_message:
            return super().__str__()
        return exception_message(str(self.translation_domain), str(self.translation_key),
                                 self.translation_placeholders)


class ServiceValidationError(HomeAssistantError):
    """A service call with invalid input."""


class IntegrationError(HomeAssistantError):
    """Base of platform and config entry errors (HA:exceptions.py L231-237)."""

    def __str__(self) -> str:
        """Return the message, or the cause's."""
        return super().__str__() or str(self.__cause__)


class PlatformNotReady(IntegrationError):
    """A platform is not ready."""


class ConfigEntryError(IntegrationError):
    """Config entry setup failed for good."""


class ConfigEntryNotReady(IntegrationError):
    """Config entry setup should be retried (HA:exceptions.py L248-261)."""

    def __init__(self, *args: object, retry_after: float | None = None, **kwargs: Any) -> None:
        """Keep the suggested retry delay."""
        super().__init__(*args, **kwargs)
        self.retry_after = retry_after


class ConfigEntryAuthFailed(IntegrationError):
    """Config entry authentication failed."""


class Unauthorized(HomeAssistantError):
    """The user may not do this."""


class UnsupportedStorageVersionError(HomeAssistantError):
    """A storage file has a newer major version (HA:exceptions.py L496-510)."""

    def __init__(self, storage_key: str, found_version: int, max_supported_version: int) -> None:
        """Keep the versions."""
        super().__init__(f"Storage file {storage_key} has version {found_version} which is newer than the max "
                         f"supported version {max_supported_version}")
        self.storage_key = storage_key
        self.found_version = found_version
        self.max_supported_version = max_supported_version


# =============================================================== homeassistant.util.dt

UTC = timezone.utc
_DT: dict[str, tzinfo] = {"tz": UTC}


def get_default_time_zone() -> tzinfo:
    """Return Home Assistant's time zone."""
    return _DT["tz"]


def set_default_time_zone(time_zone: tzinfo) -> None:
    """Set Home Assistant's time zone."""
    _DT["tz"] = time_zone
    if (installed := sys.modules.get("homeassistant.util.dt")) is not None:
        installed.DEFAULT_TIME_ZONE = time_zone


def utcnow() -> datetime:
    """Return the current time, aware, in UTC."""
    return datetime.now(UTC)


def now(time_zone: tzinfo | None = None) -> datetime:
    """Return the current time in `time_zone` or Home Assistant's."""
    return datetime.now(time_zone or _DT["tz"])


def utc_from_timestamp(timestamp: float) -> datetime:
    """Return an aware UTC datetime for an epoch timestamp."""
    return datetime.fromtimestamp(timestamp, UTC)


def as_utc(dattim: datetime) -> datetime:
    """Convert to UTC; a naive datetime is taken as Home Assistant's time zone."""
    return (dattim if dattim.tzinfo else dattim.replace(tzinfo=_DT["tz"])).astimezone(UTC)


def as_local(dattim: datetime) -> datetime:
    """Convert to Home Assistant's time zone; a naive datetime is taken as UTC."""
    return (dattim if dattim.tzinfo else dattim.replace(tzinfo=UTC)).astimezone(_DT["tz"])


# =============================================================== homeassistant.core

class CoreState(enum.Enum):
    """The run state of Home Assistant (HA:core.py L427-440)."""

    not_running = "NOT_RUNNING"
    starting = "STARTING"
    running = "RUNNING"
    stopping = "STOPPING"
    final_write = "FINAL_WRITE"
    stopped = "STOPPED"

    def __str__(self) -> str:
        """Return the value."""
        return self.value


def callback[F: Callable[..., Any]](func: F) -> F:
    """Mark a function as safe to call in the event loop."""
    setattr(func, "_hass_callback", True)
    return func


def is_callback(func: Callable[..., Any]) -> bool:
    """Return True for a function marked with @callback."""
    return getattr(func, "_hass_callback", False) is True


class HassJobType(enum.Enum):
    """How a job runs."""

    Coroutinefunction = 1
    Callback = 2
    Executor = 3


class HassJob:
    """A callable with its job type (HA:core.py L359-425)."""

    def __init__(self, target: Callable[..., Any], name: str | None = None, *,
                 cancel_on_shutdown: bool | None = None, job_type: HassJobType | None = None) -> None:
        """Classify the target once."""
        self.target = target
        self.name = name
        self.cancel_on_shutdown = cancel_on_shutdown
        check = target
        while isinstance(check, functools.partial):
            check = check.func
        if job_type is None:
            if asyncio.iscoroutine(check):
                raise ValueError("Coroutine not allowed to be passed to HassJob")
            job_type = (HassJobType.Coroutinefunction if inspect.iscoroutinefunction(check)
                        else HassJobType.Callback if is_callback(check) else HassJobType.Executor)
        self.job_type = job_type


@dataclass(frozen=True)
class HassJobWithArgs:
    """A job with its arguments."""

    job: HassJob
    args: tuple[Any, ...]


class Context:
    """What triggered something; compared by id."""

    def __init__(self, user_id: str | None = None, parent_id: str | None = None, id: str | None = None) -> None:
        """Create a context with a fresh id unless one is given."""
        self.id = id or uuid.uuid4().hex
        self.user_id = user_id
        self.parent_id = parent_id

    def __eq__(self, other: object) -> bool:
        """Contexts are equal when their ids are."""
        return isinstance(other, Context) and self.id == other.id

    __hash__ = None  # type: ignore[assignment]


class Event:
    """A fired event."""

    def __init__(self, event_type: str, data: Mapping[str, Any] | None = None, context: Context | None = None) -> None:
        """Keep the type, data and context."""
        self.event_type = event_type
        self.data = dict(data or {})
        self.context = context or Context()
        self.time_fired = utcnow()


class EventBus:
    """Listeners per event type; a callback runs inline, a coroutine function as a task (HA:core.py L1652-1742)."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Start empty."""
        self._hass = hass
        self._listeners: dict[str, list[list[Any]]] = {}
        self._queue: deque[Event] = deque()
        self._dispatching = False

    @callback
    def async_listen(self, event_type: str, listener: Callable[[Event], Any]) -> Callable[[], None]:
        """Listen to `event_type`; return the remover."""
        return self._add(event_type, listener, once=False)

    @callback
    def async_listen_once(self, event_type: str, listener: Callable[[Event], Any]) -> Callable[[], None]:
        """Listen to the next `event_type` only; return the remover."""
        return self._add(event_type, listener, once=True)

    @callback
    def async_fire_internal(self, event_type: str, event_data: Mapping[str, Any] | None = None,
                            context: Context | None = None) -> None:
        """Fire an event to its listeners and to MATCH_ALL listeners; an event fired while listeners run is
        dispatched after them (HA:core.py L1673-1700)."""
        self._queue.append(Event(event_type, event_data, context))
        if self._dispatching:
            return
        self._dispatching = True
        try:
            while self._queue:
                self._dispatch(self._queue.popleft())
        finally:
            self._dispatching = False

    async_fire = async_fire_internal

    def _dispatch(self, event: Event) -> None:
        """Run each listener once; an error is logged and the others still run (HA:core.py L1702-1742)."""
        keys = (event.event_type,) if event.event_type in _NOT_MATCH_ALL else (event.event_type, MATCH_ALL)
        for key, entry in [(key, entry) for key in keys for entry in self._listeners.get(key, ())]:
            listener, once = entry
            if once:
                with suppress(ValueError):
                    self._listeners[key].remove(entry)
            try:
                self._hass.async_run_hass_job(HassJob(listener), event)
            except Exception:
                _LOGGER.exception("Error running job: %s", listener)

    def _add(self, event_type: str, listener: Callable[[Event], Any], *, once: bool) -> Callable[[], None]:
        entry = [listener, once]
        self._listeners.setdefault(event_type, []).append(entry)

        @callback
        def remove() -> None:
            """Stop listening."""
            with suppress(ValueError):
                self._listeners[event_type].remove(entry)

        return remove


class Config:
    """The parts of hass.config the glue reads."""

    def __init__(self, config_dir: str) -> None:
        """Use `config_dir`, English and UTC."""
        self.config_dir = config_dir
        self.language = "en"
        self.time_zone = "UTC"
        self.components: set[str] = set()

    def path(self, *parts: str) -> str:
        """Return a path inside the configuration directory."""
        return os.path.join(self.config_dir, *parts)


@dataclass(slots=True)
class User:
    """A user; only admins may do admin things; HA's own users (the Supervisor's) are system-generated."""

    id: str
    name: str
    is_admin: bool = False
    is_active: bool = True
    system_generated: bool = False


class AuthManager:
    """The users the tests add."""

    def __init__(self) -> None:
        """Start without users."""
        self._users: dict[str, User] = {}

    def add_user(self, name: str, *, is_admin: bool, system_generated: bool = False) -> User:
        """Add a user and return it."""
        user = User(uuid.uuid4().hex, name, is_admin, system_generated=system_generated)
        self._users[user.id] = user
        return user

    async def async_get_user(self, user_id: str) -> User | None:
        """Return a user by id, or None."""
        return self._users.get(user_id)


def _cancelling(task: asyncio.Future[Any]) -> bool:
    """True while a task is being cancelled; an executor future has no `cancelling` (HA:util/async_.py L46-48)."""
    return bool((cancelling := getattr(task, "cancelling", None)) and cancelling())


def _create_task(target: Any, name: str | None, eager_start: bool) -> asyncio.Task[Any]:
    loop = asyncio.get_running_loop()
    if eager_start:
        return asyncio.Task(target, loop=loop, name=name, eager_start=True)
    return loop.create_task(target, name=name)


class HomeAssistant:
    """The hass object: data, the bus, task tracking, shutdown jobs and the staged stop."""

    # the stop stages (HA:core.py L113-116); a test may lower them on an instance
    STOPPING_STAGE_SHUTDOWN_TIMEOUT: float = 20
    STOP_STAGE_SHUTDOWN_TIMEOUT: float = 100
    FINAL_WRITE_STAGE_SHUTDOWN_TIMEOUT: float = 60
    CLOSE_STAGE_SHUTDOWN_TIMEOUT: float = 30

    def __init__(self, config_dir: str | os.PathLike[str] | None = None) -> None:
        """Create a running instance; without `config_dir` a fresh temporary directory is used."""
        self.data: dict[Any, Any] = {}
        self.state = CoreState.running
        self.exit_code = 0
        self.config = Config(str(config_dir) if config_dir else tempfile.mkdtemp(prefix="ha-kernel-"))
        self.bus = EventBus(self)
        self.auth = AuthManager()
        self._tasks: set[asyncio.Future[Any]] = set()
        self._background_tasks: set[asyncio.Future[Any]] = set()
        self._shutdown_jobs: list[HassJobWithArgs] = []
        self.config_entries = ConfigEntries(self)

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """Return the running event loop."""
        return asyncio.get_running_loop()

    @property
    def is_running(self) -> bool:
        """True while starting or running."""
        return self.state in (CoreState.starting, CoreState.running)

    @property
    def is_stopping(self) -> bool:
        """True while stopping or in the final write."""
        return self.state in (CoreState.stopping, CoreState.final_write)

    def set_state(self, state: CoreState) -> None:
        """Set the run state."""
        self.state = state

    @callback
    def async_create_task(self, target: Any, name: str | None = None, eager_start: bool = True) -> asyncio.Task[Any]:
        """Create a tracked task (HA:core.py L855-899)."""
        return self.async_create_task_internal(target, name, eager_start)

    @callback
    def async_create_task_internal(self, target: Any, name: str | None = None,
                                   eager_start: bool = True) -> asyncio.Task[Any]:
        """Create a task that async_block_till_done waits for; an eager one may finish at once."""
        task = _create_task(target, name, eager_start)
        if not task.done():
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return task

    @callback
    def async_create_background_task(self, target: Any, name: str, eager_start: bool = True) -> asyncio.Task[Any]:
        """Create a background task: cancelled at stop, not waited for (HA:core.py L901-931)."""
        task = _create_task(target, name, eager_start)
        if not task.done():
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return task

    @callback
    def async_add_executor_job(self, target: Callable[..., Any], *args: Any) -> asyncio.Future[Any]:
        """Run a blocking function in the executor (HA:core.py L933-947)."""
        task = self.loop.run_in_executor(None, target, *args)
        bucket = self._tasks if asyncio.current_task() in self._tasks else self._background_tasks
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    @callback
    def async_run_hass_job(self, hassjob: HassJob, *args: Any, background: bool = False) -> asyncio.Future[Any] | None:
        """Run a job: a callback inline, a coroutine function as an eager task (HA:core.py L975-997)."""
        if hassjob.job_type is HassJobType.Callback:
            hassjob.target(*args)
            return None
        if hassjob.job_type is HassJobType.Coroutinefunction:
            coro = hassjob.target(*args)
            if background:
                return self.async_create_background_task(coro, hassjob.name or "job")
            return self.async_create_task_internal(coro, hassjob.name)
        return self.async_add_executor_job(hassjob.target, *args)

    @callback
    def async_add_shutdown_job(self, hassjob: HassJob, *args: Any) -> Callable[[], None]:
        """Add a job for stop stage 1; return its remover (HA:core.py L1104-1135)."""
        job = HassJobWithArgs(hassjob, args)
        self._shutdown_jobs.append(job)

        @callback
        def remove_job() -> None:
            """Remove the shutdown job."""
            self._shutdown_jobs.remove(job)

        return remove_job

    async def async_block_till_done(self, wait_background_tasks: bool = False) -> None:
        """Wait until every tracked task is done, also the ones created meanwhile; a task being cancelled is not
        waited for (HA:core.py L1057-1071, HA:util/async_.py L46-48)."""
        await asyncio.sleep(0)
        current = asyncio.current_task()
        while pending := [task for task in (*self._tasks, *(self._background_tasks if wait_background_tasks else ()))
                          if task is not current and not task.done() and not _cancelling(task)]:
            await asyncio.wait(pending)

    async def async_stop(self, exit_code: int = 0, *, force: bool = False) -> None:
        """Stop in HA's stages (HA:core.py L1186-1323); flows are left in place."""
        if not force and (self.state is CoreState.not_running
                          or self.state in (CoreState.stopping, CoreState.final_write)):
            return
        # stage 1: the shutdown jobs, under one timeout that cancels an overrunning job
        try:
            async with asyncio.timeout(self.STOPPING_STAGE_SHUTDOWN_TIMEOUT):
                tasks = [task for job in list(self._shutdown_jobs)
                         if (task := self.async_run_hass_job(job.job, *job.args)) is not None]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
        except TimeoutError:
            _LOGGER.warning("Timed out waiting for shutdown jobs to complete")
        # stage 2: background tasks cancelled, then `stopping` and the STOP event
        running_tasks = self._tasks
        self._tasks = set()
        for task in list(self._background_tasks):
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.cancel("Home Assistant is stopping")
        self.exit_code = exit_code
        self.set_state(CoreState.stopping)
        self.bus.async_fire_internal(EVENT_HOMEASSISTANT_STOP)
        await self._block_with_timeout(self.STOP_STAGE_SHUTDOWN_TIMEOUT)
        # stage 3: the final write
        self.set_state(CoreState.final_write)
        self.bus.async_fire_internal(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await self._block_with_timeout(self.FINAL_WRITE_STAGE_SHUTDOWN_TIMEOUT)
        # stage 4: close; tasks still running from before stage 2 are cancelled
        self.set_state(CoreState.not_running)
        self.bus.async_fire_internal(EVENT_HOMEASSISTANT_CLOSE)
        for task in list(running_tasks):
            if task.done() or _cancelling(task):
                continue
            task.cancel("Home Assistant final writes shutdown stage")
            with suppress(asyncio.CancelledError, TimeoutError, Exception):
                async with asyncio.timeout(0.1):
                    await task
        await self._block_with_timeout(self.CLOSE_STAGE_SHUTDOWN_TIMEOUT)
        self.set_state(CoreState.stopped)

    async def _block_with_timeout(self, seconds: float) -> None:
        try:
            async with asyncio.timeout(seconds):
                await self.async_block_till_done()
        except TimeoutError:
            _LOGGER.warning("Timed out waiting for a shutdown stage")


# =============================================================== homeassistant.helpers.field_visibility

class ConditionOperator(StrEnum):
    """Operators of a visibility condition."""

    EQ = "eq"
    NOT_EQ = "not_eq"
    IN = "in"
    NOT_IN = "not_in"
    EXISTS = "exists"
    NOT_EXISTS = "not_exists"


_VALUE = probatio.Any(str, int, float, bool)
_CONDITION = probatio.Any(
    probatio.Schema({probatio.Required("field"): str,
                     probatio.Optional("operator"): probatio.In([ConditionOperator.EQ, ConditionOperator.NOT_EQ]),
                     probatio.Required("value"): _VALUE}),
    probatio.Schema({probatio.Required("field"): str,
                     probatio.Required("operator"): probatio.In([ConditionOperator.IN, ConditionOperator.NOT_IN]),
                     probatio.Required("value"): [_VALUE]}),
    probatio.Schema({probatio.Required("field"): str,
                     probatio.Required("operator"): probatio.In([ConditionOperator.EXISTS,
                                                                 ConditionOperator.NOT_EXISTS])}),
)
VISIBLE_SCHEMA = probatio.Any(bool, _CONDITION, [_CONDITION])


def evaluate_condition(condition: Mapping[str, Any], data: Mapping[str, Any]) -> bool:
    """Evaluate one condition on the form values (HA:helpers/field_visibility.py L66-81)."""
    actual = data.get(condition["field"])
    match condition.get("operator", ConditionOperator.EQ):
        case ConditionOperator.EQ:
            return bool(condition["value"] == actual)
        case ConditionOperator.NOT_EQ:
            return bool(condition["value"] != actual)
        case ConditionOperator.IN:
            return actual in condition["value"]
        case ConditionOperator.NOT_IN:
            return actual not in condition["value"]
        case ConditionOperator.EXISTS:
            return actual not in (None, "")
        case _:
            return actual in (None, "")


def is_field_visible(visible: Any, data: Mapping[str, Any]) -> bool:
    """True, False, one condition or a list of conditions combined with AND."""
    if visible is True or visible is False:
        return visible
    conditions = visible if isinstance(visible, list) else [visible]
    return all(evaluate_condition(condition, data) for condition in conditions)


def get_hidden_fields(visible_by_field: Mapping[str, Any], data: Mapping[str, Any]) -> set[str]:
    """The hidden fields; a hidden field reads as absent to the others, until stable (HA:field_visibility.py L101-124)."""
    values = dict(data)
    hidden: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, visible in visible_by_field.items():
            if name not in hidden and not is_field_visible(visible, values):
                hidden.add(name)
                values.pop(name, None)
                changed = True
    return hidden


# =============================================================== homeassistant.data_entry_flow

class FlowResultType(StrEnum):
    """The kinds of flow results."""

    FORM = "form"
    CREATE_ENTRY = "create_entry"
    ABORT = "abort"
    EXTERNAL_STEP = "external"
    EXTERNAL_STEP_DONE = "external_done"
    SHOW_PROGRESS = "progress"
    SHOW_PROGRESS_DONE = "progress_done"
    MENU = "menu"


EVENT_DATA_ENTRY_FLOW_PROGRESSED = "data_entry_flow_progressed"
EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE = "data_entry_flow_progress_update"
FLOW_NOT_COMPLETE_STEPS = {FlowResultType.FORM, FlowResultType.EXTERNAL_STEP, FlowResultType.EXTERNAL_STEP_DONE,
                           FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE, FlowResultType.MENU}
STEP_ID_OPTIONAL_STEPS = {FlowResultType.EXTERNAL_STEP, FlowResultType.FORM, FlowResultType.MENU,
                          FlowResultType.SHOW_PROGRESS}
FlowResult = dict
FlowContext = dict


class Required(probatio.Required):
    """A required marker that may be shown conditionally (HA:data_entry_flow.py L63-82)."""

    def __init__(self, *args: Any, visible: Any = None, **kwargs: Any) -> None:
        """Validate and keep the visibility condition."""
        super().__init__(*args, **kwargs)
        self.visible = None if visible is None else VISIBLE_SCHEMA(visible)


class Optional(probatio.Optional):
    """An optional marker that may be shown conditionally (HA:data_entry_flow.py L84-100)."""

    def __init__(self, *args: Any, visible: Any = None, **kwargs: Any) -> None:
        """Validate and keep the visibility condition."""
        super().__init__(*args, **kwargs)
        self.visible = None if visible is None else VISIBLE_SCHEMA(visible)


class section:
    """A collapsible group of fields (HA:data_entry_flow.py L999-1017)."""

    CONFIG_SCHEMA = probatio.Schema({probatio.Optional("collapsed", default=False): bool})

    def __init__(self, schema: probatio.Schema, options: Mapping[str, Any] | None = None) -> None:
        """Keep the inner schema and the options."""
        self.schema = schema
        self.options = self.CONFIG_SCHEMA(dict(options or {}))

    def __call__(self, value: Any) -> Any:
        """Validate the section's input."""
        return self.schema(value)


class FlowError(HomeAssistantError):
    """Base of the data entry errors."""


class UnknownHandler(FlowError):
    """Unknown handler."""


class UnknownFlow(FlowError):
    """Unknown flow."""


class UnknownStep(FlowError):
    """The handler has no method for the step."""


class AbortFlow(FlowError):
    """Abort the flow with a reason."""

    def __init__(self, reason: str, description_placeholders: Mapping[str, str] | None = None, *,
                 translation_domain: str | None = None) -> None:
        """Keep the reason and its placeholders."""
        super().__init__(f"Flow aborted: {reason}")
        self.reason = reason
        self.description_placeholders = description_placeholders
        self.translation_domain = translation_domain


class InvalidData(probatio.Invalid):
    """The submitted data failed the step's schema."""

    def __init__(self, message: str, path: list[Any] | None, error_message: str | None,
                 schema_errors: dict[str, Any], **kwargs: Any) -> None:
        """Keep the per-field errors."""
        super().__init__(message, path, error_message, **kwargs)
        self.schema_errors = schema_errors


def _schema_has_visible(data_schema: probatio.Schema) -> bool:
    if not isinstance(data_schema.schema, dict):
        return False
    return any(getattr(key, "visible", None) is not None
               or (isinstance(value, section) and _schema_has_visible(value.schema))
               for key, value in data_schema.schema.items())


def _strip_hidden_fields(data_schema: probatio.Schema, user_input: Mapping[str, Any]) -> tuple[probatio.Schema, Any]:
    """Drop hidden fields from schema and input; defaults apply to the conditions (HA:data_entry_flow.py L1032-1094)."""
    if not _schema_has_visible(data_schema):
        return data_schema, user_input
    eval_data = dict(user_input)
    conditions: dict[str, Any] = {}
    for key in data_schema.schema:
        name = key.schema if isinstance(key, probatio.Marker) else key
        if (isinstance(key, (probatio.Optional, probatio.Required)) and name not in eval_data
                and not isinstance(key.default, probatio.Undefined)):
            eval_data[name] = key.default()
        if (visible := getattr(key, "visible", None)) is not None:
            conditions[name] = visible
    hidden = get_hidden_fields(conditions, eval_data)
    new_schema: dict[Any, Any] = {}
    new_input: dict[str, Any] | None = None
    for key, value in data_schema.schema.items():
        name = key.schema if isinstance(key, probatio.Marker) else key
        if name in hidden:
            if name in user_input:
                new_input = dict(user_input) if new_input is None else new_input
                new_input.pop(name, None)
            continue
        if isinstance(value, section) and isinstance(inner_input := eval_data.get(name), Mapping):
            inner_schema, inner_value = _strip_hidden_fields(value.schema, inner_input)
            if inner_schema is not value.schema:
                trimmed = section(inner_schema, value.options)
                new_schema[key] = trimmed
                new_input = dict(user_input) if new_input is None else new_input
                new_input[name] = inner_value
                continue
        new_schema[key] = value
    if new_input is None and len(new_schema) == len(data_schema.schema):
        return data_schema, user_input
    return (probatio.Schema(new_schema, extra=data_schema.extra, required=data_schema.required),
            new_input if new_input is not None else user_input)


class FlowHandler:
    """A flow: steps are `async_step_<id>` methods returning results built here."""

    cur_step: dict[str, Any] | None = None
    flow_id: str = None  # type: ignore[assignment]
    hass: HomeAssistant = None  # type: ignore[assignment]
    handler: str = None  # type: ignore[assignment]
    context: dict[str, Any] = MappingProxyType({})  # type: ignore[assignment]
    init_step = "init"
    init_data: Any = None
    VERSION = 1
    MINOR_VERSION = 1
    _progress_task: asyncio.Task[Any] | None = None

    @property
    def source(self) -> str | None:
        """The source that started the flow."""
        return self.context.get("source")

    def add_suggested_values_to_schema(self, data_schema: probatio.Schema,
                                       suggested_values: Mapping[str, Any] | None) -> probatio.Schema:
        """Copy the schema with suggested values; a section takes a nested mapping (HA:data_entry_flow.py L719-755)."""
        schema: dict[Any, Any] = {}
        for key, value in data_schema.schema.items():
            if suggested_values is not None and isinstance(value, section) and key in suggested_values:
                schema[key] = section(self.add_suggested_values_to_schema(value.schema, suggested_values[key]),
                                      value.options)
                continue
            new_key = key
            if suggested_values and key in suggested_values and isinstance(key, probatio.Marker):
                new_key = copy.copy(key)
                new_key.description = {"suggested_value": suggested_values[key.schema]}
            schema[new_key] = value
        return probatio.Schema(schema)

    def _result(self, kind: FlowResultType, **fields: Any) -> dict[str, Any]:
        return {"type": kind, "flow_id": self.flow_id, "handler": self.handler, **fields}

    @callback
    def async_show_form(self, *, step_id: str | None = None, data_schema: probatio.Schema | None = None,
                        errors: dict[str, str] | None = None,
                        description_placeholders: Mapping[str, str] | None = None,
                        last_step: bool | None = None, preview: str | None = None) -> dict[str, Any]:
        """Return a form."""
        result = self._result(FlowResultType.FORM, data_schema=data_schema, errors=errors,
                              description_placeholders=description_placeholders, last_step=last_step,
                              preview=preview)
        if step_id is not None:
            result["step_id"] = step_id
        return result

    @callback
    def async_create_entry(self, *, title: str | None = None, data: Mapping[str, Any],
                           description: str | None = None,
                           description_placeholders: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Finish the flow with data."""
        result = self._result(FlowResultType.CREATE_ENTRY, data=data, description=description,
                              description_placeholders=description_placeholders, context=self.context)
        if title is not None:
            result["title"] = title
        return result

    @callback
    def async_abort(self, *, reason: str, description_placeholders: Mapping[str, str] | None = None,
                    translation_domain: str | None = None) -> dict[str, Any]:
        """Abort the flow with a reason."""
        result = self._result(FlowResultType.ABORT, reason=reason, description_placeholders=description_placeholders)
        if translation_domain is not None:
            result["translation_domain"] = translation_domain
        return result

    @callback
    def async_show_progress(self, *, step_id: str | None = None, progress_action: str,
                            description_placeholders: Mapping[str, str] | None = None,
                            progress_task: asyncio.Task[Any] | None = None) -> dict[str, Any]:
        """Show progress while `progress_task` runs."""
        result = self._result(FlowResultType.SHOW_PROGRESS, progress_action=progress_action,
                              description_placeholders=description_placeholders, progress_task=progress_task)
        if step_id is not None:
            result["step_id"] = step_id
        return result

    @callback
    def async_update_progress(self, progress: float) -> None:
        """Report the progress (0–1) to the frontend."""
        self.hass.bus.async_fire_internal(EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE,
                                          {"handler": self.handler, "flow_id": self.flow_id, "progress": progress})

    @callback
    def async_show_progress_done(self, *, next_step_id: str) -> dict[str, Any]:
        """Mark the progress done; the manager then calls `async_step_<next_step_id>`."""
        return self._result(FlowResultType.SHOW_PROGRESS_DONE, step_id=next_step_id)

    @callback
    def async_show_menu(self, *, step_id: str | None = None, menu_options: Container[str], sort: bool = False,
                        description_placeholders: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Show a menu; the choice is the next step id (HA:data_entry_flow.py L936-962)."""
        result = self._result(FlowResultType.MENU,
                              data_schema=probatio.Schema({"next_step_id": probatio.In(menu_options)}),
                              menu_options=menu_options, description_placeholders=description_placeholders)
        if sort:
            result["sort"] = sort
        if step_id is not None:
            result["step_id"] = step_id
        return result

    @callback
    def async_remove(self) -> None:
        """Notification that the flow was removed."""

    @callback
    def async_cancel_progress_task(self) -> None:
        """Cancel the running progress task."""
        if self._progress_task is not None and not self._progress_task.done():
            self._progress_task.cancel()
        self._progress_task = None

    @callback
    def async_get_progress_task(self) -> asyncio.Task[Any] | None:
        """Return the progress task."""
        return self._progress_task

    @callback
    def async_set_progress_task(self, progress_task: asyncio.Task[Any]) -> None:
        """Set the progress task."""
        self._progress_task = progress_task


class FlowManager:
    """The flows in progress and the step protocol (HA:data_entry_flow.py L206-650)."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Start without flows."""
        self.hass = hass
        self._progress: dict[str, FlowHandler] = {}

    async def async_create_flow(self, handler_key: str, *, context: dict[str, Any] | None = None,
                                data: Any = None) -> FlowHandler:
        """Create the flow of a handler."""
        raise NotImplementedError

    async def async_finish_flow(self, flow: FlowHandler, result: dict[str, Any]) -> dict[str, Any]:
        """Finish a flow on ABORT or CREATE_ENTRY."""
        raise NotImplementedError

    @callback
    def async_flow_removed(self, flow: FlowHandler) -> None:
        """Hook: a flow was removed."""

    @callback
    def async_get(self, flow_id: str) -> dict[str, Any]:
        """Return a flow in progress as a partial result."""
        if (flow := self._progress.get(flow_id)) is None:
            raise UnknownFlow
        return self._partial([flow], True)[0]

    @callback
    def async_progress(self, include_uninitialized: bool = False) -> list[dict[str, Any]]:
        """Return the flows in progress."""
        return self._partial(self._progress.values(), include_uninitialized)

    @callback
    def async_progress_by_handler(self, handler: str, include_uninitialized: bool = False,
                                  match_context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return the flows of a handler whose context contains `match_context`."""
        wanted = (match_context or {}).items()
        flows = [flow for flow in self._progress.values()
                 if flow.handler == handler and wanted <= dict(flow.context).items()]
        return self._partial(flows, include_uninitialized)

    async def async_init(self, handler: str, *, context: dict[str, Any] | None = None,
                         data: Any = None) -> dict[str, Any]:
        """Start a flow and run its init step."""
        context = {} if context is None else context
        flow = await self.async_create_flow(handler, context=context, data=data)
        if not flow:
            raise UnknownFlow("Flow was not created")
        self._register(flow, handler, context, data)
        return await self._async_handle_step(flow, flow.init_step, data)

    async def async_configure(self, flow_id: str, user_input: dict[str, Any] | None = None) -> dict[str, Any]:
        """Continue a flow; after SHOW_PROGRESS_DONE the next step runs at once (HA:data_entry_flow.py L360-378)."""
        result: dict[str, Any] | None = None
        while not result or result["type"] is FlowResultType.SHOW_PROGRESS_DONE:
            result = await self._async_configure(flow_id, user_input)
        return result

    @callback
    def async_abort(self, flow_id: str) -> None:
        """Remove a flow (the user closed the dialog)."""
        self._async_remove_flow_progress(flow_id)

    def _register(self, flow: FlowHandler, handler: str, context: dict[str, Any], data: Any) -> None:
        flow.hass = self.hass
        flow.handler = handler
        flow.flow_id = uuid.uuid4().hex
        flow.context = context
        flow.init_data = data
        self._progress[flow.flow_id] = flow

    async def _async_configure(self, flow_id: str, user_input: dict[str, Any] | None) -> dict[str, Any]:
        """Validate the input, run the step, enforce the progress rule (HA:data_entry_flow.py L380-475)."""
        if (flow := self._progress.get(flow_id)) is None:
            raise UnknownFlow
        cur_step = flow.cur_step
        assert cur_step is not None
        if (data_schema := cur_step.get("data_schema")) is not None and user_input is not None:
            schema, values = _strip_hidden_fields(data_schema, user_input)
            try:
                user_input = schema(values)
            except probatio.Invalid as err:
                errors = err.errors if isinstance(err, probatio.MultipleInvalid) else [err]
                schema_errors: dict[str, Any] = {}
                for error in errors:
                    if error.path and error.path[0] in data_schema.schema and len(error.path) == 1:
                        schema_errors[str(error.path[0])] = error.error_message
                    else:
                        schema_errors.setdefault("base", []).append(str(error))
                raise InvalidData("Schema validation failed", path=err.path, error_message=err.error_message,
                                  schema_errors=schema_errors) from err
        if cur_step["type"] is FlowResultType.MENU and user_input:
            result = await self._async_handle_step(flow, user_input["next_step_id"], None)
        else:
            result = await self._async_handle_step(flow, cur_step["step_id"], user_input)
        if cur_step["type"] is FlowResultType.SHOW_PROGRESS and result["type"] not in (
                FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE):
            raise ValueError("Show progress can only transition to show progress or show progress done.")
        return result

    async def _async_handle_step(self, flow: FlowHandler, step_id: str, user_input: Any) -> dict[str, Any]:
        """Run one step; finish and remove the flow on ABORT or CREATE_ENTRY (HA:data_entry_flow.py L536-631)."""
        self._raise_if_step_does_not_exist(flow, step_id)
        try:
            result: dict[str, Any] = await getattr(flow, f"async_step_{step_id}")(user_input)
        except AbortFlow as err:
            result = self._abort_result(flow, err)
        if flow.flow_id not in self._progress:
            if result["type"] != FlowResultType.ABORT:
                raise UnknownFlow
            return result
        if (result["type"] is FlowResultType.SHOW_PROGRESS
                and (progress_task := result.pop("progress_task", None))
                and progress_task is not flow.async_get_progress_task()):
            def schedule_configure(_: asyncio.Task[Any], flow_id: str = flow.flow_id) -> None:
                """Re-run the progress step once its task is done."""
                self.hass.async_create_task(self._configure_quietly(flow_id))

            progress_task.add_done_callback(schedule_configure)
            flow.async_set_progress_task(progress_task)
        elif result["type"] is not FlowResultType.SHOW_PROGRESS:
            flow.async_cancel_progress_task()
        if result["type"] in STEP_ID_OPTIONAL_STEPS and "step_id" not in result:
            result["step_id"] = step_id
        if result["type"] in FLOW_NOT_COMPLETE_STEPS:
            self._raise_if_step_does_not_exist(flow, result["step_id"])
            flow.cur_step = result
            return result
        try:
            result = await self.async_finish_flow(flow, dict(result))
        except AbortFlow as err:
            result = self._abort_result(flow, err)
        if result["type"] is FlowResultType.FORM:
            flow.cur_step = result
            return result
        self._async_remove_flow_progress(flow.flow_id)
        return result

    async def _configure_quietly(self, flow_id: str) -> None:
        with suppress(UnknownFlow):
            await self._async_configure(flow_id, None)

    def _raise_if_step_does_not_exist(self, flow: FlowHandler, step_id: str) -> None:
        """A missing step method removes the flow (HA:data_entry_flow.py L633-642)."""
        if not hasattr(flow, f"async_step_{step_id}"):
            self._async_remove_flow_progress(flow.flow_id)
            raise UnknownStep(f"Handler {type(flow).__name__} doesn't support step {step_id}")

    @callback
    def _async_remove_flow_progress(self, flow_id: str) -> None:
        """Remove the flow, cancel its progress task, call async_remove (HA:data_entry_flow.py L507-517)."""
        if (flow := self._progress.pop(flow_id, None)) is None:
            raise UnknownFlow
        self.async_flow_removed(flow)
        flow.async_cancel_progress_task()
        try:
            flow.async_remove()
        except Exception:
            _LOGGER.exception("Error removing %s flow", flow.handler)

    def _abort_result(self, flow: FlowHandler, err: AbortFlow) -> dict[str, Any]:
        result = {"type": FlowResultType.ABORT, "flow_id": flow.flow_id, "handler": flow.handler,
                  "reason": err.reason, "description_placeholders": err.description_placeholders}
        if err.translation_domain is not None:
            result["translation_domain"] = err.translation_domain
        return result

    @staticmethod
    def _partial(flows: Iterable[FlowHandler], include_uninitialized: bool) -> list[dict[str, Any]]:
        return [{"flow_id": flow.flow_id, "handler": flow.handler, "context": flow.context,
                 **({"step_id": flow.cur_step["step_id"]} if flow.cur_step else {})}
                for flow in flows if include_uninitialized or flow.cur_step is not None]


# =============================================================== homeassistant.config_entries

SOURCE_IGNORE = "ignore"
SOURCE_IMPORT = "import"
SOURCE_REAUTH = "reauth"
SOURCE_RECONFIGURE = "reconfigure"
SOURCE_USER = "user"
HOMEASSISTANT_DOMAIN = "homeassistant"
ConfigFlowResult = dict
HANDLERS: dict[str, type[ConfigFlow]] = {}
current_entry: ContextVar[ConfigEntry | None] = ContextVar("current_entry", default=None)


class ConfigEntryState(enum.Enum):
    """Config entry states; only recoverable ones may be unloaded or reloaded (HA:config_entries.py L159-195)."""

    LOADED = "loaded", True
    SETUP_ERROR = "setup_error", True
    MIGRATION_ERROR = "migration_error", False
    SETUP_RETRY = "setup_retry", True
    NOT_LOADED = "not_loaded", True
    FAILED_UNLOAD = "failed_unload", False
    SETUP_IN_PROGRESS = "setup_in_progress", False
    UNLOAD_IN_PROGRESS = "unload_in_progress", False

    def __new__(cls, value: str, recoverable: bool) -> ConfigEntryState:
        """Keep the recoverable flag next to the value."""
        obj = object.__new__(cls)
        obj._value_ = value
        obj._recoverable = recoverable
        return obj

    @property
    def recoverable(self) -> bool:
        """True when the entry may be unloaded and reloaded."""
        return self._recoverable  # type: ignore[attr-defined,no-any-return]


class ConfigError(HomeAssistantError):
    """Error while configuring."""


class UnknownEntry(ConfigError):
    """Unknown config entry."""


class OperationNotAllowed(ConfigError):
    """A config entry operation is not allowed in the entry's state."""


_INTEGRATIONS: dict[str, ModuleType] = {}
_STATE_KEYS = frozenset({"state", "reason", "error_reason_translation_domain", "error_reason_translation_key",
                         "error_reason_translation_placeholders"})
_FROZEN = frozenset({"entry_id", "domain", *_STATE_KEYS})
_UPDATE_ONLY = frozenset({"unique_id", "title", "data", "options", "pref_disable_new_entities",
                          "pref_disable_polling", "minor_version", "version"})


def register_integration(domain: str, component: ModuleType) -> None:
    """Use `component` as the integration module of `domain` (default: custom_components.<domain>)."""
    _INTEGRATIONS[domain] = component


def _component(domain: str) -> ModuleType:
    return _INTEGRATIONS.get(domain) or importlib.import_module(f"custom_components.{domain}")


def _flow_handler(domain: str) -> type[ConfigFlow]:
    if domain not in HANDLERS:
        with suppress(ModuleNotFoundError):
            importlib.import_module(f"{_component(domain).__name__}.config_flow")
    if (handler := HANDLERS.get(domain)) is None:
        raise UnknownHandler(domain)
    return handler


def _check_entry_method_result(domain: str, method: str, result: Any) -> None:
    """None or True pass; anything else is a ConfigEntryError in HA's own translation domain
    (HA:config_entries.py L356-382)."""
    if result is None or result is True:
        return
    if not isinstance(result, bool):
        _LOGGER.error("%s.%s returned %r, which is not supported", domain, method, result)
    raise ConfigEntryError(translation_domain=HOMEASSISTANT_DOMAIN, translation_key=f"{method}_failed")


class ConfigEntry:
    """A config entry with HA's state machine around setup, unload and removal."""

    def __init__(self, *, domain: str, title: str = "", data: Mapping[str, Any] | None = None,
                 options: Mapping[str, Any] | None = None, source: str = SOURCE_USER, unique_id: str | None = None,
                 version: int = 1, minor_version: int = 1, entry_id: str | None = None,
                 state: ConfigEntryState = ConfigEntryState.NOT_LOADED, disabled_by: str | None = None) -> None:
        """Create a NOT_LOADED entry."""
        _set = object.__setattr__
        _set(self, "entry_id", entry_id or uuid.uuid4().hex)
        _set(self, "domain", domain)
        _set(self, "title", title)
        _set(self, "data", MappingProxyType(dict(data or {})))
        _set(self, "options", MappingProxyType(dict(options or {})))
        _set(self, "unique_id", unique_id)
        _set(self, "version", version)
        _set(self, "minor_version", minor_version)
        _set(self, "pref_disable_new_entities", False)
        _set(self, "pref_disable_polling", False)
        for key in _STATE_KEYS:
            _set(self, key, None)
        _set(self, "state", state)
        self.source = source
        self.disabled_by = disabled_by
        self.setup_lock = asyncio.Lock()
        self.update_listeners: list[Callable[..., Any]] = []
        self._on_unload: list[Callable[[], Any]] | None = None
        self._tasks: set[asyncio.Future[Any]] = set()
        self._background_tasks: set[asyncio.Future[Any]] = set()

    def __setattr__(self, key: str, value: Any) -> None:
        """Refuse the attributes only async_update_entry or the state machine may change (HA:config_entries.py L627-638)."""
        if key in _UPDATE_ONLY:
            raise AttributeError(f"{key} cannot be changed directly, use async_update_entry instead")
        if key in _FROZEN:
            raise AttributeError(f"{key} cannot be changed")
        super().__setattr__(key, value)

    async def async_setup(self, hass: HomeAssistant) -> None:
        """Set the entry up under its lock (HA:config_entries.py L745-1060; no retry timer, no migration call)."""
        if self.source == SOURCE_IGNORE or self.disabled_by:
            return
        if self.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
            raise OperationNotAllowed(f"{self.entry_id} is already {self.state}")
        if not self.setup_lock.locked():
            raise OperationNotAllowed(f"{self.entry_id} cannot be set up without holding the setup lock")
        token = current_entry.set(self)
        try:
            await self._setup(hass)
        finally:
            current_entry.reset(token)

    async def _setup(self, hass: HomeAssistant) -> None:
        component = _component(self.domain)
        self._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
        handler = None  # without a registered config flow the version check is skipped (kernel simplification)
        with suppress(UnknownHandler):
            handler = _flow_handler(self.domain)
        if handler is not None and (self.version, self.minor_version) != (handler.VERSION, handler.MINOR_VERSION):
            same_major = self.version == handler.VERSION
            if self.version > handler.VERSION or not (hasattr(component, "async_migrate_entry") or same_major):
                self._async_set_state(hass, ConfigEntryState.MIGRATION_ERROR, None)
                return
        result = False
        reason: tuple[Any, ...] = (None, None, None, None)
        try:
            _check_entry_method_result(self.domain, "async_setup_entry", await component.async_setup_entry(hass, self))
            result = True
        except (asyncio.CancelledError, Exception) as exc:
            reason, retry_later = self._setup_error(hass, exc)
            if retry_later:
                return
        finally:
            if not result:
                await self._async_process_on_unload(hass)
        if result:
            self._async_set_state(hass, ConfigEntryState.LOADED, None)
        else:
            self._async_set_state(hass, ConfigEntryState.SETUP_ERROR, *reason)

    def _setup_error(self, hass: HomeAssistant, exc: BaseException) -> tuple[tuple[Any, ...], bool]:
        """The SETUP_ERROR reason of an exception; NotReady gives SETUP_RETRY (HA:config_entries.py L761-912)."""
        if isinstance(exc, (ConfigEntryError, ConfigEntryAuthFailed)):
            return ((str(exc) or "Unknown fatal config entry error", exc.translation_key,
                     exc.translation_placeholders, exc.translation_domain), False)
        if isinstance(exc, ConfigEntryNotReady):
            self._async_set_state(hass, ConfigEntryState.SETUP_RETRY, str(exc) or None, exc.translation_key,
                                  exc.translation_placeholders, exc.translation_domain)
            return ((None, None, None, None), True)
        if isinstance(exc, asyncio.CancelledError):
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                self._async_set_state(hass, ConfigEntryState.SETUP_ERROR, None)
                raise exc
        _LOGGER.error("Error setting up entry %s for %s", self.title, self.domain, exc_info=exc)
        return ((None, None, None, None), False)

    async def async_unload(self, hass: HomeAssistant) -> bool:
        """Unload; only an Exception is caught, so a cancelled unload stays UNLOAD_IN_PROGRESS (HA:config_entries.py L1115-1199)."""
        if self.source == SOURCE_IGNORE:
            self._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
            return True
        if self.state is ConfigEntryState.NOT_LOADED:
            return True
        component = _component(self.domain)
        if not self.setup_lock.locked():
            raise OperationNotAllowed(f"{self.entry_id} cannot be unloaded without holding the setup lock")
        if not self.state.recoverable:
            return False
        if self.state is not ConfigEntryState.LOADED:
            self._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
            return True
        if not hasattr(component, "async_unload_entry"):
            self._async_set_state(hass, ConfigEntryState.FAILED_UNLOAD, "Unload not supported")
            return False
        self._async_set_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS, None)
        try:
            _check_entry_method_result(self.domain, "async_unload_entry",
                                       await component.async_unload_entry(hass, self))
            await self._async_process_on_unload(hass)
            if hasattr(self, "runtime_data"):
                object.__delattr__(self, "runtime_data")
            self._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)
        except Exception as exc:
            translation = ((exc.translation_key, exc.translation_placeholders, exc.translation_domain)
                           if isinstance(exc, HomeAssistantError) else (None, None, None))
            self._async_set_state(hass, ConfigEntryState.FAILED_UNLOAD, str(exc) or "Unknown error", *translation)
            return False
        return True

    async def async_remove(self, hass: HomeAssistant) -> None:
        """Call the integration's async_remove_entry; an error is logged (HA:config_entries.py L1201-1240)."""
        if self.source == SOURCE_IGNORE:
            return
        component = _component(self.domain)
        if hasattr(component, "async_remove_entry"):
            try:
                await component.async_remove_entry(hass, self)
            except Exception:
                _LOGGER.exception("Error calling entry remove callback %s for %s", self.title, self.domain)

    @callback
    def _async_set_state(self, hass: HomeAssistant, state: ConfigEntryState, reason: str | None,
                         translation_key: str | None = None, translation_placeholders: dict[str, str] | None = None,
                         translation_domain: str | None = None) -> None:
        _set = object.__setattr__
        _set(self, "state", state)
        _set(self, "reason", reason)
        _set(self, "error_reason_translation_key", translation_key)
        _set(self, "error_reason_translation_placeholders", translation_placeholders)
        _set(self, "error_reason_translation_domain", translation_domain)

    @callback
    def async_on_unload(self, func: Callable[[], Any]) -> None:
        """Add a function to run when the entry unloads, or when its setup fails."""
        if self._on_unload is None:
            self._on_unload = []
        self._on_unload.append(func)

    async def _async_process_on_unload(self, hass: HomeAssistant) -> None:
        """Run on-unload callbacks LIFO, then cancel background tasks and wait (HA:config_entries.py L1380-1405)."""
        if self._on_unload is not None:
            while self._on_unload:
                if job := self._on_unload.pop()():
                    self.async_create_task(hass, job, eager_start=True)
        if self._tasks or self._background_tasks:
            for task in self._background_tasks:
                task.cancel(f"Config entry {self.title} with {self.domain} unloading")
            await asyncio.wait([*self._tasks, *self._background_tasks], timeout=10)

    @callback
    def async_create_task(self, hass: HomeAssistant, target: Any, name: str | None = None,
                          eager_start: bool = True) -> asyncio.Task[Any]:
        """Create a task waited for at unload (HA:config_entries.py L1525-1547)."""
        task = hass.async_create_task_internal(target, f"{name} {self.title} {self.domain} {self.entry_id}",
                                               eager_start)
        if not task.done():
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return task

    @callback
    def async_create_background_task(self, hass: HomeAssistant, target: Any, name: str,
                                     eager_start: bool = True) -> asyncio.Task[Any]:
        """Create an eager background task, cancelled at unload and at stop (HA:config_entries.py L1549-1573)."""
        task = hass.async_create_background_task(target, name, eager_start)
        if not task.done():
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return task

    def add_update_listener(self, listener: Callable[..., Any]) -> Callable[[], None]:
        """Listen for entry updates; return the remover."""
        self.update_listeners.append(listener)
        return lambda: self.update_listeners.remove(listener)

    @callback
    def async_cancel_retry_setup(self) -> None:
        """Cancel a scheduled setup retry (the kernel schedules none)."""


class PlatformDriver:
    """Forwarded platform setup: imports `<integration>.<platform>` and collects the entities it adds."""

    async def async_setup(self, hass: HomeAssistant, entry: ConfigEntry, platform: str) -> None:
        """Run the platform's async_setup_entry with a collecting add-entities callback."""
        platform_module = importlib.import_module(f"{_component(entry.domain).__name__}.{platform}")
        added = hass.data.setdefault("kernel_entities", {}).setdefault(entry.entry_id, {}).setdefault(platform, [])

        def add_entities(entities: Iterable[Any], update_before_add: bool = False) -> None:
            """Collect the platform's entities."""
            added.extend(entities)

        await platform_module.async_setup_entry(hass, entry, add_entities)

    async def async_unload(self, hass: HomeAssistant, entry: ConfigEntry, platform: str) -> bool:
        """Drop the platform's collected entities."""
        hass.data.get("kernel_entities", {}).get(entry.entry_id, {}).pop(platform, None)
        return True


_DRIVER: list[PlatformDriver] = [PlatformDriver()]


def set_platform_driver(driver: PlatformDriver) -> None:
    """Replace the platform driver (the runtime stubs plug the entity platform in here)."""
    _DRIVER[0] = driver


class ConfigEntries:
    """The config entry manager: add, set up, unload, reload, update, remove."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Start empty, with the config and options flow managers."""
        self.hass = hass
        self._entries: dict[str, ConfigEntry] = {}
        self.flow = ConfigEntriesFlowManager(hass, self)
        self.options = OptionsFlowManager(hass)
        self.removal_hooks: list[Callable[[ConfigEntry], None]] = []
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_shutdown)

    @callback
    def async_entries(self, domain: str | None = None, include_ignore: bool = True,
                      include_disabled: bool = True) -> list[ConfigEntry]:
        """Return the entries, of one domain when given."""
        return [entry for entry in self._entries.values()
                if (domain is None or entry.domain == domain)
                and (include_ignore or entry.source != SOURCE_IGNORE)
                and (include_disabled or not entry.disabled_by)]

    @callback
    def async_get_entry(self, entry_id: str) -> ConfigEntry | None:
        """Return an entry by id, or None."""
        return self._entries.get(entry_id)

    @callback
    def async_get_known_entry(self, entry_id: str) -> ConfigEntry:
        """Return an entry by id; UnknownEntry when missing."""
        if (entry := self._entries.get(entry_id)) is None:
            raise UnknownEntry(entry_id)
        return entry

    @callback
    def async_entry_for_domain_unique_id(self, domain: str, unique_id: str) -> ConfigEntry | None:
        """Return the entry of a domain with this unique id."""
        return next((entry for entry in self._entries.values()
                     if entry.domain == domain and entry.unique_id == unique_id), None)

    @callback
    def async_loaded_entries(self, domain: str) -> list[ConfigEntry]:
        """Return the LOADED entries of a domain."""
        return [entry for entry in self.async_entries(domain) if entry.state is ConfigEntryState.LOADED]

    async def async_add(self, entry: ConfigEntry) -> None:
        """Add an entry and set it up (HA:config_entries.py L2378-2389)."""
        if entry.entry_id in self._entries:
            raise HomeAssistantError(f"An entry with the id {entry.entry_id} already exists.")
        self._entries[entry.entry_id] = entry
        await self.async_setup(entry.entry_id)

    async def async_setup(self, entry_id: str, _lock: bool = True) -> bool:
        """Set up a NOT_LOADED entry (HA:config_entries.py L2573-2606)."""
        entry = self.async_get_known_entry(entry_id)
        if entry.state is not ConfigEntryState.NOT_LOADED:
            raise OperationNotAllowed(f"{entry_id} is {entry.state}, not {ConfigEntryState.NOT_LOADED}")
        self.hass.config.components.add(entry.domain)
        if _lock:
            async with entry.setup_lock:
                await entry.async_setup(self.hass)
        else:
            await entry.async_setup(self.hass)
        return entry.state is ConfigEntryState.LOADED

    async def async_unload(self, entry_id: str, _lock: bool = True) -> bool:
        """Unload an entry; a non-recoverable state raises OperationNotAllowed (HA:config_entries.py L2632-2647)."""
        entry = self.async_get_known_entry(entry_id)
        if not entry.state.recoverable:
            raise OperationNotAllowed(f"{entry_id} cannot be unloaded in the non recoverable state {entry.state}")
        if _lock:
            async with entry.setup_lock:
                return await entry.async_unload(self.hass)
        return await entry.async_unload(self.hass)

    @callback
    def async_schedule_reload(self, entry_id: str) -> None:
        """Reload in a task (HA:config_entries.py L2649-2657)."""
        entry = self.async_get_known_entry(entry_id)
        entry.async_cancel_retry_setup()
        self.hass.async_create_task(self.async_reload(entry_id), f"config entry reload {entry.entry_id}")

    async def async_reload(self, entry_id: str) -> bool:
        """Unload then set up; a NOT_LOADED entry is just set up (HA:config_entries.py L2659-2694)."""
        entry = self.async_get_known_entry(entry_id)
        entry.async_cancel_retry_setup()
        if entry.domain not in self.hass.config.components:
            return await self.async_setup(entry_id)
        async with entry.setup_lock:
            unload_result = await self.async_unload(entry_id, _lock=False)
            if not unload_result or entry.disabled_by:
                return unload_result
            return await self.async_setup(entry_id, _lock=False)

    async def async_remove(self, entry_id: str) -> dict[str, Any]:
        """Unload, remove and clean up an entry (HA:config_entries.py L2391-2421)."""
        entry = self.async_get_known_entry(entry_id)
        async with entry.setup_lock:
            if not entry.state.recoverable:
                unload_success = entry.state is not ConfigEntryState.FAILED_UNLOAD
            else:
                unload_success = await self.async_unload(entry_id, _lock=False)
            del self._entries[entry.entry_id]
            await entry.async_remove(self.hass)
        for hook in self.removal_hooks:
            hook(entry)
        return {"require_restart": not unload_success}

    @callback
    def async_update_entry(self, entry: ConfigEntry, *, data: Any = UNDEFINED, options: Any = UNDEFINED,
                           title: Any = UNDEFINED, unique_id: Any = UNDEFINED, version: Any = UNDEFINED,
                           minor_version: Any = UNDEFINED, pref_disable_new_entities: Any = UNDEFINED,
                           pref_disable_polling: Any = UNDEFINED) -> bool:
        """Replace the given fields (callers merge); listeners run only on a change (HA:config_entries.py L2734-2882)."""
        if entry.entry_id not in self._entries:
            raise UnknownEntry(entry.entry_id)
        changed = False
        for name, value in (("unique_id", unique_id), ("title", title), ("version", version),
                            ("minor_version", minor_version), ("pref_disable_new_entities", pref_disable_new_entities),
                            ("pref_disable_polling", pref_disable_polling)):
            if value is not UNDEFINED and getattr(entry, name) != value:
                object.__setattr__(entry, name, value)
                changed = True
        for name, value in (("data", data), ("options", options)):
            if value is not UNDEFINED and getattr(entry, name) != value:
                object.__setattr__(entry, name, MappingProxyType(dict(value)))
                changed = True
        if changed:  # hass tasks, not entry tasks: a listener that reloads the entry must not wait for itself
            for listener in entry.update_listeners:
                self.hass.async_create_task(listener(self.hass, entry), "config entry update listener")
        return changed

    async def async_forward_entry_setups(self, entry: ConfigEntry, platforms: Iterable[Platform | str]) -> None:
        """Set up the platforms through the platform driver."""
        for platform in platforms:
            await _DRIVER[0].async_setup(self.hass, entry, str(platform))

    async def async_unload_platforms(self, entry: ConfigEntry, platforms: Iterable[Platform | str]) -> bool:
        """Unload the platforms; True when all unloaded."""
        results = await asyncio.gather(*(_DRIVER[0].async_unload(self.hass, entry, str(platform))
                                         for platform in platforms))
        return all(results)

    async def async_unload_platforms_or_raise(self, entry: ConfigEntry, platforms: Iterable[Platform | str]) -> None:
        """Unload the platforms or raise ConfigEntryError (HA:config_entries.py L3083-3091)."""
        if not await self.async_unload_platforms(entry, platforms):
            raise ConfigEntryError(translation_domain=HOMEASSISTANT_DOMAIN, translation_key="unload_platforms_failed")

    @callback
    def _async_shutdown(self, event: Event) -> None:
        """At STOP: cancel setup retries; flows stay (HA:config_entries.py L2442-2447)."""
        for entry in self._entries.values():
            entry.async_cancel_retry_setup()


class ConfigFlow(FlowHandler):
    """A config flow; `class X(ConfigFlow, domain=...)` registers it."""

    def __init_subclass__(cls, *, domain: str | None = None, **kwargs: Any) -> None:
        """Register the handler of `domain`."""
        super().__init_subclass__(**kwargs)
        if domain is not None:
            HANDLERS[domain] = cls

    @property
    def unique_id(self) -> str | None:
        """The unique id set on the flow."""
        return self.context.get("unique_id") if self.context else None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow of an entry."""
        raise UnknownHandler

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        """True when the handler overrides async_get_options_flow."""
        return cls.async_get_options_flow is not ConfigFlow.async_get_options_flow

    async def async_set_unique_id(self, unique_id: str | None = None, *,
                                  raise_on_progress: bool = True) -> ConfigEntry | None:
        """Set the unique id; another flow with it aborts this one (HA:config_entries.py L3389-3425)."""
        if unique_id is None:
            self.context["unique_id"] = None
            return None
        if raise_on_progress and any(flow["context"].get("source") != SOURCE_REAUTH
                                     for flow in self._async_in_progress(include_uninitialized=True,
                                                                         match_context={"unique_id": unique_id})):
            raise AbortFlow("already_in_progress", translation_domain=HOMEASSISTANT_DOMAIN)
        self.context["unique_id"] = unique_id
        return self.hass.config_entries.async_entry_for_domain_unique_id(self.handler, unique_id)

    @callback
    def _abort_if_unique_id_configured(self, updates: dict[str, Any] | None = None, reload_on_update: bool = True,
                                       *, error: str = "already_configured",
                                       description_placeholders: Mapping[str, str] | None = None) -> None:
        """Abort when the unique id is configured; updates reload only a LOADED or SETUP_RETRY entry (HA:config_entries.py L3333-3387)."""
        if self.unique_id is None:
            return
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(self.handler, self.unique_id)
        if entry is None:
            return
        should_reload = (updates is not None
                         and self.hass.config_entries.async_update_entry(entry, data={**entry.data, **updates})
                         and reload_on_update
                         and entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY))
        if entry.source == SOURCE_IGNORE and self.source == SOURCE_USER:
            return
        if should_reload:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        raise AbortFlow(error, description_placeholders)

    @callback
    def _abort_if_unique_id_mismatch(self, *, reason: str = "unique_id_mismatch",
                                     description_placeholders: Mapping[str, str] | None = None) -> None:
        """Abort a reauth or reconfigure flow whose unique id differs from its entry's (HA:config_entries.py L3312-3330)."""
        if ((self.source == SOURCE_REAUTH and self._get_reauth_entry().unique_id != self.unique_id)
                or (self.source == SOURCE_RECONFIGURE
                    and self._get_reconfigure_entry().unique_id != self.unique_id)):
            raise AbortFlow(reason, description_placeholders)

    @callback
    def _async_current_entries(self, include_ignore: bool | None = None) -> list[ConfigEntry]:
        """Return the handler's entries."""
        return self.hass.config_entries.async_entries(
            self.handler, include_ignore or (include_ignore is None and self.source != SOURCE_USER))

    @callback
    def _async_current_ids(self, include_ignore: bool = True) -> set[str | None]:
        """Return the unique ids of the handler's entries."""
        return {entry.unique_id for entry in self.hass.config_entries.async_entries(self.handler, include_ignore)}

    @callback
    def _async_in_progress(self, include_uninitialized: bool = False,
                           match_context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return the handler's other flows in progress."""
        return [flow for flow in self.hass.config_entries.flow.async_progress_by_handler(
                    self.handler, include_uninitialized=include_uninitialized, match_context=match_context)
                if flow["flow_id"] != self.flow_id]

    @callback
    def async_create_entry(self, *, title: str, data: Mapping[str, Any],  # type: ignore[override]
                           description: str | None = None, description_placeholders: Mapping[str, str] | None = None,
                           options: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Finish with a new entry; refused in reauth and reconfigure flows (HA:config_entries.py L3643-3675)."""
        if self.source in {SOURCE_REAUTH, SOURCE_RECONFIGURE}:
            raise HomeAssistantError(f"Creates a new entry in a '{self.source}' flow")
        result = super().async_create_entry(title=title, data=data, description=description,
                                            description_placeholders=description_placeholders)
        result.update(minor_version=self.MINOR_VERSION, options=options or {}, version=self.VERSION)
        return result

    def _merged_update(self, entry: ConfigEntry, *, unique_id: Any, title: Any, data: Any, data_updates: Any,
                       options: Any) -> bool:
        if data_updates is not UNDEFINED:
            if data is not UNDEFINED:
                raise ValueError("Cannot set both data and data_updates")
            data = entry.data | data_updates
        return self.hass.config_entries.async_update_entry(entry, unique_id=unique_id, title=title, data=data,
                                                           options=options)

    def _done_reason(self, reason: Any) -> tuple[str, str | None]:
        if reason is not UNDEFINED:
            return reason, None
        return ("reconfigure_successful" if self.source == SOURCE_RECONFIGURE else "reauth_successful",
                HOMEASSISTANT_DOMAIN)

    @callback
    def async_update_reload_and_abort(self, entry: ConfigEntry, *, unique_id: Any = UNDEFINED, title: Any = UNDEFINED,
                                      data: Any = UNDEFINED, data_updates: Any = UNDEFINED,
                                      options: Any = UNDEFINED, reason: Any = UNDEFINED,
                                      reload_even_if_entry_is_unchanged: bool = True) -> dict[str, Any]:
        """Merge `data_updates`, schedule one reload, abort in HA's domain (HA:config_entries.py L3753-3808)."""
        changed = self._merged_update(entry, unique_id=unique_id, title=title, data=data, data_updates=data_updates,
                                      options=options)
        if reload_even_if_entry_is_unchanged or changed:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        reason, domain = self._done_reason(reason)
        return self.async_abort(reason=reason, translation_domain=domain)

    async def async_on_create_entry(self, result: dict[str, Any]) -> dict[str, Any]:
        """Hook after the entry was created."""
        return result

    def _get_reauth_entry(self) -> ConfigEntry:
        """The entry of a reauth flow."""
        if self.source != SOURCE_REAUTH:
            raise ValueError(f"Source is {self.source}, expected {SOURCE_REAUTH}")
        return self.hass.config_entries.async_get_known_entry(self.context["entry_id"])

    def _get_reconfigure_entry(self) -> ConfigEntry:
        """The entry of a reconfigure flow."""
        if self.source != SOURCE_RECONFIGURE:
            raise ValueError(f"Source is {self.source}, expected {SOURCE_RECONFIGURE}")
        return self.hass.config_entries.async_get_known_entry(self.context["entry_id"])


class ConfigEntriesFlowManager(FlowManager):
    """The config flows: a CREATE_ENTRY result adds the entry and awaits its setup before the flow goes."""

    def __init__(self, hass: HomeAssistant, config_entries: ConfigEntries) -> None:
        """Bind to the entry manager."""
        super().__init__(hass)
        self.config_entries = config_entries

    async def async_init(self, handler: str, *, context: dict[str, Any] | None = None,
                         data: Any = None) -> dict[str, Any]:
        """Start a config flow; the context needs a source, reconfigure an entry id (HA:config_entries.py L1626-1645)."""
        if not context or "source" not in context:
            raise KeyError("Context not set or doesn't have a source set")
        if context["source"] in {SOURCE_REAUTH, SOURCE_RECONFIGURE} and "entry_id" not in context:
            raise HomeAssistantError(f"Cannot initialize a {context['source']} flow without a config entry")
        return await super().async_init(handler, context=context, data=data)

    async def async_create_flow(self, handler_key: str, *, context: dict[str, Any] | None = None,
                                data: Any = None) -> FlowHandler:
        """Instantiate the handler; its first step is the source (HA:config_entries.py L1976-1993)."""
        flow = _flow_handler(handler_key)()
        flow.init_step = (context or {})["source"]
        return flow

    async def async_finish_flow(self, flow: FlowHandler, result: dict[str, Any]) -> dict[str, Any]:
        """Create and set up the entry; other flows with its unique id abort (HA:config_entries.py L1805-1974)."""
        if result["type"] is not FlowResultType.CREATE_ENTRY:
            return result
        assert isinstance(flow, ConfigFlow)
        for progress in self.async_progress_by_handler(flow.handler):
            if progress["flow_id"] != flow.flow_id and flow.unique_id and \
                    progress["context"].get("unique_id") == flow.unique_id:
                self.async_abort(progress["flow_id"])
        existing = (self.config_entries.async_entry_for_domain_unique_id(result["handler"], flow.unique_id)
                    if flow.unique_id is not None else None)
        if existing is not None and existing.source != SOURCE_IGNORE:
            await self.config_entries.async_remove(existing.entry_id)
        entry = ConfigEntry(data=result["data"], domain=result["handler"], minor_version=result["minor_version"],
                            options=result["options"], source=flow.context["source"], title=result["title"],
                            unique_id=flow.unique_id, version=result["version"])
        await self.config_entries.async_add(entry)
        result["result"] = entry
        return await flow.async_on_create_entry(result)


class OptionsFlow(FlowHandler):
    """An options flow; its handler is the entry id."""

    @property
    def config_entry(self) -> ConfigEntry:
        """The entry, looked up at every access."""
        if self.hass is None:
            raise ValueError("The config entry is not available during initialisation")
        return self.hass.config_entries.async_get_known_entry(self.handler)


class OptionsFlowWithReload(OptionsFlow):
    """An options flow whose changed options reload the entry (HA:config_entries.py L4285-4294)."""

    automatic_reload: bool = True


class OptionsFlowManager(FlowManager):
    """The options flows of config entries."""

    async def async_create_flow(self, handler_key: str, *, context: dict[str, Any] | None = None,
                                data: Any = None) -> FlowHandler:
        """Ask the entry's config flow handler for its options flow."""
        entry = self.hass.config_entries.async_get_known_entry(handler_key)
        return _flow_handler(entry.domain).async_get_options_flow(entry)

    async def async_finish_flow(self, flow: FlowHandler, result: dict[str, Any]) -> dict[str, Any]:
        """CREATE_ENTRY updates the options and, with reload, reloads only on a change; ABORT changes nothing (HA:config_entries.py L4159-4196)."""
        if result["type"] is not FlowResultType.CREATE_ENTRY:
            return result
        entry = self.hass.config_entries.async_get_known_entry(flow.handler)
        if result["data"] is not None:
            automatic_reload = isinstance(flow, OptionsFlowWithReload) and flow.automatic_reload
            if automatic_reload and entry.update_listeners:
                raise ValueError("Config entry update listeners should not be used with OptionsFlowWithReload")
            if self.hass.config_entries.async_update_entry(entry, options=result["data"]) and automatic_reload:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return result


# =============================================================== the stub modules

def _package(name: str, **attrs: object) -> ModuleType:
    mod = module(name, **attrs)
    mod.__path__ = []
    return mod


MODULES: tuple[ModuleType, ...] = (
    _package("homeassistant"),
    module("homeassistant.const", __version__=HA_VERSION, MATCH_ALL=MATCH_ALL, Platform=Platform,
           EntityCategory=EntityCategory, EVENT_HOMEASSISTANT_STARTED=EVENT_HOMEASSISTANT_STARTED,
           EVENT_HOMEASSISTANT_STOP=EVENT_HOMEASSISTANT_STOP,
           EVENT_HOMEASSISTANT_FINAL_WRITE=EVENT_HOMEASSISTANT_FINAL_WRITE,
           EVENT_HOMEASSISTANT_CLOSE=EVENT_HOMEASSISTANT_CLOSE, STATE_ON="on", STATE_OFF="off",
           STATE_UNAVAILABLE="unavailable", STATE_UNKNOWN="unknown"),
    module("homeassistant.exceptions", HomeAssistantError=HomeAssistantError,
           ServiceValidationError=ServiceValidationError, IntegrationError=IntegrationError,
           PlatformNotReady=PlatformNotReady, ConfigEntryError=ConfigEntryError,
           ConfigEntryNotReady=ConfigEntryNotReady, ConfigEntryAuthFailed=ConfigEntryAuthFailed,
           Unauthorized=Unauthorized, UnsupportedStorageVersionError=UnsupportedStorageVersionError),
    module("homeassistant.core", HomeAssistant=HomeAssistant, CoreState=CoreState, Context=Context, Event=Event,
           EventBus=EventBus, HassJob=HassJob, HassJobType=HassJobType, callback=callback, is_callback=is_callback,
           CALLBACK_TYPE=Callable[[], None]),
    module("homeassistant.data_entry_flow", FlowResultType=FlowResultType, FlowResult=FlowResult,
           FlowContext=FlowContext, FlowHandler=FlowHandler, FlowManager=FlowManager, FlowError=FlowError,
           UnknownHandler=UnknownHandler, UnknownFlow=UnknownFlow, UnknownStep=UnknownStep, AbortFlow=AbortFlow,
           InvalidData=InvalidData, Required=Required, Optional=Optional, section=section,
           EVENT_DATA_ENTRY_FLOW_PROGRESSED=EVENT_DATA_ENTRY_FLOW_PROGRESSED,
           EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE=EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE),
    module("homeassistant.config_entries", ConfigEntry=ConfigEntry, ConfigEntryState=ConfigEntryState,
           ConfigEntries=ConfigEntries, ConfigFlow=ConfigFlow, ConfigFlowResult=ConfigFlowResult,
           ConfigEntriesFlowManager=ConfigEntriesFlowManager, OptionsFlow=OptionsFlow,
           OptionsFlowWithReload=OptionsFlowWithReload, OptionsFlowManager=OptionsFlowManager,
           OperationNotAllowed=OperationNotAllowed, UnknownEntry=UnknownEntry, ConfigError=ConfigError,
           HANDLERS=HANDLERS, current_entry=current_entry, SOURCE_IGNORE=SOURCE_IGNORE, SOURCE_IMPORT=SOURCE_IMPORT,
           SOURCE_REAUTH=SOURCE_REAUTH, SOURCE_RECONFIGURE=SOURCE_RECONFIGURE, SOURCE_USER=SOURCE_USER),
    _package("homeassistant.helpers"),
    module("homeassistant.helpers.field_visibility", ConditionOperator=ConditionOperator,
           VISIBLE_SCHEMA=VISIBLE_SCHEMA, evaluate_condition=evaluate_condition, is_field_visible=is_field_visible,
           get_hidden_fields=get_hidden_fields),
    _package("homeassistant.components"),
    _package("homeassistant.util"),
    module("homeassistant.util.dt", UTC=UTC, DEFAULT_TIME_ZONE=UTC, get_default_time_zone=get_default_time_zone,
           set_default_time_zone=set_default_time_zone, utcnow=utcnow, now=now,
           utc_from_timestamp=utc_from_timestamp, as_utc=as_utc, as_local=as_local),
)
