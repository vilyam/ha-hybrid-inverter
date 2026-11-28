"""The local Home Assistant kernel (stubs_kernel.py) behaves as the Home Assistant code it mirrors does.

Its lifecycle semantics, each as HA 2026.11.2 does it: the stop sequence and its shutdown jobs, event dispatch,
setup, unload and reload of config entries, the flow manager and its progress steps, options flows with reload,
and the unique-id helpers. Like every glue test it runs only without a real Home Assistant.
"""
from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import probatio
import pytest

from tests.glue import stubs_kernel
from tests.support import stubkit

State = stubs_kernel.ConfigEntryState
Result = stubs_kernel.FlowResultType


@dataclasses.dataclass
class Integration:
    """A fake integration: counts setups and unloads and runs the hooks a test sets."""

    domain: str
    setups: int = 0
    unloads: int = 0
    on_setup: Callable[[Any, Any], Any] | None = None
    on_unload: Callable[[Any, Any], Any] | None = None

    async def async_setup_entry(self, hass: Any, entry: Any) -> None:
        """Count, then run the setup hook."""
        self.setups += 1
        if self.on_setup is not None:
            await self.on_setup(hass, entry)

    async def async_unload_entry(self, hass: Any, entry: Any) -> None:
        """Count, then run the unload hook."""
        self.unloads += 1
        if self.on_unload is not None:
            await self.on_unload(hass, entry)


@pytest.fixture
def hass(tmp_path: Any) -> stubs_kernel.HomeAssistant:
    """A running kernel instance with its own configuration folder."""
    return stubs_kernel.HomeAssistant(tmp_path)


@pytest.fixture
def integration() -> Iterator[Integration]:
    """A fake integration under a fresh domain; its config flow, if a test defines one, is dropped afterwards."""
    probe = Integration(f"kernel_probe_{uuid.uuid4().hex[:8]}")
    stubs_kernel.register_integration(probe.domain, stubkit.module(
        f"{probe.domain}_component", async_setup_entry=probe.async_setup_entry,
        async_unload_entry=probe.async_unload_entry))
    yield probe
    stubs_kernel._INTEGRATIONS.pop(probe.domain, None)
    stubs_kernel.HANDLERS.pop(probe.domain, None)


async def _loaded(hass: stubs_kernel.HomeAssistant, integration: Integration,
                  **fields: Any) -> stubs_kernel.ConfigEntry:
    entry = stubs_kernel.ConfigEntry(domain=integration.domain, title="Inverter", **fields)
    await hass.config_entries.async_add(entry)
    assert entry.state is State.LOADED
    return entry


async def _settle(hass: stubs_kernel.HomeAssistant) -> None:
    """Let scheduled callbacks and the tasks they create run to the end."""
    for _ in range(3):
        await asyncio.sleep(0)
        await hass.async_block_till_done()


def _user_flow(hass: stubs_kernel.HomeAssistant, integration: Integration) -> Any:
    return hass.config_entries.flow.async_init(integration.domain, context={"source": stubs_kernel.SOURCE_USER})


async def test_stop_runs_the_shutdown_jobs_first_and_cancels_one_that_overruns(
        hass: stubs_kernel.HomeAssistant) -> None:
    hass.STOPPING_STAGE_SHUTDOWN_TIMEOUT = 0.05
    seen: list[Any] = []

    async def background() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("background cancelled")
            raise

    task = hass.async_create_background_task(background(), "background")

    async def job() -> None:
        seen.append(("job", hass.state, task.cancelling()))
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("job cancelled")
            raise

    hass.async_add_shutdown_job(stubs_kernel.HassJob(job))
    hass.bus.async_listen_once(stubs_kernel.EVENT_HOMEASSISTANT_STOP, stubs_kernel.callback(
        lambda event: seen.append(("stop", hass.state, task.cancelling()))))
    hass.bus.async_listen_once(stubs_kernel.EVENT_HOMEASSISTANT_FINAL_WRITE, stubs_kernel.callback(
        lambda event: seen.append(("final write", hass.state))))
    await hass.async_stop()
    assert seen == [("job", stubs_kernel.CoreState.running, 0), "job cancelled",
                    ("stop", stubs_kernel.CoreState.stopping, 1), "background cancelled",
                    ("final write", stubs_kernel.CoreState.final_write)]
    assert hass.state is stubs_kernel.CoreState.stopped


async def test_stop_does_not_wait_for_a_cancelled_task_that_awaits_in_its_cleanup(
        hass: stubs_kernel.HomeAssistant) -> None:
    order: list[str] = []

    async def background() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)             # a task being cancelled is not waited for (HA:core.py L1057-1071)
            order.append("background cleanup done")
            raise

    task = hass.async_create_background_task(background(), "background")
    hass.bus.async_listen_once(stubs_kernel.EVENT_HOMEASSISTANT_FINAL_WRITE, stubs_kernel.callback(
        lambda event: order.append("final write")))
    await hass.async_stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert order == ["final write", "background cleanup done"]


async def test_a_listener_error_is_logged_and_the_stop_goes_on(hass: stubs_kernel.HomeAssistant,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    seen: list[str] = []

    @stubs_kernel.callback
    def broken(event: Any) -> None:
        raise RuntimeError("a broken stop listener")

    hass.bus.async_listen_once(stubs_kernel.EVENT_HOMEASSISTANT_STOP, broken)
    hass.bus.async_listen_once(stubs_kernel.EVENT_HOMEASSISTANT_STOP, stubs_kernel.callback(
        lambda event: seen.append("next stop listener")))
    hass.bus.async_listen_once(stubs_kernel.EVENT_HOMEASSISTANT_FINAL_WRITE, stubs_kernel.callback(
        lambda event: seen.append("final write")))
    await hass.async_stop()
    assert seen == ["next stop listener", "final write"] and hass.state is stubs_kernel.CoreState.stopped
    assert "a broken stop listener" in caplog.text


async def test_an_event_fired_by_a_listener_is_dispatched_after_the_current_one(
        hass: stubs_kernel.HomeAssistant) -> None:
    order: list[str] = []

    @stubs_kernel.callback
    def first(event: Any) -> None:
        order.append("first, listener 1")
        hass.bus.async_fire("second")

    hass.bus.async_listen("first", first)
    hass.bus.async_listen("first", stubs_kernel.callback(lambda event: order.append("first, listener 2")))
    hass.bus.async_listen("second", stubs_kernel.callback(lambda event: order.append("second")))
    hass.bus.async_fire("first")
    assert order == ["first, listener 1", "first, listener 2", "second"]


@pytest.mark.parametrize("returned", [False, 0])
async def test_a_setup_that_returns_a_value_fails_in_home_assistants_domain(
        hass: stubs_kernel.HomeAssistant, integration: Integration, returned: Any) -> None:
    async def setup_entry(hass: Any, entry: Any) -> Any:
        return returned

    stubs_kernel.register_integration(integration.domain, stubkit.module(
        f"{integration.domain}_returns", async_setup_entry=setup_entry,
        async_unload_entry=integration.async_unload_entry))
    entry = stubs_kernel.ConfigEntry(domain=integration.domain, title="Inverter")
    await hass.config_entries.async_add(entry)
    assert (entry.state, entry.reason, entry.error_reason_translation_domain, entry.error_reason_translation_key) == (
        State.SETUP_ERROR, "Failed to set up the config entry", "homeassistant", "async_setup_entry_failed")


async def test_an_update_listener_may_reload_its_own_entry(hass: stubs_kernel.HomeAssistant,
                                                          integration: Integration) -> None:
    async def unload(hass: Any, entry: Any) -> None:
        await asyncio.sleep(0)

    integration.on_unload = unload
    entry = await _loaded(hass, integration, options={"live_interval_s": 5})

    async def listener(hass: Any, entry: Any) -> None:
        await hass.config_entries.async_reload(entry.entry_id)

    entry.add_update_listener(listener)
    assert hass.config_entries.async_update_entry(entry, options={"live_interval_s": 10})
    async with asyncio.timeout(5):                 # a listener run as an entry task would wait 10 s for itself
        await _settle(hass)
    assert entry.state is State.LOADED and (integration.setups, integration.unloads) == (2, 1)


async def test_a_failed_setup_runs_the_unload_callbacks_and_keeps_the_translation(
        hass: stubs_kernel.HomeAssistant, integration: Integration) -> None:
    calls: list[str] = []

    async def setup(hass: Any, entry: Any) -> None:
        entry.async_on_unload(lambda: calls.append("on_unload"))
        raise stubs_kernel.ConfigEntryError(translation_domain=integration.domain, translation_key="profile_missing",
                                         translation_placeholders={"profile": "mini_3000"})

    integration.on_setup = setup
    entry = stubs_kernel.ConfigEntry(domain=integration.domain, title="Inverter")
    await hass.config_entries.async_add(entry)
    assert entry.state is State.SETUP_ERROR and calls == ["on_unload"]
    assert (entry.error_reason_translation_domain, entry.error_reason_translation_key,
            entry.error_reason_translation_placeholders) == (integration.domain, "profile_missing",
                                                             {"profile": "mini_3000"})


async def test_unload_runs_the_callbacks_lifo_then_cancels_the_background_tasks(
        hass: stubs_kernel.HomeAssistant, integration: Integration) -> None:
    order: list[str] = []

    async def work() -> None:
        order.append("task started")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            order.append("task cancelled")
            raise

    async def setup(hass: Any, entry: Any) -> None:
        entry.async_create_background_task(hass, work(), "work")
        order.append("task created")                       # after it started: background tasks start eagerly
        entry.async_on_unload(lambda: order.append("first"))
        entry.async_on_unload(lambda: order.append("second"))
        entry.runtime_data = object()

    integration.on_setup = setup
    entry = await _loaded(hass, integration)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert order == ["task started", "task created", "second", "first", "task cancelled"]
    assert entry.state is State.NOT_LOADED and not hasattr(entry, "runtime_data")


async def test_a_cancelled_unload_stays_in_progress_and_cannot_be_reloaded(
        hass: stubs_kernel.HomeAssistant, integration: Integration) -> None:
    gate = asyncio.Event()

    async def unload(hass: Any, entry: Any) -> None:
        await gate.wait()

    integration.on_unload = unload
    entry = await _loaded(hass, integration)
    task = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
    for _ in range(5):
        await asyncio.sleep(0)
    assert entry.state is State.UNLOAD_IN_PROGRESS
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert entry.state is State.UNLOAD_IN_PROGRESS and not entry.state.recoverable
    with pytest.raises(stubs_kernel.OperationNotAllowed):
        await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(stubs_kernel.OperationNotAllowed):
        await hass.config_entries.async_unload(entry.entry_id)


async def test_a_scheduled_reload_sets_up_a_not_loaded_entry(hass: stubs_kernel.HomeAssistant,
                                                             integration: Integration) -> None:
    entry = await _loaded(hass, integration)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is State.NOT_LOADED
    hass.config_entries.async_schedule_reload(entry.entry_id)
    await _settle(hass)
    assert entry.state is State.LOADED and (integration.setups, integration.unloads) == (2, 1)


async def test_update_entry_replaces_what_it_is_given_and_notifies_on_a_change(
        hass: stubs_kernel.HomeAssistant, integration: Integration) -> None:
    entry = await _loaded(hass, integration, data={"host": "gw-a", "tcp_port": 8899}, options={"live_interval_s": 5})
    heard: list[dict[str, Any]] = []

    async def listener(hass: Any, entry: Any) -> None:
        heard.append(dict(entry.data))

    entry.add_update_listener(listener)
    assert hass.config_entries.async_update_entry(entry, data={"host": "gw-b"})       # replaced: callers merge
    assert not hass.config_entries.async_update_entry(entry, data={"host": "gw-b"})
    await _settle(hass)
    assert (entry.data, entry.options, heard) == ({"host": "gw-b"}, {"live_interval_s": 5}, [{"host": "gw-b"}])
    with pytest.raises(AttributeError):
        entry.data = {}


@pytest.mark.parametrize("via", ["task_end", "configure"])
async def test_progress_done_makes_the_manager_call_the_named_step(hass: stubs_kernel.HomeAssistant,
                                                                   integration: Integration, via: str) -> None:
    gate = asyncio.Event()

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        task: asyncio.Task[Any] | None = None

        async def async_step_user(self, user_input: Any = None) -> Any:
            if self.task is None:
                self.task = hass.async_create_task(gate.wait())
                return self.async_show_progress(step_id="user", progress_action="probe", progress_task=self.task)
            return self.async_show_progress_done(next_step_id="probe_result")

        async def async_step_probe_result(self, user_input: Any = None) -> Any:
            return self.async_abort(reason="unsupported")

    manager = hass.config_entries.flow
    result = await _user_flow(hass, integration)
    assert result["type"] is Result.SHOW_PROGRESS
    if via == "task_end":                    # the manager re-runs the progress step when its task ends
        gate.set()
        await _settle(hass)
        assert manager.async_get(result["flow_id"])["step_id"] == "probe_result"
    final = await manager.async_configure(result["flow_id"])     # the frontend continues the flow
    assert (final["type"], final["reason"]) == (Result.ABORT, "unsupported")
    await _settle(hass)


async def test_a_progress_step_that_returns_a_form_raises(hass: stubs_kernel.HomeAssistant,
                                                         integration: Integration) -> None:
    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        task: asyncio.Task[Any] | None = None

        async def async_step_user(self, user_input: Any = None) -> Any:
            if self.task is None:
                self.task = hass.async_create_task(asyncio.Event().wait())
                return self.async_show_progress(step_id="user", progress_action="probe", progress_task=self.task)
            return self.async_show_form(step_id="user")

    manager = hass.config_entries.flow
    flow_id = (await _user_flow(hass, integration))["flow_id"]
    with pytest.raises(ValueError, match="Show progress can only transition"):
        await manager.async_configure(flow_id)
    manager.async_abort(flow_id)
    await _settle(hass)


async def test_closing_a_flow_cancels_its_progress_task_then_calls_async_remove(
        hass: stubs_kernel.HomeAssistant, integration: Integration) -> None:
    removed: list[tuple[asyncio.Task[Any], int]] = []

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_user(self, user_input: Any = None) -> Any:
            self.task = hass.async_create_task(asyncio.Event().wait())
            return self.async_show_progress(step_id="user", progress_action="probe", progress_task=self.task)

        def async_remove(self) -> None:
            removed.append((self.task, self.task.cancelling()))

    manager = hass.config_entries.flow
    manager.async_abort((await _user_flow(hass, integration))["flow_id"])
    [(task, cancelling)] = removed
    assert cancelling == 1
    with pytest.raises(asyncio.CancelledError):
        await task
    await _settle(hass)
    assert manager.async_progress(include_uninitialized=True) == []


@pytest.mark.parametrize("ending", ["abort", "create_entry", "missing_step"])
async def test_a_finished_flow_is_removed_and_told_so(hass: stubs_kernel.HomeAssistant, integration: Integration,
                                                      ending: str) -> None:
    removed: list[str] = []

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_user(self, user_input: Any = None) -> Any:
            if user_input is None:
                return self.async_show_form(step_id="user")
            if ending == "abort":
                return self.async_abort(reason="unsupported")
            if ending == "create_entry":
                return self.async_create_entry(title="Inverter", data={})
            return self.async_show_form(step_id="nowhere")

        def async_remove(self) -> None:
            removed.append(self.flow_id)

    manager = hass.config_entries.flow
    flow_id = (await _user_flow(hass, integration))["flow_id"]
    if ending == "missing_step":
        with pytest.raises(stubs_kernel.UnknownStep):
            await manager.async_configure(flow_id, {})
    else:
        await manager.async_configure(flow_id, {})
    assert removed == [flow_id] and manager.async_progress(include_uninitialized=True) == []


async def test_stop_leaves_the_flows_in_place(hass: stubs_kernel.HomeAssistant, integration: Integration) -> None:
    removed: list[str] = []

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_user(self, user_input: Any = None) -> Any:
            return self.async_show_form(step_id="user")

        def async_remove(self) -> None:
            removed.append(self.flow_id)

    flow_id = (await _user_flow(hass, integration))["flow_id"]
    await hass.async_stop()
    assert hass.state is stubs_kernel.CoreState.stopped and removed == []
    assert [flow["flow_id"] for flow in hass.config_entries.flow.async_progress()] == [flow_id]


async def test_a_created_entry_is_set_up_before_its_flow_is_removed(hass: stubs_kernel.HomeAssistant,
                                                                    integration: Integration) -> None:
    seen: list[Any] = []

    async def setup(hass: Any, entry: Any) -> None:
        seen.append(("setup", len(hass.config_entries.flow.async_progress(include_uninitialized=True))))

    integration.on_setup = setup

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_user(self, user_input: Any = None) -> Any:
            await self.async_set_unique_id("serial-1")
            return self.async_create_entry(title="Inverter", data={"host": "gw-a"}, options={"live_interval_s": 5})

        def async_remove(self) -> None:
            entry = hass.config_entries.async_entry_for_domain_unique_id(self.handler, "serial-1")
            seen.append(("removed", entry.state))

    result = await _user_flow(hass, integration)
    entry = result["result"]
    assert seen == [("setup", 1), ("removed", State.LOADED)]
    assert (entry.data, entry.options, entry.unique_id, entry.version, entry.minor_version) == (
        {"host": "gw-a"}, {"live_interval_s": 5}, "serial-1", 1, 1)


async def test_a_hidden_field_is_omitted_from_the_submitted_data(hass: stubs_kernel.HomeAssistant,
                                                                 integration: Integration) -> None:
    received: list[dict[str, Any]] = []
    schema = probatio.Schema({
        stubs_kernel.Required("grid_window"): str,
        stubs_kernel.Optional("grid_window_min_v", visible={"field": "grid_window", "value": "custom"}): int,
    })

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_user(self, user_input: Any = None) -> Any:
            if user_input is None:
                return self.async_show_form(step_id="user", data_schema=schema)
            received.append(user_input)
            return self.async_abort(reason="done")

    for window in ("auto", "custom"):
        flow_id = (await _user_flow(hass, integration))["flow_id"]
        await hass.config_entries.flow.async_configure(flow_id, {"grid_window": window, "grid_window_min_v": 170})
    assert received == [{"grid_window": "auto"}, {"grid_window": "custom", "grid_window_min_v": 170}]


@pytest.mark.parametrize("submit, reloads", [({"live_interval_s": 10}, 1), ({"live_interval_s": 5}, 0), (None, 0)],
                         ids=["changed", "unchanged", "abort"])
async def test_an_options_flow_with_reload_reloads_only_for_changed_options(
        hass: stubs_kernel.HomeAssistant, integration: Integration, submit: dict[str, int] | None,
        reloads: int) -> None:
    class Options(stubs_kernel.OptionsFlowWithReload):
        async def async_step_init(self, user_input: Any = None) -> Any:
            if submit is None:
                return self.async_abort(reason="outcome_refresh_settings_ok")
            return self.async_create_entry(data=submit)

    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        @staticmethod
        def async_get_options_flow(config_entry: Any) -> Any:
            return Options()

    entry = await _loaded(hass, integration, options={"live_interval_s": 5})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await _settle(hass)
    assert result["type"] is (Result.ABORT if submit is None else Result.CREATE_ENTRY)
    assert (integration.setups, integration.unloads, entry.state) == (1 + reloads, reloads, State.LOADED)
    assert entry.options == (submit or {"live_interval_s": 5})


async def test_update_reload_and_abort_merges_the_data_and_reloads_once(hass: stubs_kernel.HomeAssistant,
                                                                        integration: Integration) -> None:
    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_reconfigure(self, user_input: Any = None) -> Any:
            return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data_updates={"host": "gw-b"})

    entry = await _loaded(hass, integration, data={"host": "gw-a", "tcp_port": 8899}, unique_id="serial-1")
    result = await hass.config_entries.flow.async_init(
        integration.domain, context={"source": stubs_kernel.SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    await _settle(hass)
    assert (result["type"], result["reason"], result["translation_domain"]) == (
        Result.ABORT, "reconfigure_successful", "homeassistant")
    assert entry.data == {"host": "gw-b", "tcp_port": 8899}
    assert (integration.setups, integration.unloads, entry.state) == (2, 1, State.LOADED)


@pytest.mark.parametrize("serial, reason", [("serial-2", "different_inverter"), ("serial-1", "same_inverter")])
async def test_abort_if_unique_id_mismatch_aborts_with_the_reason_given(
        hass: stubs_kernel.HomeAssistant, integration: Integration, serial: str, reason: str) -> None:
    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_reconfigure(self, user_input: Any = None) -> Any:
            await self.async_set_unique_id(serial)
            self._abort_if_unique_id_mismatch(reason="different_inverter")
            return self.async_abort(reason="same_inverter")

    entry = await _loaded(hass, integration, unique_id="serial-1")
    result = await hass.config_entries.flow.async_init(
        integration.domain, context={"source": stubs_kernel.SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    assert (result["type"], result["reason"]) == (Result.ABORT, reason)


@pytest.mark.parametrize("updates, unload_first, reloads", [(None, False, 0), ({"host": "gw-b"}, False, 1),
                                                            ({"host": "gw-b"}, True, 0)],
                         ids=["without_updates", "updates_loaded", "updates_not_loaded"])
async def test_abort_if_unique_id_configured_reloads_only_a_loaded_entry_it_updated(
        hass: stubs_kernel.HomeAssistant, integration: Integration, updates: dict[str, str] | None,
        unload_first: bool, reloads: int) -> None:
    class Flow(stubs_kernel.ConfigFlow, domain=integration.domain):
        async def async_step_user(self, user_input: Any = None) -> Any:
            await self.async_set_unique_id("serial-1")
            self._abort_if_unique_id_configured(updates=updates)
            return self.async_abort(reason="not_configured")

    entry = await _loaded(hass, integration, data={"host": "gw-a"}, unique_id="serial-1")
    if unload_first:
        await hass.config_entries.async_unload(entry.entry_id)
    result = await _user_flow(hass, integration)
    await _settle(hass)
    assert (result["type"], result["reason"]) == (Result.ABORT, "already_configured")
    assert entry.data == {"host": "gw-a", **(updates or {})}
    assert integration.setups == 1 + reloads
