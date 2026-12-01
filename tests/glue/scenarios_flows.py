"""The flow scenarios: one table, run on the stub kernel locally and on real Home Assistant in CI.

Every edge of CONFIG_FLOW, RECONFIGURE_FLOW, OPTIONS_FLOW and REPAIR_FLOW (`core/tables.py`) is driven through
Home Assistant's own flow managers. A `Walk` reads each result back as a state of its machine, so every step it takes
must start where the flow is and land on its edge's target; `SCENARIOS` names the edges each scenario takes, and the
tests check that the table covers every edge. The inverter is a register fixture behind an in-memory shared Modbus
connection (`FakeModbus`, patched into `ha_port` by dotted path), whose request log shows what the probe read and
that it wrote nothing; or a text fixture's unit behind serialx's open, patched with an in-memory line on the host's
ports, so the text cable runs its real shared stream and the line's log shows every request; the inverter's own USB
port takes the host's own hidraw class and node opener through its constructor's seams, so it runs its real search,
node check and opener, and each node's log shows the requests that reached the same unit. The probe's clock does not
wait out quiet gaps (the gap is still set, and R-SEQ itself is the shell's tested rule), and a text unit on the text
cable that leaves a request unanswered times out at once, so a failing probe takes no real seconds. A bench gives what
differs between the kernel and Home Assistant: the instance, entries with a seeded Store, and the repairs manager.
"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import re
import shutil
import socket
import string
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol
from unittest.mock import patch

import pytest
import serialx
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.data_entry_flow import InvalidData, UnknownFlow, section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import SelectSelector
from modbus_connection import (ClientClosedError, ModbusConnectionError, ModbusExceptionError, ModbusProtocolError,
                               ModbusTimeoutError)
from modbus_connection.mock import MockModbusConnection, MockModbusUnit, WriteEvent

from custom_components.hybrid_inverter.core.transport import Link
from tests.support.transports import COLLECTOR, ENGINES, MODBUS_TCP, RTU_OVER_TCP, SERIAL, SERIAL_STREAM, USB_HID
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter import config_flow, flow_forms, ha_port
from custom_components.hybrid_inverter.const import DOMAIN
from custom_components.hybrid_inverter.core import tables
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, profile_of
from custom_components.hybrid_inverter.core.entry import entry_data
from custom_components.hybrid_inverter.core.fsm import Machine
from custom_components.hybrid_inverter.core.i18n import consent_variant, flow_error_key
from custom_components.hybrid_inverter.core.identity import resolve
from custom_components.hybrid_inverter.core.keys import (OPT_ALLOW_AUTOMATIONS, OPT_BATTERY_POWER_SOURCE,
                                                         OPT_CONTROL_LEVEL, OPT_GRID_WINDOW, OPT_GRID_WINDOW_MAX_V,
                                                         OPT_GRID_WINDOW_MIN_V, OPT_IGNORED_WARNINGS,
                                                         OPT_LIVE_INTERVAL_S, OPT_WRITE_DAILY_LIMIT, PAGE_BATTERY,
                                                         PAGE_CONTROL, PAGE_GRID, PAGE_WRITE_LIMITS, PAGES)
from custom_components.hybrid_inverter.core.options import MENUS, defaults, page_schema_data
from custom_components.hybrid_inverter.core.persist import to_json
from custom_components.hybrid_inverter.core.profile import Catalogue, CatalogueError, Profile
from custom_components.hybrid_inverter.core.state import (Budget, Identity, InstallFacts, LockKind, LockState,
                                                          WriteRecord)
from custom_components.hybrid_inverter.core.types import (Actor, ControlLevel, FlowError, Instant, LinkError,
                                                          LockReason, SupportLevel, Verdict)
from custom_components.hybrid_inverter.core.effects import PortError, Request, Response
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.runtime import InverterRuntime, live_runtime
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from custom_components.hybrid_inverter.shell.clock import SystemClock
from tests.support.transports import TRANSPORTS
from custom_components.hybrid_inverter.transports.collector import Collector, CollectorLink
from custom_components.hybrid_inverter.transports import usb_hid
from custom_components.hybrid_inverter.transports.ha_modbus import UnitPort
from custom_components.hybrid_inverter.transports.serial_stream import SerialStream
from tests.support.builders import fixture_replies, make_state
from tests.support.fixtures import identity_of
from tests.support.links import (COLLECTOR_HOST, collector_link, modbus_tcp_link, rtu_over_tcp_link,
                                 serial_link, serial_stream_link, usb_hid_link)
from tests.support.text_inverter import Serialx, TextInverter
from custom_components.hybrid_inverter.core.types import LinkTiming

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
PROFILES = ROOT / "custom_components" / "hybrid_inverter" / "profiles"
PORT = "/dev/ttyUSB3"                                   # present on the bench, with a by-id alias
BY_ID = "/dev/serial/by-id/usb-Example_USB_Serial_0003-if00-port0"
OTHER_PORT = "/dev/ttyUSB4"                             # present, without an alias
MISSING_PORT = "/dev/ttyUSB9"
HIDRAW, OTHER_HIDRAW = "/dev/hidraw0", "/dev/hidraw1"   # inverters' own USB ports, present on the bench
GATEWAY = "converter.local"
LOCKED = "output_source_priority"                       # Model 2: a verified setting with LCD program 01
CLOSED = "closed"                                       # what a walk observes once the dialog is closed
FLOW_MACHINES: tuple[Machine, ...] = (tables.CONFIG_FLOW, tables.RECONFIGURE_FLOW, tables.OPTIONS_FLOW,
                                      tables.REPAIR_FLOW)
SMG, CVTE = "smg_classic_v1", "cvte_3ku_v1"
MENU = ["serial", "serial_stream", "usb_hid", "rtu_over_tcp", "modbus_tcp", "collector"]   # the menu, in its order
_SMG_FIRST_BLOCK = 171                                  # the SMG identity block a "late" failure lets answer
PACKAGE_LOGGER = "custom_components.hybrid_inverter"
MISSING_LABEL = "—"                                     # what the flow texts show for a path our files lack


# ================================================================ the inverter and its host

class FakeModbus:
    """HA's shared Modbus connections in memory: one per endpoint, its holds, `device_in_use` for other line settings
    on a held endpoint (HA:components/modbus/connection.py L104-208); every FC16 is logged in `writes`."""

    def __init__(self) -> None:
        """No endpoint yet."""
        self._shared: dict[Any, list[Any]] = {}            # endpoint -> [params, connection, holds]
        self._watched: set[int] = set()
        self.writes: list[WriteEvent] = []
        self.hints: tuple[str, ...] = ()                   # what a collector search finds
        self.searches: list[dict[str, Any]] = []           # the form defaults each search was given

    def _endpoint(self, params: Any) -> list[Any]:
        if params.endpoint not in self._shared:
            self._shared[params.endpoint] = [params, MockModbusConnection(), 0]
        return self._shared[params.endpoint]

    def unit_of(self, params: Any, unit_id: int) -> MockModbusUnit:
        """The device at a unit id behind an endpoint; it keeps its registers whatever holds it."""
        unit = self._endpoint(params)[1].for_unit(unit_id)
        if id(unit) not in self._watched:
            self._watched.add(id(unit))
            unit.on_write(self.writes.append)
        return unit

    def unit(self, link: Link) -> MockModbusUnit:
        """The device behind a link."""
        return self.unit_of(_params(link), link.device_id)

    def holds(self, link: Link) -> int:
        """How many holds the link's endpoint has (entries and flows)."""
        return int(self._endpoint(_params(link))[2])

    def _hold(self, params: Any) -> Callable[[], Awaitable[None]]:
        shared = self._endpoint(params)
        if shared[2] and shared[0] != params:
            raise HomeAssistantError(translation_domain="modbus", translation_key="device_in_use")
        shared[0], shared[2] = params, shared[2] + 1

        async def release() -> None:
            shared[2] -= 1
        return release

    def get_unit(self, hass: Any, entry: Any, params: Any, unit_id: int) -> MockModbusUnit:
        """`async_get_unit`: the entry's hold, released at its unload."""
        entry.async_on_unload(self._hold(params))
        return self.unit_of(params, unit_id)

    @asynccontextmanager
    async def temporary_unit(self, hass: Any, params: Any, unit_id: int) -> AsyncIterator[MockModbusUnit]:
        """`async_get_temporary_unit`: a flow's hold for the context."""
        release = self._hold(params)
        try:
            yield self.unit_of(params, unit_id)
        finally:
            await release()

    def collector_open(self, link: Link, engine: Any, host: Any, timing: LinkTiming) -> Any:
        """`Collector.open`: the collector's device as an in-memory unit behind its listener port, held through the
        host as a Modbus unit would be (an entry's until it unloads, a probe's for the context); the unit ignores what
        is no register request, so another protocol's query times out."""
        return self._collector_port(link, host, timing)

    async def collector_discover(self, host: Any, defaults: Mapping[str, Any]) -> tuple[str, ...]:
        """`Collector.discover`: the scenario's addresses, without a network."""
        self.searches.append(dict(defaults))
        return self.hints

    @asynccontextmanager
    async def _collector_port(self, link: Link, host: Any, timing: LinkTiming) -> AsyncIterator[Any]:
        assert isinstance(link, CollectorLink)
        async with host.modbus_unit(_params(link), link.device_id) as unit:
            yield _CollectorPort(unit, timing)


class _CollectorPort(UnitPort):
    """A Modbus unit behind the bench's collector: it answers register requests only and ignores any other, as a
    Modbus inverter ignores a text protocol's bytes, so such a request times out instead of failing as unmapped."""

    async def transact(self, request: Request) -> Response:
        """The unit's answer to a register read or write; a timeout for any other request."""
        if not isinstance(request, ReadRegisters | WriteRegisters):
            raise PortError(LinkError.TIMEOUT)
        return await super().transact(request)


@dataclass(frozen=True)
class _CollectorParams:
    """What a collector link is to the bench: one endpoint per listener port."""

    endpoint: str


def _params(link: Link) -> Any:
    """The bench's endpoint parameters of a link: HA's modbus ones, or a collector listener's."""
    if link.transport == COLLECTOR.kind:
        return _CollectorParams(link.endpoint)
    return TRANSPORTS[link.transport].params(link)


def _no_text() -> Serialx:
    """What a text cable reaches before a scenario puts a text unit there: silence, as from a Modbus inverter, which
    ignores text; an unanswered request times out at once."""
    return Serialx(TextInverter({}, silent=True), waits=False)


class HidNode:
    """An inverter's own USB port on the bench, opened: a socket pair whose far end is the text unit behind the HID
    bridge, which takes the reports written to the node and, once a request's CR is in, sends its reply in 8-byte
    reports padded with 0x00."""

    def __init__(self, path: str, inverter: TextInverter) -> None:
        self.path, self.inverter = path, inverter
        self._end, self._device = socket.socketpair()
        self.sent: list[bytes] = []                      # each request the unit took, without report numbers or padding
        self._request = b""

    @property
    def closed(self) -> bool:
        return self._end.fileno() < 0

    def fileno(self) -> int:
        return self._end.fileno()

    def read(self, size: int) -> bytes:
        return self._end.recv(size)

    def write(self, report: bytes) -> int:
        self._request += report[1:]
        if b"\r" in self._request:
            frame, self._request = self._request[:self._request.index(b"\r") + 1], b""
            self.sent.append(frame)
            reply = self.inverter.reply(frame)
            if reply is not None:
                self._device.sendall(reply + bytes(-len(reply) % usb_hid.REPORT))
        return len(report)

    def close(self) -> None:
        self._end.close()
        self._device.close()


@dataclass
class Ports:
    """The host's serial ports: which local paths exist, their by-id aliases, every presence check, and the text unit
    serialx's patched open reaches on them, with each line it opened; and the host's hidraw class (`hidraw`, its
    /sys/class/hidraw) and node opener, which the USB HID transport takes in place of this computer's, with each node
    it opened: the same text unit behind each."""

    present: set[str]
    aliases: dict[str, str]
    checked: list[str]
    serialx: Serialx = field(default_factory=_no_text)
    hidraw: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="hidraw-")))
    hid_nodes: list[HidNode] = field(default_factory=list)

    async def present_now(self, hass: Any, path: str) -> bool:
        """`ha_port.async_port_present`."""
        self.checked.append(path)
        return path in self.present

    async def canonical(self, hass: Any, path: str) -> str:
        """`ha_port.async_canonical_port`."""
        return self.aliases.get(path, path)

    def plug_hid(self, *nodes: str) -> None:
        """The inverters' own USB ports the hidraw class lists now, as their nodes under /dev, and no other node."""
        for entry in self.hidraw.iterdir():
            shutil.rmtree(entry)
        for node in nodes:
            device = self.hidraw / Path(node).name / "device"
            device.mkdir(parents=True)
            (device / "uevent").write_text(f"{usb_hid.INVERTER}\n", encoding="ascii")

    def open_node(self, path: str) -> HidNode:
        """The USB HID transport's node opener, in its worker thread: a node to the unit serialx's open reaches."""
        self.hid_nodes.append(node := HidNode(path, self.serialx.inverter))
        return node


class NoWaitClock(SystemClock):
    """The probe's clock without its waits: a quiet gap is set, not sat out."""

    async def sleep_until(self, mono: float) -> None:
        """Yield once."""
        await asyncio.sleep(0)


@contextmanager
def patched(modbus: FakeModbus, ports: Ports) -> Iterator[None]:
    """Put the in-memory connections and ports behind `ha_port` by dotted path (DEVELOPING §3.9), the text lines
    behind serialx's open, the host's hidraw class and node opener into the USB HID transport (what its constructor
    takes), and the clock; the nodes and the hidraw class go at the end."""
    try:
        with patch.multiple(ha_port, async_get_unit=modbus.get_unit, async_get_temporary_unit=modbus.temporary_unit,
                            async_port_present=ports.present_now, async_canonical_port=ports.canonical), \
                patch.object(Collector, "open", modbus.collector_open), \
                patch.object(Collector, "discover", modbus.collector_discover), \
                patch.object(serialx, "open_serial_connection", ports.serialx.open_serial_connection), \
                patch.multiple(EXTENSIONS.transports[USB_HID.kind], _sys_hidraw=ports.hidraw, _node=ports.open_node), \
                patch.object(flow_forms, "SystemClock", NoWaitClock):
            yield
    finally:
        for node in ports.hid_nodes:
            node.close()
        shutil.rmtree(ports.hidraw, ignore_errors=True)


def new_host() -> tuple[FakeModbus, Ports]:
    """A host with two USB serial ports, the first one with a by-id alias, and two inverters' own USB ports."""
    return FakeModbus(), Ports({PORT, BY_ID, OTHER_PORT, HIDRAW, OTHER_HIDRAW}, {PORT: BY_ID}, [])


# ================================================================ entries

class Bench(Protocol):
    """What a scenario needs from its Home Assistant; `expected_errors`: the errors a scenario makes the glue log."""

    hass: Any
    modbus: FakeModbus
    ports: Ports
    taken: list[str]
    expected_errors: list[str]

    async def async_add(self, plan: Plan, *, store: Mapping[str, Any] | None = None) -> ConfigEntry:
        """Add the plan's entry and set it up; `store`: the Persisted content put in its Store first."""

    def repairs(self) -> Any:
        """The repairs flow manager."""


@cache
def catalogue() -> Catalogue:
    """The shipped catalogue."""
    return build_catalogue(read_profile_documents(PROFILES), EXTENSIONS)


def registers(fixture: str, **changes: int) -> dict[str, dict[str, int]]:
    """A register fixture as MockModbusUnit.load_raw takes it; `changes` (`r<address>=value`) overwrite registers."""
    raw = json.loads((FIXTURES / f"{fixture}.json").read_text(encoding="utf-8"))
    raw["holding"].update({name[1:]: value for name, value in changes.items()})
    return raw  # type: ignore[no-any-return]


def text_unit(fixture: str) -> TextInverter:
    """A text fixture's unit, answering in the dialect of the family that reads it."""
    family_id, _ = identify(fixture)
    return TextInverter(fixture_replies(fixture), dialect=catalogue().families[family_id].engine)


def identify(fixture: str) -> tuple[str, Identity]:
    """The fixture's family and identity, as the probe reads them."""
    found = identity_of(fixture)
    assert found is not None, f"{fixture} has no valid identity"
    return found


@dataclass(frozen=True)
class Plan:
    """An entry as the config flow creates it, behind its link."""

    data: dict[str, Any]
    options: dict[str, Any]
    unique_id: str
    title: str
    link: Link
    profile: Profile


def plan(fixture: str, *, link: Link | None = None, for_diagnostics: bool = False, **options: Any) -> Plan:
    """The entry of a fixture with every option stored (INV21); `options` overwrite some."""
    family_id, identity = identify(fixture)
    profile_id = None if for_diagnostics else resolve(identity, catalogue(), family_id).profile_id
    profile = profile_of(catalogue(), profile_id or family_id)
    assert profile is not None
    link = link or serial_link(1, port=BY_ID)
    facts = InstallFacts(has_pv=True)
    return Plan(entry_data(link, identity, family_id, profile_id, facts),
                {**defaults(profile, facts), **options},
                identity.serial, profile.naming.filled(identity.flat()).model, link, profile)


async def add(bench: Bench, fixture: str = "smg_m2", *, store: Mapping[str, Any] | None = None,
              **kwargs: Any) -> tuple[ConfigEntry, Plan]:
    """Load the fixture into its device, a Modbus unit or the text unit on the host's ports, and add its entry."""
    found = plan(fixture, **kwargs)
    if found.link.transport in (SERIAL_STREAM.kind, USB_HID.kind):
        bench.ports.serialx.inverter = text_unit(fixture)
    else:
        bench.modbus.unit(found.link).load_raw(registers(fixture))
    return await bench.async_add(found, store=store), found


def locked_store(profile: Profile, key: str = LOCKED) -> dict[str, Any]:
    """Persisted content with one setting locked after a mismatch (requested raw 3, read raw 2), and that write in
    the log and the budget a minute ago (wall clock: the runtime prunes the budget to the last 24 h)."""
    now = Instant(1_000.0, time.time())
    sent = now.wall - 60
    lock = LockState(LockKind.LOCKED, LockReason.MISMATCH, sent, 3, 2)
    record = WriteRecord("w1", key, Verdict.MISMATCH, None, None, 0, 3, 2, Actor.ADMIN, sent, sent + 2)
    state = make_state(profile, locks={key: lock}, write_log=(record,),
                       budget=Budget(stamps=(sent,), last_by_key=MappingProxyType({key: sent})))
    return dict(to_json(state, now))


def rt(entry: ConfigEntry) -> InverterRuntime:
    """The entry's live runtime."""
    runtime = live_runtime(entry)
    assert runtime is not None, entry.state
    return runtime


async def settle(bench: Bench) -> None:
    """Let the scheduled callbacks and the tasks they start run (a progress task and its configure)."""
    for _ in range(3):
        await asyncio.sleep(0)
        await bench.hass.async_block_till_done()


async def set_level(bench: Bench, entry: ConfigEntry, level: ControlLevel) -> None:
    """Store another control level and reload, as a saved control page does."""
    bench.hass.config_entries.async_update_entry(entry, options={**entry.options, OPT_CONTROL_LEVEL: str(level)})
    await bench.hass.config_entries.async_reload(entry.entry_id)
    await settle(bench)


# ================================================================ walks

_STEP_STATES: dict[str, dict[str, str]] = {
    "CONFIG_FLOW": {"user": "user", **{kind: "form" for kind in TRANSPORTS}, "probe": "probe",
                    "probe_result": "probe_result", "unsupported": "unsupported",
                    **{f"confirm_{s}": "confirm" for s in ("full", "monitor", "experimental")}},
    "RECONFIGURE_FLOW": {"reconfigure": "r_user", **{kind: "r_form" for kind in TRANSPORTS}, "r_probe": "r_probe",
                         "r_result": "r_result"},
    "OPTIONS_FLOW": {**{variant: "init" for variant in MENUS}, "advanced": "advanced", "actions": "actions",
                     **{page: "page" for page in PAGES},
                     **{consent_variant(page): "consent" for page in (PAGE_CONTROL, PAGE_GRID, PAGE_WRITE_LIMITS)},
                     **{info: "info" for info in ("status", "write_log", "notifications")},
                     **{step: step for step in ("unlock_pick", "unlock_confirm", "reset_energy", "action_progress",
                                                "action_result")}},
    "REPAIR_FLOW": {"confirm": "confirm"},
}
_END_STATES: dict[str, dict[str, str]] = {
    "CONFIG_FLOW": {"create_entry": "created", "already_configured": "abort_already_configured",
                    "unsupported": "abort_unsupported", CLOSED: "closed"},
    "RECONFIGURE_FLOW": {"reconfigure_successful": "r_done", "different_inverter": "r_abort_other",
                         "unsupported": "r_abort_unsupported", CLOSED: "r_closed"},
    "OPTIONS_FLOW": {"create_entry": "saved", "outcome": "outcome", CLOSED: "closed"},
    "REPAIR_FLOW": {"create_entry": "fixed", "not_loaded": "not_loaded", CLOSED: "closed"},
}


def state_of(machine: Machine, result: Mapping[str, Any] | str) -> str:
    """The machine state a flow result shows: its step, or the way it ended."""
    ends = _END_STATES[machine.name]
    if result == CLOSED:
        return ends[CLOSED]
    assert isinstance(result, Mapping)
    kind = str(result.get("type", ""))
    if kind == "create_entry":
        return ends[kind]
    if kind == "abort":
        reason = str(result["reason"])
        return ends["outcome" if machine is tables.OPTIONS_FLOW and reason.startswith("outcome_") else reason]
    return _STEP_STATES[machine.name][result["step_id"]]


_TEXT_FLOWS = {"CONFIG_FLOW": "config", "RECONFIGURE_FLOW": "config", "OPTIONS_FLOW": "options"}


@cache
def _english() -> Mapping[str, Any]:
    return json.loads((Path(flow_forms.__file__).parent / "translations" / "en.json").read_text(encoding="utf-8"))


def unfilled(machine: Machine, result: Mapping[str, Any] | str) -> set[str]:
    """The placeholders our texts of a result name that it does not pass: Home Assistant would show them raw."""
    flow = _TEXT_FLOWS.get(machine.name)
    if flow is None or not isinstance(result, Mapping):
        return set()
    texts, node = [], _english()[flow]
    if result.get("type") == "abort":
        texts.append(node["abort"].get(str(result["reason"]), ""))      # reconfigure_successful is HA's own
    elif "step_id" in result:
        step = node["step"].get(str(result["step_id"]), {})
        texts += [step.get("title", ""), step.get("description", ""),
                  node.get("progress", {}).get(str(result.get("progress_action")), ""),
                  *(node["error"].get(str(error), "") for error in (result.get("errors") or {}).values())]
    named = {field for text in texts for _, field, _, _ in string.Formatter().parse(text) if field}
    return named - set(result.get("description_placeholders") or {})


class Walk:
    """One flow driven through its manager, edge by edge, each landing checked against core/tables.py."""

    def __init__(self, bench: Bench, machine: Machine, manager: Any, result: Mapping[str, Any]) -> None:
        """Start where the flow's first result is."""
        self.bench, self.machine, self.manager = bench, machine, manager
        self.flow_id: str = result["flow_id"]
        self.result: Any = result
        self.state = state_of(machine, result)
        self._edges = {edge.id: edge for edge in machine.edges}
        assert not unfilled(machine, result), (result.get("step_id"), unfilled(machine, result))

    def _land(self, edge_id: str, event: str, result: Any) -> Any:
        edge = self._edges[edge_id]
        assert (edge.source, edge.event) == (self.state, event), f"{edge_id} from {self.state} by {event}"
        observed = state_of(self.machine, result)
        assert observed == edge.target, f"{edge_id}: landed on {observed}, the table says {edge.target}: {result}"
        assert not unfilled(self.machine, result), f"{edge_id}: unfilled placeholders {unfilled(self.machine, result)}"
        self.state, self.result = observed, result
        self.bench.taken.append(edge_id)
        return result

    async def pick(self, edge_id: str, option: str) -> Any:
        """Choose a menu option."""
        return self._land(edge_id, "pick", await self.manager.async_configure(self.flow_id, {"next_step_id": option}))

    async def submit(self, edge_id: str, values: Mapping[str, Any] | None = None) -> Any:
        """Submit a form."""
        return self._land(edge_id, "submit", await self.manager.async_configure(self.flow_id, dict(values or {})))

    async def refused(self, edge_id: str, values: Mapping[str, Any]) -> Any:
        """Submit a form that Home Assistant's schema refuses: the flow stays on the form."""
        try:
            await self.manager.async_configure(self.flow_id, dict(values))
        except InvalidData:
            return self._land(edge_id, "submit", self.manager.async_get(self.flow_id))
        raise AssertionError(f"{values} passed the schema")

    async def finished(self, edge_id: str) -> Any:
        """Let the progress task finish: Home Assistant moves the flow on to its result step."""
        assert self.result["type"] == "progress", self.result
        await settle(self.bench)
        event = "task_done" if self.machine is tables.OPTIONS_FLOW else "probe_done"
        return self._land(edge_id, event, self.manager.async_get(self.flow_id))

    async def dispatched(self, edge_id: str) -> Any:
        """Home Assistant calls the result step, which dispatches the outcome."""
        return self._land(edge_id, "done", await self.manager.async_configure(self.flow_id))

    async def refresh(self) -> Any:
        """The frontend asks for the step again: no event of the machine, the flow stays where it is."""
        result = await self.manager.async_configure(self.flow_id)
        assert state_of(self.machine, result) == self.state and result["step_id"] == self.result["step_id"], result
        self.result = result
        return result

    async def close(self, edge_id: str) -> None:
        """The owner closes the dialog: Home Assistant removes the flow and cancels its progress task."""
        self.manager.async_abort(self.flow_id)
        try:
            self.manager.async_get(self.flow_id)
        except UnknownFlow:
            self._land(edge_id, "close", CLOSED)
            return
        raise AssertionError("the flow is still in progress")

    @property
    def placeholders(self) -> Mapping[str, str]:
        """The current result's description placeholders."""
        return self.result.get("description_placeholders") or {}


async def config(bench: Bench) -> Walk:
    """A new config flow, at its transport menu."""
    manager = bench.hass.config_entries.flow
    return Walk(bench, tables.CONFIG_FLOW, manager, await manager.async_init(DOMAIN, context={"source": "user"}))


async def reconfigure(bench: Bench, entry: ConfigEntry) -> Walk:
    """A Reconfigure flow of an entry, at its transport menu."""
    manager = bench.hass.config_entries.flow
    result = await manager.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    return Walk(bench, tables.RECONFIGURE_FLOW, manager, result)


async def options(bench: Bench, entry: ConfigEntry) -> Walk:
    """An options flow of an entry, at its hub."""
    manager = bench.hass.config_entries.options
    return Walk(bench, tables.OPTIONS_FLOW, manager, await manager.async_init(entry.entry_id))


async def repair(bench: Bench, issue_id: str) -> Walk:
    """A fix flow of one of our issues, at its confirm step."""
    manager = bench.repairs()
    return Walk(bench, tables.REPAIR_FLOW, manager, await manager.async_init(DOMAIN, context={"issue_id": issue_id}))


async def hub_variant(bench: Bench, entry: ConfigEntry) -> str:
    """The hub's variant of an entry; its menu must be `options.MENUS[variant]["init"]`."""
    manager = bench.hass.config_entries.options
    result = await manager.async_init(entry.entry_id)
    assert result["menu_options"] == list(MENUS[result["step_id"]]["init"])
    manager.async_abort(result["flow_id"])
    return str(result["step_id"])


def serial_form(port: str = PORT, **line: Any) -> dict[str, Any]:
    """The serial form's values: the port and the `link` section (defaults: 9600 8N1, unit 1)."""
    return {"port": port, "link": {"baudrate": 9600, "device_id": 1, "bytesize": 8, "parity": "none",
                                   "stopbits": 1, **line}}


def stream_form(port: str = PORT, **line: Any) -> dict[str, Any]:
    """The text cable form's values: the port and the `link` section (defaults: 2400 8N1)."""
    return {"port": port, "link": {"baudrate": 2400, "bytesize": 8, "parity": "none", "stopbits": 1, **line}}


def tcp_form(tcp_port: int, device_id: int = 1, host: str = GATEWAY) -> dict[str, Any]:
    """A gateway form's values."""
    return {"host": host, "tcp_port": tcp_port, "link": {"device_id": device_id}}


def collector_form(tcp_port: int, device_id: int = 1, host: str = COLLECTOR_HOST) -> dict[str, Any]:
    """A collector form's values: the listener port, the collector's address and the unit id."""
    return {"tcp_port": tcp_port, "host": host, "link": {"device_id": device_id}}


def address_options(result: Mapping[str, Any], name: str = "host") -> list[str] | None:
    """The addresses a form offers on its address field `name` (it also takes a typed one); None for a field of its
    kind's own selector (a text box, a port list)."""
    for marker, selector in result["data_schema"].schema.items():
        if marker.schema == name:
            if not isinstance(selector, SelectSelector):
                return None
            assert selector.config["custom_value"]
            return list(selector.config["options"])
    raise AssertionError(f"the form has no {name} field")


def shown(result: Mapping[str, Any]) -> dict[str, Any]:
    """What a transport form shows: every field's value, the `link` section's fields too."""
    values: dict[str, Any] = {}
    for key, value in result["data_schema"].schema.items():
        inner = value.schema.schema if isinstance(value, section) else {key: None}
        values.update({marker.schema: marker.default() for marker in inner if callable(marker.default)})
    return values


async def probe_to_result(walk: Walk, values: Mapping[str, Any], *, edges: tuple[str, str, str]) -> Any:
    """Submit a transport form, let the probe finish and dispatch its outcome (F4/F5/F6-F10, R3/R4/R5-R8)."""
    await walk.submit(edges[0], values)
    await walk.finished(edges[1])
    return await walk.dispatched(edges[2])


def read_starts(unit: MockModbusUnit) -> list[int]:
    """The start address of every read the device saw, in order."""
    return [event.address for event in unit.read_events]


def identity_starts(family_id: str) -> list[int]:
    """The start addresses of a family's identity group, in plan order."""
    return [block.start for block in catalogue().families[family_id].identity.blocks]


def identity_frames(family_id: str) -> list[bytes]:
    """The requests of a text family's identity group as they go out, in plan order."""
    family = catalogue().families[family_id]
    frames = ENGINES[family.engine].frames
    assert frames is not None
    return [frames.encode(block.request(), 0) for block in family.identity.blocks]


def text_sent(bench: Bench) -> list[bytes]:
    """Every request the text unit got, in order, over every line serialx opened."""
    return [data for line in bench.ports.serialx.lines for _, data in line.sent]


def hid_sent(bench: Bench) -> list[bytes]:
    """Every request the text unit got, in order, through every USB HID node the transport opened."""
    return [frame for node in bench.ports.hid_nodes for frame in node.sent]


def error_of(result: Mapping[str, Any]) -> str:
    """The base error of a form."""
    return str((result.get("errors") or {}).get("base", ""))


# ================================================================ the table

@dataclass(frozen=True)
class Scenario:
    """A scenario and the edges it takes, in order."""

    run: Callable[[Bench], Awaitable[None]]
    edges: tuple[str, ...]


SCENARIOS: dict[str, Scenario] = {}


def scenario(*edges: str) -> Callable[[Callable[[Bench], Awaitable[None]]], Callable[[Bench], Awaitable[None]]]:
    """Register a scenario with the edges it takes."""
    def register(run: Callable[[Bench], Awaitable[None]]) -> Callable[[Bench], Awaitable[None]]:
        SCENARIOS[run.__name__] = Scenario(run, edges)
        return run
    return register


def every_edge() -> set[str]:
    """The edge ids of the four flow machines."""
    return {edge.id for machine in FLOW_MACHINES for edge in machine.edges}


def names(prefix: str) -> list[str]:
    """The scenarios of one machine, by its edge prefix (F, R, O, P), sorted."""
    return sorted(name for name, found in SCENARIOS.items() if found.edges[0].startswith(prefix))


def check_errors(bench: Bench, records: Iterable[logging.LogRecord]) -> None:
    """The package logged exactly the errors the scenario provokes: each expected one, and no other."""
    errors = [record.getMessage() for record in records
              if record.name.startswith(PACKAGE_LOGGER) and record.levelno >= logging.ERROR]
    assert all(any(error.startswith(expected) for error in errors) for expected in bench.expected_errors), errors
    assert all(any(error.startswith(expected) for expected in bench.expected_errors) for error in errors), errors


@contextmanager
def label_misses() -> Iterator[list[str]]:
    """The translation paths the flow texts read that our files lack (each would show «—» to the owner)."""
    misses: list[str] = []
    read = flow_forms.FlowTexts.get

    def get(texts: flow_forms.FlowTexts, path: str) -> str:
        text = read(texts, path)
        if text == MISSING_LABEL:
            misses.append(path)
        return text

    with patch.object(flow_forms.FlowTexts, "get", get):
        yield misses


async def run_checked(name: str, bench: Bench, caplog: pytest.LogCaptureFixture) -> None:
    """Run one scenario: it takes exactly the edges it names, logs only the errors it provokes, and every label its
    texts read exists."""
    found = SCENARIOS[name]
    with caplog.at_level(logging.WARNING), label_misses() as misses:
        await found.run(bench)
    assert bench.taken == list(found.edges)
    check_errors(bench, caplog.records)
    assert not misses, misses


# ---------------------------------------------------------------- CONFIG_FLOW

@scenario("F1", "F4", "F5", "F10", "F11")
async def config_full_model_on_a_usb_port(bench: Bench) -> None:
    """Model 2 on a USB port: SMG is probed first, reads only, stops at its valid identity; every option stored."""
    link = serial_link(1, port=BY_ID)
    unit = bench.modbus.unit(link)
    unit.load_raw(registers("smg_m2"))
    walk = await config(bench)
    assert walk.result["menu_options"] == MENU
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_full" and shown(result) == {"has_pv": True}
    await walk.refresh()
    assert walk.placeholders["serial"] == "…0002" and walk.placeholders["port"] == BY_ID
    assert walk.placeholders["profile"] == "anj_4000w_24v_p1" and walk.placeholders["rated_power"] == "4200 W"
    assert read_starts(unit) == identity_starts(SMG) and not bench.modbus.writes          # FC03 only, then stop
    result = await walk.submit("F11", {"has_pv": False})
    entry: ConfigEntry = result["result"]
    found, facts = plan("smg_m2"), InstallFacts(has_pv=False)
    assert entry.unique_id == "10000000000002" and entry.title == found.title
    assert dict(entry.data) == entry_data(link, identify("smg_m2")[1], SMG, "anj_4000w_24v_p1", facts)
    assert dict(entry.options) == defaults(found.profile, facts)          # INV21: every option, explicitly
    assert entry.options[OPT_IGNORED_WARNINGS] == ["pv_low_voltage"]       # muted without panels
    assert entry.data["parity"] == "N" and bench.ports.checked == [PORT]
    await settle(bench)
    assert entry.state is ConfigEntryState.LOADED and not bench.modbus.writes


@scenario("F1", "F4", "F5", "F10", "F11")
async def config_tries_smg_then_cvte(bench: Bench) -> None:
    """A CVTE unit: SMG reads zeros (EMPTY), then CVTE reads a valid identity: the experimental confirm, which shows
    the CVTE identity in the same rows as an SMG one (its variant, and the model's rated power)."""
    unit = bench.modbus.unit(serial_link(1, port=BY_ID))
    unit.load_raw(registers("cvte_6k5"))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_experimental"
    assert read_starts(unit) == identity_starts(SMG) + identity_starts(CVTE)
    shown_identity = {key: walk.placeholders[key] for key in ("model_name", "model_code", "variant", "rated_power")}
    assert shown_identity == {"model_name": "3KU · 6.5 kW · 48 V", "model_code": "0", "variant": "0",
                              "rated_power": "6500 W"}
    result = await walk.submit("F11", {"has_pv": True})
    assert result["result"].data["profile_id"] == "cvte_3ku_6k5" and not bench.modbus.writes


@scenario("F1", "F4", "F5", "F10", "F18")
async def config_monitor_model_then_close(bench: Bench) -> None:
    """A known variant with an unknown model code: monitor support on the family view; closing adds nothing."""
    bench.modbus.unit(serial_link(1, port=BY_ID)).load_raw(registers("smg_m2", r171=12345))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_monitor" and walk.placeholders["profile"] == SMG
    await walk.close("F18")
    assert not bench.hass.config_entries.async_entries(DOMAIN)


@scenario("F1", "F4", "F5", "F9", "F12")
async def config_unsupported_added_for_diagnostics(bench: Bench) -> None:
    """Layout 2 is unsupported: the menu shows the values; the diagnostics entry pins the family only, and loads."""
    bench.modbus.unit(serial_link(1, port=BY_ID)).load_raw(registers("smg_m2", r184=2))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F9"))
    assert result["menu_options"] == ["add_for_diagnostics", "finish"]
    assert walk.placeholders["variant"] == "2" and walk.placeholders["model_code"] == "13569"
    result = await walk.pick("F12", "add_for_diagnostics")
    entry: ConfigEntry = result["result"]
    assert entry.data["family_id"] == SMG and entry.data["profile_id"] is None
    await settle(bench)
    assert entry.state is ConfigEntryState.LOADED and rt(entry).ctx.support == SupportLevel.UNSUPPORTED


@scenario("F1", "F4", "F5", "F9", "F13")
async def config_unsupported_finish(bench: Bench) -> None:
    """`finish` adds nothing."""
    bench.modbus.unit(serial_link(1, port=BY_ID)).load_raw(registers("smg_m2", r184=4))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F9"))
    await walk.pick("F13", "finish")
    assert not bench.hass.config_entries.async_entries(DOMAIN)


@scenario("F1", "F4", "F5", "F9", "F19")
async def config_unsupported_closed(bench: Bench) -> None:
    """Closing the unsupported menu adds nothing."""
    bench.modbus.unit(serial_link(1, port=BY_ID)).load_raw(registers("smg_m2", r184=2))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F9"))
    await walk.close("F19")
    assert not bench.hass.config_entries.async_entries(DOMAIN)


@scenario("F1", "F4", "F5", "F8")
async def config_already_configured(bench: Bench) -> None:
    """The serial is another entry's: abort, the existing entry unchanged (its link changes only by Reconfigure)."""
    entry, _ = await add(bench, "smg_m2")
    before, runtime = dict(entry.data), rt(entry)
    gateway = rtu_over_tcp_link(1, host=GATEWAY, tcp_port=8899)
    bench.modbus.unit(gateway).load_raw(registers("smg_m2"))
    walk = await config(bench)
    await walk.pick("F1", "rtu_over_tcp")
    await probe_to_result(walk, tcp_form(8899), edges=("F4", "F5", "F8"))
    await settle(bench)
    assert dict(entry.data) == before and rt(entry) is runtime


@scenario("F1", "F4", "F5", "F6", "F15")
async def config_no_modbus_answer(bench: Bench) -> None:
    """No family got a Modbus frame: `no_modbus_serial` with the line's values; the form keeps them; close."""
    bench.modbus.unit(serial_link(7, port=BY_ID)).fail_requests(ModbusTimeoutError())
    walk = await config(bench)
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(device_id=7, baudrate=19200), edges=("F4", "F5", "F6"))
    assert error_of(result) == flow_error_key("no_modbus_serial")
    assert walk.placeholders["baudrate"] == "19200" and walk.placeholders["device_id"] == "7"
    assert shown(result)["baudrate"] == 19200 and shown(result)["port"] == PORT and not bench.modbus.writes
    await walk.close("F15")


@scenario("F1", "F4", "F5", "F7", "F2", "F2", "F3", "F15", "F14")
async def config_identity_empty_then_bad_input(bench: Bench) -> None:
    """Zeros from every family: `identity_empty`; then a socket:// URL without a port, unit id 0, a missing port."""
    walk = await config(bench)
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F7"))
    assert error_of(result) == flow_error_key(FlowError.IDENTITY_EMPTY)
    result = await walk.submit("F2", serial_form(f"socket://{GATEWAY}"))
    assert result["errors"] == {"port": flow_error_key(FlowError.INVALID_ADDRESS)}
    assert walk.placeholders["example_url"].startswith("socket://")
    await walk.refused("F2", serial_form(device_id=0))                       # 0 broadcasts: the schema refuses it
    result = await walk.submit("F3", serial_form(MISSING_PORT))
    assert result["errors"] == {"port": flow_error_key("port_missing")}
    await walk.close("F15")
    await (await config(bench)).close("F14")


@scenario("F1", "F2", "F2", "F2", "F2", "F15")
async def config_a_gateway_host_that_is_no_host(bench: Bench) -> None:
    """A gateway form refuses what is no host name or address, on its host field and with a host for example: a
    host with its port, spaces only, a URL, a host with a space. Each stays on the form (F2): nothing is probed."""
    walk = await config(bench)
    await walk.pick("F1", "modbus_tcp")
    for host in (f"{GATEWAY}:8899", "   ", f"tcp://{GATEWAY}", "gate way"):
        result = await walk.submit("F2", tcp_form(502, host=host))
        assert result["errors"] == {"host": flow_error_key(FlowError.INVALID_ADDRESS)}, host
        assert walk.placeholders["example_url"] == "converter.local"
    await walk.close("F15")


@scenario("F1", "F4", "F5", "F10", "F11")
async def config_socket_url_in_the_serial_form(bench: Bench) -> None:
    """A typed socket:// port is RTU over TCP: no presence check; stored as host and TCP port."""
    bench.modbus.unit(rtu_over_tcp_link(1, host=GATEWAY, tcp_port=8899)).load_raw(
        registers("smg_m1"))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    await probe_to_result(walk, serial_form(f"socket://{GATEWAY}:8899"), edges=("F4", "F5", "F10"))
    result = await walk.submit("F11", {"has_pv": True})
    data = result["result"].data
    assert data["transport"] == "rtu_over_tcp" and data["host"] == GATEWAY and data["tcp_port"] == 8899
    assert "port" not in data and not bench.ports.checked


@scenario("F1", "F4", "F5", "F10", "F11", "F1", "F15")
async def config_a_collector_the_search_found(bench: Bench) -> None:
    """A setup searches once on the form's default port: the form offers what it found, a single address prefilled,
    and the entry stores it; a second setup no longer offers the address the first entry took."""
    bench.modbus.unit(collector_link(1)).load_raw(registers("smg_m1"))
    bench.modbus.hints = (COLLECTOR_HOST,)
    walk = await config(bench)
    result = await walk.pick("F1", "collector")
    assert shown(result) == {"tcp_port": 8899, "host": COLLECTOR_HOST, "device_id": 1}
    assert address_options(result) == [COLLECTOR_HOST]
    assert [search["tcp_port"] for search in bench.modbus.searches] == [8899]
    await probe_to_result(walk, collector_form(8899), edges=("F4", "F5", "F10"))
    data = (await walk.submit("F11", {"has_pv": True}))["result"].data
    assert data["transport"] == "collector" and data["host"] == COLLECTOR_HOST
    bench.modbus.hints = (COLLECTOR_HOST, "192.0.2.11")
    walk = await config(bench)
    result = await walk.pick("F1", "collector")
    assert address_options(result) == ["192.0.2.11"] and shown(result)["host"] == "192.0.2.11"
    await walk.close("F15")


@scenario("F1", "F2", "F2", "F2", "F2", "F2", "F2", "F15")
async def config_a_collector_address_of_no_single_device(bench: Bench) -> None:
    """With nothing found the address is an empty list with nothing in it, which takes a typed address, and only an
    IPv4 address of one device: a name, an IPv6 literal, a broadcast, multicast, loopback or unspecified address
    stays on the form (F2) with an IPv4 address for example."""
    walk = await config(bench)
    result = await walk.pick("F1", "collector")
    assert "host" not in shown(result) and address_options(result) == []
    for host in ("collector.local", "fe80::1", "255.255.255.255", "224.0.0.1", "127.0.0.1", "0.0.0.0"):
        result = await walk.submit("F2", collector_form(8899, host=host))
        assert result["errors"] == {"host": flow_error_key(FlowError.INVALID_ADDRESS)}, host
        assert walk.placeholders["example_url"] == "192.168.1.50"
    await walk.close("F15")


@scenario("F1", "F4", "F5", "F10", "F18")
async def config_other_url_skips_the_presence_check(bench: Bench) -> None:
    """An rfc2217:// port goes to the probe without a presence check (HA reports URLs only from scanners)."""
    url = f"rfc2217://{GATEWAY}:4000"
    bench.modbus.unit(serial_link(1, port=url)).load_raw(registers("smg_m1"))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    await probe_to_result(walk, serial_form(url), edges=("F4", "F5", "F10"))
    assert not bench.ports.checked and walk.placeholders["port"] == url
    await walk.close("F18")


@scenario("F1", "F2", "F4", "F5", "F10", "F11")
async def config_modbus_tcp_gateway(bench: Bench) -> None:
    """A Modbus TCP gateway: unit ids 1-255 (0 refused); the entry stores host and port."""
    bench.modbus.unit(modbus_tcp_link(255, host=GATEWAY, tcp_port=502)).load_raw(
        registers("smg_m1"))
    walk = await config(bench)
    result = await walk.pick("F1", "modbus_tcp")
    assert shown(result) == {"tcp_port": 502, "device_id": 1}
    await walk.refused("F2", tcp_form(502, device_id=0))
    await probe_to_result(walk, tcp_form(502, device_id=255), edges=("F4", "F5", "F10"))
    data = (await walk.submit("F11", {"has_pv": True}))["result"].data
    assert data["device_id"] == 255 and data["transport"] == "modbus_tcp"


@scenario("F1", "F4", "F16")
async def config_closed_during_the_probe(bench: Bench) -> None:
    """Closing cancels the probe task: the request cut in flight sets the quiet gap; the temporary unit is released."""
    link = serial_link(1, port=BY_ID)
    unit, entered, gate = bench.modbus.unit(link), asyncio.Event(), asyncio.Event()

    async def held_read(address: int, count: int) -> list[int]:
        entered.set()
        await gate.wait()
        return [0] * count

    unit.read_holding_registers = held_read                                   # type: ignore[method-assign]
    walk = await config(bench)
    await walk.pick("F1", "serial")
    await walk.submit("F4", serial_form())
    await asyncio.wait_for(entered.wait(), 5)
    assert bench.modbus.holds(link) == 1
    await walk.close("F16")
    for _ in range(5):
        await asyncio.sleep(0)
    assert bench.modbus.holds(link) == 0 and ha_port.endpoint_record(bench.hass, link).quiet_until_mono > 0
    assert not bench.modbus.writes


@scenario("F1", "F4", "F5", "F17")
async def config_closed_at_the_result(bench: Bench) -> None:
    """The dialog can close between the progress and the result step."""
    bench.modbus.unit(serial_link(1, port=BY_ID)).load_raw(registers("smg_m2"))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    await walk.submit("F4", serial_form())
    await walk.finished("F5")
    await walk.close("F17")
    assert not bench.hass.config_entries.async_entries(DOMAIN)


@scenario("F1", "F4", "F5", "F6", "F4", "F5", "F10")
async def config_line_settings_of_a_shared_port(bench: Bench) -> None:
    """A port another entry holds at other line settings: `link_settings_conflict`, and the form now shows them."""
    held = serial_link(1, port=BY_ID, baudrate=19200)
    await add(bench, "smg_m1", link=held)
    bench.modbus.unit(replace(held, device_id=2)).load_raw(registers("smg_m2"))
    walk = await config(bench)
    await walk.pick("F1", "serial")
    result = await probe_to_result(walk, serial_form(device_id=2), edges=("F4", "F5", "F6"))
    assert error_of(result) == flow_error_key(FlowError.LINK_SETTINGS_CONFLICT)
    assert {key: shown(result)[key] for key in ("baudrate", "device_id", "parity")} == {
        "baudrate": 19200, "device_id": 2, "parity": "none"}
    result = await probe_to_result(walk, serial_form(device_id=2, baudrate=19200), edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_full" and walk.placeholders["serial"] == "…0002"


@scenario("F1", "F4", "F5", "F10", "F11")
async def config_a_pi30_unit_on_the_text_cable(bench: Bench) -> None:
    """A PI30 unit on the text cable: the form offers 2400 8N1; the probe opens the port's alias with them, reads the
    PI30 identity group only and stops there; the full model's confirm; the entry names no unit address."""
    bench.ports.serialx.inverter = text_unit("pi30_base")
    walk = await config(bench)
    result = await walk.pick("F1", SERIAL_STREAM.kind)
    assert shown(result) == {"baudrate": 2400, "bytesize": 8, "parity": "none", "stopbits": 1}
    result = await probe_to_result(walk, stream_form(), edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_full" and walk.placeholders["profile"] == "pi30_generic"
    assert walk.placeholders["serial"] == "…0001" and walk.placeholders["rated_power"] == "4000 W"
    assert bench.ports.serialx.calls == [((BY_ID,), {"baudrate": 2400, "byte_size": 8, "parity": "N", "stopbits": 1})]
    assert text_sent(bench) == identity_frames("pi30_v1")
    result = await walk.submit("F11", {"has_pv": True})
    entry: ConfigEntry = result["result"]
    facts = InstallFacts(has_pv=True)
    assert dict(entry.data) == entry_data(serial_stream_link(port=BY_ID), identify("pi30_base")[1], "pi30_v1",
                                          "pi30_generic", facts)
    assert "device_id" not in entry.data and entry.title == "PI30 · 4000 W"
    await settle(bench)
    assert entry.state is ConfigEntryState.LOADED


@scenario("F1", "F4", "F5", "F10", "F18")
async def config_a_pi18_unit_after_the_pi30_family(bench: Bench) -> None:
    """A PI18 unit refuses PI30's first query in its own dialect, which PI30 reads as garbage: the PI30 family stops
    there, and the PI18 family, tried next, reads the unit; closing adds nothing."""
    bench.ports.serialx.inverter = text_unit("pi18_base")
    walk = await config(bench)
    await walk.pick("F1", SERIAL_STREAM.kind)
    result = await probe_to_result(walk, stream_form(), edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_full" and walk.placeholders["profile"] == "pi18_generic"
    assert text_sent(bench) == identity_frames("pi30_v1")[:1] + identity_frames("pi18_v1")
    await walk.close("F18")
    assert not bench.hass.config_entries.async_entries(DOMAIN)


@scenario("F1", "F4", "F5", "F6", "F15")
async def config_a_modbus_unit_on_the_text_cable(bench: Bench) -> None:
    """A Modbus inverter ignores text: each family's first query goes unanswered, so the probe says no PI30 or PI18
    answer came, with the line's speed; the form keeps the port; close."""
    walk = await config(bench)
    await walk.pick("F1", SERIAL_STREAM.kind)
    result = await probe_to_result(walk, stream_form(), edges=("F4", "F5", "F6"))
    assert error_of(result) == flow_error_key("no_reply_serial_stream") and walk.placeholders["baudrate"] == "2400"
    assert shown(result)["port"] == PORT
    assert text_sent(bench) == identity_frames("pi30_v1")[:1] + identity_frames("pi18_v1")[:1]
    await walk.close("F15")


@scenario("F1", "F4", "F5", "F10", "F11")
async def config_a_pi30_unit_on_its_own_usb_port(bench: Bench) -> None:
    """The search found the inverter's node, which the list offers and prefills; the probe opens it, reads the PI30
    identity group only and stops there; the full model's confirm; the entry stores the node and no unit address."""
    bench.ports.serialx.inverter = text_unit("pi30_base")
    bench.ports.plug_hid(HIDRAW)
    walk = await config(bench)
    result = await walk.pick("F1", USB_HID.kind)
    assert address_options(result, "port") == [HIDRAW] and shown(result) == {"port": HIDRAW}
    result = await probe_to_result(walk, {"port": HIDRAW}, edges=("F4", "F5", "F10"))
    assert result["step_id"] == "confirm_full" and walk.placeholders["profile"] == "pi30_generic"
    assert [node.path for node in bench.ports.hid_nodes] == [HIDRAW] and hid_sent(bench) == identity_frames("pi30_v1")
    result = await walk.submit("F11", {"has_pv": True})
    entry: ConfigEntry = result["result"]
    assert dict(entry.data) == entry_data(usb_hid_link(port=HIDRAW), identify("pi30_base")[1], "pi30_v1",
                                          "pi30_generic", InstallFacts(has_pv=True))
    await settle(bench)
    assert entry.state is ConfigEntryState.LOADED


@scenario("F1", "F15", "F1", "F15")
async def config_the_usb_port_list_offers_what_the_search_found(bench: Bench) -> None:
    """Two inverters' nodes: both offered, neither prefilled; none found: an empty list, which takes a typed path."""
    bench.ports.plug_hid(HIDRAW, OTHER_HIDRAW)
    walk = await config(bench)
    result = await walk.pick("F1", USB_HID.kind)
    assert address_options(result, "port") == [HIDRAW, OTHER_HIDRAW] and "port" not in shown(result)
    await walk.close("F15")
    bench.ports.plug_hid()
    walk = await config(bench)
    result = await walk.pick("F1", USB_HID.kind)
    assert address_options(result, "port") == [] and "port" not in shown(result)
    await walk.close("F15")


@scenario("F1", "F15")
async def config_a_transport_that_does_not_search_runs_no_search(bench: Bench) -> None:
    """Only a transport that `searches` has its `discover` called: the text cable's form, whose port is Home Assistant's
    own list, asks it nothing, even when it would answer."""
    searched: list[str] = []

    async def discover(transport: SerialStream, host: Any, defaults: Mapping[str, Any]) -> tuple[str, ...]:
        searched.append(transport.kind)
        return (PORT,)

    with patch.object(SerialStream, "discover", discover):
        walk = await config(bench)
        result = await walk.pick("F1", SERIAL_STREAM.kind)
    assert searched == [] and address_options(result, "port") is None
    await walk.close("F15")


# every config error a probe can end with (F6): the device's failure, the transport and the error key
PROBE_ERRORS: tuple[tuple[Any, str, str], ...] = (
    (OSError(errno.EBUSY, "busy"), SERIAL.kind, "port_busy"),
    (OSError(errno.EACCES, "denied"), SERIAL.kind, "port_access"),
    (OSError(errno.ENOENT, "gone"), SERIAL.kind, "port_missing"),
    (ModbusConnectionError("down"), SERIAL.kind, "cannot_connect_serial"),
    (ModbusConnectionError("down"), RTU_OVER_TCP.kind, "cannot_connect_tcp"),
    (ClientClosedError("no collector dialled in"), COLLECTOR.kind, "cannot_connect_collector"),
    (OSError(errno.EADDRINUSE, "in use"), COLLECTOR.kind, "collector_port_busy"),
    (ModbusTimeoutError(), COLLECTOR.kind, "no_modbus_collector"),
    (ModbusTimeoutError(), MODBUS_TCP.kind, "no_modbus_tcp"),
    (ModbusExceptionError(4), SERIAL.kind, FlowError.DEVICE_EXCEPTION),
    (RuntimeError("a bug below the port"), SERIAL.kind, FlowError.UNKNOWN),
)
# a failure after the first SMG identity block answered (a frame was seen): (failure, transport, error key)
LATE_ERRORS: tuple[tuple[Any, str, str], ...] = (
    (ModbusTimeoutError(), SERIAL.kind, "no_answer_serial"),
    (ModbusTimeoutError(), RTU_OVER_TCP.kind, "no_answer_tcp"),
    (ModbusProtocolError("garbage"), SERIAL.kind, "garbled_serial"),
    (ModbusProtocolError("garbage"), MODBUS_TCP.kind, "garbled_tcp"),
    (ModbusTimeoutError(), COLLECTOR.kind, "no_answer_collector"),
    (ModbusProtocolError("garbage"), COLLECTOR.kind, "garbled_collector"),
)
_TCP_PORTS = {RTU_OVER_TCP.kind: 8899, MODBUS_TCP.kind: 502, COLLECTOR.kind: 8899}


def _case(transport: str, device_id: int) -> tuple[Link, dict[str, Any]]:
    """The link and the form values of one diagnosis case (its own unit id, so its own device)."""
    if transport == SERIAL.kind:
        return serial_link(device_id, port=BY_ID), serial_form(device_id=device_id)
    port = _TCP_PORTS[transport]
    if transport == COLLECTOR.kind:
        return collector_link(device_id, tcp_port=port), collector_form(port, device_id)
    gateway = rtu_over_tcp_link if transport == RTU_OVER_TCP.kind else modbus_tcp_link
    return gateway(device_id, host=GATEWAY, tcp_port=port), tcp_form(port, device_id)


async def _diagnosis(bench: Bench, transport: str,
                     values: Mapping[str, Any]) -> tuple[str, Mapping[str, str]]:
    walk = await config(bench)
    await walk.pick("F1", str(transport))
    result = await probe_to_result(walk, values, edges=("F4", "F5", "F6"))
    walk.manager.async_abort(walk.flow_id)
    return error_of(result), walk.placeholders


@scenario(*("F1", "F4", "F5", "F6") * (len(PROBE_ERRORS) + len(LATE_ERRORS)))
async def config_every_probe_diagnosis(bench: Bench) -> None:
    """Each failure gives its own diagnosis, the most specific one (DEVELOPING §10.1); a probe never writes."""
    for device_id, (failure, transport, expected) in enumerate(PROBE_ERRORS, 2):
        link, values = _case(transport, device_id)
        bench.modbus.unit(link).fail_requests(failure)
        error, placeholders = await _diagnosis(bench, transport, values)
        assert error == flow_error_key(expected), (failure, transport)
        assert expected != FlowError.DEVICE_EXCEPTION or placeholders["code"] == "4"
    for device_id, (failure, transport, expected) in enumerate(LATE_ERRORS, 2 + len(PROBE_ERRORS)):
        link, values = _case(transport, device_id)
        unit = bench.modbus.unit(link)
        for family in catalogue().families.values():               # the first SMG block answers, nothing else
            for block in family.identity.blocks:                   # (another protocol's query times out anyway)
                request = block.request()
                if isinstance(request, ReadRegisters) and request.address != _SMG_FIRST_BLOCK:
                    unit.fail_read(request.address, failure)
        assert (await _diagnosis(bench, transport, values))[0] == flow_error_key(expected), (failure, transport)
    assert not bench.modbus.writes


@scenario("F1", "F4", "F5", "F6")
async def config_with_a_damaged_catalogue(bench: Bench) -> None:
    """With the profile files damaged the form still shows, without the families' defaults, and the probe that cannot
    run ends as `unknown`; the log has the cause."""
    bench.expected_errors.append("The probe of")
    walk = await config(bench)
    with patch.object(config_flow, "async_catalogue", side_effect=CatalogueError(("damaged",))):
        assert shown(await walk.pick("F1", "serial")) == {}
        result = await probe_to_result(walk, serial_form(), edges=("F4", "F5", "F6"))
    assert error_of(result) == flow_error_key(FlowError.UNKNOWN)


# ---------------------------------------------------------------- RECONFIGURE_FLOW

@scenario("R1", "R3", "R4", "R8")
async def reconfigure_a_gateway_entry(bench: Bench) -> None:
    """A gateway entry's form shows its host, port and unit id; a new host merges into the entry."""
    entry, _ = await add(bench, "smg_m2", link=rtu_over_tcp_link(1, host=GATEWAY, tcp_port=8899))
    moved = rtu_over_tcp_link(1, host="converter2.local", tcp_port=8899)
    bench.modbus.unit(moved).load_raw(registers("smg_m2"))
    walk = await reconfigure(bench, entry)
    result = await walk.pick("R1", "rtu_over_tcp")
    assert shown(result) == {"host": GATEWAY, "tcp_port": 8899, "device_id": 1}
    await probe_to_result(walk, tcp_form(8899, host="converter2.local"), edges=("R3", "R4", "R8"))
    await settle(bench)
    assert entry.data["host"] == "converter2.local" and entry.state is ConfigEntryState.LOADED


@scenario("R1", "R3", "R4", "R8")
async def reconfigure_a_collector_entry_without_a_search(bench: Bench) -> None:
    """A collector entry's form shows its address in an empty list and searches nothing, which would disturb the
    running entry; a typed new address merges into the entry."""
    entry, _ = await add(bench, "smg_m2", link=collector_link(1))
    bench.modbus.hints = ("192.0.2.12",)
    walk = await reconfigure(bench, entry)
    result = await walk.pick("R1", "collector")
    assert shown(result) == {"tcp_port": 8899, "host": COLLECTOR_HOST, "device_id": 1}
    assert address_options(result) == [] and not bench.modbus.searches
    await probe_to_result(walk, collector_form(8899, host="192.0.2.12"), edges=("R3", "R4", "R8"))
    await settle(bench)
    assert entry.data["host"] == "192.0.2.12" and entry.state is ConfigEntryState.LOADED


@scenario("R1", "R3", "R4", "R8")
async def reconfigure_a_text_cable_entry_probes_on_the_port_it_holds(bench: Bench) -> None:
    """A text cable entry's form shows its port and line settings; its probe shares the one open port of the loaded
    entry, as serialx locks a port for one opener; success reloads the entry, which opens the port again."""
    entry, _ = await add(bench, "pi30_base", link=serial_stream_link(port=BY_ID))
    runtime, lines = rt(entry), bench.ports.serialx.lines
    walk = await reconfigure(bench, entry)
    result = await walk.pick("R1", SERIAL_STREAM.kind)
    assert shown(result) == {"port": BY_ID, "baudrate": 2400, "bytesize": 8, "parity": "none", "stopbits": 1}
    await walk.submit("R3", stream_form(BY_ID))
    assert entry.state is ConfigEntryState.LOADED and rt(entry) is runtime     # the probe runs next to it
    await walk.finished("R4")
    assert len(lines) == 1 and not lines[0].closed                 # the probe read the unit on the entry's open
    await walk.dispatched("R8")
    await settle(bench)
    assert entry.state is ConfigEntryState.LOADED and rt(entry) is not runtime
    assert len(lines) == 2 and lines[0].closed


@scenario("R1", "R3", "R4", "R8")
async def reconfigure_a_usb_port_entry_without_a_search(bench: Bench) -> None:
    """An entry on the inverter's own USB port shows its node in an empty list and searches nothing, although a search
    would offer the other inverter's node; its probe shares the node the loaded entry holds; success reloads the
    entry."""
    bench.ports.plug_hid(HIDRAW, OTHER_HIDRAW)
    entry, _ = await add(bench, "pi30_base", link=usb_hid_link(port=HIDRAW))
    runtime, nodes = rt(entry), bench.ports.hid_nodes
    walk = await reconfigure(bench, entry)
    result = await walk.pick("R1", USB_HID.kind)
    assert shown(result) == {"port": HIDRAW} and address_options(result, "port") == []
    await walk.submit("R3", {"port": HIDRAW})
    assert entry.state is ConfigEntryState.LOADED and rt(entry) is runtime     # the probe runs next to it
    await walk.finished("R4")
    assert len(nodes) == 1 and not nodes[0].closed                 # the probe read the unit on the entry's open
    await walk.dispatched("R8")
    await settle(bench)
    assert entry.state is ConfigEntryState.LOADED and rt(entry) is not runtime
    assert len(nodes) == 2 and nodes[0].closed


@scenario("O2", "O17", "O25", "R1", "R3", "R4", "R8")
async def a_damaged_entry_says_why_and_reconfigure_mends_it(bench: Bench) -> None:
    """Unreadable entry data: the hub offers the status, which says what to do; Reconfigure writes a whole link."""
    found = plan("smg_m2", link=serial_link(1, port=OTHER_PORT))
    bench.modbus.unit(found.link).load_raw(registers("smg_m2"))
    entry = await bench.async_add(replace(found, data={**found.data, "parity": "X"}))
    assert entry.state is ConfigEntryState.SETUP_ERROR and entry.error_reason_translation_key == "invalid_entry"
    walk = await options(bench, entry)
    assert walk.result["step_id"] == "init_unloaded"
    await walk.pick("O2", "status")
    assert walk.placeholders["status"] not in ("", "—", "invalid_entry")
    await walk.submit("O17")
    await walk.close("O25")
    walk = await reconfigure(bench, entry)
    result = await walk.pick("R1", "serial")
    assert "port" not in shown(result)                                  # nothing to prefill from
    await probe_to_result(walk, serial_form(OTHER_PORT), edges=("R3", "R4", "R8"))
    await settle(bench)
    assert entry.data["parity"] == "N" and entry.state is ConfigEntryState.LOADED


@scenario("R1", "R3", "R4", "R8")
async def reconfigure_to_another_port(bench: Bench) -> None:
    """The form is prefilled from the entry (parity as its slug); the entry stays loaded; success reloads it once."""
    entry, found = await add(bench, "smg_m2")
    runtime = rt(entry)
    bench.modbus.unit(serial_link(1, port=OTHER_PORT)).load_raw(registers("smg_m2"))
    walk = await reconfigure(bench, entry)
    assert walk.result["menu_options"] == MENU
    result = await walk.pick("R1", "serial")
    assert shown(result) == {"port": BY_ID, "baudrate": 9600, "device_id": 1, "bytesize": 8, "parity": "none",
                             "stopbits": 1}
    reloads: list[str] = []
    real_reload = bench.hass.config_entries.async_reload

    async def counted(entry_id: str) -> bool:
        reloads.append(entry_id)
        return bool(await real_reload(entry_id))

    with patch.object(bench.hass.config_entries, "async_reload", counted):
        await walk.submit("R3", serial_form(OTHER_PORT))
        assert entry.state is ConfigEntryState.LOADED and rt(entry) is runtime     # the probe runs next to it
        await walk.finished("R4")
        result = await walk.dispatched("R8")
        await settle(bench)
    assert result.get("translation_domain") == "homeassistant" and reloads == [entry.entry_id]
    assert entry.data["port"] == OTHER_PORT and entry.data["identity"] == found.data["identity"]
    assert entry.state is ConfigEntryState.LOADED and rt(entry) is not runtime


@scenario("R1", "R3", "R4", "R8", "R1", "R3", "R4", "R8")
async def reconfigure_to_a_model_renames_an_entry_named_by_its_profile(bench: Bench) -> None:
    """An entry on the family view (an older catalogue had no model for it) takes the model's name when Reconfigure
    pins the model; an entry the owner named keeps that name."""
    for fixture, title, expected in (("smg_m2", "Classic · 1", "ANJ-4000W-24V · P1"),
                                     ("smg_m1", "Garage", "Garage")):
        found = plan(fixture, link=serial_link(1, port=OTHER_PORT if title == "Garage" else BY_ID))
        bench.modbus.unit(found.link).load_raw(registers(fixture))
        entry = await bench.async_add(replace(found, data={**found.data, "profile_id": SMG}, title=title))
        walk = await reconfigure(bench, entry)
        await walk.pick("R1", "serial")
        await probe_to_result(walk, serial_form(found.link.port or ""), edges=("R3", "R4", "R8"))
        await settle(bench)
        assert (entry.data["profile_id"], entry.title) == (found.data["profile_id"], expected)


@scenario("R1", "R3", "R4", "R6")
async def reconfigure_finds_another_inverter(bench: Bench) -> None:
    """A different serial aborts `different_inverter` (add it as a new entry); nothing changed."""
    entry, _ = await add(bench, "smg_m2")
    before, runtime = dict(entry.data), rt(entry)
    bench.modbus.unit(serial_link(1, port=OTHER_PORT)).load_raw(registers("smg_m1"))
    walk = await reconfigure(bench, entry)
    await walk.pick("R1", "serial")
    await probe_to_result(walk, serial_form(OTHER_PORT), edges=("R3", "R4", "R6"))
    await settle(bench)
    assert dict(entry.data) == before and rt(entry) is runtime


@scenario("R1", "R3", "R4", "R7")
async def reconfigure_finds_an_unsupported_one(bench: Bench) -> None:
    """The same serial with a variant we do not support: abort `unsupported`; the entry keeps its data."""
    entry, _ = await add(bench, "smg_m2")
    before = dict(entry.data)
    bench.modbus.unit(serial_link(1, port=OTHER_PORT)).load_raw(registers("smg_m2", r184=3))
    walk = await reconfigure(bench, entry)
    await walk.pick("R1", "serial")
    await probe_to_result(walk, serial_form(OTHER_PORT), edges=("R3", "R4", "R7"))
    assert dict(entry.data) == before


@scenario("R1", "R3", "R4", "R5", "R10")
async def reconfigure_line_settings_on_its_own_port(bench: Bench) -> None:
    """Other line settings on the port the entry holds: `link_settings_conflict`; the form shows the held ones."""
    entry, _ = await add(bench, "smg_m2")
    walk = await reconfigure(bench, entry)
    await walk.pick("R1", "serial")
    result = await probe_to_result(walk, serial_form(BY_ID, baudrate=19200), edges=("R3", "R4", "R5"))
    assert error_of(result) == flow_error_key(FlowError.LINK_SETTINGS_CONFLICT) and shown(result)["baudrate"] == 9600
    await walk.close("R10")
    assert entry.state is ConfigEntryState.LOADED and entry.data["baudrate"] == 9600


@scenario("R1", "R2", "R2", "R10")
async def reconfigure_refuses_bad_input(bench: Bench) -> None:
    """A missing port and an unparseable URL keep the form; closing changes nothing."""
    entry, _ = await add(bench, "smg_m2")
    before = dict(entry.data)
    walk = await reconfigure(bench, entry)
    await walk.pick("R1", "serial")
    result = await walk.submit("R2", serial_form(MISSING_PORT))
    assert result["errors"] == {"port": flow_error_key("port_missing")}
    result = await walk.submit("R2", serial_form("socket://:8899"))
    assert result["errors"] == {"port": flow_error_key(FlowError.INVALID_ADDRESS)}
    await walk.close("R10")
    assert dict(entry.data) == before


@scenario("R9")
async def reconfigure_closed_at_the_menu(bench: Bench) -> None:
    """Closing the transport menu changes nothing."""
    entry, _ = await add(bench, "smg_m2")
    await (await reconfigure(bench, entry)).close("R9")
    assert entry.state is ConfigEntryState.LOADED


@scenario("R1", "R3", "R11")
async def reconfigure_closed_during_the_probe(bench: Bench) -> None:
    """Closing during the probe changes nothing and leaves the entry loaded: no step unloads it (INV24)."""
    entry, _ = await add(bench, "smg_m2")
    before, runtime = dict(entry.data), rt(entry)
    walk = await reconfigure(bench, entry)
    await walk.pick("R1", "serial")
    await walk.submit("R3", serial_form(OTHER_PORT))
    await walk.close("R11")
    await settle(bench)
    assert dict(entry.data) == before and rt(entry) is runtime


@scenario("R1", "R3", "R4", "R12")
async def reconfigure_closed_at_the_result(bench: Bench) -> None:
    """Closing at the result step changes nothing."""
    entry, _ = await add(bench, "smg_m2")
    before = dict(entry.data)
    bench.modbus.unit(serial_link(1, port=OTHER_PORT)).load_raw(registers("smg_m2"))
    walk = await reconfigure(bench, entry)
    await walk.pick("R1", "serial")
    await walk.submit("R3", serial_form(OTHER_PORT))
    await walk.finished("R4")
    await walk.close("R12")
    assert dict(entry.data) == before


# ---------------------------------------------------------------- OPTIONS_FLOW

@scenario("O4", "O7", "O3", "O11", "O25")
async def options_every_variant_offers_its_menus(bench: Bench) -> None:
    """Each variant's menus are `options.MENUS[variant]`; back returns to the hub; close at the hub."""
    entry, _ = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    assert walk.result["step_id"] == "init_monitor" and walk.placeholders["profile"] == "anj_4000w_24v_p1"
    assert walk.placeholders["writes_today"] == "0" and walk.placeholders["daily_limit"] == "20"
    result = await walk.pick("O4", "advanced")
    assert result["menu_options"] == list(MENUS["init_monitor"]["advanced"])
    await walk.pick("O7", "back")
    result = await walk.pick("O3", "actions")
    assert result["menu_options"] == list(MENUS["init_monitor"]["actions"])
    await walk.pick("O11", "back")
    await walk.close("O25")
    for level in (ControlLevel.OWNER, ControlLevel.EXPERT):
        await set_level(bench, entry, level)
        assert await hub_variant(bench, entry) == f"init_{level}"
    cvte, _ = await add(bench, "cvte_6k5", link=serial_link(1, port=OTHER_PORT))
    assert await hub_variant(bench, cvte) == "init_read_only"
    diagnostics, _ = await add(bench, "smg_m1", for_diagnostics=True,
                               link=modbus_tcp_link(1, host=GATEWAY, tcp_port=502))
    assert await hub_variant(bench, diagnostics) == "init_unsupported"
    await bench.hass.config_entries.async_unload(diagnostics.entry_id)
    assert await hub_variant(bench, diagnostics) == "init_unloaded"


@scenario("O1", "O13", "O15", "O16")
async def options_control_level_needs_consent(bench: Bench) -> None:
    """Raising the level asks first, listing what becomes writable and its risks; the save reloads into owner."""
    entry, _ = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    result = await walk.pick("O1", PAGE_CONTROL)
    assert [key.schema for key in result["data_schema"].schema] == [OPT_CONTROL_LEVEL, OPT_ALLOW_AUTOMATIONS]
    result = await walk.submit("O13", {OPT_CONTROL_LEVEL: "owner", OPT_ALLOW_AUTOMATIONS: True})
    assert result["step_id"] == "consent_control"
    await walk.refresh()
    changes, risks = walk.placeholders["changes"], walk.placeholders["risks"]
    assert changes.count("- ") == 7 and " 01 " in changes and "{" not in changes and risks.count(".") >= 2
    bms_only = _english()["selector"]["setting_note"]["options"]["bms_link_only"]    # the SOC thresholds' note
    assert sorted(line.split(":")[0] for line in changes.splitlines() if line.endswith(f" · {bms_only}")) == [
        "- Back to battery SOC", "- Back to grid SOC"]
    result = await walk.submit("O15", {"i_understand": False})
    assert result["errors"] == {"i_understand": flow_error_key(FlowError.CONSENT_REQUIRED)}
    result = await walk.submit("O16", {"i_understand": True})
    await settle(bench)
    assert result["data"][OPT_CONTROL_LEVEL] == "owner" and result["data"][OPT_ALLOW_AUTOMATIONS] is True
    assert rt(entry).ctx.options.control == ControlLevel.OWNER and await hub_variant(bench, entry) == "init_owner"


@scenario("O1", "O14")
async def options_unchanged_page_does_not_reload(bench: Bench) -> None:
    """Saving a page as it was reloads nothing (OptionsFlowWithReload reloads changed options only)."""
    entry, found = await add(bench, "smg_m2")
    runtime = rt(entry)
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_BATTERY)
    assert walk.placeholders["default_deadband_w"] != "—" and walk.placeholders["default_source"] != "—"
    await walk.submit("O14", page_schema_data(PAGE_BATTERY, entry.options, found.profile))
    await settle(bench)
    assert rt(entry) is runtime and dict(entry.options) == found.options


_GRID = {OPT_GRID_WINDOW: "custom", "grid_loss_samples": 2, "grid_restore_after_s": 30}


@scenario("O1", "O12", "O12", "O14", "O1", "O28")
async def options_grid_window_needs_both_bounds(bench: Bench) -> None:
    """A custom window without a bound or with min ≥ max is `invalid_window`; a narrower one saves, reloads and is
    then the window in use."""
    entry, _ = await add(bench, "smg_m2")
    runtime = rt(entry)
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_GRID)
    assert walk.placeholders["window_max_v"] == "280" and walk.placeholders["window_min_v"] in ("90", "170")
    automatic = walk.placeholders["window_source"]
    result = await walk.submit("O12", {**_GRID, OPT_GRID_WINDOW_MAX_V: 250})
    assert result["errors"] == {OPT_GRID_WINDOW_MIN_V: flow_error_key(FlowError.INVALID_WINDOW)}
    result = await walk.submit("O12", {**_GRID, OPT_GRID_WINDOW_MIN_V: 250, OPT_GRID_WINDOW_MAX_V: 200})
    assert result["errors"] == {OPT_GRID_WINDOW_MAX_V: flow_error_key(FlowError.INVALID_WINDOW)}
    result = await walk.submit("O14", {**_GRID, OPT_GRID_WINDOW_MIN_V: 180, OPT_GRID_WINDOW_MAX_V: 260})
    await settle(bench)
    assert result["data"][OPT_GRID_WINDOW_MIN_V] == 180 and rt(entry) is not runtime
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_GRID)
    assert (walk.placeholders["window_min_v"], walk.placeholders["window_max_v"]) == ("180", "260")
    assert walk.placeholders["window_source"] not in ("—", automatic)
    await walk.close("O28")


@scenario("O1", "O13", "O29")
async def options_wider_grid_window_asks(bench: Bench) -> None:
    """A window wider than the automatic one asks for consent; closing saves nothing."""
    entry, found = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_GRID)
    await walk.submit("O13", {**_GRID, OPT_GRID_WINDOW_MIN_V: 100, OPT_GRID_WINDOW_MAX_V: 290})
    assert walk.result["step_id"] == "consent_grid" and "100" in walk.placeholders["changes"]
    await walk.close("O29")
    assert dict(entry.options) == found.options


@scenario("O4", "O5", "O13", "O16")
async def options_looser_write_limits_ask(bench: Bench) -> None:
    """A higher daily limit asks first and shows current → proposed; then it saves."""
    entry, found = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O4", "advanced")
    await walk.pick("O5", PAGE_WRITE_LIMITS)
    assert walk.placeholders["write_spacing_s"] == "5" and "–" in walk.placeholders["charge_ranges"]
    values = {**page_schema_data(PAGE_WRITE_LIMITS, entry.options, found.profile), OPT_WRITE_DAILY_LIMIT: 40}
    await walk.submit("O13", values)
    assert "20 → 40" in walk.placeholders["changes"]
    result = await walk.submit("O16", {"i_understand": True})
    assert result["data"][OPT_WRITE_DAILY_LIMIT] == 40


@scenario("O1", "O13", "O29", *("O4", "O5", "O13", "O29") * 3, "O4", "O5", "O14")
async def options_every_risk_asks(bench: Bench) -> None:
    """Each riskier change asks first (DEVELOPING §6.13 `raises_risk`): automations on, a shorter interval, a cap raised
    or removed; a safer change, a new cap, saves at once."""
    entry, found = await add(bench, "smg_m2", **{OPT_CONTROL_LEVEL: "owner", "write_min_interval_s": 600})
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_CONTROL)
    await walk.submit("O13", {OPT_CONTROL_LEVEL: "owner", OPT_ALLOW_AUTOMATIONS: True})
    assert walk.result["step_id"] == "consent_control" and walk.placeholders["risks"] != "—"
    await walk.close("O29")
    limits = page_schema_data(PAGE_WRITE_LIMITS, entry.options, found.profile)
    voltage_cap = limits["charge_voltage_max_v"]
    riskier = ({**limits, "write_min_interval_s": 300}, {**limits, "charge_voltage_max_v": voltage_cap + 2},
               {key: value for key, value in limits.items() if key != "charge_voltage_max_v"})
    for values in riskier:
        walk = await options(bench, entry)
        await walk.pick("O4", "advanced")
        await walk.pick("O5", PAGE_WRITE_LIMITS)
        await walk.submit("O13", values)
        assert walk.result["step_id"] == "consent_write_limits", values
        await walk.close("O29")
    walk = await options(bench, entry)
    await walk.pick("O4", "advanced")
    await walk.pick("O5", PAGE_WRITE_LIMITS)
    result = await walk.submit("O14", {**limits, "charge_current_max_a": 50})
    assert result["data"]["charge_current_max_a"] == 50 and dict(entry.options) != found.options


@scenario("O4", "O5", "O14", "O4", "O5", "O14")
async def options_polling_and_warnings_save(bench: Bench) -> None:
    """Polling and warnings save without consent (the polling page shows the profile's link timing)."""
    entry, _ = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O4", "advanced")
    await walk.pick("O5", "polling")
    assert walk.placeholders["profile"] == "anj_4000w_24v_p1" and walk.placeholders["link_timeout_s"] == "1.5"
    result = await walk.submit("O14", {OPT_LIVE_INTERVAL_S: 10, "settings_interval_s": 60})
    assert result["data"][OPT_LIVE_INTERVAL_S] == 10
    await settle(bench)
    walk = await options(bench, entry)
    await walk.pick("O4", "advanced")
    await walk.pick("O5", "warnings")
    result = await walk.submit("O14", {OPT_IGNORED_WARNINGS: ["pv_low_voltage"]})
    assert result["data"][OPT_IGNORED_WARNINGS] == ["pv_low_voltage"]


@scenario("O2", "O17", "O4", "O6", "O17", "O2", "O30")
async def options_info_pages(bench: Bench) -> None:
    """The status of a read-only entry (with what to send) and the notifications; each returns to the hub."""
    entry, _ = await add(bench, "cvte_6k5")
    walk = await options(bench, entry)
    await walk.pick("O2", "status")
    status = walk.placeholders["status"]
    assert "cvte_3ku_6k5" in status and "…0003" in status and "{" not in status and status.count("\n") >= 4
    await walk.submit("O17")
    await walk.pick("O4", "advanced")
    await walk.pick("O6", "notifications")
    assert walk.placeholders["grid_outage_notify_url"].startswith("https://my.home-assistant.io/redirect/")
    release = json.loads((Path(flow_forms.__file__).parent / "manifest.json").read_text(encoding="utf-8"))["version"]
    assert walk.placeholders["dashboard_url"].endswith(f"/blob/{release}/examples/dashboard.yaml")   # this version's
    assert f"%2Fblob%2F{release}%2Fblueprints%2F" in walk.placeholders["grid_outage_notify_url"]
    await walk.submit("O17")
    await walk.pick("O2", "status")
    await walk.close("O30")


@scenario("O4", "O6", "O17", "O4", "O26")
async def options_write_log_page(bench: Bench) -> None:
    """The write log of a FULL entry (none yet: «—»); close at the advanced menu."""
    entry, _ = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O4", "advanced")
    await walk.pick("O6", "write_log")
    assert walk.placeholders["log"] == "—"
    await walk.submit("O17")
    await walk.pick("O4", "advanced")
    await walk.close("O26")


@scenario("O3", "O8", "O18", "O3", "O27")
async def options_unlock_with_nothing_locked(bench: Bench) -> None:
    """With nothing locked the page has no field and leads back to the hub; close at the actions menu."""
    entry, _ = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    result = await walk.pick("O8", "unlock_setting")
    assert not result["data_schema"].schema
    await walk.submit("O18")
    await walk.pick("O3", "actions")
    await walk.close("O27")


@scenario("O3", "O8", "O19", "O20")
async def options_unlock_a_locked_setting(bench: Bench) -> None:
    """A stored lock: pick it, see what happened and which program to check, unlock it; no reload."""
    entry, found = await add(bench, "smg_m2", store=locked_store(plan("smg_m2").profile))
    runtime = rt(entry)
    assert runtime.shell.snapshot.state.locks[LOCKED].kind == LockKind.LOCKED
    walk = await options(bench, entry)
    assert walk.placeholders["locks"] == "1"
    await walk.pick("O3", "actions")
    await walk.pick("O8", "unlock_setting")
    result = await walk.submit("O19", {"setting": LOCKED})
    assert result["step_id"] == "unlock_confirm" and walk.placeholders["program"] == "01"
    await walk.refresh()
    assert walk.placeholders["setting"] not in (LOCKED, "—") and walk.placeholders["reason"] != "—"
    assert "—" not in (walk.placeholders["requested"], walk.placeholders["observed"])
    result = await walk.submit("O20")
    assert result["reason"] == "outcome_unlock_setting_ok" and walk.placeholders["setting"] not in (LOCKED, "—")
    await settle(bench)
    assert rt(entry) is runtime and runtime.shell.snapshot.state.locks[LOCKED].kind == LockKind.UNLOCKED


@scenario("O3", "O8", "O19", "O32", "O3", "O8", "O31")
async def options_unlock_closed(bench: Bench) -> None:
    """Closing at the pick or the confirm leaves the lock."""
    entry, _ = await add(bench, "smg_m2", store=locked_store(plan("smg_m2").profile))
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O8", "unlock_setting")
    await walk.submit("O19", {"setting": LOCKED})
    await walk.close("O32")
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O8", "unlock_setting")
    await walk.close("O31")
    assert rt(entry).shell.snapshot.state.locks[LOCKED].kind == LockKind.LOCKED


@scenario("O3", "O9", "O21", "O21", "O22", "O3", "O9", "O33")
async def options_reset_energy(bench: Bench) -> None:
    """No counter or no tick is refused; then the chosen counters reset, without a reload; close at the form."""
    entry, _ = await add(bench, "smg_m2")
    runtime = rt(entry)
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O9", "reset_energy")
    result = await walk.submit("O21", {"counters": [], "i_understand": False})
    assert result["errors"] == {"counters": flow_error_key(FlowError.NO_COUNTERS),
                                "i_understand": flow_error_key(FlowError.CONSENT_REQUIRED)}
    result = await walk.submit("O21", {"counters": ["pv_energy"], "i_understand": False})
    assert result["errors"] == {"i_understand": flow_error_key(FlowError.CONSENT_REQUIRED)}
    result = await walk.submit("O22", {"counters": ["pv_energy", "output_energy"], "i_understand": True})
    assert result["reason"] == "outcome_reset_energy_ok" and walk.placeholders["count"] == "2"
    await settle(bench)
    assert rt(entry) is runtime
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O9", "reset_energy")
    await walk.close("O33")


@scenario("O3", "O10", "O23", "O24", "O3", "O10", "O23", "O35", "O3", "O10", "O34")
async def options_task_actions(bench: Bench) -> None:
    """A task action runs as the progress task and ends with its outcome, no reload; close at progress and result."""
    entry, _ = await add(bench, "smg_m2")
    runtime = rt(entry)
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    result = await walk.pick("O10", "refresh_settings")
    assert result["progress_action"] == "refresh_settings"
    await walk.finished("O23")
    result = await walk.dispatched("O24")
    assert result["reason"] == "outcome_refresh_settings_ok" and int(walk.placeholders["blocks"]) >= 1
    await settle(bench)
    assert rt(entry) is runtime and not bench.modbus.writes
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O10", "reprobe_identity")
    await walk.finished("O23")
    await walk.close("O35")
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O10", "export_settings")
    await walk.close("O34")


@scenario("O1", "O28")
async def options_page_closed(bench: Bench) -> None:
    """Closing a page saves nothing."""
    entry, found = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_CONTROL)
    await walk.close("O28")
    assert dict(entry.options) == found.options


@scenario("O1", "O14")
async def options_monitor_resets_allow_automations(bench: Bench) -> None:
    """At «Monitor only» the hidden `allow_automations` is omitted, so a stored true is saved as false."""
    entry, _ = await add(bench, "smg_m2", **{OPT_ALLOW_AUTOMATIONS: True})
    walk = await options(bench, entry)
    await walk.pick("O1", PAGE_CONTROL)
    result = await walk.submit("O14", {OPT_CONTROL_LEVEL: "monitor", OPT_ALLOW_AUTOMATIONS: True})
    assert result["data"][OPT_ALLOW_AUTOMATIONS] is False and result["data"][OPT_CONTROL_LEVEL] == "monitor"


@scenario("O1", "O4", "O5", "O14", "O14")
async def options_two_flows_do_not_revert_each_other(bench: Bench) -> None:
    """A page saves over the options stored at its submit, so a second open flow keeps the first save."""
    entry, found = await add(bench, "smg_m2")
    first, second = await options(bench, entry), await options(bench, entry)
    await first.pick("O1", PAGE_BATTERY)
    await second.pick("O4", "advanced")
    await second.pick("O5", "polling")
    await second.submit("O14", {OPT_LIVE_INTERVAL_S: 20, "settings_interval_s": 120})
    await settle(bench)
    values = {**page_schema_data(PAGE_BATTERY, found.options, found.profile),
              OPT_BATTERY_POWER_SOURCE: "voltage_x_current"}
    await first.submit("O14", values)
    await settle(bench)
    assert entry.options[OPT_LIVE_INTERVAL_S] == 20 and entry.options[OPT_BATTERY_POWER_SOURCE] == "voltage_x_current"


@scenario("O3", "O10", "O23", "O24", "O3", "O10", "O23", "O24")
async def options_steps_reach_the_live_runtime(bench: Bench) -> None:
    """A step after a reload reaches the new runtime; one after an unload says the integration is not loaded."""
    entry, _ = await add(bench, "smg_m2")
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await bench.hass.config_entries.async_reload(entry.entry_id)
    await settle(bench)
    await walk.pick("O10", "refresh_settings")
    await walk.finished("O23")
    assert (await walk.dispatched("O24"))["reason"] == "outcome_refresh_settings_ok"
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await bench.hass.config_entries.async_unload(entry.entry_id)
    await walk.pick("O10", "reprobe_identity")
    await walk.finished("O23")
    assert (await walk.dispatched("O24"))["reason"] == "outcome_reprobe_identity_not_loaded"


@scenario("O2", "O17", "O4", "O6", "O17", "O4", "O5", "O28")
async def options_history_of_a_locked_setting(bench: Bench) -> None:
    """The status lists verification and the lock; the write log shows the write; the limits page its budget."""
    entry, _ = await add(bench, "smg_m2", store=locked_store(plan("smg_m2").profile))
    walk = await options(bench, entry)
    await walk.pick("O2", "status")
    status = walk.placeholders["status"]
    assert status.count("\n- ") >= 20 and "{" not in status                # every writable setting and the lock
    for label in ("blocks_fresh", "profile", "version", "digest", "serial", "sources"):     # each value labelled
        assert f"\n- {_english()['selector']['status_label']['options'][label]}: " in status, label
    assert "owner_lcd_m2" in status and "FC16 writes read back" not in status             # sources by id
    await walk.submit("O17")
    await walk.pick("O4", "advanced")
    await walk.pick("O6", "write_log")
    log = walk.placeholders["log"]
    assert log.count("\n") == 0 and log.count(" → ") == 1 and log != "—"    # one write: old → new · verdict
    assert re.match(r"- \d\d\.\d\d \d\d:\d\d · ", log)                         # the record's day and time
    await walk.submit("O17")
    await walk.pick("O4", "advanced")
    await walk.pick("O5", PAGE_WRITE_LIMITS)
    assert walk.placeholders["budget_table"].startswith("- ") and " → " in walk.placeholders["budget_table"]
    await walk.close("O28")


@scenario("O2", "O30")
async def options_status_of_a_silent_inverter(bench: Bench) -> None:
    """A silent inverter's status says the link is lost, and why."""
    found = plan("smg_m2")
    bench.modbus.unit(found.link).fail_requests(ModbusTimeoutError())
    entry = await bench.async_add(found)
    walk = await options(bench, entry)
    await walk.pick("O2", "status")
    link_line, fresh_line = walk.placeholders["status"].splitlines()[2:4]
    assert link_line.count("(") == 1 and ": 0/" in fresh_line                 # lost (no answer), nothing fresh
    await walk.close("O30")


@scenario("O3", "O10", "O23", "O24", "O3", "O10", "O23", "O24")
async def options_actions_that_fail(bench: Bench) -> None:
    """A refresh that gets no answer explains why with the config error's text; a bug behind an action reads
    `failed`, and the log has the cause."""
    entry, found = await add(bench, "smg_m2")
    bench.modbus.unit(found.link).fail_requests(ModbusTimeoutError())
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    await walk.pick("O10", "refresh_settings")
    await walk.finished("O23")
    result = await walk.dispatched("O24")
    diagnosis = walk.placeholders["diagnosis"]
    assert result["reason"] == "outcome_refresh_settings_failed" and "9600" in diagnosis and "{" not in diagnosis
    bench.expected_errors.append("The export_settings action failed")
    walk = await options(bench, entry)
    await walk.pick("O3", "actions")
    with patch.object(InverterRuntime, "async_run_action", side_effect=RuntimeError("a bug")):
        await walk.pick("O10", "export_settings")
        await walk.finished("O23")
    assert (await walk.dispatched("O24"))["reason"] == "outcome_export_settings_failed"


# ---------------------------------------------------------------- REPAIR_FLOW

def _issue_id(entry: ConfigEntry) -> str:
    return f"setting_locked_{entry.entry_id}_{LOCKED}"


@scenario("P1")
async def repair_unlocks_the_setting(bench: Bench) -> None:
    """The issue's confirm form; the submit unlocks the setting through the runtime, and the issue goes."""
    entry, _ = await add(bench, "smg_m2", store=locked_store(plan("smg_m2").profile))
    issue_id = _issue_id(entry)
    assert ir.async_get(bench.hass).async_get_issue(DOMAIN, issue_id) is not None
    walk = await repair(bench, issue_id)
    assert walk.placeholders["program"] == "01"
    await walk.submit("P1")
    await settle(bench)
    assert rt(entry).shell.snapshot.state.locks[LOCKED].kind == LockKind.UNLOCKED
    assert ir.async_get(bench.hass).async_get_issue(DOMAIN, issue_id) is None


@scenario("P2")
async def repair_without_a_runtime(bench: Bench) -> None:
    """Without a loaded runtime the fix aborts `not_loaded`; the issue stays."""
    entry, _ = await add(bench, "smg_m2", store=locked_store(plan("smg_m2").profile))
    issue_id = _issue_id(entry)
    await bench.hass.config_entries.async_unload(entry.entry_id)
    ir.async_create_issue(bench.hass, DOMAIN, issue_id, config_entry_id=entry.entry_id, is_fixable=True,
                          severity=ir.IssueSeverity.ERROR, translation_key="setting_locked_mismatch",
                          data={"entry_id": entry.entry_id, "key": LOCKED},
                          translation_placeholders={"setting": "—", "requested": "—", "observed": "—",
                                                    "program": "01"})
    await (await repair(bench, issue_id)).submit("P2")
    assert ir.async_get(bench.hass).async_get_issue(DOMAIN, issue_id) is not None


@scenario("P3")
async def repair_closed(bench: Bench) -> None:
    """Closing the fix leaves the lock and the issue."""
    entry, _ = await add(bench, "smg_m2", store=locked_store(plan("smg_m2").profile))
    await (await repair(bench, _issue_id(entry))).close("P3")
    assert rt(entry).shell.snapshot.state.locks[LOCKED].kind == LockKind.LOCKED
    assert ir.async_get(bench.hass).async_get_issue(DOMAIN, _issue_id(entry)) is not None
