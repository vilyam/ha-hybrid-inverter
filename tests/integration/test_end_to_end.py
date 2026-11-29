"""The real core and shell composed as setup composes them, on an in-memory Modbus unit and simulated time.

The harness at the top is the end-to-end composition, shared with the wire suite (`test_wire_end_to_end.py`); it
needs no Home Assistant:
- `probe` is the config flow's probe: each family's identity group in probe order, reads only, over the shell's
  `run_sequence`, decided by `core.flow.probe_outcome`;
- `new_entry` is what the flow stores for a probed unit: the entry data and every option, at a control level;
- `compose` is what setup builds from an entry and its Store: the pinned profile, the context, the bootstrap
  state and a `DeviceShell` running `CORE_OPS` on a `UnitPort`;
- `Sink` stands for the coordinator: it keeps what the shell publishes, logs and saves.

The tests below run each fixture (`tests/fixtures/<name>.json` in a `MockModbusUnit`) on a `FakeClock`: the probe,
polls and decoding, energy over simulated time, a grid outage and its return, Model 2's write paths at the expert
level (CONFIRMED, MISMATCH, UNCONFIRMED), a lock and its unlock, and a reload in the middle of a write.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import timezone
from functools import partial
from typing import Any

import pytest
from modbus_connection import ModbusTimeoutError, ModbusUnit
from modbus_connection.mock import MockModbusConnection, MockModbusUnit, WriteEvent

from custom_components.hybrid_inverter.extensions import TRANSPORTS
from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.transports.ha_modbus import SerialLink
from custom_components.hybrid_inverter.core.budget import writes_today
from custom_components.hybrid_inverter.core.catalogue import profile_of
from custom_components.hybrid_inverter.core.effects import Clock, Decoded, TxOk
from custom_components.hybrid_inverter.core.energy import source_power
from custom_components.hybrid_inverter.extensions import ENGINES
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS
from custom_components.hybrid_inverter.core.entities import build_specs, is_available, value
from custom_components.hybrid_inverter.core.entry import entry_data, link_timing, make_ctx, parse_entry
from custom_components.hybrid_inverter.core.flow import ProbeOutcome, probe_outcome
from custom_components.hybrid_inverter.core.guard import encode
from custom_components.hybrid_inverter.core.identity import classify, resolve_pinned
from custom_components.hybrid_inverter.core.keys import OPT_CONTROL_LEVEL
from custom_components.hybrid_inverter.core.ops import CORE_OPS
from custom_components.hybrid_inverter.core.options import defaults, effective
from custom_components.hybrid_inverter.core.persist import bootstrap, from_json
from custom_components.hybrid_inverter.core.persist import Persisted
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile
from custom_components.hybrid_inverter.core.specs import EntitySpec
from custom_components.hybrid_inverter.core.state import (Ctx, IdentityKind, InstallFacts, LinkKind, LockKind,
                                                          ReadingKind, Snapshot, WriteRequest, WriteResult)
from custom_components.hybrid_inverter.core.types import (Actor, ControlLevel, LockReason, RefusalReason, SupportLevel,
                                                          Value, Verdict)
from custom_components.hybrid_inverter.shell.device import DeviceShell
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence
from custom_components.hybrid_inverter.transports.ha_modbus import UnitPort
from tests.conformance.test_kit import accepted
from tests.support.builders import fixture_regs
from tests.support.fake_clock import FakeClock
from tests.support.fixtures import shipped_catalogue

CATALOGUE = shipped_catalogue()
# the fixture of each unit -> what the probe finds: (family, profile, support)
UNITS: Mapping[str, tuple[str, str, SupportLevel]] = {
    "smg_m1": ("smg_classic_v1", "anl_4200t_24l_w", SupportLevel.FULL),
    "smg_m2": ("smg_classic_v1", "anj_4000w_24v_p1", SupportLevel.FULL),
    "cvte_6k5": ("cvte_3ku_v1", "cvte_3ku_6k5", SupportLevel.EXPERIMENTAL),
}
PRIORITY = "output_source_priority"           # Model 2: a verified setting of the control tier, a select


# ================================================================ the composition (shared with the wire suite)

class Sink:
    """The coordinator's side of the shell: every snapshot published out of a poll, every log code, the last save."""

    def __init__(self) -> None:
        self.published: list[Snapshot] = []
        self.logs: list[str] = []
        self.saved: Persisted | None = None

    def publish(self, snapshot: Snapshot) -> None:
        """Keep a snapshot the shell published."""
        self.published.append(snapshot)

    def log(self, level: str, code: str, params: Mapping[str, Any]) -> None:
        """Keep a log line's code."""
        self.logs.append(code)

    def save(self, data_func: Callable[[], Persisted]) -> None:
        """Run the save at once, as the Store's 0-s delayed save does next."""
        self.saved = data_func()


async def probe(unit: ModbusUnit, link: Link, clock: Clock, endpoint: EndpointRecord, *,
                timing: tuple[float, float] | None = None) -> ProbeOutcome:
    """The config flow's probe: each family's identity group in probe order, reads only, until one reads VALID."""
    found = []
    families = sorted((f for f in CATALOGUE.families.values() if link.transport in f.transports),
                      key=lambda family: family.probe_order)
    for family in families:
        engine = ENGINES[family.engine]
        plan = engine.plan(family, tuple(block.key for block in family.identity.blocks))
        timeout_s, spacing_s = timing or link_timing(family, link.transport)
        quiet_s = family.timing.quiet_after_failure_s
        results = await run_sequence(UnitPort(unit, timeout_s=timeout_s, spacing_s=spacing_s), plan, clock,
                                     quiet_s=timeout_s if quiet_s is None else quiet_s, endpoint=endpoint,
                                     plausible=partial(engine.plausible, family))
        replies = {result.key: result.response for result in results if isinstance(result, TxOk)}
        reading = classify(replies, family, MODBUS_BLOCKS) if len(replies) == len(plan) else None
        found.append((family.id, results, reading))
        if reading is not None and reading.kind == ReadingKind.VALID:
            break
    return probe_outcome(found, CATALOGUE, TRANSPORTS[link.transport], frozenset())


@dataclass(frozen=True)
class Entry:
    """A config entry as the flow creates it: its data, every option, and the serial (its unique id)."""

    data: Mapping[str, Any]
    options: Mapping[str, Any]
    serial: str


def new_entry(outcome: ProbeOutcome, link: Link, level: ControlLevel, *, has_pv: bool = True,
              catalogue: Catalogue = CATALOGUE) -> Entry:
    """The entry of a probed unit: the pins, the identity and every option of a new entry, at `level`."""
    assert outcome.identity is not None and outcome.resolution is not None and outcome.family_id is not None, outcome
    facts = InstallFacts(has_pv)
    profile_id = outcome.resolution.profile_id
    profile = profile_of(catalogue, profile_id or outcome.family_id)
    assert profile is not None
    return Entry(entry_data(link, TRANSPORTS[link.transport], outcome.identity, outcome.family_id, profile_id, facts),
                 {**defaults(profile, facts), OPT_CONTROL_LEVEL: str(level)}, outcome.identity.serial)


@dataclass(frozen=True)
class Inverter:
    """One loaded entry: its context, its shell, the sink the shell's effects land in, and the entry's facts."""

    ctx: Ctx
    shell: DeviceShell
    sink: Sink
    facts: InstallFacts


def _spawn(coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
    return asyncio.get_running_loop().create_task(coro, name=name)


def compose(entry: Entry, unit: ModbusUnit, clock: Clock, endpoint: EndpointRecord, *,
            stored: Persisted | None = None, timing: tuple[float, float] | None = None,
            catalogue: Catalogue = CATALOGUE) -> Inverter:
    """Set an entry up as setup does, without Home Assistant; `stored` is the Store content, through JSON."""
    view = parse_entry(entry.data, entry.serial, TRANSPORTS)
    resolution = resolve_pinned(catalogue, view.family_id, view.profile_id, view.identity)
    assert resolution is not None
    profile = profile_of(catalogue, resolution.profile_id or view.family_id)
    assert profile is not None
    timing = timing or link_timing(profile, view.link.transport)
    ctx = make_ctx(profile, ENGINES[profile.engine], resolution.support, view, effective(entry.options, profile),
                   timing, timezone.utc, TRANSPORTS[view.link.transport])
    now = clock.now()
    loaded = None if stored is None else from_json(json.loads(json.dumps(stored)))
    state = bootstrap(loaded, ctx, view.identity, now, clock.local_day(now.wall))
    sink = Sink()
    shell = DeviceShell(ops=CORE_OPS, ctx=ctx, port=UnitPort(unit, timeout_s=timing[0], spacing_s=timing[1]),
                        clock=clock, sink=sink, initial=state, spawn=_spawn, endpoint=endpoint)
    return Inverter(ctx, shell, sink, view.facts)


def write_request(key: str, value_: float | int | str | bool, clock: Clock, *, actor: Actor = Actor.ADMIN
                  ) -> WriteRequest:
    """A control entity's write request, as the glue builds it."""
    return WriteRequest(f"test-{key}", key, value_, actor, None, clock.now())


def decoded(profile: Profile, fixture: str) -> Decoded:
    """What the engine decodes from every block of a fixture's register image."""
    words = fixture_regs(fixture)
    responses = {block.key: tuple(words.get(block.start + i, 0) for i in range(block.count))
                 for block in profile.blocks}
    return ENGINES[profile.engine].decode(profile, responses)


def rendered(inverter: Inverter, snap: Snapshot) -> dict[str, tuple[EntitySpec, Value]]:
    """Every entity of the entry's level that is available on the snapshot, with its state."""
    ctx = inverter.ctx
    specs = build_specs(ctx.profile, ctx.support, ctx.options.control, inverter.facts)
    return {f"{spec.platform}.{spec.key}": (spec, value(spec, snap, ctx)) for spec in specs
            if is_available(spec, snap, ctx)}


# ================================================================ the in-memory bench

LINK = SerialLink(1, port="/dev/ttyUSB0")
MIDNIGHT = 1_795_824_000.0               # 2026-11-28 00:00 UTC, 14 h after the fake clock's default start
_IDLE_ROUNDS = 100                       # loop rounds without progress before the fake clock moves


@dataclass(frozen=True)
class Bench:
    """A fixture's unit on the bench: the in-memory unit, the fake clock, the endpoint, the entry and its runtime."""

    unit: MockModbusUnit
    clock: FakeClock
    endpoint: EndpointRecord
    entry: Entry
    inverter: Inverter

    @property
    def ctx(self) -> Ctx:
        """The runtime's context."""
        return self.inverter.ctx

    @property
    def shell(self) -> DeviceShell:
        """The runtime's shell."""
        return self.inverter.shell


async def bench(fixture: str, level: ControlLevel = ControlLevel.MONITOR, *, clock: FakeClock | None = None) -> Bench:
    """Probe the fixture's unit and set its entry up at `level`."""
    unit = MockModbusConnection().for_unit(LINK.device_id)
    unit.load_raw({"holding": fixture_regs(fixture)})
    clock, endpoint = clock or FakeClock(), EndpointRecord()
    entry = new_entry(await probe(unit, LINK, clock, endpoint), LINK, level)
    return Bench(unit, clock, endpoint, entry, compose(entry, unit, clock, endpoint))


async def run[T](clock: FakeClock, awaitable: Awaitable[T], *, limit_s: float = 120.0) -> T:
    """Await, moving the fake clock to the next sleeper's wake-up only when nothing else runs."""
    task = asyncio.ensure_future(awaitable)
    start, idle = clock.mono, 0
    while not task.done():
        await asyncio.sleep(0)
        idle += 1
        if idle >= _IDLE_ROUNDS and (wakeup := clock.next_wakeup()) is not None:
            assert wakeup - start <= limit_s, f"still running after {limit_s} s of fake time"
            clock.advance(max(0.0, wakeup - clock.mono))
            idle = 0
        assert idle < 100 * _IDLE_ROUNDS, "stuck: nothing runs and nothing waits for the clock"
    return task.result()


async def poll(b: Bench, times: int = 1, *, then_s: float | None = None) -> Snapshot:
    """Run `times` poll cycles, the clock moving one live interval (or `then_s`) after each; the last snapshot."""
    for _ in range(times):
        snap = await run(b.clock, b.shell.async_poll_cycle())
        b.clock.advance(b.ctx.options.live_interval_s if then_s is None else then_s)
    return snap


async def write(b: Bench, key: str, value_: float | int | str | bool) -> WriteResult:
    """An admin's write through the shell, the clock running."""
    return await run(b.clock, b.shell.async_write(write_request(key, value_, b.clock)))


def raw_of(b: Bench, key: str, value_: float | int | str | bool) -> int:
    """The raw a setting's value writes."""
    return encode(b.ctx.profile.settings[key], value_, b.ctx.profile.enums)


def keep_old_value(b: Bench, key: str) -> Callable[[], None]:
    """The inverter acks every FC16 to `key` but keeps its old value; the returned function ends that."""
    address = b.ctx.profile.settings[key].at.address
    old = b.unit.holding[address]

    def undo(event: WriteEvent) -> None:
        if event.address == address:
            b.unit.holding[address] = old
    return b.unit.on_write(undo)


def silent_after_writes(b: Bench, key: str) -> None:
    """The inverter applies an FC16 to `key`, then its containing block never answers again."""
    block = next(block for block in b.ctx.profile.blocks if block.key == b.ctx.profile.settings[key].block)
    b.unit.on_write(lambda event: b.unit.fail_read(block.start, ModbusTimeoutError("silent")))


def hang_reads_after_writes(b: Bench) -> Callable[[], None]:
    """After the next FC16 every read waits forever; the returned function lets reads answer again."""
    read = b.unit.read_holding_registers
    released = asyncio.Event()

    async def hung(address: int, count: int) -> list[int]:
        await released.wait()
        return await read(address, count)

    def hang(event: WriteEvent) -> None:
        b.unit.read_holding_registers = hung        # type: ignore[method-assign]

    stop = b.unit.on_write(hang)

    def release() -> None:
        stop()
        b.unit.read_holding_registers = read        # type: ignore[method-assign]
        released.set()
    return release


async def settled(done: Callable[[], bool], *, rounds: int = 1_000) -> None:
    """Let the loop run, the clock standing still, until `done()` holds."""
    for _ in range(rounds):
        if done():
            return
        await asyncio.sleep(0)
    raise AssertionError("not reached without the clock moving")


def events(snapshots: list[Snapshot], entity_key: str) -> list[str]:
    """The event types the snapshots carry for one event entity."""
    return [e.event_type for snap in snapshots for e in snap.events if e.entity_key == entity_key]


# ================================================================ probe, polls and decoding

@pytest.mark.parametrize("fixture", UNITS)
async def test_the_probe_finds_the_unit_and_polls_read_every_block(fixture: str) -> None:
    """Each fixture resolves to its profile; four polls confirm it and read every block as the fixture holds it."""
    b = await bench(fixture)
    assert (b.ctx.profile.family_id, b.ctx.profile.id, b.ctx.support) == UNITS[fixture]
    snap = await poll(b, times=4)
    state = snap.state
    assert (state.identity.kind, state.link.kind) == (IdentityKind.CONFIRMED, LinkKind.UP)
    assert all(block.ok_mono is not None for block in state.blocks.values()), dict(state.blocks)
    image = decoded(b.ctx.profile, fixture)
    assert (dict(state.values), dict(state.settings), dict(state.status)) == (
        dict(image.values), dict(image.settings), dict(image.status))
    assert b.shell.snapshot is snap and b.inverter.sink.published == []       # a poll publishes nothing itself


@pytest.mark.parametrize("fixture", UNITS)
async def test_every_entity_renders_and_the_default_ones_are_available(fixture: str) -> None:
    """After four polls every default-enabled entity is available, and every state is one HA accepts."""
    b = await bench(fixture)
    snap = await poll(b, times=4)
    shown = rendered(b.inverter, snap)
    specs = build_specs(b.ctx.profile, b.ctx.support, b.ctx.options.control, b.inverter.facts)
    assert {f"{s.platform}.{s.key}" for s in specs if s.enabled_default} <= set(shown)
    assert [name for name, (spec, state) in shown.items() if not accepted(spec, state)] == []


async def test_a_monitor_entry_writes_nothing() -> None:
    """At the monitor level a write is refused on arrival: no request, no record, no event."""
    b = await bench("smg_m2")
    await poll(b, times=4)
    requests = len(b.unit.read_events)
    result = await write(b, PRIORITY, "sbu")
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, RefusalReason.CONTROL_LEVEL)
    assert len(b.unit.read_events) == requests and b.shell.snapshot.state.write_log == ()
    assert b.inverter.sink.published == []


# ================================================================ energy over simulated time

def _powers(b: Bench, snap: Snapshot) -> dict[str, float]:
    energy = b.ctx.profile.energy
    return {c.key: source_power(c, snap.state.values, energy, b.ctx.options) for c in energy.counters}


def _totals(snap: Snapshot) -> dict[str, float]:
    return {key: counter.total_kwh for key, counter in snap.state.energy.items()}


@pytest.mark.parametrize("fixture", UNITS)
async def test_energy_is_the_source_power_over_the_polled_time(fixture: str) -> None:
    """Ten minutes of polls every 5 s: each total is its source power times 600 s (the first sample primes)."""
    b = await bench(fixture)
    snap = await poll(b, times=121)
    powers = _powers(b, snap)
    assert any(powers.values()), powers
    assert _totals(snap) == pytest.approx({key: power * 600 / 3.6e6 for key, power in powers.items()})


async def test_a_gap_is_never_integrated() -> None:
    """A poll later than the gap allows adds nothing and is counted; the next one integrates again."""
    b = await bench("smg_m1")
    snap = await poll(b, times=3)
    before, powers = _totals(snap), _powers(b, snap)
    b.clock.advance(b.ctx.max_gap_s)
    snap = await poll(b)
    assert _totals(snap) == before
    assert {key: counter.skipped_gaps for key, counter in snap.state.energy.items()} == dict.fromkeys(powers, 1)
    snap = await poll(b)
    assert _totals(snap) == pytest.approx({key: before[key] + p * 5 / 3.6e6 for key, p in powers.items()})


async def test_the_daily_counters_start_again_at_local_midnight() -> None:
    """A day's counter restarts at the first sample of the new day; the totals go on."""
    b = await bench("smg_m1", clock=FakeClock(wall=MIDNIGHT - 30))
    snap = await poll(b, times=6)                       # the last sample before midnight is at -5 s
    evening = _totals(snap)
    snap = await poll(b, times=6)
    assert {key: c.today_kwh for key, c in snap.state.energy.items()} == pytest.approx(
        {key: total - evening[key] for key, total in _totals(snap).items()})
    assert all(c.day_key == "2026-11-28" for c in snap.state.energy.values())


async def test_an_energy_reset_starts_the_chosen_counters_from_zero() -> None:
    """The reset action zeroes the chosen totals, saves and publishes once; integration then starts again."""
    b = await bench("smg_m1")
    await poll(b, times=10)
    chosen = "output_energy"
    result = b.shell.reset_energy(frozenset({chosen}))
    state = b.shell.snapshot.state
    assert (result.outcome, dict(result.placeholders)) == ("ok", {"count": "1"})
    assert state.energy[chosen].total_kwh == 0.0 and state.energy["grid_import_energy"].total_kwh > 0
    assert len(b.inverter.sink.published) == 1 and b.inverter.sink.saved is not None
    snap = await poll(b, times=3)                       # primes, then two intervals
    assert snap.state.energy[chosen].total_kwh == pytest.approx(_powers(b, snap)[chosen] * 10 / 3.6e6)


# ================================================================ grid loss and return

@pytest.mark.parametrize("fixture", UNITS)
async def test_a_grid_outage_and_its_return_fire_one_event_each(fixture: str) -> None:
    """The grid voltage drops to 0 and comes back: `lost` after the loss samples, `restored` after the hold."""
    b = await bench(fixture)
    channel = b.ctx.profile.channels[b.ctx.profile.grid.voltage]
    normal = b.unit.holding[channel.at.address]
    seen = [await poll(b) for _ in range(3)]
    grid = next(spec for spec in build_specs(b.ctx.profile, b.ctx.support, b.ctx.options.control, b.inverter.facts)
                if spec.key == "grid")
    assert value(grid, seen[-1], b.ctx) is True
    b.unit.holding[channel.at.address] = 0
    seen += [await poll(b) for _ in range(b.ctx.options.loss_samples)]
    assert events(seen, "grid_event") == ["lost"] and value(grid, seen[-1], b.ctx) is False
    b.unit.holding[channel.at.address] = normal
    returning = int(b.ctx.options.restore_after_s // b.ctx.options.live_interval_s) + 2
    seen += [await poll(b) for _ in range(returning)]
    assert events(seen, "grid_event") == ["lost", "restored"] and value(grid, seen[-1], b.ctx) is True


# ================================================================ Model 2's write paths at the expert level

async def _model_2_at_expert() -> Bench:
    b = await bench("smg_m2", ControlLevel.EXPERT)
    await poll(b, times=4)
    return b


async def test_a_confirmed_write() -> None:
    """One FC16, read back as written: CONFIRMED, one setting_change, the budget used once, the state updated."""
    b = await _model_2_at_expert()
    sent: list[WriteEvent] = []
    b.unit.on_write(sent.append)
    result = await write(b, PRIORITY, "sbu")
    raw, address = raw_of(b, PRIORITY, "sbu"), b.ctx.profile.settings[PRIORITY].at.address
    assert (result.verdict, result.old, result.final) == (Verdict.CONFIRMED, 0, raw)
    assert [(e.address, e.values, e.function_code) for e in sent] == [(address, [raw], 0x10)]
    published = b.inverter.sink.published
    assert len(published) == 1 and [(e.entity_key, e.event_type) for e in published[0].events] == [
        ("setting_change", "confirmed")]
    state = b.shell.snapshot.state
    assert state.settings[PRIORITY] == raw and state.locks[PRIORITY].kind == LockKind.UNLOCKED
    assert writes_today(state.budget, b.clock.now()) == 1 and [r.verdict for r in state.write_log] == [
        Verdict.CONFIRMED]
    assert b.inverter.sink.saved is not None and b.inverter.sink.saved["write_log"][-1]["verdict"] == "confirmed"


async def test_a_mismatch_locks_the_setting_until_the_owner_unlocks_it() -> None:
    """The inverter keeps its old value: MISMATCH and a lock; refused while locked; unlocked, the next write lands."""
    b = await _model_2_at_expert()
    repaired = keep_old_value(b, PRIORITY)
    result = await write(b, PRIORITY, "sbu")
    raw = raw_of(b, PRIORITY, "sbu")
    assert (result.verdict, result.final) == (Verdict.MISMATCH, 0)
    lock = b.shell.snapshot.state.locks[PRIORITY]
    assert (lock.kind, lock.reason, lock.requested, lock.observed) == (LockKind.LOCKED, LockReason.MISMATCH, raw, 0)
    assert b.inverter.sink.saved["locks"][PRIORITY]["reason"] == "mismatch"
    refused = await write(b, PRIORITY, "sbu")
    assert (refused.verdict, refused.refusal.reason) == (Verdict.REFUSED, RefusalReason.LOCKED)
    assert [r.verdict for r in b.shell.snapshot.state.write_log] == [Verdict.MISMATCH]   # refused on arrival
    unlocked = b.shell.unlock(PRIORITY, Actor.ADMIN)
    assert unlocked.outcome == "ok" and b.shell.snapshot.state.locks[PRIORITY].kind == LockKind.UNLOCKED
    assert PRIORITY not in b.inverter.sink.saved["locks"] and "setting_unlocked" in b.inverter.sink.logs
    repaired()                                          # the owner checked the unit: it keeps values again
    b.clock.advance(b.ctx.options.write_min_interval_s)
    await poll(b)
    assert (await write(b, PRIORITY, "sbu")).verdict == Verdict.CONFIRMED


async def test_a_write_without_a_read_back_is_unconfirmed_and_locks() -> None:
    """The FC16 lands but the block never answers again: UNCONFIRMED, and the setting locks."""
    b = await _model_2_at_expert()
    silent_after_writes(b, PRIORITY)
    result = await write(b, PRIORITY, "sbu")
    assert (result.verdict, result.final) == (Verdict.UNCONFIRMED, None)
    address = b.ctx.profile.settings[PRIORITY].at.address
    assert b.unit.holding[address] == raw_of(b, PRIORITY, "sbu")        # it did land: only the proof is missing
    lock = b.shell.snapshot.state.locks[PRIORITY]
    assert (lock.kind, lock.reason) == (LockKind.LOCKED, LockReason.UNCONFIRMED)
    assert [(e.entity_key, e.event_type) for e in b.inverter.sink.published[-1].events] == [
        ("setting_change", "unconfirmed")]


# ================================================================ a reload in the middle of a write

async def _write_sent(b: Bench, key: str, value_: str) -> tuple[asyncio.Future[WriteResult], float]:
    """A write whose FC16 has just been sent and which now waits for its read-back; when the FC16 went out."""
    sent: list[float] = []
    stop = b.unit.on_write(lambda event: sent.append(b.clock.mono))
    task = asyncio.ensure_future(b.shell.async_write(write_request(key, value_, b.clock)))
    await settled(lambda: bool(sent))
    stop()
    assert b.shell.write_active and not task.done()
    return task, sent[0]


def _reloaded(b: Bench, final: Persisted) -> Bench:
    """The entry set up again on the same unit and endpoint record, from the unload's final save."""
    return Bench(b.unit, b.clock, b.endpoint, b.entry, compose(b.entry, b.unit, b.clock, b.endpoint, stored=final))


async def test_a_reload_drains_the_write_and_the_new_runtime_keeps_its_record() -> None:
    """The unload's quiesce lets the write finish; the reloaded runtime has its record, budget and spacing."""
    b = await _model_2_at_expert()
    task, first = await _write_sent(b, PRIORITY, "sbu")
    final = await run(b.clock, b.shell.async_quiesce(b.ctx.profile.timing.stop_grace_s))
    assert task.done() and task.result().verdict == Verdict.CONFIRMED
    assert [record["verdict"] for record in final["write_log"]] == ["confirmed"]
    again = _reloaded(b, final)
    state = again.shell.snapshot.state
    assert [r.verdict for r in state.write_log] == [Verdict.CONFIRMED]
    assert writes_today(state.budget, b.clock.now()) == 1
    await poll(again, then_s=0.0)
    sent: list[float] = []
    b.unit.on_write(lambda event: sent.append(b.clock.mono))
    assert (await write(again, "charger_source_priority", "oso")).verdict == Verdict.CONFIRMED
    assert sent[0] - first >= b.ctx.profile.timing.write_spacing_s           # the spacing outlived the reload


async def test_a_reload_past_the_grace_ends_the_write_unconfirmed_and_the_lock_survives() -> None:
    """A read-back that never comes: quiesce cancels the write after the grace; UNCONFIRMED and its lock are saved
    and restored, so the reloaded runtime refuses the setting until it is unlocked."""
    b = await _model_2_at_expert()
    release = hang_reads_after_writes(b)
    task, _ = await _write_sent(b, PRIORITY, "sbu")
    final = await run(b.clock, b.shell.async_quiesce(b.ctx.profile.timing.stop_grace_s))
    assert task.result().verdict == Verdict.UNCONFIRMED
    assert final["locks"][PRIORITY]["reason"] == "unconfirmed"
    release()
    again = _reloaded(b, final)
    await poll(again, times=2)
    assert again.shell.snapshot.state.locks[PRIORITY].reason == LockReason.UNCONFIRMED
    refused = await write(again, PRIORITY, "sol")
    assert (refused.verdict, refused.refusal.reason) == (Verdict.REFUSED, RefusalReason.LOCKED)
