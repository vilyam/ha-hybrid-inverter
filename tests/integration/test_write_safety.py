"""Write safety end to end, on the real core and shell (the bench of `test_end_to_end.py`).

- Link sessions: a write, a read action and a poll never act on a device reached through a reconnect before the
  identity group has read it in that session; the FC16 and its read-backs go out in the session the pre-read was
  judged in, or not at all.
- Mode rules are judged on a read under the device lock: the pre-read reads the live block of `fault_mode` too.
- A committed write that a bug ends is in the write log and spends the budget and the spacing.
"""
from __future__ import annotations

from dataclasses import replace

import tests.integration.test_end_to_end as e2e
from custom_components.hybrid_inverter.core.budget import writes_today
from custom_components.hybrid_inverter.core.keys import OPT_LIVE_INTERVAL_S
from custom_components.hybrid_inverter.core.ops import CORE_OPS
from custom_components.hybrid_inverter.core.state import IdentityKind
from custom_components.hybrid_inverter.core.types import (ActionKind, ControlLevel, LockReason, RefusalReason,
                                                          Verdict)
from tests.integration.test_end_to_end import PRIORITY, Bench, bench, compose, poll, raw_of, run, write

_SERIAL_LAST_WORD = 192          # the last word of the ascii serial (186..197) of the smg_m2 fixture
_ID_BLOCKS = {171, 184, 186, 643}
_MODE, _FAULT = 201, 6           # the SMG mode channel in the live block, and its fault raw
_OTHER_UNIT = 0x3033             # serial ...02 -> ...03: another inverter of the same model


async def _confirmed() -> Bench:
    b = await bench("smg_m2", ControlLevel.OWNER)
    assert (await poll(b, times=4)).state.identity.kind == IdentityKind.CONFIRMED
    return b


def _swap_unit(b: Bench) -> None:
    """The link drops; when it comes back, the same address reaches another unit of the same model."""
    b.unit.holding[_SERIAL_LAST_WORD] = _OTHER_UNIT
    b.unit._conn.simulate_connection_lost()


def _sent(b: Bench) -> list[int]:
    sent: list[int] = []
    b.unit.on_write(lambda event: sent.append(event.address))
    return sent


# ---------------------------------------------------------------- link sessions

async def test_a_write_after_a_reconnect_is_refused_until_the_identity_is_read_again() -> None:
    """The pre-read opens the new session, so the write is refused on identity; the polls then find the other unit."""
    b = await _confirmed()
    epoch, sent = b.endpoint.epoch, _sent(b)
    _swap_unit(b)
    reads = len(b.unit.read_events)
    result = await write(b, PRIORITY, "sbu")
    assert b.endpoint.epoch == epoch + 1                                    # the pre-read reconnected
    assert not {event.address for event in b.unit.read_events[reads:]} & _ID_BLOCKS
    assert (result.verdict, result.refusal.reason) == (Verdict.REFUSED, RefusalReason.IDENTITY) and sent == []
    assert (await write(b, PRIORITY, "sbu")).refusal.reason == RefusalReason.IDENTITY   # on arrival too
    snap = await poll(b, times=2)
    assert snap.state.identity.kind == IdentityKind.SUSPECT and snap.state.identity.observed.serial.endswith("03")
    assert sent == []


async def test_a_settings_refresh_after_a_reconnect_ingests_nothing() -> None:
    b = await _confirmed()
    before = b.shell.snapshot.state.settings["soc_back_to_grid"]
    _swap_unit(b)
    b.unit.holding[341] = 33                                                 # the other unit's soc_back_to_grid
    result = await run(b.clock, b.shell.async_action(ActionKind.REFRESH_SETTINGS))
    state = b.shell.snapshot.state
    assert (result.outcome, result.placeholders["blocks"]) == ("ok", "0")
    assert state.identity.kind == IdentityKind.UNVERIFIED and state.settings["soc_back_to_grid"] == before


async def test_a_reconnect_inside_a_poll_ends_the_poll_there(monkeypatch) -> None:
    """The link drops right after the identity group: the live block is not read in the new session, and nothing
    of the other unit is ingested; the next polls find it."""
    b = await _confirmed()
    unit, original = b.unit, b.unit.read_holding_registers

    async def drop_after_identity(address: int, count: int) -> list[int]:
        words = await original(address, count)
        if address == 643:                                                   # the last identity block of the group
            _swap_unit(b)
            unit.holding[202] = 1111                                         # the other unit's grid voltage
        return words

    monkeypatch.setattr(unit, "read_holding_registers", drop_after_identity)
    b.shell._state = replace(b.shell._state, identity=replace(b.shell._state.identity, next_read_mono=0.0))
    epoch = b.endpoint.epoch
    snap = await poll(b)
    assert b.endpoint.epoch == epoch and snap.state.values["grid_voltage"] != 111.1
    monkeypatch.setattr(unit, "read_holding_registers", original)
    snap = await poll(b, times=2)
    assert b.endpoint.epoch == epoch + 1 and snap.state.values["grid_voltage"] != 111.1
    assert snap.state.identity.kind == IdentityKind.SUSPECT


async def test_no_fc16_goes_out_on_a_new_session(monkeypatch) -> None:
    """The link drops after the pre-read: the FC16 is not sent (CANCELLED, nothing sent, no budget)."""
    b = await _confirmed()
    sent, original = _sent(b), b.unit.read_holding_registers

    async def drop_after_config(address: int, count: int) -> list[int]:
        words = await original(address, count)
        if address == 300:                                                   # the pre-read of the config block
            b.unit._conn.simulate_connection_lost()
        return words

    monkeypatch.setattr(b.unit, "read_holding_registers", drop_after_config)
    result = await write(b, PRIORITY, "sbu")
    assert result.verdict == Verdict.CANCELLED and sent == []
    assert writes_today(b.shell.snapshot.state.budget, b.clock.now()) == 0


async def test_no_read_back_goes_out_on_a_new_session() -> None:
    """The link drops after the FC16: no read-back reconnects, so the write ends UNCONFIRMED and locked."""
    b = await _confirmed()
    sent, epoch = _sent(b), b.endpoint.epoch
    b.unit.on_write(lambda event: b.unit._conn.simulate_connection_lost())
    reads = len(b.unit.read_events)
    result = await write(b, PRIORITY, "sbu")
    assert result.verdict == Verdict.UNCONFIRMED and len(sent) == 1
    assert len(b.unit.read_events) - reads == 2                              # the pre-read only: live, config
    assert b.endpoint.epoch == epoch and b.shell.snapshot.state.locks[PRIORITY].reason == LockReason.UNCONFIRMED


# ---------------------------------------------------------------- mode rules on a read under the device lock

async def _at_interval(seconds: int) -> Bench:
    b = await bench("smg_m2", ControlLevel.OWNER)
    entry = replace(b.entry, options={**b.entry.options, OPT_LIVE_INTERVAL_S: seconds})
    return Bench(b.unit, b.clock, b.endpoint, entry, compose(entry, b.unit, b.clock, b.endpoint))


async def test_a_unit_that_faulted_after_the_last_poll_is_not_written() -> None:
    for interval, after_s in ((60, 70.0), (5, 1.0)):
        b = await _at_interval(interval)
        await poll(b, times=4, then_s=0.0)
        b.unit.holding[_MODE] = _FAULT                                       # the inverter faults after the poll
        b.clock.advance(after_s)
        sent = _sent(b)
        result = await write(b, PRIORITY, "sbu")
        assert (result.verdict, result.refusal.reason, result.refusal.rule_id) == (
            Verdict.REFUSED, RefusalReason.MODE, "fault_mode"), interval
        assert sent == [] and b.unit.holding[b.ctx.profile.settings[PRIORITY].at.address] != raw_of(b, PRIORITY, "sbu")


async def test_the_pre_read_reads_the_live_block_then_the_setting_s_block() -> None:
    b = await _confirmed()
    reads = len(b.unit.read_events)
    assert (await write(b, PRIORITY, "sbu")).verdict == Verdict.CONFIRMED
    assert [event.address for event in b.unit.read_events[reads:reads + 2]] == [201, 300]


# ---------------------------------------------------------------- the fallback verdict

async def test_a_bug_after_the_fc16_is_recorded_and_spends_the_budget(monkeypatch) -> None:
    calls = {"n": 0}

    def finish_raising_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("a bug in write_finish")
        return CORE_OPS.write_finish(*args, **kwargs)

    monkeypatch.setattr(e2e, "CORE_OPS", replace(CORE_OPS, write_finish=finish_raising_once))
    b = await _confirmed()
    sent: list[float] = []
    b.unit.on_write(lambda event: sent.append(b.clock.mono))
    result = await write(b, PRIORITY, "sbu")
    assert result.verdict == Verdict.UNCONFIRMED
    state = b.shell.snapshot.state
    assert state.locks[PRIORITY].reason == LockReason.UNCONFIRMED
    assert [(r.key, r.verdict, r.reason) for r in state.write_log] == [(PRIORITY, Verdict.UNCONFIRMED,
                                                                        "write_unconfirmed")]
    assert writes_today(state.budget, b.clock.now()) == 1 and state.budget.last_send_mono is not None
    assert [r["verdict"] for r in b.inverter.sink.saved["write_log"]] == ["unconfirmed"]
    second = await write(b, "charger_source_priority", "oso")                # the spacing holds the next one
    assert second.verdict == Verdict.CONFIRMED
    assert len(sent) == 2 and sent[1] - sent[0] >= b.ctx.profile.timing.write_spacing_s
