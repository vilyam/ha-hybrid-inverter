"""The same composition over the wire: real tmodbus frames on a TCP loopback, against the fixtures' simulators.

Each test opens modbus-connection's tmodbus `ModbusConnection` for RTU over TCP to `tests.support.simulator`
(pymodbus, answering as the fixture's oracle says), through a `Cable`: a TCP relay that a test can mute (the unit
falls silent), cut (the link drops) or make hold a request. The runtime is composed exactly as in
`test_end_to_end.py`, with a link timeout of 0.25 s instead of the profile's, so a silent unit costs a quarter of a
second. Covered: the probe of both SMG models and the CVTE unit, and of a silent port; polls; the write paths at the
monitor, owner and expert levels; a write the profile allows and the inverter refuses; the family read views (an
unknown SMG model, an SMG variant of another map added for diagnostics, another CVTE variant); a link cut in the
middle of a poll; a unit that falls silent; and an unload while a committed write is on the line.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import timezone
from typing import Any

import pytest
from modbus_connection import ModbusUnit
from modbus_connection.tmodbus import ModbusConnection

from tests.support.transports import TRANSPORTS
from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.entities import build_specs
from custom_components.hybrid_inverter.core.profile import Catalogue
from custom_components.hybrid_inverter.core.state import (BlockKind, IdentityKind, LinkKind, LockKind, RequestRecord,
                                                          Snapshot)
from custom_components.hybrid_inverter.core.types import (Actor, ControlLevel, LinkError, Platform,
                                                          RefusalReason, RejectMeaning, SupportLevel, Verdict)
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from custom_components.hybrid_inverter.shell.clock import SystemClock
from custom_components.hybrid_inverter.shell.port import EndpointRecord
from tests.integration.test_end_to_end import (CATALOGUE, PRIORITY, UNITS, Inverter, compose, decoded, new_entry,
                                               probe, rendered, write_request)
from tests.support.simulator import Simulator
from tests.support.stubkit import PACKAGE_DIR
from tests.support.links import rtu_over_tcp_link
from custom_components.hybrid_inverter.core.types import LinkTiming

pytestmark = pytest.mark.wire

CLOCK = SystemClock(timezone.utc)
FAST = LinkTiming(0.25, 0.0)       # the link timing on the loopback
PATIENT = LinkTiming(2.0, 0.0)               # a link timeout long enough for a test to act while a request is held
_WAIT_S = 5.0                      # the longest real wait for something the simulator or the cable does


class Cable:
    """A TCP relay from our connection to a simulator: `muted` swallows requests, `cut_at` drops the link at that
    request, and from `held_from` on requests wait at the relay until `release()`."""

    def __init__(self, target_port: int) -> None:
        self._target = target_port
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._released = asyncio.Event()
        self.muted = False
        self.requests = 0                       # request frames that reached the relay
        self.cut_at: int | None = None          # the request frame whose arrival drops the link
        self.held_from: int | None = None       # the first request frame that waits for release()
        self.holding = False                    # a request frame waits at the relay

    @property
    def port(self) -> int:
        """The relay's own port, where our connection goes."""
        assert self._server is not None
        return self._server.sockets[0].getsockname()[1]

    async def __aenter__(self) -> Cable:
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.cut()
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    def cut(self) -> None:
        """Drop every open connection through the relay; the next request opens a new one."""
        self.cut_at = None
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    def release(self) -> None:
        """Let the held requests through, and every later one."""
        self.held_from = None
        self._released.set()

    async def _relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self._target)
        self._writers += [writer, upstream_writer]
        await asyncio.gather(self._pump(reader, upstream_writer, requests=True),
                             self._pump(upstream_reader, writer, requests=False))

    async def _pump(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter, *, requests: bool) -> None:
        try:
            while data := await source.read(4096):
                if requests:
                    self.requests += 1
                    if self.cut_at is not None and self.requests >= self.cut_at:
                        self.cut()
                        return
                    if self.held_from is not None and self.requests >= self.held_from:
                        self.holding = True
                        await self._released.wait()
                    if self.muted:
                        continue
                sink.write(data)
                await sink.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            sink.close()


def link_to(port: int) -> Link:
    """RTU over TCP to a loopback port."""
    return rtu_over_tcp_link(1, host="127.0.0.1", tcp_port=port)


@contextlib.asynccontextmanager
async def wired(fixture: str) -> AsyncIterator[tuple[Simulator, Cable, ModbusUnit]]:
    """The fixture's simulator, a cable to it, and our unit on a shared connection through the cable."""
    async with Simulator(fixture) as sim, Cable(int(sim.url.rsplit(":", 1)[1])) as cable:
        connection = ModbusConnection(TRANSPORTS["rtu_over_tcp"].params(link_to(cable.port)))
        try:
            yield sim, cable, connection.for_unit(1)
        finally:
            await connection.close()


async def bring_up(unit: ModbusUnit, cable: Cable, level: ControlLevel = ControlLevel.MONITOR, *,
                   catalogue: Catalogue = CATALOGUE, timing: LinkTiming = FAST
                   ) -> tuple[Inverter, EndpointRecord]:
    """Probe the unit, create its entry at `level`, set it up and poll until every block was read."""
    endpoint = EndpointRecord()
    link = link_to(cable.port)
    entry = new_entry(await probe(unit, link, CLOCK, endpoint, timing=timing), link, level, catalogue=catalogue)
    inverter = compose(entry, unit, CLOCK, endpoint, timing=timing, catalogue=catalogue)
    await polls(inverter, 4)
    return inverter, endpoint


async def polls(inverter: Inverter, times: int) -> Snapshot:
    """Poll `times` times back to back; the last snapshot."""
    for _ in range(times):
        snap = await inverter.shell.async_poll_cycle()
    return snap


def healthy(snap: Snapshot) -> bool:
    """Identity confirmed, link up, every block read."""
    state = snap.state
    return (state.identity.kind == IdentityKind.CONFIRMED and state.link.kind == LinkKind.UP
            and all(block.ok_mono is not None for block in state.blocks.values()))


def made(snap: Snapshot, since: Snapshot) -> list[RequestRecord]:
    """The requests recorded after an earlier snapshot: what the polls between them sent."""
    return [record for record in snap.state.requests if record.at_mono > since.at.mono]


def set_identity(sim: Simulator, family_id: str, **fields: int) -> None:
    """Give the simulated unit other identity values, at the addresses its family reads them from."""
    plan = CATALOGUE.families[family_id].identity
    sim.registers.update({plan.fields[name].at.address: raw for name, raw in fields.items()})


# ================================================================ the probe and the polls

@pytest.mark.parametrize("fixture", UNITS)
async def test_each_unit_is_probed_and_read_over_the_wire(fixture: str) -> None:
    """The probe reads each family's identity group in probe order until one reads VALID (the CVTE unit answers
    the SMG rows with exception 02 or data that is no identity); four polls then read every block."""
    async with wired(fixture) as (sim, cable, unit):
        link, endpoint = link_to(cable.port), EndpointRecord()
        outcome = await probe(unit, link, CLOCK, endpoint, timing=FAST)
        probed = cable.requests
        inverter = compose(new_entry(outcome, link, ControlLevel.MONITOR), unit, CLOCK, endpoint, timing=FAST)
        snap = await polls(inverter, 4)
    ctx = inverter.ctx
    assert (ctx.profile.family_id, ctx.profile.id, ctx.support) == UNITS[fixture]
    found = CATALOGUE.families[ctx.profile.family_id].probe_order
    assert probed == sum(len(f.identity.blocks) for f in CATALOGUE.families.values() if f.probe_order <= found)
    assert healthy(snap) and endpoint.quiet_until_mono == 0.0
    image = decoded(ctx.profile, fixture)
    assert (dict(snap.state.values), dict(snap.state.settings)) == (dict(image.values), dict(image.settings))
    specs = build_specs(ctx.profile, ctx.support, ctx.options.control, inverter.facts)
    assert {f"{s.platform}.{s.key}" for s in specs if s.enabled_default} <= set(rendered(inverter, snap))
    assert sim.writes == []


async def test_a_silent_port_is_reported_as_no_modbus_answer() -> None:
    """A gateway that takes the connection and never answers: no Modbus frame from any family."""
    async with wired("smg_m1") as (sim, cable, unit):
        cable.muted = True
        outcome = await probe(unit, link_to(cable.port), CLOCK, EndpointRecord(), timing=FAST)
    assert (outcome.kind, outcome.error) == ("failed", "no_modbus_tcp")


async def test_a_unit_that_falls_silent_shows_unavailable_and_returns() -> None:
    """Polls never raise: a silent unit's live values go unavailable, the link entity stays; it comes back."""
    async with wired("smg_m1") as (sim, cable, unit):
        inverter, _ = await bring_up(unit, cable)
        cable.muted = True
        silent = await polls(inverter, 3)
        cable.muted = False
        back = await polls(inverter, 3)
    assert (silent.state.link.kind, silent.state.link.last_error) == (LinkKind.DOWN, LinkError.TIMEOUT)
    shown = rendered(inverter, silent)
    assert "binary_sensor.link" in shown and shown["binary_sensor.link"][1] is False
    assert "sensor.battery_soc" not in shown and "sensor.output_power" not in shown
    assert healthy(back) and "sensor.battery_soc" in rendered(inverter, back)


# ================================================================ writes by control level

WRITES = [
    # fixture, level, setting, value, verdict, refusal: who may write what (Model 1 has no verified setting)
    ("smg_m2", ControlLevel.MONITOR, PRIORITY, "sbu", Verdict.REFUSED, RefusalReason.CONTROL_LEVEL),
    ("smg_m2", ControlLevel.OWNER, PRIORITY, "sbu", Verdict.CONFIRMED, None),
    ("smg_m2", ControlLevel.OWNER, "max_charge_current", 70.0, Verdict.REFUSED, RefusalReason.CONTROL_LEVEL),
    ("smg_m2", ControlLevel.EXPERT, "max_charge_current", 70.0, Verdict.CONFIRMED, None),
    ("smg_m1", ControlLevel.OWNER, PRIORITY, "sbu", Verdict.REFUSED, RefusalReason.CONTROL_LEVEL),
    ("smg_m1", ControlLevel.EXPERT, PRIORITY, "sbu", Verdict.CONFIRMED, None),
    ("cvte_6k5", ControlLevel.EXPERT, PRIORITY, "sbu", Verdict.REFUSED, RefusalReason.NOT_WRITABLE),
]


@pytest.mark.parametrize(("fixture", "level", "key", "value_", "verdict", "refusal"), WRITES,
                         ids=[f"{w[0]}-{w[1]}-{w[2]}" for w in WRITES])
async def test_writes_follow_the_control_level(fixture: str, level: ControlLevel, key: str, value_: Any,
                                               verdict: Verdict, refusal: RefusalReason | None) -> None:
    """A confirmed write is one FC16 the unit applied and the read-back showed; a refusal sends nothing."""
    async with wired(fixture) as (sim, cable, unit):
        inverter, _ = await bring_up(unit, cable, level)
        result = await inverter.shell.async_write(write_request(key, value_, CLOCK))
    assert (result.verdict, result.refusal and result.refusal.reason) == (verdict, refusal)
    if verdict == Verdict.CONFIRMED:
        address = inverter.ctx.profile.settings[key].at.address
        assert sim.writes == [(address, (result.requested,))] and sim.registers[address] == result.final
        assert inverter.shell.snapshot.state.settings[key] == result.requested
    else:
        assert sim.writes == []


def _permissive() -> Catalogue:
    """The shipped catalogue with one deliberate error: Model 2 lets max_discharge_current go to 900 A."""
    documents = copy.deepcopy(read_profile_documents(PACKAGE_DIR / "profiles"))
    model = next(doc for doc in documents.values() if doc["id"] == "anj_4000w_24v_p1")
    setting = next(s for s in model["settings"] if s["key"] == "max_discharge_current")
    setting["write"]["range"]["max"] = 900
    return build_catalogue(documents, EXTENSIONS)


async def test_a_write_the_profile_allows_and_the_inverter_refuses_is_rejected() -> None:
    """The guard lets 600 A through; the unit answers exception 03: REJECTED, nothing applied, no lock."""
    async with wired("smg_m2") as (sim, cable, unit):
        inverter, _ = await bring_up(unit, cable, ControlLevel.EXPERT, catalogue=_permissive())
        address = inverter.ctx.profile.settings["max_discharge_current"].at.address
        old = sim.registers[address]
        result = await inverter.shell.async_write(write_request("max_discharge_current", 600, CLOCK))
    assert (result.verdict, result.exception_code, result.reject_meaning) == (
        Verdict.REJECTED, 3, RejectMeaning.VALUE)
    assert sim.writes == [] and sim.registers[address] == old
    state = inverter.shell.snapshot.state
    assert state.locks["max_discharge_current"].kind == LockKind.UNLOCKED
    assert [(e.entity_key, e.event_type) for e in inverter.sink.published[-1].events] == [
        ("setting_change", "rejected")]


# ================================================================ the family read views

FAMILY_VIEWS = [
    # fixture, the identity it answers instead, the family view and support the probe finds
    ("smg_m1", {"model_code": 30724}, ("smg_classic_v1", SupportLevel.MONITOR)),     # another model, variant 11
    ("cvte_6k5", {"model_code": 16}, ("cvte_3ku_v1", SupportLevel.EXPERIMENTAL)),    # another 3KU variant
]


@pytest.mark.parametrize(("fixture", "identity", "found"), FAMILY_VIEWS, ids=[v[0] for v in FAMILY_VIEWS])
async def test_a_unit_without_its_model_runs_on_the_family_view(fixture: str, identity: Mapping[str, int],
                                                                 found: tuple[str, SupportLevel]) -> None:
    """An identity no model matches gets the family's read view: everything read, nothing writable."""
    async with wired(fixture) as (sim, cable, unit):
        set_identity(sim, found[0], **identity)
        inverter, _ = await bring_up(unit, cable, ControlLevel.EXPERT)
        snap = inverter.shell.snapshot
        refused = await inverter.shell.async_write(write_request(PRIORITY, "sbu", CLOCK))
    assert (inverter.ctx.profile.id, inverter.ctx.support) == found
    assert healthy(snap) and refused.verdict == Verdict.REFUSED and sim.writes == []
    specs = build_specs(inverter.ctx.profile, inverter.ctx.support, ControlLevel.EXPERT, inverter.facts)
    assert not any(spec.write for spec in specs)
    assert {f"{s.platform}.{s.key}" for s in specs if s.enabled_default} <= set(rendered(inverter, snap))


async def test_an_smg_unit_of_another_map_runs_for_diagnostics_only() -> None:
    """Layout 2 is no map we read: an entry added for diagnostics has the link entity, polls the identity group
    alone, and its raw dump reads every identity block, block and probe block."""
    async with wired("smg_m2") as (sim, cable, unit):
        set_identity(sim, "smg_classic_v1", variant=2)
        endpoint, link = EndpointRecord(), link_to(cable.port)
        outcome = await probe(unit, link, CLOCK, endpoint, timing=FAST)
        assert (outcome.kind, outcome.resolution.support, outcome.resolution.profile_id) == (
            "unsupported", SupportLevel.UNSUPPORTED, None)
        inverter = compose(new_entry(outcome, link, ControlLevel.MONITOR), unit, CLOCK, endpoint, timing=FAST)
        start = inverter.shell.snapshot
        snap = await polls(inverter, 3)
        dump = await inverter.shell.async_raw_dump()
    profile = inverter.ctx.profile
    assert (profile.id, inverter.ctx.support) == ("smg_classic_v1", SupportLevel.UNSUPPORTED)
    specs = build_specs(profile, inverter.ctx.support, ControlLevel.MONITOR, inverter.facts)
    assert [(s.platform, s.key) for s in specs] == [(Platform.BINARY_SENSOR, "link")]
    identity = {block.start for block in profile.identity.blocks}
    assert {record.request.address for record in made(snap, start)} == identity
    assert snap.state.identity.kind == IdentityKind.CONFIRMED
    assert set(dump) == {b.key for b in (*profile.identity.blocks, *profile.blocks, *profile.probe_blocks)}


# ================================================================ link loss and unload

async def test_a_link_cut_in_the_middle_of_a_poll_comes_back_as_a_new_session() -> None:
    """The cable drops at the second request of a poll: the poll ends there and the block cut short backs off. The
    next request reconnects into a new link session, whose values are taken only once the identity group has been
    read and confirmed again."""
    async with wired("smg_m1") as (sim, cable, unit):
        endpoint, link = EndpointRecord(), link_to(cable.port)
        entry = new_entry(await probe(unit, link, CLOCK, endpoint, timing=FAST), link, ControlLevel.MONITOR)
        inverter = compose(entry, unit, CLOCK, endpoint, timing=FAST)
        first = await inverter.shell.async_poll_cycle()     # the identity, the live block and the first slow blocks
        epoch = endpoint.epoch
        cable.cut_at = cable.requests + 2
        cut = await inverter.shell.async_poll_cycle()       # the live block, then the slow blocks left
        channel = inverter.ctx.profile.channels[inverter.ctx.profile.grid.voltage]
        sim.registers[channel.at.address] += 10             # 1 V more from now on
        reconnected = await inverter.shell.async_poll_cycle()
        confirmed = await inverter.shell.async_poll_cycle()
    assert first.state.identity.kind == IdentityKind.CONFIRMED
    assert [record.result for record in made(cut, first)] == ["ok", str(LinkError.CONNECTION)]   # nothing after
    assert [key for key, b in cut.state.blocks.items() if b.last_error == LinkError.CONNECTION] == [
        key for key, b in cut.state.blocks.items() if b.kind == BlockKind.BACKOFF]
    key, old = channel.key, first.state.values[channel.key]
    assert endpoint.epoch == epoch + 1
    assert (reconnected.state.identity.kind, reconnected.state.values[key]) == (IdentityKind.UNVERIFIED, old)
    assert (confirmed.state.identity.kind, confirmed.state.link.kind) == (IdentityKind.CONFIRMED, LinkKind.UP)
    assert confirmed.state.values[key] == pytest.approx(old + 10 * channel.scale)
    identity = {block.start for block in inverter.ctx.profile.identity.blocks}
    assert identity <= {record.request.address for record in made(confirmed, reconnected)}


async def _until(done: Callable[[], object]) -> None:
    """Wait until `done()` holds, at most a few seconds of real time."""
    for _ in range(int(_WAIT_S / 0.005)):
        if done():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never got there")


async def test_an_unload_during_a_write_drains_it_and_then_sends_nothing() -> None:
    """Quiesce latches while the committed write's FC16 waits at the cable: the FC16 lands, the read-back still goes
    out, and the verdict is CONFIRMED and saved; after the latch a poll, a write and an unlock send nothing."""
    async with wired("smg_m2") as (sim, cable, unit):
        inverter, _ = await bring_up(unit, cable, ControlLevel.OWNER, timing=PATIENT)
        cable.held_from = cable.requests + 3                # the write's pre-read (live, config) passes; its FC16 waits
        writing = asyncio.ensure_future(inverter.shell.async_write(write_request(PRIORITY, "sbu", CLOCK)))
        await _until(lambda: cable.holding)
        quiescing = asyncio.ensure_future(inverter.shell.async_quiesce(inverter.ctx.profile.timing.stop_grace_s))
        await _until(lambda: inverter.shell.closing)
        assert sim.writes == [] and inverter.shell.write_active
        cable.release()
        final, result = await quiescing, await writing
        sent = cable.requests
        last = inverter.shell.snapshot
        assert await inverter.shell.async_poll_cycle() is last
        late = await inverter.shell.async_write(write_request("charger_source_priority", "oso", CLOCK))
        unlock = inverter.shell.unlock(PRIORITY, Actor.ADMIN)
        assert cable.requests == sent
    address = inverter.ctx.profile.settings[PRIORITY].at.address
    assert result.verdict == Verdict.CONFIRMED and sim.registers[address] == result.final
    assert [record["verdict"] for record in final["write_log"]] == ["confirmed"]
    assert (late.verdict, late.refusal.reason, unlock.outcome) == (Verdict.REFUSED, RefusalReason.SHUTTING_DOWN,
                                                                   "not_loaded")
