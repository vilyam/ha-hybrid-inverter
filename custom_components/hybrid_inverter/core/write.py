"""WRITE (DEVELOPING §6.8): one request from its arrival to its one verdict, and what the verdict does to the state.

The shell performs the single pending action of each state (`WriteState.pending`) and feeds its result back through
`write_step`; the updates are pure and return no effects. Nothing is sent before W8, the commit, which needs a
fresh pre-read under the device lock of the setting's block and of every block its mode rules and rules judge
(`guard.admission_blocks`). The write and its read-backs go out in the link session the pre-read was judged in, or not
at all. `write_finish` turns the verdict of an admitted request into the next snapshot; `fallback_finish` is the
verdict whenever anything raised.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Literal

from .blocks import decode, plan
from .budget import budget_consume, budget_prune, spacing_until
from .effects import (AwaitDeviceLock, AwaitUntil, AwaitWriteLock, CallerCancelled, Check, Decoded, DeviceLocked,
                      Effect, Persist, PlannedRequest, Shutdown, SlotReady, Transact, TxFailed, TxOk, WriteInput,
                      WriteLocked)
from .fsm import Executable, FsmError, Step
from .guard import EncodeError, admission_blocks, decode_setting, dynamic_check, encode, static_check
from .i18n import verdict_key
from .lock import UNLOCKED, lock_step
from .profile import EnumMap, Profile, SettingSpec
from .schedule import block_step
from .state import (WRITE_LOG_CAP, BlockEvent, BlockKind, BlockState, Ctx, DeviceState, DomainEvent, LockEvent,
                    LockKind, LockState, Refusal, Snapshot, WriteCtx, WriteEvent, WritePhase, WriteRecord,
                    WriteRequest, WriteResult, WriteState)
from .tables import WRITE
from .types import Instant, LinkError, LocalDay, LockReason, RefusalReason, RejectMeaning, Value, Verdict

_NOTHING_READ: Mapping[str, int] = MappingProxyType({})
_SIGNALS = {Check: "check", WriteLocked: "write_locked", SlotReady: "slot_ready", DeviceLocked: "device_locked",
            CallerCancelled: "caller_cancelled", Shutdown: "shutdown"}
_NOT_SENT = frozenset({LinkError.CLOSED, LinkError.PORT_BUSY, LinkError.PORT_MISSING, LinkError.PORT_ACCESS,
                       LinkError.CONFLICT})                    # the port never opened, so the frame never left
_LOCKABLE = frozenset({RejectMeaning.READ_ONLY, RejectMeaning.BAD_ADDRESS})
_UNCHANGED = frozenset({RejectMeaning.VALUE, RejectMeaning.MODE})
_READ_BACK = frozenset({Verdict.CONFIRMED, Verdict.MISMATCH, Verdict.UNCONFIRMED})   # their final is a read-back's
_READ_OK = BlockEvent("read_ok")

type _Update = tuple[WriteState, tuple[Effect, ...]]


# ---------------------------------------------------------------- the adapter

def _sent_event(result: TxOk | TxFailed) -> str:
    if isinstance(result, TxOk):
        return "acked"
    if result.error == LinkError.REJECTED:
        return "rejected"
    return "not_sent" if result.error in _NOT_SENT else "no_ack"


def _answers(pending: object, inp: TxOk | TxFailed) -> bool:
    """A reply answers the pending request; a failure may be one of its lead's, which ended the sequence."""
    if not isinstance(pending, Transact):
        return False
    lead = () if isinstance(inp, TxOk) else tuple(planned.request for planned in pending.lead)
    return inp.request in (pending.planned.request, *lead)


def event_of(ws: WriteState, inp: WriteInput) -> WriteEvent:
    """The adapter of DEVELOPING §6.8: a shell result as its WRITE event; a reply to no pending request: FsmError."""
    if not isinstance(inp, (TxOk, TxFailed)):
        return WriteEvent(_SIGNALS[type(inp)], inp)
    pending = ws.pending
    if not _answers(pending, inp):
        raise FsmError(f"WRITE: the reply to {inp.key} answers no pending request of {ws.request.key}")
    if ws.kind == WritePhase.SENDING:              # the one request of that phase is the write itself (W8)
        return WriteEvent(_sent_event(inp), inp)
    return WriteEvent("read_ok" if isinstance(inp, TxOk) else "read_failed", inp)


# ---------------------------------------------------------------- what the guards and updates read

def _key(ws: WriteState) -> str:
    return ws.request.key


def _read(e: WriteEvent, c: WriteCtx) -> Decoded:
    """What a read reply decodes to: the setting's block, and for the pre-read every block of its lead."""
    result = e.input
    return decode(c.runtime.profile, {r.key: r.response for r in (*result.lead, result)})


def _decoded(e: WriteEvent, c: WriteCtx) -> Mapping[str, int]:
    """The setting raws of a read reply."""
    return _read(e, c).settings


def _meaning(e: WriteEvent, c: WriteCtx) -> RejectMeaning:
    return c.runtime.profile.exceptions.get(e.input.code, RejectMeaning.UNCERTAIN)


def _read_for(ws: WriteState, c: WriteCtx) -> PlannedRequest:
    profile = c.runtime.profile
    return plan(profile, (profile.settings[_key(ws)].block,))[0]


def _next_read(e: WriteEvent, c: WriteCtx) -> float:
    """When the next read-back may start: a gap after a reply; after a failure the quiet gap too (W17, W19)."""
    timing = c.runtime.profile.timing
    gap = timing.readback_gap_s if isinstance(e.input, TxOk) else max(timing.readback_gap_s, c.runtime.quiet_s)
    return e.input.at.mono + gap


def _admission(ws: WriteState, e: WriteEvent, c: WriteCtx) -> Refusal | None | Literal["skip"]:
    read = _read(e, c)
    return dynamic_check(ws.request, ws.raw, read.settings, read.values, c)  # W1 refused raw None


# ---------------------------------------------------------------- guards (the names of core/tables.py)

def _static_refusal(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return static_check(ws.request, ws.raw, c, arrival=True) is not None


def _admission_refusal(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return isinstance(_admission(ws, e, c), Refusal)


def _already_set(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return _admission(ws, e, c) == "skip"


def _rejected_lockable(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return _meaning(e, c) in _LOCKABLE


def _rejected_unchanged(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return _meaning(e, c) in _UNCHANGED


def _read_back_matches(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return _decoded(e, c).get(_key(ws)) == ws.raw


def _can_retry(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    """Attempts are left, and the next read-back can end before the verification deadline."""
    timing = c.runtime.profile.timing
    deadline = ws.sent_at.mono + timing.verify_deadline_s  # set when verifying began
    return ws.attempts + 1 < timing.readback_attempts and _next_read(e, c) + c.runtime.link_timeout_s <= deadline


def _had_read_back(ws: WriteState, e: WriteEvent, c: WriteCtx) -> bool:
    return ws.last_read is not None


# ---------------------------------------------------------------- updates (by edge id; none returns an effect)

def _to(ws: WriteState, kind: WritePhase | Verdict, **fields: object) -> _Update:
    return replace(ws, kind=kind, **fields), ()


def _w1(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.REFUSED, refusal=static_check(ws.request, ws.raw, c, arrival=True))


def _w2(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, WritePhase.WAITING, pending=AwaitWriteLock())


def _w3(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """The write spacing, computed once the write lock is held."""
    until = spacing_until(c.state.budget, c.runtime.profile.timing.write_spacing_s)
    return _to(ws, WritePhase.SPACING, pending=AwaitUntil(until))


def _w4(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, WritePhase.QUEUED, pending=AwaitDeviceLock())


def _w5(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """The pre-read: the blocks admission judges (a mode rule's live block first), then the setting's own block."""
    profile = c.runtime.profile
    lead = plan(profile, admission_blocks(profile, _key(ws))[:-1])
    return _to(ws, WritePhase.PRE_READING, pending=Transact(_read_for(ws, c), lead=lead))


def _w6(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.REFUSED, refusal=_admission(ws, e, c), fresh=_decoded(e, c), pending=None)


def _w7(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.SKIPPED, fresh=_decoded(e, c), pending=None)


def _w8(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """The commit: the old value from the pre-read, then the write of the raw encoded at arrival, in this session; the
    setting's location makes the request from the pre-read reply of its own block."""
    fresh, key = _decoded(e, c), _key(ws)
    spec = c.runtime.profile.settings[key]
    sent = replace(_read_for(ws, c), key=f"write:{key}", request=spec.at.write(ws.raw, spec.scale, e.input.response))
    return _to(ws, WritePhase.SENDING, fresh=fresh, old=fresh.get(key), committed=True, session=c.epoch,
               pending=Transact(sent, session=c.epoch))


def _w9(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.REFUSED, refusal=Refusal(RefusalReason.PRE_READ_FAILED), pending=None)


def _verify(ws: WriteState, e: WriteEvent, c: WriteCtx, wait_s: float, **fields: object) -> _Update:
    """W10, W11, W14: the first read-back of the setting's block, `wait_s` after the write's result (`sent_at`)."""
    sent = e.input.at
    pending = Transact(_read_for(ws, c), sent.mono + wait_s, ws.session)
    return _to(ws, WritePhase.VERIFYING, sent_at=sent, attempts=0, pending=pending, **fields)


def _w10(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _verify(ws, e, c, c.runtime.profile.timing.settle_s)


def _w11(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """No ack: the first read-back also waits out the quiet gap, so a late reply is drained before it."""
    return _verify(ws, e, c, max(c.runtime.profile.timing.settle_s, c.runtime.quiet_s))


def _w14(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """An exception that may have applied the value: verify like an ack."""
    return _verify(ws, e, c, c.runtime.profile.timing.settle_s, reject_code=e.input.code,
                   reject_meaning=RejectMeaning.UNCERTAIN)


def _rejected(ws: WriteState, e: WriteEvent, c: WriteCtx, lock: LockReason | None) -> _Update:
    return _to(ws, Verdict.REJECTED, sent_at=e.input.at, reject_code=e.input.code,
               reject_meaning=_meaning(e, c), lock_reason=lock, pending=None)


def _w12(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _rejected(ws, e, c, LockReason.REJECTED)


def _w13(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _rejected(ws, e, c, None)


def _w15(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.CANCELLED, sent_at=e.input.at, pending=None)


def _read_back(ws: WriteState, e: WriteEvent, c: WriteCtx) -> dict[str, object]:
    """What a read-back reply sets: the value read, merged into the latest read of the block."""
    decoded = _decoded(e, c)
    return {"last_read": decoded.get(_key(ws)), "fresh": MappingProxyType({**ws.fresh, **decoded})}


def _w16(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.CONFIRMED, pending=None, **_read_back(ws, e, c))


def _retry(ws: WriteState, e: WriteEvent, c: WriteCtx, **fields: object) -> _Update:
    """W17, W19: one attempt more, the next read-back at `_next_read`."""
    pending = Transact(_read_for(ws, c), _next_read(e, c), ws.session)
    return _to(ws, WritePhase.VERIFYING, attempts=ws.attempts + 1, pending=pending, **fields)


def _w17(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _retry(ws, e, c, **_read_back(ws, e, c))


def _w18(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.MISMATCH, lock_reason=LockReason.MISMATCH, pending=None, **_read_back(ws, e, c))


def _w19(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _retry(ws, e, c)


def _w20(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    return _to(ws, Verdict.MISMATCH, lock_reason=LockReason.MISMATCH, pending=None)


def _unconfirmed(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """W21, W33: no read-back confirmed the value."""
    return _to(ws, Verdict.UNCONFIRMED, lock_reason=LockReason.UNCONFIRMED, pending=None)


def _cancelled(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """W22-W29: cancelled before the commit, nothing sent."""
    return _to(ws, Verdict.CANCELLED, pending=None)


def _w31(ws: WriteState, e: WriteEvent, c: WriteCtx) -> _Update:
    """A shutdown while the write request is out: it may have arrived, so it counts as sent at the shutdown."""
    return _to(ws, Verdict.UNCONFIRMED, sent_at=e.input.at, lock_reason=LockReason.UNCONFIRMED, pending=None)


WRITE_EXEC: Executable[WriteState, WriteEvent, WriteCtx] = Executable(
    WRITE,
    guards=MappingProxyType({
        "static_refusal": _static_refusal, "admission_refusal": _admission_refusal, "already_set": _already_set,
        "rejected_lockable": _rejected_lockable, "rejected_unchanged": _rejected_unchanged,
        "read_back_matches": _read_back_matches, "can_retry": _can_retry, "had_read_back": _had_read_back}),
    updates=MappingProxyType({
        "W1": _w1, "W2": _w2, "W3": _w3, "W4": _w4, "W5": _w5, "W6": _w6, "W7": _w7, "W8": _w8, "W9": _w9,
        "W10": _w10, "W11": _w11, "W12": _w12, "W13": _w13, "W14": _w14, "W15": _w15, "W16": _w16, "W17": _w17,
        "W18": _w18, "W19": _w19, "W20": _w20, "W21": _unconfirmed,
        **{f"W{n}": _cancelled for n in range(22, 30)}, "W31": _w31, "W33": _unconfirmed}),
)


# ---------------------------------------------------------------- the request's life

def write_begin(req: WriteRequest, wctx: WriteCtx) -> WriteState:
    """A new request in `admitting`, its value encoded once (raw None when it does not encode)."""
    spec = wctx.runtime.profile.settings.get(req.key)
    try:
        raw = None if spec is None else encode(spec, req.value, wctx.runtime.profile.enums)
    except EncodeError:
        raw = None
    return WriteState(WritePhase.ADMITTING, req, raw, pending=None, fresh=_NOTHING_READ, old=None, reject_code=None,
                      reject_meaning=None, attempts=0, last_read=None, sent_at=None, refusal=None, committed=False,
                      lock_reason=None, session=None)


def write_step(ws: WriteState, inp: WriteInput, wctx: WriteCtx) -> Step[WriteState]:
    """One WRITE step on the result of the pending action, judged on the state of this moment."""
    return WRITE_EXEC.step(ws, event_of(ws, inp), wctx)


def _final(ws: WriteState) -> int | None:
    """The value the setting holds after the request, as far as a read shows it."""
    return ws.last_read if ws.kind in _READ_BACK else ws.fresh.get(_key(ws))


def write_result(ws: WriteState, now: Instant) -> WriteResult:
    """The caller's result of a request at its verdict; for a W1 refusal it is all there is (no state change)."""
    return WriteResult(ws.request.request_id, _key(ws), Verdict(ws.kind), ws.refusal, ws.reject_meaning,
                       ws.reject_code, ws.old, ws.raw, _final(ws), ws.request.at, now)


def _shown(spec: SettingSpec, raw: int | None, enums: Mapping[str, EnumMap]) -> Value:
    """A raw as setting_change shows it: its value, else its special slug, else the raw itself."""
    if raw is None:
        return None
    value, extra = decode_setting(spec, raw, enums)
    return value if value is not None else extra.get("special", raw)


def _event(ws: WriteState, result: WriteResult, ctx: Ctx) -> DomainEvent:
    spec, enums = ctx.profile.settings[result.key], ctx.profile.enums
    attributes = {"setting": result.key, "old": _shown(spec, result.old, enums),
                  "requested": _shown(spec, result.requested, enums), "final": _shown(spec, result.final, enums),
                  "reason": verdict_key(result), "by": str(ws.request.actor)}
    return DomainEvent("setting_change", str(result.verdict), MappingProxyType(attributes), ws.request.user_id)


def _record(ws: WriteState, result: WriteResult) -> WriteRecord:
    return WriteRecord(result.request_id, result.key, result.verdict, verdict_key(result), result.exception_code,
                       result.old, result.requested, result.final, ws.request.actor, result.started.wall,
                       result.finished.wall)


def _settings_only(profile: Profile, block: str) -> bool:
    """A block that holds no channel and no status word: the settings merged from a write's read are all of it."""
    return not any(spec.block == block for spec in (*profile.channels.values(), *profile.status))


def _ingest(state: DeviceState, ws: WriteState, now: Instant, ctx: Ctx) -> DeviceState:
    """The setting raws of the request's last read, unless it predates a write that may have applied.

    The setting's block counts as read (BLOCK B9) only when it holds settings alone: its channels and status words
    are the poll's to ingest, so their freshness never outlives their value and a status change fires its event.
    """
    if not ws.fresh or ws.kind == Verdict.UNCONFIRMED and ws.last_read is None:
        return state
    settings = MappingProxyType({**state.settings, **ws.fresh})
    home = ctx.profile.settings[_key(ws)].block
    if not _settings_only(ctx.profile, home):
        return replace(state, settings=settings)
    block = next(b for b in ctx.profile.blocks if b.key == home)     # a written setting lies in a block (V3)
    read, _ = block_step(state.blocks.get(home, BlockState(BlockKind.DUE)), _READ_OK, now, block, ctx)
    return replace(state, settings=settings, blocks=MappingProxyType({**state.blocks, home: read}))


def write_finish(state: DeviceState, ws: WriteState, now: Instant, day: LocalDay,
                 ctx: Ctx) -> tuple[Snapshot, tuple[Effect, ...], WriteResult]:
    """An admitted request's verdict: setting_change, record, LOCK event, budget, values read, and Persist."""
    # the budget is spent once, at `sent_at`, for a committed request that was not cancelled; Persist when a lock
    # or the budget changed
    key, result = _key(ws), write_result(ws, now)
    verdict = LockEvent("verdict", ws.lock_reason is not None, ws.lock_reason, ws.raw, result.final)
    lock, saves = lock_step(state.locks.get(key, UNLOCKED), verdict, now)
    spent = ws.committed and ws.kind != Verdict.CANCELLED
    budget = budget_prune(budget_consume(state.budget, key, ws.sent_at), now) if spent else state.budget
    persist = spent or any(isinstance(effect, Persist) for effect in saves)
    new = replace(state, seq=state.seq + 1, locks=MappingProxyType({**state.locks, key: lock}), budget=budget,
                  write_log=(*state.write_log, _record(ws, result))[-WRITE_LOG_CAP:], writing=state.writing - {key},
                  saved_mono=now.mono if persist else state.saved_mono)
    effects: tuple[Effect, ...] = (Persist(),) if persist else ()
    return Snapshot(_ingest(new, ws, now, ctx), (_event(ws, result, ctx),), now, day), effects, result


def fallback_finish(state: DeviceState, ws: WriteState, now: Instant) -> tuple[DeviceState, WriteResult]:
    """The verdict when anything raised: committed → UNCONFIRMED and locked, else REFUSED(internal); no effects.

    The request goes into the write log like any admitted one, and a committed one spends the budget at its
    `sent_at` (now when the write's result never got stepped): its frame may have landed.
    """
    # no table and nothing that can raise: the lock is set directly, and the key leaves `writing`
    key, locks, budget = _key(ws), state.locks, state.budget
    if ws.committed:
        ws = replace(ws, kind=Verdict.UNCONFIRMED, lock_reason=LockReason.UNCONFIRMED, pending=None)
        lock = LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, now.wall, ws.raw, ws.last_read)
        locks = MappingProxyType({**locks, key: lock})
        budget = budget_prune(budget_consume(budget, key, ws.sent_at or now), now)
    else:
        ws = replace(ws, kind=Verdict.REFUSED, refusal=Refusal(RefusalReason.INTERNAL), lock_reason=None, pending=None)
    result = write_result(ws, now)
    log = (*state.write_log, _record(ws, result))[-WRITE_LOG_CAP:]
    return replace(state, locks=locks, budget=budget, write_log=log, writing=state.writing - {key}), result
