"""WRITE (DEVELOPING §6.8, §8.6, §8.7): the adapter, the exception codes, the read-back deadline, the verdict's effects.

`Run` drives one request as the shell does (DEVELOPING §7.7): it answers each pending action, advances a fake clock by
what the action takes, and builds the WriteCtx of every step from the state of that moment.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core import write
from custom_components.hybrid_inverter.core.effects import (AwaitDeviceLock, AwaitUntil, AwaitWriteLock,
                                                            CallerCancelled, Check, DeviceLocked, Effect,
                                                            PlannedRequest, Persist, Shutdown, SlotReady, Transact,
                                                            TxFailed, TxOk, WriteInput, WriteLocked)
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.core.fsm import FsmError
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.core.state import (WRITE_LOG_CAP, BlockKind, Ctx, DeviceState, DomainEvent,
                                                          LockKind, LockState, Refusal, Snapshot, WriteCtx,
                                                          WritePhase, WriteRecord, WriteRequest, WriteResult,
                                                          WriteState)
from custom_components.hybrid_inverter.core.types import (QUIETS, Actor, Cadence, Instant, LinkError, LockReason,
                                                          RefusalReason, RejectMeaning, Verdict)
from tests.core.test_guard import KEY, ask, block_words, ready_ctx, ready_state
from tests.support.builders import START, make_snapshot, make_wctx
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_PROFILE, MINI_REGISTERS
from tests.support.fixtures import shipped_profile
from custom_components.hybrid_inverter.core.blocks import plan as plan_reads

READ_S, ACK_S = 0.3, 0.2                # how long a read and an FC16 take when the inverter answers
WRITTEN = {203: 300}                    # the image change a write of 30.0 A makes


# --------------------------------------------------------------------- the shell, as a test drives it

type Reply = Mapping[int, int] | LinkError | tuple[LinkError, int] | None     # None: an ack, or the image unchanged


def _verdict(ws: WriteState) -> bool:
    return ws.kind not in WritePhase


@dataclass
class Run:
    """One request, driven as the shell drives it; `replies` answer its Transacts in order."""

    replies: Iterable[Reply] = ()
    req: WriteRequest = field(default_factory=ask)
    state: DeviceState = field(default_factory=ready_state)
    ctx: Ctx = field(default_factory=ready_ctx)
    clock: FakeClock = field(default_factory=FakeClock)
    image: Mapping[int, int] = MINI_REGISTERS
    edges: list[str] = field(default_factory=list)
    sent: list[Instant] = field(default_factory=list)       # when each FC16 was answered
    _next: Iterator[Reply] = field(init=False)

    def __post_init__(self) -> None:
        self._next = iter(self.replies)

    def wctx(self) -> WriteCtx:
        return make_wctx(self.state, self.ctx, self.clock.now())

    def _wait(self, mono: float | None) -> None:
        if mono is not None and mono > self.clock.mono:
            self.clock.advance(mono - self.clock.mono)

    def answer(self, ws: WriteState, reply: Reply) -> WriteInput:
        """The result of the pending action: a lock or slot signal, or the reply to the pending request."""
        pending, clock = ws.pending, self.clock
        if isinstance(pending, AwaitWriteLock):
            return WriteLocked(clock.now())
        if isinstance(pending, AwaitDeviceLock):
            return DeviceLocked(clock.now())
        if isinstance(pending, AwaitUntil):
            self._wait(pending.not_before_mono)
            return SlotReady(clock.now())
        assert isinstance(pending, Transact)
        self._wait(pending.not_before_mono)
        planned = pending.planned
        if isinstance(reply, LinkError | tuple):
            error, code = (reply, None) if isinstance(reply, LinkError) else reply
            clock.advance(self.ctx.link_timeout_s if error in QUIETS else 0.05)
            return TxFailed(planned.key, planned.request, error, code, clock.now(), 0.0)
        if isinstance(planned.request, WriteRegisters):
            clock.advance(ACK_S)
            return TxOk(planned.key, planned.request, None, clock.now(), ACK_S)
        lead = tuple(self._read(lead, reply) for lead in pending.lead)        # the pre-read's lead, in one sequence
        return replace(self._read(planned, reply), lead=lead)

    def _read(self, planned: PlannedRequest, reply: Reply) -> TxOk:
        self.clock.advance(READ_S)
        words = block_words(self.ctx.profile, planned.key, {**self.image, **(reply or {})})
        return TxOk(planned.key, planned.request, words, self.clock.now(), READ_S)

    def step(self, ws: WriteState, inp: WriteInput) -> WriteState:
        step = write.write_step(ws, inp, self.wctx())
        assert step.effects == (), step.edge
        self.edges.append(step.edge)
        if isinstance(inp, TxOk | TxFailed) and isinstance(inp.request, WriteRegisters):
            self.sent.append(inp.at)
        return step.state

    def start(self) -> WriteState:
        """W1 or W2 on arrival; an admitted key joins `writing` before any await, as the shell does."""
        ws = self.step(write.write_begin(self.req, self.wctx()), Check(self.clock.now()))
        if ws.kind == WritePhase.WAITING:
            self.state = replace(self.state, writing=self.state.writing | {self.req.key})
        return ws

    def advance(self, ws: WriteState, until: Callable[[WriteState], bool] = _verdict) -> WriteState:
        """Answer the pending actions until `until` holds (by default: until the verdict)."""
        while not until(ws):
            ws = self.step(ws, self.answer(ws, next(self._next, None) if isinstance(ws.pending, Transact) else None))
        return ws

    def finish(self, ws: WriteState) -> tuple[Snapshot, tuple[Effect, ...], WriteResult]:
        now = self.clock.now()
        return write.write_finish(self.state, ws, now, self.clock.local_day(now.wall), self.ctx)


def run(*replies: Reply, **fields: object) -> tuple[Run, WriteState]:
    """A request driven to its verdict."""
    driver = Run(replies, **fields)
    return driver, driver.advance(driver.start())


# --------------------------------------------------------------------- the adapter (DEVELOPING §6.8)

READ = ReadRegisters(200, 8)
FC16 = WriteRegisters(203, (300,))
BASE = write.write_begin(ask(), make_wctx(ready_state(), ready_ctx()))


def awaiting(request: ReadRegisters | WriteRegisters) -> WriteState:
    """A state awaiting `request`: an FC16 is awaited only while SENDING (W8), a read in any other phase."""
    kind = WritePhase.SENDING if isinstance(request, WriteRegisters) else BASE.kind
    return replace(BASE, kind=kind, pending=Transact(PlannedRequest("config", request)))


@pytest.mark.parametrize("inp, kind", [
    (Check(START), "check"), (WriteLocked(START), "write_locked"), (SlotReady(START), "slot_ready"),
    (DeviceLocked(START), "device_locked"), (CallerCancelled(START), "caller_cancelled"), (Shutdown(START), "shutdown"),
], ids=lambda value: value if isinstance(value, str) else type(value).__name__)
def test_signals_map_to_the_events_of_their_name(inp: WriteInput, kind: str) -> None:
    event = write.event_of(BASE, inp)
    assert (event.kind, event.input) == (kind, inp)


def test_a_reads_results() -> None:
    reading = awaiting(READ)
    assert write.event_of(reading, TxOk("config", READ, (0,) * 8, START, READ_S)).kind == "read_ok"
    for error in LinkError:
        assert write.event_of(reading, TxFailed("config", READ, error, 2, START, 0.0)).kind == "read_failed"


@pytest.mark.parametrize("error", list(LinkError), ids=str)
def test_the_fc16s_results(error: LinkError) -> None:
    sending = awaiting(FC16)
    expected = {LinkError.REJECTED: "rejected", LinkError.CLOSED: "not_sent", LinkError.PORT_BUSY: "not_sent",
                LinkError.PORT_MISSING: "not_sent", LinkError.PORT_ACCESS: "not_sent",
                LinkError.CONFLICT: "not_sent"}.get(error, "no_ack")
    assert write.event_of(sending, TxFailed("write:x", FC16, error, 3, START, 0.0)).kind == expected
    assert write.event_of(sending, TxOk("write:x", FC16, None, START, ACK_S)).kind == "acked"


def test_no_ack_covers_exactly_the_errors_after_which_the_frame_may_have_arrived() -> None:
    sending = awaiting(FC16)
    no_ack = {error for error in LinkError
              if write.event_of(sending, TxFailed("w", FC16, error, None, START, 0.0)).kind == "no_ack"}
    assert no_ack == {LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.CONNECTION, LinkError.IMPLAUSIBLE,
                      LinkError.UNKNOWN}


def test_a_reply_to_no_pending_request_is_a_bug() -> None:
    with pytest.raises(FsmError):
        write.event_of(BASE, TxOk("config", READ, (0,) * 8, START, READ_S))            # nothing pending
    with pytest.raises(FsmError):
        write.event_of(awaiting(READ), TxOk("write:x", FC16, None, START, ACK_S))      # another request


def test_a_failure_of_the_pre_read_s_lead_is_the_pre_read_s_failure() -> None:
    """The lead is read first in the same sequence: its failure ends the pre-read; its reply alone answers nothing."""
    live = PlannedRequest("live", ReadRegisters(100, 12))
    reading = replace(BASE, pending=Transact(PlannedRequest("config", READ), lead=(live,)))
    assert write.event_of(reading, TxFailed("live", live.request, LinkError.TIMEOUT, None, START, 0.0)).kind == \
        "read_failed"
    with pytest.raises(FsmError):
        write.event_of(reading, TxOk("live", live.request, (0,) * 12, START, READ_S))


# --------------------------------------------------------------------- the path, step by step

def test_the_happy_path_takes_the_table_in_order() -> None:
    driver, ws = run(None, None, WRITTEN)
    assert driver.edges == ["W2", "W3", "W4", "W5", "W8", "W10", "W16"]
    assert ws.kind == Verdict.CONFIRMED and ws.committed and (ws.old, ws.last_read) == (200, 300)


def test_every_pending_action_in_turn() -> None:
    driver = Run()
    ws = driver.start()
    assert ws.pending == AwaitWriteLock()
    ws = driver.step(ws, WriteLocked(START))
    assert ws.pending == AwaitUntil(float("-inf"))                    # nothing sent before
    ws = driver.step(ws, SlotReady(START))
    assert ws.pending == AwaitDeviceLock()
    ws = driver.step(ws, DeviceLocked(START))
    own = plan_reads(MINI_PROFILE, (MINI_PROFILE.settings[KEY].block,))[0]   # the mode rule's live block, then its own
    assert ws.pending == Transact(own, lead=plan_reads(MINI_PROFILE, ("live",)))
    ws = driver.step(ws, driver.answer(ws, None))
    assert ws.kind == WritePhase.SENDING and ws.pending.not_before_mono is None
    assert ws.pending.planned == PlannedRequest(f"write:{KEY}", WriteRegisters(203, (300,)))
    assert ws.pending.session == ws.session == driver.state.epoch_seen     # the FC16 goes out in the judged session
    ws = driver.step(ws, driver.answer(ws, None))
    assert ws.pending.session == ws.session                              # and so does every read-back


def test_the_spacing_is_computed_once_the_write_lock_is_held() -> None:
    driver = Run()
    ws = driver.start()
    driver.state = replace(driver.state, budget=replace(driver.state.budget, last_send_mono=START.mono - 1.0))
    ws = driver.step(ws, WriteLocked(START))
    assert ws.pending == AwaitUntil(START.mono - 1.0 + MINI_PROFILE.timing.write_spacing_s)


def test_every_edge_out_of_sending_records_when_the_fc16_answered() -> None:
    for reply in (None, LinkError.TIMEOUT, (LinkError.REJECTED, 3), (LinkError.REJECTED, 1),
                  (LinkError.REJECTED, 4), LinkError.CLOSED):
        driver, ws = run(None, reply, WRITTEN)
        assert ws.sent_at == driver.sent[0], reply


def test_no_ack_waits_for_the_quiet_gap_before_the_first_read_back() -> None:
    driver = Run((None, LinkError.TIMEOUT))
    ws = driver.advance(driver.start(), lambda ws: ws.kind == WritePhase.VERIFYING)
    assert driver.edges[-1] == "W11"                                    # the FC16 got no ack
    assert ws.pending.not_before_mono == ws.sent_at.mono + max(MINI_PROFILE.timing.settle_s, driver.ctx.quiet_s)


@pytest.mark.parametrize("code, edge, verdict, locked", [
    (1, "W12", Verdict.REJECTED, True), (2, "W12", Verdict.REJECTED, True),
    (3, "W13", Verdict.REJECTED, False), (7, "W13", Verdict.REJECTED, False),
    (4, "W14", Verdict.CONFIRMED, False), (5, "W14", Verdict.CONFIRMED, False), (6, "W14", Verdict.CONFIRMED, False),
    (11, "W14", Verdict.CONFIRMED, False),
])
def test_the_exception_codes(code: int, edge: str, verdict: Verdict, locked: bool) -> None:
    driver, ws = run(None, (LinkError.REJECTED, code), WRITTEN)
    assert edge in driver.edges and ws.kind == verdict and ws.reject_code == code
    assert ws.reject_meaning == MINI_PROFILE.exceptions.get(code, RejectMeaning.UNCERTAIN)
    snapshot, _, result = driver.finish(ws)
    assert (snapshot.state.locks[KEY].kind == LockKind.LOCKED) == locked
    if locked:
        assert snapshot.state.locks[KEY].reason == LockReason.REJECTED


def test_an_uncertain_exception_is_verified_and_can_lock() -> None:
    driver, ws = run(None, (LinkError.REJECTED, 4), {203: 250}, {203: 250}, {203: 250})
    assert ws.kind == Verdict.MISMATCH and "W14" in driver.edges and ws.lock_reason == LockReason.MISMATCH


def test_a_family_without_code_7_verifies_it() -> None:
    without = replace(MINI_PROFILE, exceptions=MappingProxyType(
        {code: meaning for code, meaning in MINI_PROFILE.exceptions.items() if code != 7}))
    driver, ws = run(None, (LinkError.REJECTED, 7), WRITTEN, ctx=ready_ctx(without))
    assert "W14" in driver.edges and ws.kind == Verdict.CONFIRMED


def test_not_sent_is_cancelled_with_nothing_spent() -> None:
    driver, ws = run(None, LinkError.PORT_BUSY)
    assert driver.edges[-1] == "W15" and ws.kind == Verdict.CANCELLED and ws.committed
    snapshot, effects, _ = driver.finish(ws)
    assert snapshot.state.budget == driver.state.budget and effects == ()


# --------------------------------------------------------------------- read-back attempts and the deadline

TIMINGS = [(profile_id, transport) for profile_id in ("anj_4000w_24v_p1", "cvte_3ku_6k5")
           for transport in sorted(shipped_profile(profile_id).transports)]     # what each family offers


@pytest.mark.parametrize("profile_id, transport", TIMINGS, ids=[f"{p}-{t}" for p, t in TIMINGS])
def test_a_silent_inverter_gets_one_read_back_after_the_quiet_gap(profile_id: str, transport: str) -> None:
    timing = shipped_profile(profile_id).timing                    # the family's timing on the test profile
    ctx = ready_ctx(replace(MINI_PROFILE, timing=timing), transport=transport)
    driver = Run((None, LinkError.TIMEOUT, LinkError.TIMEOUT), ctx=ctx)    # a second read-back would read 20.0 A
    ws = driver.advance(driver.start(), lambda ws: ws.kind == WritePhase.VERIFYING)
    assert ws.pending.not_before_mono == ws.sent_at.mono + max(timing.settle_s, ctx.quiet_s)
    ws = driver.advance(ws)
    assert driver.edges[-2:] == ["W11", "W21"] and ws.kind == Verdict.UNCONFIRMED   # one read-back, then the verdict


def test_can_retry_counts_attempts_and_the_deadline() -> None:
    # an ack, then read-backs that answer another value: three attempts fit the 5.0 s deadline
    driver, ws = run(None, None, {203: 250}, {203: 250}, {203: 250}, {203: 250})
    assert driver.edges[-3:] == ["W17", "W17", "W18"] and ws.attempts == 2 and ws.last_read == 250
    # an ack, then read-backs that time out: the quiet gap after each leaves room for two
    driver, ws = run(None, None, LinkError.TIMEOUT, LinkError.TIMEOUT, LinkError.TIMEOUT)
    assert driver.edges[-2:] == ["W19", "W21"] and ws.kind == Verdict.UNCONFIRMED
    # a read-back that answered at 0.6 s, then a timeout at 2.6 s: a third attempt would end at 4.1 + 1.5 > 5.0 s,
    # so the value read decides
    driver, ws = run(None, None, {203: 250}, LinkError.TIMEOUT, LinkError.TIMEOUT)
    assert driver.edges[-3:] == ["W10", "W17", "W20"] and ws.kind == Verdict.MISMATCH and ws.last_read == 250
    assert driver.clock.mono - driver.sent[0].mono == pytest.approx(2.6)


def test_a_late_match_confirms() -> None:
    driver, ws = run(None, None, {203: 200}, WRITTEN)
    assert driver.edges[-2:] == ["W17", "W16"] and ws.kind == Verdict.CONFIRMED


# --------------------------------------------------------------------- write_finish (DEVELOPING §6.8, §8.6)

def test_a_confirmed_write_finishes_with_every_effect() -> None:
    driver, ws = run(None, None, WRITTEN)
    snapshot, effects, result = driver.finish(ws)
    now, state = driver.clock.now(), snapshot.state
    assert effects == (Persist(),)
    assert snapshot.events == (DomainEvent("setting_change", "confirmed", MappingProxyType(
        {"setting": KEY, "old": 20.0, "requested": 30.0, "final": 30.0, "reason": None, "by": "admin"}), "user-1"),)
    assert state.write_log[-1] == WriteRecord("request-1", KEY, Verdict.CONFIRMED, None, None, 200, 300, 300,
                                              Actor.ADMIN, START.wall, now.wall)
    assert KEY not in state.writing and state.seq == driver.state.seq + 1 and state.saved_mono == now.mono
    assert state.locks[KEY].kind == LockKind.UNLOCKED
    sent = driver.sent[0]
    assert (state.budget.stamps, state.budget.last_by_key, state.budget.last_send_mono) == (
        (sent.wall,), {KEY: sent.wall}, sent.mono)
    assert state.settings[KEY] == 300                                # the read value, never an optimistic one
    assert state.blocks["config"].kind == BlockKind.WAITING and state.blocks["config"].ok_mono == now.mono
    assert result.verdict == Verdict.CONFIRMED and (result.old, result.requested, result.final) == (200, 300, 300)
    assert (result.started, result.finished) == (START, now)


def test_a_mismatch_locks_with_what_was_read() -> None:
    driver, ws = run(None, None, {203: 250}, {203: 250}, {203: 250})
    snapshot, effects, result = driver.finish(ws)
    assert effects == (Persist(),)
    assert snapshot.state.locks[KEY] == LockState(LockKind.LOCKED, LockReason.MISMATCH, driver.clock.now().wall,
                                                  300, 250)
    event = snapshot.events[0]
    assert (event.event_type, event.attributes["reason"], event.attributes["final"]) == (
        "mismatch", "write_mismatch", 25.0)
    assert snapshot.state.settings[KEY] == 250 and result.final == 250


def test_an_unconfirmed_write_locks_and_keeps_what_the_poll_read() -> None:
    driver, ws = run(None, LinkError.TIMEOUT, LinkError.TIMEOUT)
    snapshot, effects, result = driver.finish(ws)
    assert ws.kind == Verdict.UNCONFIRMED and result.final is None
    assert snapshot.state.locks[KEY].reason == LockReason.UNCONFIRMED
    assert snapshot.state.settings == driver.state.settings               # the pre-read predates the FC16
    assert snapshot.state.blocks == driver.state.blocks
    assert len(snapshot.state.budget.stamps) == 1 and effects == (Persist(),)


@pytest.mark.parametrize("replies, verdict, spent", [
    ((None, None, WRITTEN), Verdict.CONFIRMED, True),
    ((WRITTEN,), Verdict.SKIPPED, False),
    ((LinkError.TIMEOUT,), Verdict.REFUSED, False),                         # W9: the pre-read failed
    ((None, (LinkError.REJECTED, 3)), Verdict.REJECTED, True),
    ((None, (LinkError.REJECTED, 1)), Verdict.REJECTED, True),
    ((None, LinkError.CLOSED), Verdict.CANCELLED, False),                    # W15: committed, never sent
    ((None, LinkError.TIMEOUT, LinkError.TIMEOUT), Verdict.UNCONFIRMED, True),
], ids=["confirmed", "skipped", "pre_read_failed", "rejected-value", "rejected-read_only", "not_sent", "unconfirmed"])
def test_the_budget_is_spent_once_for_a_committed_request_that_was_not_cancelled(
        replies: tuple[Reply, ...], verdict: Verdict, spent: bool) -> None:
    driver, ws = run(*replies)
    snapshot, effects, _ = driver.finish(ws)
    assert ws.kind == verdict
    assert len(snapshot.state.budget.stamps) == int(spent)
    locked = snapshot.state.locks[KEY].kind == LockKind.LOCKED
    assert effects == ((Persist(),) if spent or locked else ())
    assert [event.entity_key for event in snapshot.events] == ["setting_change"]
    assert snapshot.state.write_log[-1].verdict == verdict and KEY not in snapshot.state.writing


def test_a_refusal_at_the_pre_read_is_admitted() -> None:
    driver, ws = run({202: 250})                                   # the rule fails on the fresh values
    snapshot, effects, result = driver.finish(ws)
    assert driver.edges[-1] == "W6" and effects == ()
    assert result.refusal == Refusal(RefusalReason.RULE, "ac_charge_le_total", MappingProxyType(
        {"max_ac_charge_current": "20.0", "max_charge_current": "25.0"}))
    assert snapshot.events[0].attributes["reason"] == "refused_rule_ac_charge_le_total"
    assert snapshot.state.settings["max_charge_current"] == 250        # what the pre-read read is shown


def test_the_write_log_keeps_the_last_fifty() -> None:
    old = WriteRecord("old", KEY, Verdict.CONFIRMED, None, None, 1, 2, 2, Actor.ADMIN, 0.0, 1.0)
    driver, ws = run(None, None, WRITTEN, state=ready_state(write_log=(old,) * WRITE_LOG_CAP))
    log = driver.finish(ws)[0].state.write_log
    assert len(log) == WRITE_LOG_CAP and log[-1].request_id == "request-1" and log[0] == old


def test_setting_change_carries_the_caller_and_the_values_as_shown() -> None:
    req = replace(ask("uti", "output_source_priority"), actor=Actor.SYSTEM, user_id=None)
    driver, ws = run(None, None, {201: 0}, req=req, ctx=ready_ctx(allow_automations=True))
    event = driver.finish(ws)[0].events[0]
    assert ws.kind == Verdict.CONFIRMED
    assert (event.context_user_id, event.attributes["by"], event.attributes["old"], event.attributes["final"]) == (
        None, "system", "sbu", "uti")
    driver, ws = run(None, None, {204: 280}, req=replace(ask(28.0, "bulk_charge_voltage"), user_id="person"))
    event = driver.finish(ws)[0].events[0]
    assert (event.context_user_id, event.attributes["requested"], event.attributes["old"]) == ("person", 28.0, 28.4)


def test_a_special_value_shows_its_slug() -> None:
    driver, ws = run({203: 0}, None, WRITTEN)                       # the setting held the special raw `off`
    assert driver.finish(ws)[0].events[0].attributes["old"] == "off"


# a live block that holds the mode channel and the written settings together (a layout data may declare)
_MODE_AT = 208
MIXED = replace(
    MINI_PROFILE,
    blocks=tuple(replace(b, count=9, cadence=Cadence.LIVE, canary=None) if b.key == "config" else b
                 for b in MINI_PROFILE.blocks),
    channels=MappingProxyType({**MINI_PROFILE.channels,
                               "mode": replace(MINI_PROFILE.channels["mode"], at=Reg(_MODE_AT), block="config")}))


def _mixed(*replies: Reply, mode: int = 1) -> tuple[Run, WriteState]:
    image = {**MINI_REGISTERS, _MODE_AT: mode}
    return run(*replies, state=ready_state(MIXED, image), ctx=ready_ctx(MIXED), image=image)


def test_the_pre_read_s_own_channels_judge_the_mode_rule() -> None:
    driver, ws = _mixed({_MODE_AT: 3})                               # the unit faulted after the last poll
    assert driver.edges[-1] == "W6" and ws.refusal == Refusal(RefusalReason.MODE, "fault_mode")
    cleared = {_MODE_AT: 1}
    driver, ws = _mixed(cleared, None, {**WRITTEN, **cleared}, mode=3)   # the poll saw a fault that has cleared
    assert ws.kind == Verdict.CONFIRMED and driver.ctx.profile.channels["mode"].block == "config"


def test_a_block_that_holds_channels_is_not_counted_as_read_by_a_write() -> None:
    """Its settings are merged; its channels keep the poll's value and the poll's freshness."""
    driver, ws = _mixed(None, None, WRITTEN)
    state = driver.finish(ws)[0].state
    assert state.settings[KEY] == 300 and state.blocks["config"] == driver.state.blocks["config"]
    assert state.values["mode"] == driver.state.values["mode"]


# --------------------------------------------------------------------- write_result and fallback_finish

def test_write_result_of_a_w1_refusal_is_all_there_is() -> None:
    driver, ws = run(req=ask("thirty"))
    result = write.write_result(ws, driver.clock.now())
    assert driver.edges == ["W1"] and result.verdict == Verdict.REFUSED
    assert result.refusal == Refusal(RefusalReason.INVALID_VALUE, placeholders=MappingProxyType({"value": "thirty"}))
    assert (result.old, result.requested, result.final) == (None, None, None)
    assert driver.state == ready_state()                           # no state change, record or event


def test_write_result_refuses_a_request_without_a_verdict() -> None:
    with pytest.raises(ValueError):
        write.write_result(BASE, START)


def test_fallback_after_the_commit_is_unconfirmed_locked_recorded_and_spent() -> None:
    """Its FC16 may have landed: the lock, a write-log record, and the budget spent at once (the result never came)."""
    driver = Run()
    ws = driver.advance(driver.start(), lambda ws: ws.committed)
    now = driver.clock.now()
    state, result = write.fallback_finish(driver.state, ws, now)
    assert result.verdict == Verdict.UNCONFIRMED and result.final is None
    assert state.locks[KEY] == LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, now.wall, 300, None)
    assert state.writing == frozenset()
    assert state.write_log == (WriteRecord("request-1", KEY, Verdict.UNCONFIRMED, "write_unconfirmed", None, 200, 300,
                                           None, Actor.ADMIN, START.wall, now.wall),)
    assert (state.budget.stamps, state.budget.last_send_mono) == ((now.wall,), now.mono)
    assert replace(state, locks=driver.state.locks, writing=driver.state.writing, write_log=(),
                   budget=driver.state.budget) == driver.state


def test_fallback_after_the_fc16_spends_the_budget_at_its_send() -> None:
    driver = Run()
    ws = driver.advance(driver.start(), lambda ws: ws.kind == WritePhase.VERIFYING)
    state, _ = write.fallback_finish(driver.state, ws, driver.clock.now())
    assert state.budget.stamps == (ws.sent_at.wall,) and state.budget.last_send_mono == ws.sent_at.mono


def test_fallback_before_the_commit_is_an_internal_refusal() -> None:
    driver = Run()
    ws = driver.start()
    state, result = write.fallback_finish(driver.state, ws, START)
    assert result.verdict == Verdict.REFUSED and result.refusal == Refusal(RefusalReason.INTERNAL)
    assert state.locks == driver.state.locks and state.writing == frozenset()
    assert [(r.verdict, r.reason) for r in state.write_log] == [(Verdict.REFUSED, "refused_internal")]
    assert replace(state, writing=driver.state.writing, write_log=()) == driver.state       # no budget: nothing sent


def test_fallback_of_a_finished_verdict_is_conservative() -> None:
    driver, ws = run(None, None, WRITTEN)                          # as if write_finish raised on a confirmed write
    state, result = write.fallback_finish(driver.state, ws, driver.clock.now())
    assert result.verdict == Verdict.UNCONFIRMED and state.locks[KEY].kind == LockKind.LOCKED
    assert result.final == 300                                     # what the read-back read


def test_write_begin_encodes_once() -> None:
    wctx = make_wctx(ready_state(), ready_ctx())
    assert write.write_begin(ask(30.0), wctx).raw == 300
    assert write.write_begin(ask("thirty"), wctx).raw is None
    assert write.write_begin(ask(30.0, "no_such_setting"), wctx).raw is None
    ws = write.write_begin(ask(), wctx)
    assert (ws.kind, ws.pending, ws.fresh, ws.committed, ws.attempts) == (WritePhase.ADMITTING, None, {}, False, 0)


def test_the_snapshot_day_is_the_callers() -> None:
    driver, ws = run(None, None, WRITTEN)
    now = driver.clock.now()
    day = make_snapshot(driver.state, now).day
    assert write.write_finish(driver.state, ws, now, day, driver.ctx)[0].day == day
