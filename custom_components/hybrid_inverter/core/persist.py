"""The Store (DEVELOPING §9.6): its shape, the persisted part of the state, its shape check, and the bootstrap state.

The Store is the single source of truth for energy, the grid record, locks, the write budget and the write log.
Content without the shape of `Persisted` is no content: the runtime starts fresh, with totals at 0, which
`total_increasing` statistics read as a meter reset. Every Store key name is spelled in this module only.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from types import MappingProxyType
from typing import Any, Literal, TypedDict, cast

from .budget import budget_prune
from .state import (WRITE_LOG_CAP, BlockKind, BlockState, Budget, CounterKind, CounterState, Ctx, DeviceState,
                    GridPhase, GridState, Identity, IdentityKind, IdentityState, LinkKind, LinkState, LockKind,
                    LockState, WriteRecord)
from .types import Actor, Instant, LocalDay, LockReason, Verdict

# ---------------------------------------------------------------- the shape (the Store key is per entry)

STORE_VERSION = 1           # HA's Store versions the data
STORE_MINOR = 1


class EnergyRecord(TypedDict):
    """One energy counter: its total and its value for the stored local day."""

    total_kwh: float
    today_kwh: float
    day: str


class GridRecord(TypedDict):
    """The last grid phase and since when, for `grid_since` only."""

    phase: Literal["present", "absent"] | None
    since: float | None


class LockRecord(TypedDict):
    """A locked setting."""

    reason: str
    since: float
    requested: int | None
    observed: int | None


class BudgetRecord(TypedDict):
    """The write budget: wall stamps of the last 24 h and each setting's last send."""

    stamps: list[float]
    last_by_key: dict[str, float]


class WriteLogRecord(TypedDict):
    """One admitted write request."""

    request_id: str
    key: str
    verdict: str
    reason: str | None
    exception_code: int | None
    old: int | None
    requested: int
    final: int | None
    actor: str
    started: float
    finished: float


class Persisted(TypedDict):
    """The whole Store content of one entry."""

    saved_at: float
    energy: dict[str, EnergyRecord]
    grid: GridRecord
    locks: dict[str, LockRecord]
    budget: BudgetRecord
    write_log: list[WriteLogRecord]


# the top-level keys of Persisted
STORE_SAVED_AT = "saved_at"
STORE_ENERGY = "energy"
STORE_GRID = "grid"
STORE_LOCKS = "locks"
STORE_BUDGET = "budget"
STORE_WRITE_LOG = "write_log"

# the phase the grid binary sensor shows: on while present or losing, off while absent or returning
_STORED_PHASE: Mapping[GridPhase, Literal["present", "absent"]] = MappingProxyType({
    GridPhase.PRESENT: "present", GridPhase.LOSING: "present", GridPhase.ABSENT: "absent",
    GridPhase.RETURNING: "absent"})
_EMPTY: Mapping[Any, Any] = MappingProxyType({})

# ---------------------------------------------------------------- state -> Store


def _grid_record(grid: GridState) -> GridRecord:
    """The phase the binary sensor shows and since when; before the first sample, the stored record unchanged."""
    if grid.kind == GridPhase.UNKNOWN:
        return {"phase": grid.stored_phase, "since": grid.stored_since}
    return {"phase": _STORED_PHASE[grid.kind], "since": grid.since_wall}


def _log_record(r: WriteRecord) -> WriteLogRecord:
    return {"request_id": r.request_id, "key": r.key, "verdict": str(r.verdict), "reason": r.reason,
            "exception_code": r.exception_code, "old": r.old, "requested": r.requested, "final": r.final,
            "actor": str(r.actor), "started": r.started_wall, "finished": r.finished_wall}


def to_json(state: DeviceState, now: Instant) -> Persisted:
    """The Store content of a state: the energy records, the grid record, the locks, the pruned budget and the log."""
    budget = budget_prune(state.budget, now)
    return cast(Persisted, {
        STORE_SAVED_AT: now.wall,
        STORE_ENERGY: {key: {"total_kwh": c.total_kwh, "today_kwh": c.today_kwh, "day": c.day_key}
                       for key, c in state.energy.items()},
        STORE_GRID: _grid_record(state.grid),
        STORE_LOCKS: {key: {"reason": str(lock.reason), "since": lock.since_wall or now.wall,
                            "requested": lock.requested, "observed": lock.observed}
                      for key, lock in state.locks.items() if lock.kind == LockKind.LOCKED},
        STORE_BUDGET: {"stamps": list(budget.stamps), "last_by_key": dict(budget.last_by_key)},
        STORE_WRITE_LOG: [_log_record(r) for r in state.write_log[-WRITE_LOG_CAP:]],
    })


# ---------------------------------------------------------------- the shape check


type _Check = Callable[[object], bool]


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value: object) -> bool:
    return isinstance(value, str)


def _optional(check: _Check) -> _Check:
    return lambda value: value is None or check(value)


def _of(members: Iterable[str]) -> _Check:
    known = frozenset(map(str, members))
    return lambda value: isinstance(value, str) and value in known


# each record: field -> its check; unknown fields are ignored
_ENERGY = {"total_kwh": _number, "today_kwh": _number, "day": _text}
_GRID = {"phase": _optional(_of(_STORED_PHASE.values())), "since": _optional(_number)}
_LOCK = {"reason": _of(LockReason), "since": _number, "requested": _optional(_int), "observed": _optional(_int)}
_LOG = {"request_id": _text, "key": _text, "verdict": _of(Verdict), "reason": _optional(_text),
        "exception_code": _optional(_int), "old": _optional(_int), "requested": _int, "final": _optional(_int),
        "actor": _of(Actor), "started": _number, "finished": _number}


def _record(value: object, fields: Mapping[str, _Check]) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or not all(name in value and check(value[name]) for name, check in fields.items()):
        return None
    return {name: value[name] for name in fields}


def _records(value: object, fields: Mapping[str, _Check]) -> dict[str, Any] | None:
    """A mapping of key -> record, every record of the right shape."""
    if not isinstance(value, Mapping) or not all(map(_text, value)):
        return None
    found = {key: _record(item, fields) for key, item in value.items()}
    return None if None in found.values() else found


def _budget(value: object) -> BudgetRecord | None:
    if not isinstance(value, Mapping):
        return None
    stamps, last = value.get("stamps"), value.get("last_by_key")
    if not isinstance(stamps, list) or not all(map(_number, stamps)) or not isinstance(last, Mapping) \
            or not all(_text(k) and _number(v) for k, v in last.items()):
        return None
    return {"stamps": list(stamps), "last_by_key": dict(last)}


def from_json(obj: object) -> Persisted | None:
    """The Store content when it has the shape of `Persisted` (unknown keys ignored), else None."""
    if not isinstance(obj, Mapping) or not _number(obj.get(STORE_SAVED_AT)):
        return None
    log = obj.get(STORE_WRITE_LOG)
    parts = {STORE_ENERGY: _records(obj.get(STORE_ENERGY), _ENERGY), STORE_GRID: _record(obj.get(STORE_GRID), _GRID),
             STORE_LOCKS: _records(obj.get(STORE_LOCKS), _LOCK), STORE_BUDGET: _budget(obj.get(STORE_BUDGET)),
             STORE_WRITE_LOG: [_record(item, _LOG) for item in log] if isinstance(log, list) else None}
    if any(part is None for part in parts.values()) or None in parts[STORE_WRITE_LOG]:
        return None
    return cast(Persisted, {STORE_SAVED_AT: obj[STORE_SAVED_AT], **parts})


# ---------------------------------------------------------------- Store -> state


def _counter(record: EnergyRecord | None, day: LocalDay) -> CounterState:
    """A counter from its record: the total, and today's value only when the record is of the current day."""
    if record is None:
        return CounterState(CounterKind.EMPTY, day_key=day.key)
    today = record["today_kwh"] if record["day"] == day.key else 0.0
    return CounterState(CounterKind.EMPTY, total_kwh=record["total_kwh"], today_kwh=today, day_key=day.key)


def _lock(record: LockRecord | None) -> LockState:
    if record is None:
        return LockState(LockKind.UNLOCKED)
    return LockState(LockKind.LOCKED, LockReason(record["reason"]), record["since"], record["requested"],
                     record["observed"])


def _budget_state(record: BudgetRecord | None, now: Instant) -> Budget:
    """The stored budget pruned to 24 h (future stamps clamped); the write spacing runs on from the newest stamp."""
    if record is None:
        return Budget()
    pruned = budget_prune(Budget(tuple(record["stamps"]), MappingProxyType(dict(record["last_by_key"]))), now)
    newest = max(pruned.stamps, default=None)
    return Budget(pruned.stamps, pruned.last_by_key, None if newest is None else now.mono - (now.wall - newest))


def _write_record(r: WriteLogRecord) -> WriteRecord:
    return WriteRecord(r["request_id"], r["key"], Verdict(r["verdict"]), r["reason"], r["exception_code"], r["old"],
                       r["requested"], r["final"], Actor(r["actor"]), r["started"], r["finished"])


def bootstrap(loaded: Persisted | None, ctx: Ctx, expected: Identity, now: Instant, day: LocalDay) -> DeviceState:
    """The first state of a runtime: every machine initial, with the Store's energy, grid record, locks and budget."""
    profile, stored = ctx.profile, cast(Mapping[str, Any], loaded or {})
    energy, grid, locks = stored.get(STORE_ENERGY, {}), stored.get(STORE_GRID, {}), stored.get(STORE_LOCKS, {})
    counters = MappingProxyType({c.key: _counter(energy.get(c.key), day) for c in profile.energy.counters})
    return DeviceState(
        seq=0, link=LinkState(LinkKind.IDLE), identity=IdentityState(IdentityKind.UNVERIFIED, expected),
        blocks=MappingProxyType({block.key: BlockState(BlockKind.DUE) for block in profile.blocks}),
        values=_EMPTY, settings=_EMPTY, status=_EMPTY, status_baseline=False, identity_values=_EMPTY,
        grid=GridState(GridPhase.UNKNOWN, stored_phase=grid.get("phase"), stored_since=grid.get("since")),
        energy=counters,
        # one LOCK per setting with a write policy, whatever the control level; a stored lock of another key is gone
        locks=MappingProxyType({key: _lock(locks.get(key)) for key, spec in profile.settings.items()
                                if spec.write is not None}),
        budget=_budget_state(stored.get(STORE_BUDGET), now),
        write_log=tuple(_write_record(r) for r in stored.get(STORE_WRITE_LOG, [])[-WRITE_LOG_CAP:]),
        writing=frozenset(), requests=(), epoch_seen=0, saved_mono=now.mono, shown_energy=counters, held=_EMPTY)
