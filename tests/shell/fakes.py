"""Fakes for the shell tests: a CoreOps with scripted reducers, a recording sink, an eager spawn and a harness.

`FakeOps` is not the core. Its poll and actions are scripted (`plan`, `effects`, `patch`) and every reducer
records its calls. Its write path binds the frozen WRITE table (core/tables.py) with small stand-in guards and
updates, so a request walks the real DAG through the real pending actions: the write lock, the spacing, the
device lock, the pre-read of `BLOCK`, the FC16 and the read-backs. A guard refuses for the latch, a lock, a busy
key, an identity that is not confirmed or a key in `forbidden` (a stand-in for a lowered control level), each
judged on the WriteCtx the shell built for that step.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from custom_components.hybrid_inverter.core import tables
from custom_components.hybrid_inverter.core.ops import CORE_OPS
from custom_components.hybrid_inverter.core.effects import (AwaitDeviceLock, AwaitUntil, AwaitWriteLock,
                                                            CallerCancelled, Check, CoreOps, DeviceLocked, Effect,
                                                            Persist, PlannedRequest, Response, Shutdown, SlotReady,
                                                            Transact, TxFailed, TxOk, TxResult, WriteInput,
                                                            WriteLocked)
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.core.fsm import Executable, Step
from custom_components.hybrid_inverter.core.state import (ActionResult, Ctx, DeviceState, DomainEvent, EndpointView,
                                                          IdentityKind, IdentityState, LinkKind, LinkState, LockKind,
                                                          LockState, Refusal, Snapshot, WriteCtx, WriteEvent,
                                                          WritePhase, WriteRequest, WriteResult, WriteState)
from custom_components.hybrid_inverter.core.types import (ActionKind, Actor, Instant, LinkError, LocalDay,
                                                          LockReason, Outcome, RefusalReason, Verdict)
from custom_components.hybrid_inverter.shell.device import DeviceShell
from custom_components.hybrid_inverter.shell.port import EndpointRecord
from tests.support.builders import make_ctx, make_state
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE, MINI_REGISTERS
from tests.support.scripted_port import ScriptedPort

LIVE = PlannedRequest("live", ReadRegisters(100, 4))
STATUS = PlannedRequest("status", ReadRegisters(130, 2))
BLOCK = PlannedRequest("config", ReadRegisters(200, 8))   # every fake setting lives here
ADDRESS = MappingProxyType({f"s{n}": 200 + n for n in range(1, 6)})         # s1..s5 at 201..205
SPACING_S = 5.0          # the write spacing
SETTLE_S = 0.3           # the first read-back after an ack
GAP_S = 0.5              # between read-backs
ATTEMPTS = 3             # read-backs at most
_NOT_SENT = frozenset({LinkError.CLOSED, LinkError.PORT_BUSY, LinkError.PORT_MISSING, LinkError.PORT_ACCESS,
                       LinkError.CONFLICT})
_SIGNALS = {Check: "check", WriteLocked: "write_locked", SlotReady: "slot_ready", DeviceLocked: "device_locked",
            CallerCancelled: "caller_cancelled", Shutdown: "shutdown"}


def ready_state(**over: Any) -> DeviceState:
    """A device state ready to write: LINK up, identity confirmed; `over` replaces fields."""
    base = dict(link=LinkState(LinkKind.UP), identity=IdentityState(IdentityKind.CONFIRMED, MINI_IDENTITY))
    return make_state(MINI_PROFILE, **{**base, **over})


def fc16(key: str, raw: int) -> WriteRegisters:
    """The FC16 the fake write path sends for one setting."""
    return WriteRegisters(ADDRESS[key], (raw,))


def _word(e: WriteEvent, key: str) -> int | None:
    response = e.input.response
    return None if response is None else response[ADDRESS[key] - BLOCK.request.address]


def _locked(state: DeviceState, key: str) -> bool:
    lock = state.locks.get(key)
    return lock is not None and lock.kind == LockKind.LOCKED


def _read_back(at: Instant, wait_s: float) -> Transact:
    return Transact(BLOCK, at.mono + wait_s)


def _nothing(ws: WriteState, e: WriteEvent, c: WriteCtx) -> None:
    return None


@dataclass
class FakeOps:
    """The scripted reducers; `core()` binds them as a CoreOps."""

    plan: tuple[PlannedRequest, ...] = (LIVE,)
    effects: tuple[Effect, ...] = ()
    patch: dict[str, Any] = field(default_factory=dict)    # DeviceState fields the next poll's reduce sets
    implausible: set[str] = field(default_factory=set)      # block keys whose replies fail the canary
    forbidden: set[str] = field(default_factory=set)        # keys refused at W1 and W6 (a lowered level)
    action_plan: tuple[PlannedRequest, ...] = (BLOCK,)
    planned: int = 0                                         # plan_cycle calls
    cycles: list[tuple[tuple[TxResult, ...], EndpointView]] = field(default_factory=list)
    actions: list[tuple[ActionKind, tuple[TxResult, ...]]] = field(default_factory=list)
    finished: list[WriteState] = field(default_factory=list)     # write_finish calls: one setting_change each
    fallbacks: list[WriteState] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)               # the WRITE edges taken, in order

    def __post_init__(self) -> None:
        self._exec: Executable[WriteState, WriteEvent, WriteCtx] = Executable(
            tables.WRITE, guards=MappingProxyType(self._guards()), updates=MappingProxyType(self._updates()))

    def core(self) -> CoreOps:
        """These reducers as the CoreOps the shell interprets."""
        return CoreOps(self.plan_cycle, self.plausible, self.reduce_cycle, self.write_begin, self.write_step,
                       self.write_finish, self.write_result, self.write_fallback, self.plan_action,
                       self.reduce_action, self.unlock, self.reset_energy, self.to_persisted,
                       CORE_OPS.plan_dump, CORE_OPS.dump_entry)

    # ------------------------------------------------------------ the poll and the actions

    def plan_cycle(self, state: DeviceState, now: Instant, ctx: Ctx) -> tuple[PlannedRequest, ...]:
        """The scripted plan."""
        self.planned += 1
        return self.plan

    def plausible(self, ctx: Ctx, planned: PlannedRequest, response: Response) -> bool:
        """False for the blocks in `implausible`."""
        return planned.key not in self.implausible

    def reduce_cycle(self, state: DeviceState, results: tuple[TxResult, ...], now: Instant, day: LocalDay, ctx: Ctx,
                     endpoint: EndpointView) -> tuple[Snapshot, tuple[Effect, ...]]:
        """Record the cycle; the next seq with `patch` applied, and the scripted effects."""
        self.cycles.append((results, endpoint))
        new = replace(state, seq=state.seq + 1, **self.patch)
        return Snapshot(new, (), now, day), self.effects

    def plan_action(self, state: DeviceState, action: ActionKind, ctx: Ctx) -> tuple[PlannedRequest, ...]:
        """The scripted action plan."""
        return self.action_plan

    def reduce_action(self, state: DeviceState, action: ActionKind, results: tuple[TxResult, ...], now: Instant,
                      day: LocalDay, ctx: Ctx, endpoint: EndpointView) -> tuple[Snapshot, tuple[Effect, ...],
                                                                               ActionResult]:
        """Record the action; ok with the number of blocks read, and the scripted effects."""
        self.actions.append((action, results))
        read = sum(isinstance(r, TxOk) for r in results)
        result = ActionResult(action, "ok", MappingProxyType({"blocks": str(read)}))
        return Snapshot(replace(state, seq=state.seq + 1), (), now, day), self.effects, result

    def unlock(self, state: DeviceState, key: str, actor: Actor, now: Instant,
               day: LocalDay) -> tuple[Snapshot, tuple[Effect, ...], ActionResult]:
        """Unlock `key`; Persist when it was locked."""
        was = _locked(state, key)
        locks = MappingProxyType({k: v for k, v in state.locks.items() if k != key})
        snap = Snapshot(replace(state, seq=state.seq + 1, locks=locks), (), now, day)
        return snap, (Persist(),) if was else (), ActionResult(ActionKind.UNLOCK_SETTING, Outcome.OK,
                                                                MappingProxyType({"setting": key}))

    def reset_energy(self, state: DeviceState, counters: frozenset[str], now: Instant,
                     day: LocalDay) -> tuple[Snapshot, tuple[Effect, ...], ActionResult]:
        """Reset nothing, but as the core does it: one Persist, the count of counters."""
        result = ActionResult(ActionKind.RESET_ENERGY, Outcome.OK, MappingProxyType({"count": str(len(counters))}))
        return Snapshot(replace(state, seq=state.seq + 1), (), now, day), (Persist(),), result

    def to_persisted(self, state: DeviceState, now: Instant) -> Any:
        """What would be saved: the seq and the locked keys."""
        return {"seq": state.seq, "locked": sorted(k for k in state.locks if _locked(state, k))}

    # ------------------------------------------------------------ the write path

    def write_begin(self, req: WriteRequest, wctx: WriteCtx) -> WriteState:
        """A new request; an int value encodes as itself, anything else does not."""
        raw = req.value if isinstance(req.value, int) and not isinstance(req.value, bool) else None
        return WriteState(WritePhase.ADMITTING, req, raw, None, MappingProxyType({}), None, None, None, 0, None, None,
                          None, False, None, None)

    def write_step(self, ws: WriteState, inp: WriteInput, wctx: WriteCtx) -> Step[WriteState]:
        """One step of the real WRITE table on the fake guards and updates."""
        step = self._exec.step(ws, _event(ws, inp), wctx)
        self.steps.append(step.edge)
        return step

    def write_result(self, ws: WriteState, now: Instant) -> WriteResult:
        """The caller's result of a request at its verdict."""
        return WriteResult(ws.request.request_id, ws.request.key, Verdict(ws.kind), ws.refusal, ws.reject_meaning,
                           ws.reject_code, ws.old, ws.raw, ws.last_read, ws.request.at, now)

    def write_finish(self, state: DeviceState, ws: WriteState, now: Instant, day: LocalDay,
                     ctx: Ctx) -> tuple[Snapshot, tuple[Effect, ...], WriteResult]:
        """One setting_change, the lock, the spacing stamp of a committed request, Persist when either changed."""
        self.finished.append(ws)
        key = ws.request.key
        locks = dict(state.locks)
        if ws.lock_reason is not None:
            locks[key] = LockState(LockKind.LOCKED, ws.lock_reason, now.wall, ws.raw, ws.last_read)
        spent = ws.committed and ws.kind != Verdict.CANCELLED
        budget = replace(state.budget, last_send_mono=ws.sent_at.mono) if spent else state.budget
        new = replace(state, seq=state.seq + 1, locks=MappingProxyType(locks), budget=budget,
                      writing=state.writing - {key})
        event = DomainEvent("setting_change", str(ws.kind), MappingProxyType({"setting": key}), ws.request.user_id)
        effects: tuple[Effect, ...] = (Persist(),) if spent or ws.lock_reason else ()
        return Snapshot(new, (event,), now, day), effects, self.write_result(ws, now)

    def write_fallback(self, state: DeviceState, ws: WriteState, now: Instant) -> tuple[DeviceState, WriteResult]:
        """Committed: UNCONFIRMED and locked; otherwise REFUSED(internal); the key leaves `writing`."""
        self.fallbacks.append(ws)
        key, locks = ws.request.key, dict(state.locks)
        if ws.committed:
            ws = replace(ws, kind=Verdict.UNCONFIRMED, lock_reason=LockReason.UNCONFIRMED)
            locks[key] = LockState(LockKind.LOCKED, LockReason.UNCONFIRMED, now.wall, ws.raw, ws.last_read)
        else:
            ws = replace(ws, kind=Verdict.REFUSED, refusal=Refusal(RefusalReason.INTERNAL), lock_reason=None)
        return replace(state, locks=MappingProxyType(locks), writing=state.writing - {key}), self.write_result(ws, now)

    def _refusal(self, ws: WriteState, c: WriteCtx, *, arrival: bool) -> Refusal | None:
        key = ws.request.key
        checks = ((c.closing, RefusalReason.SHUTTING_DOWN), (key in self.forbidden, RefusalReason.CONTROL_LEVEL),
                  (c.state.identity.kind != IdentityKind.CONFIRMED, RefusalReason.IDENTITY),
                  (_locked(c.state, key), RefusalReason.LOCKED), (arrival and key in c.state.writing, RefusalReason.BUSY),
                  (ws.raw is None, RefusalReason.INVALID_VALUE))
        return next((Refusal(reason) for failed, reason in checks if failed), None)

    def _guards(self) -> dict[str, Callable[[WriteState, WriteEvent, WriteCtx], bool]]:
        return {
            "static_refusal": lambda ws, e, c: self._refusal(ws, c, arrival=True) is not None,
            "admission_refusal": lambda ws, e, c: self._refusal(ws, c, arrival=False) is not None,
            "already_set": lambda ws, e, c: _word(e, ws.request.key) == ws.raw,
            "rejected_lockable": lambda ws, e, c: e.input.code in (1, 2),
            "rejected_unchanged": lambda ws, e, c: e.input.code in (3, 7),
            "read_back_matches": lambda ws, e, c: _word(e, ws.request.key) == ws.raw,
            "can_retry": lambda ws, e, c: ws.attempts + 1 < ATTEMPTS,
            "had_read_back": lambda ws, e, c: ws.last_read is not None,
        }

    def _updates(self) -> dict[str, Callable[[WriteState, WriteEvent, WriteCtx], tuple[WriteState, tuple[Any, ...]]]]:
        def to(kind: WritePhase | Verdict, **fields: Any) -> Callable[..., tuple[WriteState, tuple[Any, ...]]]:
            return lambda ws, e, c: (replace(ws, kind=kind, **{k: v(ws, e, c) for k, v in fields.items()}), ())

        def spacing(ws: WriteState, e: WriteEvent, c: WriteCtx) -> AwaitUntil:
            last = c.state.budget.last_send_mono
            return AwaitUntil(0.0 if last is None else last + SPACING_S)

        def fresh(ws: WriteState, e: WriteEvent, c: WriteCtx) -> MappingProxyType[str, int]:
            return MappingProxyType({ws.request.key: _word(e, ws.request.key)})

        verify, none = WritePhase.VERIFYING, _nothing
        return {
            "W1": to(Verdict.REFUSED, refusal=lambda ws, e, c: self._refusal(ws, c, arrival=True)),
            "W2": to(WritePhase.WAITING, pending=lambda ws, e, c: AwaitWriteLock()),
            "W3": to(WritePhase.SPACING, pending=spacing),
            "W4": to(WritePhase.QUEUED, pending=lambda ws, e, c: AwaitDeviceLock()),
            "W5": to(WritePhase.PRE_READING, pending=lambda ws, e, c: Transact(BLOCK)),
            "W6": to(Verdict.REFUSED, refusal=lambda ws, e, c: self._refusal(ws, c, arrival=False), fresh=fresh,
                     pending=none),
            "W7": to(Verdict.SKIPPED, fresh=fresh, pending=none),
            "W8": to(WritePhase.SENDING, fresh=fresh, old=lambda ws, e, c: _word(e, ws.request.key),
                     committed=lambda ws, e, c: True,
                     pending=lambda ws, e, c: Transact(PlannedRequest(f"write:{ws.request.key}",
                                                                      fc16(ws.request.key, ws.raw)))),
            "W9": to(Verdict.REFUSED, refusal=lambda ws, e, c: Refusal(RefusalReason.PRE_READ_FAILED), pending=none),
            "W10": to(verify, sent_at=lambda ws, e, c: e.input.at, pending=lambda ws, e, c: _read_back(e.input.at,
                                                                                                         SETTLE_S)),
            "W11": to(verify, sent_at=lambda ws, e, c: e.input.at,
                      pending=lambda ws, e, c: _read_back(e.input.at, max(SETTLE_S, c.runtime.quiet_s))),
            "W12": to(Verdict.REJECTED, sent_at=lambda ws, e, c: e.input.at, reject_code=lambda ws, e, c: e.input.code,
                      lock_reason=lambda ws, e, c: LockReason.REJECTED, pending=none),
            "W13": to(Verdict.REJECTED, sent_at=lambda ws, e, c: e.input.at, reject_code=lambda ws, e, c: e.input.code,
                      pending=none),
            "W14": to(verify, sent_at=lambda ws, e, c: e.input.at, reject_code=lambda ws, e, c: e.input.code,
                      pending=lambda ws, e, c: _read_back(e.input.at, SETTLE_S)),
            "W15": to(Verdict.CANCELLED, sent_at=lambda ws, e, c: e.input.at, pending=none),
            "W16": to(Verdict.CONFIRMED, last_read=lambda ws, e, c: _word(e, ws.request.key), pending=none),
            "W17": to(verify, attempts=lambda ws, e, c: ws.attempts + 1, last_read=lambda ws, e, c: _word(e, ws.request.key),
                      pending=lambda ws, e, c: _read_back(e.input.at, GAP_S)),
            "W18": to(Verdict.MISMATCH, last_read=lambda ws, e, c: _word(e, ws.request.key),
                      lock_reason=lambda ws, e, c: LockReason.MISMATCH, pending=none),
            "W19": to(verify, attempts=lambda ws, e, c: ws.attempts + 1,
                      pending=lambda ws, e, c: _read_back(e.input.at, max(GAP_S, c.runtime.quiet_s))),
            "W20": to(Verdict.MISMATCH, lock_reason=lambda ws, e, c: LockReason.MISMATCH, pending=none),
            **{f"W{n}": to(Verdict.CANCELLED, pending=none) for n in range(22, 30)},
            **{edge: to(Verdict.UNCONFIRMED, lock_reason=lambda ws, e, c: LockReason.UNCONFIRMED, pending=none)
               for edge in ("W21", "W33")},
            "W31": to(Verdict.UNCONFIRMED, sent_at=lambda ws, e, c: e.input.at,     # the FC16 may have arrived
                      lock_reason=lambda ws, e, c: LockReason.UNCONFIRMED, pending=none),
        }


def _event(ws: WriteState, inp: WriteInput) -> WriteEvent:
    """The WRITE event of a shell result, as write.event_of maps it."""
    if not isinstance(inp, (TxOk, TxFailed)):
        return WriteEvent(_SIGNALS[type(inp)], inp)
    if not isinstance(inp.request, WriteRegisters):
        return WriteEvent("read_ok" if isinstance(inp, TxOk) else "read_failed", inp)
    if isinstance(inp, TxOk):
        return WriteEvent("acked", inp)
    if inp.error == LinkError.REJECTED:
        return WriteEvent("rejected", inp)
    return WriteEvent("not_sent" if inp.error in _NOT_SENT else "no_ack", inp)


@dataclass
class RecordingSink:
    """An EffectSink that records what reaches it; `fail_publish` / `fail_save` make it raise."""

    published: list[Snapshot] = field(default_factory=list)
    logs: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    saves: list[Callable[[], Any]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)               # every call, in order
    fail_publish: bool = False
    fail_save: bool = False

    def publish(self, snapshot: Snapshot) -> None:
        """Record a publish."""
        self.calls.append("publish")
        if self.fail_publish:
            raise RuntimeError("publish failed")
        self.published.append(snapshot)

    def log(self, level: str, code: str, params: Any) -> None:
        """Record a log line."""
        self.calls.append(f"log:{code}")
        self.logs.append((level, code, dict(params)))

    def save(self, data_func: Callable[[], Any]) -> None:
        """Record a save; `saved()` builds what it would write."""
        self.calls.append("save")
        if self.fail_save:
            raise RuntimeError("save failed")
        self.saves.append(data_func)

    def saved(self) -> list[Any]:
        """The data each recorded save would write now."""
        return [func() for func in self.saves]


@dataclass
class Spawner:
    """A Spawn that starts its tasks eagerly, as Home Assistant's background tasks do (or lazily), and keeps them."""

    tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    eager: bool = True

    def __call__(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        """Start `coro` as a task named `name`."""
        task = asyncio.Task(coro, loop=asyncio.get_running_loop(), name=name, eager_start=self.eager)
        self.tasks.append(task)
        return task

    def named(self, name: str) -> asyncio.Task[Any]:
        """The last task spawned under `name`."""
        return next(task for task in reversed(self.tasks) if task.get_name() == name)


@dataclass
class Harness:
    """A shell over the fakes, with everything a test reaches into."""

    shell: DeviceShell
    ops: FakeOps
    port: ScriptedPort
    clock: FakeClock
    sink: RecordingSink
    spawner: Spawner
    endpoint: EndpointRecord
    ctx: Ctx
    _ids: int = 0

    def request(self, key: str = "s1", value: Any = 7, *, actor: Actor = Actor.ADMIN) -> WriteRequest:
        """A write request for `key`, made now."""
        self._ids += 1
        return WriteRequest(f"request-{self._ids}", key, value, actor, "user-1", self.clock.now())

    def write(self, key: str = "s1", value: Any = 7) -> asyncio.Task[WriteResult]:
        """Start `async_write` in a caller task of its own."""
        return asyncio.ensure_future(self.shell.async_write(self.request(key, value)))

    def locked(self, key: str = "s1") -> bool:
        """True while the committed state holds the setting locked."""
        return _locked(self.shell.snapshot.state, key)

    def locks_free(self) -> bool:
        """True when the shell holds neither its write lock nor its device lock (INV18)."""
        return not self.shell._write_lock.locked() and not self.shell._device_lock.locked()


def harness(ops: FakeOps | None = None, *, state: DeviceState | None = None, endpoint: EndpointRecord | None = None,
            clock: FakeClock | None = None, port: ScriptedPort | None = None, core: CoreOps | None = None) -> Harness:
    """A DeviceShell over FakeOps, a ScriptedPort on the mini profile's registers and a FakeClock."""
    ops = ops or FakeOps()
    clock = clock or FakeClock()
    port = port or ScriptedPort.from_registers(MINI_REGISTERS, clock=clock)
    sink, spawner = RecordingSink(), Spawner()
    endpoint = endpoint or EndpointRecord()
    ctx = make_ctx(MINI_PROFILE)
    shell = DeviceShell(ops=core or ops.core(), ctx=ctx, port=port, clock=clock, sink=sink,
                        initial=state or ready_state(), spawn=spawner, endpoint=endpoint)
    return Harness(shell, ops, port, clock, sink, spawner, endpoint, ctx)


async def settle(rounds: int = 30) -> None:
    """Let every runnable task run until it waits."""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def bounded[T](awaitable: Awaitable[T], seconds: float = 10.0) -> T:
    """Await `awaitable` for at most `seconds` of real time, so a broken shell fails a test instead of hanging it."""
    return await asyncio.wait_for(awaitable, seconds)
