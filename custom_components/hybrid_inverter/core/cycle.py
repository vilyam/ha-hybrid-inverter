"""The poll cycle's reducer (DEVELOPING §6.5) and the read actions: one sequence's results in, the next snapshot out."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

from .effects import Effect, Persist, PlannedRequest, ReadRegisters, TxFailed, TxOk, TxResult
from .canon import CANON
from .energy import energy_step, source_channels, source_power
from .grid import grid_step, presence
from .identity import classify, compare, identity_step, rated_power
from .link import link_step
from .profile import Counter, Profile, StatusWord
from .schedule import step_blocks
from .state import (REQUEST_LOG_CAP, ActionResult, BlockEvent, CounterKind, CounterState, Ctx, DeviceState,
                    DomainEvent, EndpointView, EnergyEvent, GridEvent, Held, IdentityEvent, IdentityKind, LinkEvent,
                    RequestRecord, Snapshot)
from .types import ABORTS, LINK_FAILS, ActionKind, Cadence, Instant, LinkError, LocalDay, Outcome, Value

_SILENT_S = 300.0          # LINK L9: no request of ours on the endpoint got a reply for this long
_ENERGY_SAVE_S = 60.0      # energy alone saves at most once a minute (step 9)
_HELD_S, _HELD_STEP = 60.0, 2.0      # a temperature shows a reading held this long, or this far off at once
_HELD = frozenset(key for key, c in CANON.items() if c.device_class == "temperature")
_READS = {"same": "read_same", "different": "read_different", "glitch": "read_glitch"}
_REPROBED = {"read_same": Outcome.SAME, "read_different": Outcome.SUSPECT}
_TICK, _FORCE = BlockEvent("tick"), BlockEvent("force")
_NO_COUNTER = CounterState(CounterKind.EMPTY)
_NONE: Mapping[str, str] = MappingProxyType({})

type _Effects = tuple[Effect, ...]


def _changes(prev: int, cur: int, word: StatusWord) -> list[tuple[int, str, str]]:
    """(bit number, key, raised|cleared) of every bit that changed: named bits in importance order, then the rest."""
    flipped, now_set = word.active_bits(prev ^ cur), set(word.active_bits(cur))
    named = dict(word.bits)
    order = [bit for bit, _ in word.bits if bit in flipped] + [bit for bit in flipped if bit not in named]
    return [(bit, named.get(bit, "other"), "raised" if bit in now_set else "cleared") for bit in order]


def bit_transitions(prev: int, cur: int, word: StatusWord) -> tuple[tuple[str, str], ...]:
    """The (bit key, raised|cleared) changes between two raws of a status word; an unnamed bit is `other`."""
    return tuple((key, kind) for _, key, kind in _changes(prev, cur, word))


def _replied(results: tuple[TxResult, ...]) -> bool:
    """A reply arrived: a TxOk, or an exception or implausible reply."""
    return any(isinstance(r, TxOk) or r.error not in LINK_FAILS for r in results)


def _link_event(results: tuple[TxResult, ...], replied: bool, now: Instant, endpoint: EndpointView) -> LinkEvent:
    if replied:
        return LinkEvent("ok")
    error = next((r.error for r in results if isinstance(r, TxFailed) and r.error in LINK_FAILS), LinkError.UNKNOWN)
    silent = endpoint.last_reply_mono is None or now.mono - endpoint.last_reply_mono >= _SILENT_S
    return LinkEvent("fail", error, silent)


def _identity_event(results: tuple[TxResult, ...], state: DeviceState, ctx: Ctx) -> IdentityEvent | None:
    """read_failed when an identity request failed, a comparison when the whole group was read, else nothing."""
    profile = ctx.profile
    keys = {block.key for block in profile.identity.blocks}
    mine = [r for r in results if r.key in keys]
    if any(isinstance(r, TxFailed) for r in mine):
        return IdentityEvent("read_failed")
    responses = {r.key: r.response for r in mine if isinstance(r, TxOk)}
    if set(responses) != keys:
        return None
    reading = classify(responses, profile, ctx.engine)
    return IdentityEvent(_READS[compare(reading, state.identity.expected, profile.identity)], reading)


def _read_identity(state: DeviceState, results: tuple[TxResult, ...], now: Instant,
                   ctx: Ctx) -> tuple[DeviceState, _Effects, str | None]:
    """Step 3: IDENTITY takes the group's reading; a reading of the expected inverter refreshes its fields."""
    event = _identity_event(results, state, ctx)
    if event is None:
        return state, (), None
    identity, effects = identity_step(state.identity, event, now, ctx.profile)
    seen = event.reading.identity if event.kind == "read_same" and event.reading is not None else None
    values = state.identity_values if seen is None else seen.flat()
    return replace(state, identity=identity, identity_values=values), effects, event.kind


def _block_event(result: TxResult, replied: bool) -> BlockEvent:
    if isinstance(result, TxOk):
        return BlockEvent("read_ok")
    return BlockEvent("read_failed", result.error, result.code, replied)


def _stamp(channels: Iterable[str], data: Mapping[str, TxOk], profile: Profile) -> Instant | None:
    """The later reply stamp of the blocks holding `channels`, when every one was ingested in this cycle."""
    specs = [profile.channels.get(name) for name in channels]
    if not specs or any(spec is None or spec.block not in data for spec in specs):
        return None
    return max((data[spec.block].at for spec in specs if spec is not None), key=lambda at: at.mono)


def _grid(state: DeviceState, data: Mapping[str, TxOk], ctx: Ctx) -> tuple[DeviceState, tuple[DomainEvent, ...], bool]:
    """Step 6: a fresh sample of both grid channels, never reused, stamped with its later reply."""
    at = _stamp((ctx.profile.grid.voltage, ctx.profile.grid.frequency), data, ctx.profile)
    present = None if at is None else presence(state.values, state.settings, ctx.profile, ctx.options)
    if at is None or present is None:
        return state, (), False
    grid, events, saved = grid_step(state.grid, GridEvent("sample_present" if present else "sample_absent", at), ctx)
    return replace(state, grid=grid), events, saved


def _rated_power(state: DeviceState, profile: Profile) -> float:
    """The identity's rated power, else the model's hardware, else the family's maximum (DEVELOPING §9.4)."""
    return rated_power(state.identity.expected, profile) or profile.energy.max_power_w


def _energy_event(counter: Counter, state: DeviceState, data: Mapping[str, TxOk], now: Instant, ctx: Ctx,
                  ingest: bool) -> EnergyEvent | None:
    if not ingest:
        return EnergyEvent("gap", now)
    policy = ctx.profile.energy
    at = _stamp(source_channels(counter, policy, ctx.options), data, ctx.profile)
    if at is None:
        return None
    power = source_power(counter, state.values, policy, ctx.options)
    return EnergyEvent("sample_none", at) if power is None else EnergyEvent("sample_valid", at, power)


def _record(counter: CounterState | None) -> tuple[float, float, str] | None:
    return None if counter is None else (counter.total_kwh, counter.today_kwh, counter.day_key)


def _energy(state: DeviceState, data: Mapping[str, TxOk], now: Instant, day: LocalDay, ctx: Ctx,
            ingest: bool) -> tuple[DeviceState, bool]:
    """Step 7: one event per counter whose source was read in this cycle, `gap` for all while not ingesting."""
    limit = ctx.profile.energy.plausible_factor * _rated_power(state, ctx.profile)
    energy = dict(state.energy)
    for counter in ctx.profile.energy.counters:
        event = _energy_event(counter, state, data, now, ctx, ingest)
        if event is not None:      # a poll never resets, so no edge taken here emits Persist (step 9 saves)
            energy[counter.key], _ = energy_step(energy.get(counter.key, _NO_COUNTER), event, day, ctx.max_gap_s,
                                                 limit)
    changed = any(_record(energy[key]) != _record(state.energy.get(key)) for key in energy)
    return replace(state, energy=MappingProxyType(energy)), changed


def _held(held: Mapping[str, Held], decoded: Mapping[str, Value], now: Instant) -> Mapping[str, Held]:
    """Step 4: a temperature shows a new reading once it has held for a minute, or at once 2 °C away; a reading
    that toggles between two degrees changes nothing."""
    out = dict(held)
    for key in _HELD & decoded.keys():
        value, old = decoded[key], held.get(key)
        if not isinstance(value, int | float) or isinstance(value, bool):
            out.pop(key, None)
        elif old is None or value == old.shown or abs(value - old.shown) >= _HELD_STEP:
            out[key] = Held(value)
        elif value != old.candidate or old.since_mono is None:
            out[key] = Held(old.shown, value, now.mono)
        elif now.mono - old.since_mono >= _HELD_S:
            out[key] = Held(value)
    return MappingProxyType(out)


def _status_events(state: DeviceState, status: Mapping[str, int], ctx: Ctx) -> tuple[DomainEvent, ...]:
    """Step 8: bit changes after the baseline read; warnings say whether the owner ignores them."""
    if not state.status_baseline:
        return ()
    events = []
    for word in ctx.profile.status:
        prev, cur = state.status.get(word.key), status.get(word.key)
        for bit, code, kind in () if prev is None or cur is None else _changes(prev, cur, word):
            attributes: dict[str, Any] = {"code": code, "bit": bit}
            if word.key == "warning":
                attributes["muted"] = code in ctx.options.ignored_warnings
            events.append(DomainEvent(f"{word.key}_event", kind, MappingProxyType(attributes)))
    return tuple(events)


def _merge(old: Mapping[str, Any], new: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType({**old, **new}) if new else old


def _request_record(r: TxResult) -> RequestRecord:
    request = r.request
    count = request.count if isinstance(request, ReadRegisters) else len(request.values)
    fc = 3 if isinstance(request, ReadRegisters) else 16
    result, code = ("ok", None) if isinstance(r, TxOk) else (str(r.error), r.code)
    return RequestRecord(r.at.mono, fc, request.address, count, result, code, round(r.took_s * 1000))


def _reduce(state: DeviceState, results: tuple[TxResult, ...], now: Instant, day: LocalDay, ctx: Ctx,
            first: Mapping[str, BlockEvent]) -> tuple[Snapshot, _Effects, str | None]:
    """Steps 3-9 of DEVELOPING §6.5, for the poll and the read actions; `first` steps blocks before the replies."""
    state, effects, read = _read_identity(state, results, now, ctx)
    ingest = state.identity.kind == IdentityKind.CONFIRMED
    blocks = {block.key for block in ctx.profile.blocks}
    data = {r.key: r for r in results if isinstance(r, TxOk) and r.key in blocks} if ingest else {}
    decoded = ctx.engine.decode(ctx.profile, {key: r.response for key, r in data.items()})
    replied = _replied(results)
    steps = [*((key, event, now) for key, event in first.items()),
             *((r.key, _block_event(r, replied), r.at) for r in results if r.key in blocks)]
    state, logs = step_blocks(state, steps, ctx)
    status_events = _status_events(state, decoded.status, ctx)
    state = replace(state, values=_merge(state.values, decoded.values),
                    settings=_merge(state.settings, decoded.settings), status=_merge(state.status, decoded.status),
                    status_baseline=state.status_baseline or bool(decoded.status),
                    held=_held(state.held, decoded.values, now))
    state, grid_events, grid_saved = _grid(state, data, ctx)
    saved_mono = state.saved_mono
    state, energy_changed = _energy(state, data, now, day, ctx, ingest)
    save = grid_saved or energy_changed and (saved_mono is None or now.mono - saved_mono >= _ENERGY_SAVE_S)
    state = replace(state, seq=state.seq + 1, saved_mono=now.mono if save else saved_mono,
                    shown_energy=state.energy if save else state.shown_energy,
                    requests=(*state.requests, *map(_request_record, results))[-REQUEST_LOG_CAP:])
    effects = (*effects, *logs, *((Persist(),) if save else ()))
    return Snapshot(state, (*grid_events, *status_events), now, day), effects, read


def _session(state: DeviceState, started: bool, now: Instant, ctx: Ctx,
             endpoint: EndpointView) -> tuple[DeviceState, _Effects]:
    """Step 2: a new link session (LINK L1/L8, or another endpoint epoch) restarts IDENTITY and GRID's debounce.

    IDENTITY takes `session_started`, so nothing is ingested until the identity group reads the expected inverter in
    the new session; GRID takes `stale`, as after a gap (INV8). `epoch_seen` follows the endpoint, and the held
    temperatures start over, so the session's first reading shows at once.
    """
    if not started and endpoint.epoch == state.epoch_seen:
        return state, ()
    identity, logs = identity_step(state.identity, IdentityEvent("session_started"), now, ctx.profile)
    grid, _, _ = grid_step(state.grid, GridEvent("stale", now), ctx)
    return replace(state, identity=identity, grid=grid, epoch_seen=endpoint.epoch, held=MappingProxyType({})), logs


def reduce_cycle(state: DeviceState, results: tuple[TxResult, ...], now: Instant, day: LocalDay, ctx: Ctx,
                 endpoint: EndpointView) -> tuple[Snapshot, tuple[Effect, ...]]:
    """Reduce one poll (DEVELOPING §6.5): LINK, session, IDENTITY, ingest, BLOCK, GRID, ENERGY, status, Persist."""
    replied = _replied(results)
    link, effects = link_step(state.link, _link_event(results, replied, now, endpoint), now)
    state, logs = _session(replace(state, link=link), link.session != state.link.session, now, ctx, endpoint)
    snapshot, more, _ = _reduce(state, results, now, day, ctx, {block.key: _TICK for block in ctx.profile.blocks})
    return snapshot, (*effects, *logs, *more)


def _action_reads(action: ActionKind, profile: Profile) -> tuple[str, ...]:
    if action == ActionKind.REFRESH_SETTINGS:
        return tuple(block.key for block in profile.blocks if block.cadence == Cadence.SETTINGS)
    if action == ActionKind.REPROBE_IDENTITY:
        return tuple(block.key for block in profile.identity.blocks)
    raise ValueError(f"{action} is not a read action")


def _action_forces(action: ActionKind, profile: Profile) -> tuple[str, ...]:
    """refresh_settings forces the settings blocks; reprobe_identity every optional block (DEVELOPING §6.3)."""
    if action == ActionKind.REFRESH_SETTINGS:
        return _action_reads(action, profile)
    return tuple(block.key for block in profile.blocks if block.optional)


def plan_action(state: DeviceState, action: ActionKind, ctx: Ctx) -> tuple[PlannedRequest, ...]:
    """The requests of a read action: every settings block, or the identity group."""
    return ctx.engine.plan(ctx.profile, _action_reads(action, ctx.profile))


def _refresh_result(results: tuple[TxResult, ...], ingested: bool) -> ActionResult:
    """ok with the number of blocks ingested (none in a link session whose identity is not read yet), or failed."""
    error = next((r.error for r in results if isinstance(r, TxFailed) and r.error in ABORTS), None)
    if error is not None:
        return ActionResult(ActionKind.REFRESH_SETTINGS, Outcome.FAILED, MappingProxyType({"error": str(error)}))
    read = sum(isinstance(r, TxOk) for r in results) if ingested else 0
    return ActionResult(ActionKind.REFRESH_SETTINGS, Outcome.OK, MappingProxyType({"blocks": str(read)}))


def reduce_action(state: DeviceState, action: ActionKind, results: tuple[TxResult, ...], now: Instant, day: LocalDay,
                  ctx: Ctx, endpoint: EndpointView) -> tuple[Snapshot, tuple[Effect, ...], ActionResult]:
    """Reduce a read action: REFRESH_SETTINGS gives ok or failed, REPROBE_IDENTITY same, suspect or failed.

    The session rule of a poll applies: an action that opened a new link session ingests nothing until the identity
    group has read the expected inverter in it (REPROBE_IDENTITY reads that group first)."""
    forced = {key: _FORCE for key in _action_forces(action, ctx.profile)}
    state, logs = _session(state, False, now, ctx, endpoint)
    snapshot, effects, read = _reduce(state, results, now, day, ctx, forced)
    effects = (*logs, *effects)
    if action == ActionKind.REFRESH_SETTINGS:
        result = _refresh_result(results, state.identity.kind == IdentityKind.CONFIRMED)
    else:
        result = ActionResult(action, _REPROBED.get(read or "", Outcome.FAILED), _NONE)
    return snapshot, effects, result
