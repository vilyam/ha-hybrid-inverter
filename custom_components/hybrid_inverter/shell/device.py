"""DeviceShell: the pure core's interpreter for one inverter, with its locks, drain and cancellation (DEVELOPING §7).

One shell per loaded entry holds the device state between steps and performs what the reducers ask for:
- a poll cycle: plan, R-SEQ, reduce, then the effects, all under the device lock;
- a write: admission in the caller, then a task that performs the one pending action of each WRITE state, under
  the write lock and then the device lock, up to exactly one verdict;
- the read actions, the raw dump, an unlock and an energy reset;
- quiesce: the latch, the drain of the running writes and the final state.

Every snapshot committed outside a poll is published once; a poll publishes nothing (the coordinator does,
INV17); after the latch nothing is published or saved (INV19). A write task ends holding no lock, however it
ends (INV18), and a bug in it ends the write with the fallback verdict (DEVELOPING §7.4).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import replace
from functools import partial
from typing import Any, Protocol

from ..core.effects import (AwaitDeviceLock, AwaitUntil, AwaitWriteLock, CallerCancelled, Check, Clock, CoreOps,
                            DeviceLocked, Effect, Log, Pending, Persist, PlannedRequest, Port, PortError,
                            RecycleLink, Response, Shutdown, SlotReady, Transact, TxFailed, TxResult,
                            WriteInput, WriteLocked)
from ..core.persist import Persisted
from ..core.state import (ActionResult, Ctx, DeviceState, Snapshot, WriteCtx, WritePhase, WriteRequest, WriteResult,
                          WriteState)
from ..core.types import SILENT, ActionKind, Actor, Instant, LinkError
from .cancel import HeldLocks, Ticket, acquire_or_cancel, sleep_or_cancel
from .port import EndpointRecord, run_sequence

_LOGGER = logging.getLogger(__name__)
_DUMP_LOCK_WAIT_S = 10.0   # the raw dump waits this long at most for the device lock (DEVELOPING §13)
# the failures the raw dump records and goes on after: the device's refusal, or no frame back (a unit that answers an
# unknown query with silence loses that block only); any other failure is the port's, and the dump stops there
_DUMP_RECORDS: frozenset[LinkError] = SILENT | {LinkError.REJECTED}


class EffectSink(Protocol):
    """Where the shell's effects land; the coordinator implements it."""

    def publish(self, snapshot: Snapshot) -> None:
        """Publish a snapshot out of a poll: its data and the listeners, never a timer re-arm."""

    def log(self, level: str, code: str, params: Mapping[str, Any]) -> None:
        """Log a developer-facing line by its code."""

    def save(self, data_func: Callable[[], Persisted]) -> None:
        """Save the state with a 0-s delay; `data_func` builds it when the save runs."""


type Spawn = Callable[[Coroutine[Any, Any, Any], str], "asyncio.Task[Any]"]


async def _within(clock: Clock, seconds: float, tasks: set[asyncio.Task[Any]]) -> set[asyncio.Task[Any]]:
    """Wait for `tasks` for at most `seconds` of `clock`; return those still running."""
    grace = asyncio.ensure_future(clock.sleep_until(clock.now().mono + seconds))
    try:
        while tasks and not grace.done():
            done, _ = await asyncio.wait((*tasks, grace), return_when=asyncio.FIRST_COMPLETED)
            tasks -= done
    finally:
        grace.cancel()
    return tasks


async def _cancel_at(clock: Clock, mono: float, ticket: Ticket) -> None:
    await clock.sleep_until(mono)
    ticket.cancel()


async def _acquire_within(lock: asyncio.Lock, clock: Clock, seconds: float, held: HeldLocks) -> bool:
    """Acquire `lock` within `seconds` of `clock` (recorded in `held`); False when it is not had by then."""
    deadline = Ticket()
    timer = asyncio.ensure_future(_cancel_at(clock, clock.now().mono + seconds, deadline))
    try:
        return await acquire_or_cancel(lock, deadline, held)
    finally:
        timer.cancel()


def _never() -> bool:
    """A write's own requests are never stopped by the latch: a committed write runs to its verdict (§7.5)."""
    return False


def _any_reply(planned: PlannedRequest, response: Response) -> bool:
    """The raw dump records every reply: a block of an unknown layout is the evidence it is read for (§13)."""
    return True


def _transact_result(pending: Transact, results: tuple[TxResult, ...], at: Instant) -> TxResult:
    """A Transact's one result: its first failure, else its request's reply carrying the lead's replies, else CLOSED
    for a request that R-SEQ did not send (it would have gone out on another link session)."""
    failed = next((result for result in results if isinstance(result, TxFailed)), None)
    if failed is not None:
        return failed
    if len(results) == len(pending.lead) + 1:
        *lead, reply = results
        return replace(reply, lead=tuple(lead))
    return TxFailed(pending.planned.key, pending.planned.request, LinkError.CLOSED, None, at, 0.0)


def _dumped(results: tuple[TxResult, ...]) -> TxResult:
    """One block's result in the raw dump, from its one-request sequence: its reply, its refusal or its silent
    failure; PortError for any other failure, CLOSED for a block the latch stopped before its request."""
    if not results:
        raise PortError(LinkError.CLOSED)
    result = results[0]
    if isinstance(result, TxFailed) and result.error not in _DUMP_RECORDS:
        raise PortError(result.error, result.code)
    return result


class DeviceShell:
    """The interpreter of one inverter's core: polls, writes, actions, raw dumps and quiesce (DEVELOPING §7.7)."""

    def __init__(self, *, ops: CoreOps, ctx: Ctx, port: Port, clock: Clock, sink: EffectSink, initial: DeviceState,
                 spawn: Spawn, endpoint: EndpointRecord) -> None:
        """Start from `initial`; nothing runs until a poll, a write or an action is awaited."""
        self._ops, self._ctx, self._port, self._clock, self._sink = ops, ctx, port, clock, sink
        self._spawn, self._endpoint = spawn, endpoint
        now = clock.now()
        self._state = initial
        self._snap = Snapshot(initial, (), now, clock.local_day(now.wall))
        self._write_lock = asyncio.Lock()
        self._device_lock = asyncio.Lock()
        self._writes: dict[asyncio.Task[WriteResult], Ticket] = {}
        self._closing = False
        self._quiesce: asyncio.Task[Persisted] | None = None

    @property
    def snapshot(self) -> Snapshot:
        """The latest snapshot."""
        return self._snap

    @property
    def write_active(self) -> bool:
        """True while an admitted write request is unfinished."""
        return bool(self._state.writing)

    @property
    def closing(self) -> bool:
        """True from the quiesce latch on (INV19)."""
        return self._closing

    # ------------------------------------------------------------ polls, actions, raw dumps

    async def async_poll_cycle(self) -> Snapshot:
        """Run one poll cycle under the device lock; return the latest snapshot. Never raises, never publishes."""
        if self._closing:
            return self._snap
        async with self._device_lock:
            if not self._closing:                    # it may have latched while this poll waited (INV19)
                try:
                    await self._cycle()
                except Exception:
                    _LOGGER.exception("A poll cycle failed")
        return self._snap

    async def _cycle(self) -> None:
        """Plan, read under R-SEQ, reduce and commit, then the effects (none once latched); no Publish here."""
        plan = self._ops.plan_cycle(self._state, self._clock.now(), self._ctx)
        results = await self._read(plan, self._latched)
        if not results:                              # stopped before its first request: nothing to reduce
            return
        now = self._clock.now()
        snap, effects = self._ops.reduce_cycle(self._state, results, now, self._clock.local_day(now.wall), self._ctx,
                                               self._endpoint.view())
        self._commit(snap)
        await self._run(effects)

    async def async_action(self, action: ActionKind) -> ActionResult:
        """Run REFRESH_SETTINGS or REPROBE_IDENTITY as one sequence under the device lock (R-SEQ)."""
        if self._closing:
            return ActionResult.not_loaded(action)
        async with self._device_lock:
            if self._closing:
                return ActionResult.not_loaded(action)
            plan = self._ops.plan_action(self._state, action, self._ctx)
            results = await self._read(plan, self._latched)
            now = self._clock.now()
            snap, effects, result = self._ops.reduce_action(self._state, action, results, now,
                                                            self._clock.local_day(now.wall), self._ctx,
                                                            self._endpoint.view())
            self._settle(snap, effects)
            return result

    async def async_raw_dump(self) -> dict[str, TxResult]:
        """Read every identity block, block and probe block under the device lock, each block a one-request sequence
        of its own (R-SEQ), for the diagnostics."""
        # each block's result: a reply, a refusal or a silent failure (diagnostics renders them); PortError for any
        # other failure (the port itself), CLOSED after the latch, TIMEOUT when the device lock is not had within 10 s
        dump: dict[str, TxResult] = {}
        held = HeldLocks()
        try:
            got = not self._closing and await _acquire_within(self._device_lock, self._clock, _DUMP_LOCK_WAIT_S, held)
            if self._closing or not got:
                raise PortError(LinkError.CLOSED if self._closing else LinkError.TIMEOUT)
            for planned in self._ops.plan_dump(self._ctx):  # its own sequence: a silent block does not end the dump
                dump[planned.key] = _dumped(await self._read((planned,), self._latched, _any_reply))
        finally:
            held.release_all()
        return dump

    def unlock(self, key: str, actor: Actor) -> ActionResult:
        """Unlock a setting (the owner's action or repair): commit, save and publish; not_loaded once latched."""
        if self._closing:
            return ActionResult.not_loaded(ActionKind.UNLOCK_SETTING)
        now = self._clock.now()
        snap, effects, result = self._ops.unlock(self._state, key, actor, now, self._clock.local_day(now.wall))
        self._settle(snap, effects)
        return result

    def reset_energy(self, counters: frozenset[str]) -> ActionResult:
        """Reset the chosen energy counters: commit, save and publish; not_loaded once latched."""
        if self._closing:
            return ActionResult.not_loaded(ActionKind.RESET_ENERGY)
        now = self._clock.now()
        snap, effects, result = self._ops.reset_energy(self._state, counters, now, self._clock.local_day(now.wall))
        self._settle(snap, effects)
        return result

    async def _read(self, plan: tuple[PlannedRequest, ...], stop: Callable[[], bool],
                    plausible: Callable[[PlannedRequest, Response], bool] | None = None, *,
                    session: int | None = None) -> tuple[TxResult, ...]:
        """Send `plan` under R-SEQ on this device's endpoint (the block canaries unless told otherwise)."""
        return await run_sequence(self._port, plan, self._clock, quiet_s=self._ctx.quiet_s, endpoint=self._endpoint,
                                  plausible=plausible or partial(self._ops.plausible, self._ctx), stop=stop,
                                  session=session)

    def _latched(self) -> bool:
        return self._closing

    # ------------------------------------------------------------ commits and effects

    def _commit(self, snap: Snapshot) -> None:
        self._snap, self._state = snap, snap.state

    def _persisted(self) -> Persisted:
        """The state to save, built when the save runs."""
        return self._ops.to_persisted(self._state, self._clock.now())

    def _apply(self, effects: tuple[Effect, ...]) -> None:
        """Run the Log and Persist effects of a batch in order, each on its own; none once latched (INV19)."""
        for effect in effects:
            if self._closing:
                return
            try:
                if isinstance(effect, Log):
                    self._sink.log(effect.level, effect.code, effect.params)
                elif isinstance(effect, Persist):
                    self._sink.save(self._persisted)
            except Exception:
                _LOGGER.exception("The effect %s failed", type(effect).__name__)

    async def _run(self, effects: tuple[Effect, ...]) -> None:
        """Run a poll's effects in order; RecycleLink disconnects while the poll holds the device lock."""
        for effect in effects:
            if not isinstance(effect, RecycleLink):
                self._apply((effect,))
            elif not self._closing:
                try:
                    await self._port.recycle()
                except Exception:
                    _LOGGER.exception("Recycling the link failed")

    def _publish(self) -> None:
        if self._closing:
            return
        try:
            self._sink.publish(self._snap)
        except Exception:
            _LOGGER.exception("Publishing a snapshot failed")

    def _settle(self, snap: Snapshot, effects: tuple[Effect, ...]) -> None:
        """Commit a snapshot made outside a poll, run its effects and publish it once (nothing once latched)."""
        self._commit(snap)
        self._apply(effects)
        self._publish()

    # ------------------------------------------------------------ writes

    def _wctx(self) -> WriteCtx:
        """The context of one WRITE step: the state, the clock, the latch and the link session of this moment."""
        return WriteCtx(self._state, self._ctx, self._clock.now(), self._closing, self._endpoint.epoch)

    def _step(self, ws: WriteState, inp: WriteInput) -> WriteState:
        return self._ops.write_step(ws, inp, self._wctx()).state

    def _cancel_input(self) -> WriteInput:
        now = self._clock.now()
        return Shutdown(now) if self._closing else CallerCancelled(now)

    async def async_write(self, request: WriteRequest) -> WriteResult:
        """Run one write request to its one verdict; never raises but the CancelledError of a cancelled caller."""
        ws = self._ops.write_begin(request, self._wctx())
        try:
            ws = self._step(ws, Check(self._clock.now()))          # W1/W2, synchronous in the caller
        except Exception:
            _LOGGER.exception("Admitting the write of %s failed", request.key)
            return self._ops.write_fallback(self._state, ws, self._clock.now())[1]   # not admitted: nothing kept
        if ws.kind not in WritePhase:                              # refused on arrival: no task, state or event
            return self._ops.write_result(ws, self._clock.now())
        self._state = replace(self._state, writing=self._state.writing | {request.key})   # before any await
        ticket = Ticket()
        task: asyncio.Task[WriteResult] = self._spawn(self._run_write(ws, ticket), f"write {request.key}")
        self._writes[task] = ticket
        task.add_done_callback(self._writes.pop)
        try:
            return await asyncio.shield(task)                       # a caller's cancel never cancels the task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task.cancelled() and current is not None and current.cancelling() == 0:   # quiesce cancelled it
                return ticket.result or self._finish(ws, Shutdown(self._clock.now()))     # (or before it ran)
            ticket.cancel()                                         # applied when the task's current await ends
            raise

    async def _run_write(self, ws: WriteState, ticket: Ticket) -> WriteResult:
        """Perform the pending action of each WRITE state up to the verdict; the locks never outlive the task."""
        held = HeldLocks()
        try:
            try:
                while ws.kind in WritePhase:
                    inp = await self._perform(ws.pending, ticket, held)
                    if ticket.cancelled and not ws.committed:     # a cancel wins over the result of that await
                        inp = self._cancel_input()
                    ws = self._step(ws, inp)
            except asyncio.CancelledError:                        # quiesce after the grace, or HA's stage 2
                ticket.result = self._finish(ws, Shutdown(self._clock.now()))
                raise
            except Exception:                                     # a bug anywhere in this write
                _LOGGER.exception("The write of %s failed", ws.request.key)
                return self._commit_fallback(ws)
            return self._commit_verdict(ws)
        finally:
            held.release_all()

    async def _perform(self, pending: Pending | None, ticket: Ticket, held: HeldLocks) -> WriteInput:
        """Perform a write's pending action and return its result; the waits before the commit race the ticket."""
        if isinstance(pending, AwaitWriteLock):
            got = await acquire_or_cancel(self._write_lock, ticket, held)
            return WriteLocked(self._clock.now()) if got else self._cancel_input()
        if isinstance(pending, AwaitUntil):
            ready = await sleep_or_cancel(self._clock, pending.not_before_mono, ticket)
            return SlotReady(self._clock.now()) if ready else self._cancel_input()
        if isinstance(pending, AwaitDeviceLock):
            got = await acquire_or_cancel(self._device_lock, ticket, held)
            return DeviceLocked(self._clock.now()) if got else self._cancel_input()
        if isinstance(pending, Transact):                         # the pre-read, the write request and each read-back
            if pending.not_before_mono is not None:
                await self._clock.sleep_until(pending.not_before_mono)
            results = await self._read((*pending.lead, pending.planned), _never, session=pending.session)
            return _transact_result(pending, results, self._clock.now())
        raise TypeError(f"a write has no action to perform for {pending!r}")

    def _finish(self, ws: WriteState, inp: WriteInput) -> WriteResult:
        """Step a lifecycle input to the verdict and commit it, or commit the fallback's if the step raises."""
        try:
            ws = self._step(ws, inp)
        except Exception:
            _LOGGER.exception("Stopping the write of %s failed", ws.request.key)
            return self._commit_fallback(ws)
        return self._commit_verdict(ws)

    def _commit_verdict(self, ws: WriteState) -> WriteResult:
        """Commit a verdict through write_finish (the fallback's if that raises), run its effects, publish it."""
        now = self._clock.now()
        try:
            snap, effects, result = self._ops.write_finish(self._state, ws, now, self._clock.local_day(now.wall),
                                                           self._ctx)
        except Exception:
            _LOGGER.exception("Finishing the write of %s failed", ws.request.key)
            return self._commit_fallback(ws)
        self._settle(snap, effects)
        return result

    def _commit_fallback(self, ws: WriteState) -> WriteResult:
        """Commit the fallback verdict (no table, DEVELOPING §7.4), then save and publish it: it may hold a new lock."""
        now = self._clock.now()
        state, result = self._ops.write_fallback(self._state, ws, now)
        self._settle(Snapshot(state, (), now, self._clock.local_day(now.wall)), (Persist(),))
        return result

    # ------------------------------------------------------------ quiesce

    async def async_quiesce(self, grace_s: float) -> Persisted:
        """Latch, drain and stop: one shielded task for every caller; the final state (raises only if cancelled)."""
        if self._quiesce is None:
            self._latch()
            self._quiesce = self._spawn(self._drain(grace_s), "quiesce")
        try:
            return await asyncio.shield(self._quiesce)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if not self._quiesce.cancelled() or current is not None and current.cancelling():
                raise                                # the caller itself is cancelled
            return self._ops.to_persisted(self._state, self._clock.now())   # HA's stop cancelled the drain task

    def _latch(self) -> None:
        """From now on writes refuse, polls and actions return at once, and the pre-commit writes cancel (§7.5)."""
        self._closing = True
        for ticket in self._writes.values():
            ticket.cancel()

    async def _drain(self, grace_s: float) -> Persisted:
        """Await the running writes for at most the grace, cancel the rest, then take the device lock for good."""
        late = await _within(self._clock, grace_s, set(self._writes))
        for task in late:
            task.cancel()                            # each commits its verdict as it ends (§7.4)
        if late:
            await asyncio.wait(late)
        await self._device_lock.acquire()           # a poll in flight first ends its request and commits
        return self._ops.to_persisted(self._state, self._clock.now())
