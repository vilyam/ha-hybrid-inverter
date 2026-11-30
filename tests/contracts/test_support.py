"""The shared test support behaves as documented.

The fake clock and the scripted port; the mini profile (its documents pass the loader's rules, and its
register image is a healthy unit); the builders; and the stub installer. The Home Assistant kernel's
own tests are tests/glue/test_stubs_kernel.py.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import sys
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any

import pytest

from tests.support.transports import MODBUS_TCP, RTU_OVER_TCP
from tests.support.transports import SERIAL as SERIAL_LINE
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.canon import SERIAL
from custom_components.hybrid_inverter.core.catalogue import problems
from custom_components.hybrid_inverter.core.effects import Port, PortError
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import location_raw
from custom_components.hybrid_inverter.core.expr import evaluate
from custom_components.hybrid_inverter.core.engine import Block
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, Budget, CounterKind, EffectiveOptions,
                                                          GridPhase, GridState, IdentityKind, IdentityState,
                                                          InstallFacts, LinkKind, LinkState, LockKind, LockState,
                                                          Snapshot, WriteCtx)
from custom_components.hybrid_inverter.core.types import (BatterySource, Cadence, ControlLevel, Instant, Kind,
                                                          LinkError, LocalDay, SupportLevel)
from tests.support import stubkit
from tests.support.builders import (FIXTURES, START, fixture_regs, fixture_replies, make_ctx, make_snapshot,
                                    make_state, make_wctx)
from tests.support.fake_clock import DEFAULT_WALL, FakeClock
from tests.support.fixtures import REGISTER_FIXTURES, TEXT_FIXTURES, identity_of, shipped_catalogue
from tests.support.mini_profile import MINI_DOCUMENTS, MINI_IDENTITY, MINI_PROFILE, MINI_REGISTERS, MINI_SERIAL
from tests.support.scripted_port import Reply, ScriptedPort

# ================================================================ FakeClock

def test_fake_clock_reads_both_clocks_and_local_days() -> None:
    clock = FakeClock(tz=timezone(timedelta(hours=2)))
    assert clock.now() == START == Instant(1000.0, DEFAULT_WALL)
    midnight = datetime(2026, 11, 28, tzinfo=clock.tz).timestamp()
    assert clock.local_day(midnight - 1) == LocalDay("2026-11-27")
    assert clock.local_day(midnight) == LocalDay("2026-11-28")


def test_fake_clock_moves_only_when_told() -> None:
    clock = FakeClock()
    clock.advance(2.5)
    assert clock.now() == Instant(1002.5, DEFAULT_WALL + 2.5)
    clock.set_wall(DEFAULT_WALL - 3600)                   # a wall-clock correction leaves the monotonic clock
    assert clock.now() == Instant(1002.5, DEFAULT_WALL - 3600)
    with pytest.raises(ValueError):
        clock.advance(-1)


async def test_fake_clock_wakes_each_sleeper_at_its_target() -> None:
    clock = FakeClock()
    woke: list[float] = []

    async def sleeper(mono: float) -> None:
        await clock.sleep_until(mono)
        woke.append(clock.now().mono)

    tasks = [asyncio.create_task(sleeper(1003.0)), asyncio.create_task(sleeper(1001.0))]
    await asyncio.sleep(0)
    assert (clock.sleepers, clock.next_wakeup()) == (2, 1001.0)
    clock.advance(0.5)
    await asyncio.sleep(0)
    assert woke == []
    await clock.run_for(5.0)
    assert woke == [1001.0, 1003.0] and clock.now().mono == 1005.5
    assert (clock.sleepers, clock.next_wakeup()) == (0, None)
    await asyncio.gather(*tasks)
    await clock.sleep_until(0.0)                          # a target already passed returns at once


async def test_fake_clock_forgets_a_cancelled_sleeper() -> None:
    clock = FakeClock()
    task = asyncio.create_task(clock.sleep_until(1010.0))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (clock.sleepers, clock.next_wakeup()) == (0, None)


# ================================================================ ScriptedPort

READ = ReadRegisters(10, 1)


async def test_scripted_port_answers_from_its_registers() -> None:
    port = ScriptedPort.from_registers({"10": 7, "11": 8})
    assert Port in ScriptedPort.__mro__ and port.connected
    assert await port.transact(ReadRegisters(10, 3)) == (7, 8, 0)
    assert await port.transact(WriteRegisters(12, (9,))) is None
    assert port.registers[12] == 9
    assert port.requests() == [ReadRegisters(10, 3), WriteRegisters(12, (9,))]
    assert port.writes() == [WriteRegisters(12, (9,))]
    assert [call.outcome for call in port.calls] == ["ok", "ok"]


async def test_scripted_port_plays_its_script_in_order() -> None:
    port = ScriptedPort(registers={10: 7})
    port.script(READ, Reply(value=(1,)), Reply(error=PortError(LinkError.REJECTED, 2)))
    port.fail(READ, LinkError.TIMEOUT, times=2)
    assert await port.transact(READ) == (1,)
    for kind, code in ((LinkError.REJECTED, 2), (LinkError.TIMEOUT, None), (LinkError.TIMEOUT, None)):
        with pytest.raises(PortError) as err:
            await port.transact(READ)
        assert (err.value.kind, err.value.code) == (kind, code)
    assert await port.transact(READ) == (7,)              # the script is used up: the registers answer again
    assert [call.outcome for call in port.calls] == ["ok", "error:rejected", "error:timeout", "error:timeout", "ok"]


async def test_scripted_port_waits_on_the_clock_and_at_a_gate() -> None:
    clock, gate = FakeClock(), asyncio.Event()
    port = ScriptedPort(registers={10: 7}, clock=clock)
    port.script(READ, Reply(delay_s=2.0), Reply(gate=gate))
    delayed = asyncio.create_task(port.transact(READ))
    await asyncio.sleep(0)
    assert not delayed.done()
    await clock.run_for(2.0)
    assert delayed.result() == (7,)
    assert (port.calls[0].started, port.calls[0].ended) == (Instant(1000.0, DEFAULT_WALL),
                                                            Instant(1002.0, DEFAULT_WALL + 2.0))
    held = asyncio.create_task(port.transact(READ))
    await clock.run_for(60.0)
    assert not held.done()
    gate.set()
    assert await held == (7,)


async def test_scripted_port_disconnects_recycles_and_logs_a_cancelled_request() -> None:
    port = ScriptedPort(registers={10: 7})
    port.script(READ, Reply(disconnect=True))
    await port.transact(READ)
    assert not port.connected
    await port.transact(READ)
    assert port.connected and [call.reconnected for call in port.calls] == [False, True]
    await port.recycle()
    assert (port.connected, port.recycles) == (False, 1)
    port.script(READ, Reply(gate=asyncio.Event()))
    task = asyncio.create_task(port.transact(READ))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (port.calls[-1].outcome, port.calls[-1].reconnected) == ("cancelled", True)


async def test_scripted_port_can_be_silent_and_refuses_what_is_not_modbus() -> None:
    port = ScriptedPort(registers={10: 7}, default_error=LinkError.TIMEOUT)
    with pytest.raises(PortError) as silent:
        await port.transact(READ)
    assert silent.value.kind is LinkError.TIMEOUT
    port.script(READ, Reply(value=(5,)))
    assert await port.transact(READ) == (5,)              # a scripted value still answers
    with pytest.raises(PortError) as other:
        await ScriptedPort().transact("not a request")    # type: ignore[arg-type]
    assert other.value.kind is LinkError.UNKNOWN


# ================================================================ MINI_PROFILE

def _span(block: Block) -> range:
    return range(block.start, block.start + block.count)


def _mutable_mappings(value: Any, path: str) -> list[str]:
    """Every mapping reachable from `value` that is not a read-only MappingProxyType."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [m for f in dataclasses.fields(value)
                for m in _mutable_mappings(getattr(value, f.name), f"{path}.{f.name}")]
    if isinstance(value, Mapping):
        own = [] if isinstance(value, MappingProxyType) else [path]
        return own + [m for k, v in value.items() for m in _mutable_mappings(v, f"{path}[{k!r}]")]
    if isinstance(value, (tuple, frozenset)):
        return [m for i, v in enumerate(value) for m in _mutable_mappings(v, f"{path}[{i}]")]
    return []


def test_mini_profile_has_the_planned_shape() -> None:
    p = MINI_PROFILE
    cadences = [b.cadence for b in p.blocks]
    assert (cadences.count(Cadence.LIVE), cadences.count(Cadence.STATUS), cadences.count(Cadence.SETTINGS)) == (2, 1, 1)
    writable = {key: s.write for key, s in p.settings.items() if s.write}
    assert len(writable) == 3 and [key for key, w in writable.items() if w.verified] == ["output_source_priority"]
    assert {p.settings[key].kind for key in writable} == {Kind.ENUM, Kind.NUMBER}
    assert (len(p.rules), len(p.status), p.support, p.engine) == (2, 1, SupportLevel.FULL, "modbus_blocks")
    assert p.grid and p.energy.counters and p.identity.fallbacks


def test_the_mini_documents_pass_every_rule_of_the_loader() -> None:
    """tests/fixtures/profiles builds with no problem (V1-V15, V17), into an immutable profile."""
    assert problems(MINI_DOCUMENTS, EXTENSIONS) == ()
    assert _mutable_mappings(MINI_PROFILE, "MINI_PROFILE") == []


def test_mini_registers_are_a_healthy_unit() -> None:
    p, regs = MINI_PROFILE, MINI_REGISTERS
    assert set(regs) == {a for b in (*p.blocks, *p.identity.blocks, *p.probe_blocks) for a in _span(b)}
    assert all(0 <= word <= 0xFFFF for word in regs.values())
    plan = p.identity
    serial = location_raw(plan.fields[SERIAL].at, regs)
    assert serial == MINI_SERIAL and re.fullmatch(plan.serial_pattern, serial)
    identity = {name: location_raw(f.at, regs) for name, f in plan.fields.items() if name != SERIAL}
    assert identity == dict(MINI_IDENTITY.fields)
    assert plan.accept is None or evaluate(plan.accept, identity)
    assert all(identity[key] in values for key, values in p.match.items())
    assert any(identity[key] for key in plan.empty_fields)
    raw = {spec.key: location_raw(spec.at, regs) for spec in (*p.channels.values(), *p.settings.values())}
    for expr in (*(b.canary for b in p.blocks if b.canary), *(r.expr for r in p.rules),
                 *(m.require for m in p.mode_rules)):
        assert evaluate(expr, raw) is True, expr
    for spec in (*p.channels.values(), *p.settings.values()):
        assert spec.enum is None or raw[spec.key] in dict(p.enums[spec.enum].values), spec.key
        write = getattr(spec, "write", None)
        if write is not None and write.range is not None:
            assert write.range.min <= raw[spec.key] <= write.range.max, spec.key
    bulk = p.settings["bulk_charge_voltage"]
    assert raw[bulk.key] * bulk.scale <= make_ctx(p).options.charge_voltage_max_v   # the default cap allows it


# ================================================================ builders

def test_make_state_puts_every_machine_in_its_initial_state() -> None:
    s = make_state(MINI_PROFILE)
    assert s.link == LinkState(LinkKind.IDLE)
    assert s.identity == IdentityState(IdentityKind.UNVERIFIED, MINI_IDENTITY)
    assert s.blocks == {b.key: BlockState(BlockKind.DUE) for b in MINI_PROFILE.blocks}
    assert {key: c.kind for key, c in s.energy.items()} == {
        c.key: CounterKind.EMPTY for c in MINI_PROFILE.energy.counters}
    assert s.locks == {key: LockState(LockKind.UNLOCKED) for key in
                       ("output_source_priority", "max_ac_charge_current", "bulk_charge_voltage")}
    assert s.grid == GridState(GridPhase.UNKNOWN)
    assert (s.seq, s.values, s.settings, s.status, s.status_baseline, s.identity_values) == (0, {}, {}, {}, False, {})
    assert (s.budget, s.write_log, s.writing, s.requests, s.epoch_seen, s.saved_mono) == (Budget(), (), frozenset(),
                                                                                          (), 0, None)
    assert _mutable_mappings(s, "state") == []


def test_make_state_replaces_fields_and_freezes_what_it_is_given() -> None:
    s = make_state(MINI_PROFILE, seq=3, settings={"bulk_charge_voltage": 284}, writing={"bulk_charge_voltage"},
                   write_log=[])
    assert (s.seq, s.settings, s.writing, s.write_log) == (3, {"bulk_charge_voltage": 284},
                                                          frozenset({"bulk_charge_voltage"}), ())
    assert isinstance(s.settings, MappingProxyType) and s.blocks == make_state(MINI_PROFILE).blocks
    with pytest.raises(TypeError):
        make_state(MINI_PROFILE, no_such_field=1)


@pytest.mark.parametrize("transport, timeout, poll, write, gap", [     # a write pre-reads the live and config blocks
    (SERIAL_LINE.kind, 1.5, 4.0, 9.5, 20.0),
    (RTU_OVER_TCP.kind, 2.5, 5.0, 12.5, 24.0),
    (MODBUS_TCP.kind, 2.5, 15.0, 22.5, 44.0),              # both budgets hold the 10-s TCP open
])
def test_make_ctx_derives_the_timing(transport: str, timeout: float, poll: float, write: float,
                                     gap: float) -> None:
    ctx = make_ctx(MINI_PROFILE, transport)
    assert (ctx.link_timeout_s, ctx.quiet_s, ctx.poll_budget_s, ctx.write_budget_s, ctx.max_gap_s) == (
        timeout, timeout, poll, write, gap)
    assert make_ctx(MINI_PROFILE, transport, live_interval_s=60).max_gap_s == gap + 55
    timing = dataclasses.replace(MINI_PROFILE.timing, quiet_after_failure_s=3.0)
    assert make_ctx(dataclasses.replace(MINI_PROFILE, timing=timing), transport).quiet_s == 3.0


def test_make_ctx_starts_from_the_option_defaults() -> None:
    ctx = make_ctx(MINI_PROFILE)
    assert ctx.options == EffectiveOptions(
        control=ControlLevel.MONITOR, allow_automations=False, live_interval_s=5, settings_interval_s=60,
        write_min_interval_s=60, write_daily_limit=20, battery_source=BatterySource.BATTERY_POWER,
        battery_inverted=False, deadband_w=20.0, charge_voltage_max_v=28.8, charge_current_max_a=None,
        grid_window_v=None, loss_samples=2, restore_after_s=30.0, ignored_warnings=frozenset())
    assert (ctx.profile, ctx.support, ctx.serial, ctx.tz) == (MINI_PROFILE, SupportLevel.FULL, MINI_SERIAL,
                                                              timezone.utc)
    assert _mutable_mappings(ctx.options, "options") == []


def test_make_ctx_applies_options_and_facts() -> None:
    ctx = make_ctx(MINI_PROFILE, facts=InstallFacts(has_pv=False), control=ControlLevel.EXPERT,
                   battery_source=BatterySource.VOLTAGE_X_CURRENT)
    assert (ctx.options.control, ctx.options.battery_source, ctx.options.deadband_w) == (
        ControlLevel.EXPERT, BatterySource.VOLTAGE_X_CURRENT, 20.0)         # the deadband the entry was created with
    assert ctx.options.ignored_warnings == frozenset({"pv_low_voltage"})
    assert make_ctx(MINI_PROFILE, ignored_warnings={"overload"}).options.ignored_warnings == frozenset({"overload"})
    no_hardware = dataclasses.replace(MINI_PROFILE, hardware=None)
    assert make_ctx(no_hardware).options.charge_voltage_max_v is None
    family = dataclasses.replace(MINI_PROFILE, model_id=None, support=None)
    assert make_ctx(family).support == SupportLevel.MONITOR                 # a family view: its first fallback
    assert make_ctx(family, support=SupportLevel.UNSUPPORTED).support == SupportLevel.UNSUPPORTED
    with pytest.raises(TypeError):
        make_ctx(MINI_PROFILE, no_such_option=1)


def test_make_snapshot_and_make_wctx() -> None:
    state, ctx = make_state(MINI_PROFILE), make_ctx(MINI_PROFILE)
    assert make_snapshot(state) == Snapshot(state, (), START, LocalDay("2026-11-27"))
    later, day = Instant(2000.0, DEFAULT_WALL + 86400), LocalDay("2026-11-28")
    assert make_snapshot(state, later) == Snapshot(state, (), later, day)
    assert make_wctx(state, ctx) == WriteCtx(state, ctx, START, False, state.epoch_seen)
    assert make_wctx(state, ctx, later, closing=True, epoch=3) == WriteCtx(state, ctx, later, True, 3)


@pytest.mark.parametrize("name", REGISTER_FIXTURES)
def test_fixture_regs_loads_every_register_fixture(name: str) -> None:
    """A fixture is a register image that one family reads as a valid identity, its serial in the family's pattern."""
    regs = fixture_regs(name)
    assert regs and all(isinstance(address, int) and 0 <= word <= 0xFFFF for address, word in regs.items())
    read = identity_of(name)
    assert read is not None, f"no family reads {name} as an identity"
    assert re.fullmatch(shipped_catalogue().families[read[0]].identity.serial_pattern, read[1].serial)


@pytest.mark.parametrize("name", TEXT_FIXTURES)
def test_fixture_replies_loads_every_text_fixture(name: str) -> None:
    """A text fixture holds each command's reply as a list of texts, and one family reads it as a valid identity, its
    serial in the family's pattern."""
    replies = fixture_replies(name)
    assert replies and all(isinstance(fields, list) and all(isinstance(field, str) for field in fields)
                           for fields in replies.values())
    read = identity_of(name)
    assert read is not None, f"no family reads {name} as an identity"
    assert re.fullmatch(shipped_catalogue().families[read[0]].identity.serial_pattern, read[1].serial)


def test_every_oracle_names_a_register_fixture() -> None:
    assert {"smg_m1", "smg_m2", "cvte_6k5"} <= set(REGISTER_FIXTURES)
    for path in sorted(FIXTURES.glob("*.sim.json")):
        oracle = json.loads(path.read_text(encoding="utf-8"))
        assert oracle["fixture"] == path.name.removesuffix(".sim.json") and oracle["fixture"] in REGISTER_FIXTURES


# ================================================================ stubkit

PROBE = "stubkit_probe"


@pytest.fixture
def clean_stubkit(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """stubkit with empty registries and no Home Assistant; nothing of the probe stays in sys.modules."""
    monkeypatch.setattr(stubkit, "_defined", {})
    monkeypatch.setattr(stubkit, "_implicit", set())
    monkeypatch.setattr(stubkit, "_origins", set())
    monkeypatch.setattr(stubkit, "real_homeassistant", lambda: False)
    yield
    for name in [name for name in sys.modules if name.split(".")[0] == PROBE]:
        del sys.modules[name]


def test_stubkit_install_refuses_a_module_defined_twice(clean_stubkit: None) -> None:
    stubkit.install([stubkit.module(f"{PROBE}.helpers.thing", value=1)], origin="kernel")
    assert sys.modules[PROBE].helpers.thing.value == 1            # the parents exist and are bound
    stubkit.install([stubkit.module(f"{PROBE}.helpers", other=2)], origin="runtime")   # an implicit parent, once
    assert sys.modules[f"{PROBE}.helpers"].thing.value == 1 and stubkit.installed("runtime")
    with pytest.raises(stubkit.StubConflict, match="defined by kernel and again by flows"):
        stubkit.install([stubkit.module(f"{PROBE}.helpers.thing")], origin="flows")
    with pytest.raises(stubkit.StubConflict, match="already imported"):
        stubkit.install([stubkit.module("json")], origin="flows")
    assert not stubkit.installed("flows")
