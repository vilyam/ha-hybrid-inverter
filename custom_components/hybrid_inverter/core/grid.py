"""Grid presence (DEVELOPING §9.7) and GRID (DEVELOPING §6.6): a gap-aware debounce that fires `lost` and `restored`."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from .effects import Effect, Persist
from .fsm import Executable
from .profile import Profile
from .state import Ctx, DomainEvent, EffectiveOptions, GridEvent, GridPhase, GridState
from .tables import GRID
from .types import Instant, Value

_STORED = {GridPhase.PRESENT: "present", GridPhase.ABSENT: "absent"}


def _range_slug(settings: Mapping[str, int], profile: Profile) -> str:
    """The slug of the range setting's last known raw, whatever its age; '' when it was never read."""
    spec = profile.settings.get(profile.grid.range_setting or "")
    raw = None if spec is None else settings.get(spec.key)
    table = None if spec is None or spec.enum is None else profile.enums.get(spec.enum)
    return "" if raw is None or table is None else table.slug(raw) or ""


def window(settings: Mapping[str, int], profile: Profile, options: EffectiveOptions) -> tuple[float, float]:
    """The voltage window presence uses: the custom one, else the range setting's, else the unknown window."""
    grid = profile.grid
    return options.grid_window_v or grid.windows_v.get(_range_slug(settings, profile),
                                                       grid.windows_v[grid.unknown_window])


def presence(values: Mapping[str, Value], settings: Mapping[str, int], profile: Profile,
             options: EffectiveOptions) -> bool | None:
    """Whether the grid sample is inside the voltage window and the frequency tolerance; None without a sample."""
    grid = profile.grid
    voltage, frequency = values.get(grid.voltage), values.get(grid.frequency)
    if not isinstance(voltage, int | float) or not isinstance(frequency, int | float):
        return None
    low, high = window(settings, profile, options)
    raw = settings.get(grid.nominal_setting) if grid.nominal_setting else None
    nominal = grid.nominal_default_hz if raw is None else grid.nominal_by_raw.get(raw, grid.nominal_default_hz)
    return low <= voltage <= high and abs(frequency - nominal) <= grid.tolerance_hz


@dataclass(frozen=True, slots=True)
class GridCtx:
    """One GRID step: the debounce options. Times come from the sample's own stamp."""

    loss_samples: int
    restore_after_s: float


type _Update = tuple[GridState, tuple[Effect | DomainEvent, ...]]


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, timezone.utc).isoformat(timespec="seconds")


def _grid_event(kind: str, lost_at: Instant | None, restored_at: Instant | None, duration_s: float | None,
                uncertain: bool) -> DomainEvent:
    return DomainEvent("grid_event", kind, MappingProxyType({
        "lost_at": None if lost_at is None else _iso(lost_at.wall),
        "restored_at": None if restored_at is None else _iso(restored_at.wall),
        "duration_s": duration_s, "uncertain": uncertain}))


def _single_sample_loss(s: GridState, e: GridEvent, c: GridCtx) -> bool:
    return c.loss_samples == 1


def _loss_confirmed(s: GridState, e: GridEvent, c: GridCtx) -> bool:
    return s.misses + 1 >= c.loss_samples


def _restore_confirmed(s: GridState, e: GridEvent, c: GridCtx) -> bool:
    return s.stable_since is not None and e.at.mono - s.stable_since.mono >= c.restore_after_s


def _baseline(s: GridState, e: GridEvent, phase: GridPhase, **fields: Any) -> _Update:
    """G1 and G2: the first sample is the baseline; `since` keeps the stored one when the phase is the same."""
    same = s.stored_phase == _STORED[phase]
    new = replace(s, kind=phase, since_wall=s.stored_since if same else e.at.wall, **fields)
    return new, () if same else (Persist(),)


def _g1(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return _baseline(s, e, GridPhase.PRESENT)


def _g2(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return _baseline(s, e, GridPhase.ABSENT, lost_at=None, lost_uncertain=True)


def _lose(s: GridState, at: Instant, uncertain: bool) -> _Update:
    """G5 and G8: the outage began at `at`."""
    new = replace(s, kind=GridPhase.ABSENT, lost_at=at, lost_uncertain=uncertain, since_wall=at.wall)
    return new, (_grid_event("lost", at, None, None, uncertain), Persist())


def _g4(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, after_gap=False), ()


def _g5(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return _lose(s, e.at, s.after_gap)


def _g6(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, kind=GridPhase.LOSING, misses=1, first_miss=e.at, lost_uncertain=s.after_gap), ()


def _g7(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, after_gap=True), ()


def _g8(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return _lose(s, s.first_miss or e.at, s.lost_uncertain)


def _g9(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, misses=s.misses + 1), ()


def _g10(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, kind=GridPhase.PRESENT, misses=0), ()


def _g11(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, kind=GridPhase.PRESENT, misses=0, after_gap=True), ()


def _g12(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, kind=GridPhase.RETURNING, stable_since=e.at), ()


def _g14(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, gap_during_outage=True), ()


def _g15(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    back = s.stable_since or e.at
    duration = None if s.lost_at is None else round(back.mono - s.lost_at.mono, 1)
    event = _grid_event("restored", s.lost_at, back, duration, s.lost_uncertain or s.gap_during_outage)
    new = replace(s, kind=GridPhase.PRESENT, since_wall=back.wall, lost_at=None, gap_during_outage=False,
                  after_gap=False)                         # a confirmed return: the present phase begins with no gap
    return new, (event, Persist())


def _g17(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, kind=GridPhase.ABSENT, stable_since=None), ()


def _g18(s: GridState, e: GridEvent, c: GridCtx) -> _Update:
    return replace(s, kind=GridPhase.ABSENT, stable_since=None, gap_during_outage=True), ()


GRID_EXEC: Executable[GridState, GridEvent, GridCtx] = Executable(
    GRID,
    guards=MappingProxyType({"single_sample_loss": _single_sample_loss, "loss_confirmed": _loss_confirmed,
                             "restore_confirmed": _restore_confirmed}),
    updates=MappingProxyType({"G1": _g1, "G2": _g2, "G4": _g4, "G5": _g5, "G6": _g6, "G7": _g7, "G8": _g8,
                              "G9": _g9, "G10": _g10, "G11": _g11, "G12": _g12, "G14": _g14, "G15": _g15,
                              "G17": _g17, "G18": _g18}),
)


def grid_step(state: GridState, event: GridEvent, ctx: Ctx) -> tuple[GridState, tuple[DomainEvent, ...], bool]:
    """Step GRID with one sample after its pre-step (a `stale` first after a gap); its events and whether it saved."""
    # every time comes from the sample's stamp `event.at`; `last_sample_mono` is written after every sample
    c = GridCtx(ctx.options.loss_samples, ctx.options.restore_after_s)
    effects: list[object] = []
    sample = event.kind != "stale"
    if sample and state.last_sample_mono is not None and event.at.mono - state.last_sample_mono > ctx.max_gap_s:
        stale = GRID_EXEC.step(state, GridEvent("stale", event.at), c)
        state, effects = stale.state, [*stale.effects]
    step = GRID_EXEC.step(state, event, c)
    state, effects = step.state, [*effects, *step.effects]
    if sample:
        state = replace(state, last_sample_mono=event.at.mono)
    return (state, tuple(x for x in effects if isinstance(x, DomainEvent)),
            any(isinstance(x, Persist) for x in effects))
