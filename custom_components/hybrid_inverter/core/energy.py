"""Energy sources (DEVELOPING §9.1, §9.2) and ENERGY (DEVELOPING §6.7): a left Riemann sum on the real sample stamps,
and the reset action that steps its E4/E9."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType

from .effects import Effect, Persist
from .fsm import Executable
from .profile import BatterySourceSpec, Counter, EnergyPolicy
from .state import ActionResult, CounterKind, CounterState, DeviceState, EffectiveOptions, EnergyEvent, Snapshot
from .tables import ENERGY
from .types import ActionKind, BatterySource, Instant, LocalDay, Outcome, Value

_J_PER_KWH = 3.6e6
_BATTERY = ("battery_charge", "battery_discharge")

type _Update = tuple[CounterState, tuple[Effect, ...]]


def _number(value: Value) -> float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _battery_spec(policy: EnergyPolicy, options: EffectiveOptions) -> BatterySourceSpec | None:
    return next((spec for spec in policy.battery if spec.kind == options.battery_source), None)


def source_channels(counter: Counter, policy: EnergyPolicy, options: EffectiveOptions) -> tuple[str, ...]:
    """The channels a counter's source reads; a sample needs every one of them read in its cycle."""
    if counter.source in _BATTERY:
        spec = _battery_spec(policy, options)
        if spec is None:
            return ()
        return tuple(name for name in spec.channels if name is not None)
    return (counter.source.partition(":")[2],)


def battery_power_w(values: Mapping[str, Value], policy: EnergyPolicy, options: EffectiveOptions) -> float | None:
    """Battery power in W, positive while charging, after the owner's sign option and deadband (DEVELOPING §9.2)."""
    spec = _battery_spec(policy, options)
    if spec is None:
        return None
    if spec.kind == BatterySource.BATTERY_POWER:
        power = _number(values.get(spec.power or ""))
    else:
        voltage, current = _number(values.get(spec.voltage or "")), _number(values.get(spec.current or ""))
        power = None if voltage is None or current is None else voltage * current
    if power is None:
        return None
    power = power if spec.positive_is_charge else -power
    power = -power if options.battery_inverted else power
    return 0.0 if abs(power) < options.deadband_w else power


def source_power(counter: Counter, values: Mapping[str, Value], policy: EnergyPolicy,
                 options: EffectiveOptions) -> float | None:
    """The power (W, never negative) that feeds a counter, or None when its source has no value."""
    if counter.source in _BATTERY:
        power, positive = battery_power_w(values, policy, options), counter.source == "battery_charge"
    else:
        direction, _, channel = counter.source.partition(":")
        power, positive = _number(values.get(channel)), direction == "positive"
    if power is None:
        return None
    return max(0.0, power if positive else -power)


def _dt(s: CounterState, e: EnergyEvent) -> float | None:
    return None if s.last_mono is None else e.at.mono - s.last_mono


def _within_gap(s: CounterState, e: EnergyEvent, max_gap_s: float) -> bool:
    dt = _dt(s, e)
    return dt is not None and 0 < dt <= max_gap_s


def _e1(s: CounterState, e: EnergyEvent, max_gap_s: float) -> _Update:
    return replace(s, kind=CounterKind.PRIMED, last_mono=e.at.mono, last_power_w=e.power_w), ()


def _rejected(s: CounterState, e: EnergyEvent, max_gap_s: float) -> _Update:
    """E3 and E8: a spike is counted and never integrated."""
    return replace(s, kind=CounterKind.EMPTY, rejected_samples=s.rejected_samples + 1), ()


def _reset(s: CounterState, e: EnergyEvent, max_gap_s: float) -> _Update:
    """E4 and E9."""
    return replace(s, kind=CounterKind.EMPTY, total_kwh=0.0, today_kwh=0.0), (Persist(),)


def _e5(s: CounterState, e: EnergyEvent, max_gap_s: float) -> _Update:
    delta = (s.last_power_w or 0.0) * (_dt(s, e) or 0.0) / _J_PER_KWH
    return replace(s, total_kwh=s.total_kwh + delta, today_kwh=s.today_kwh + delta, last_mono=e.at.mono,
                   last_power_w=e.power_w), ()


def _e6(s: CounterState, e: EnergyEvent, max_gap_s: float) -> _Update:
    return replace(s, skipped_gaps=s.skipped_gaps + 1, last_mono=e.at.mono, last_power_w=e.power_w), ()


def _e7(s: CounterState, e: EnergyEvent, max_gap_s: float) -> _Update:
    return replace(s, kind=CounterKind.EMPTY), ()


ENERGY_EXEC: Executable[CounterState, EnergyEvent, float] = Executable(
    ENERGY,
    guards=MappingProxyType({"within_gap": _within_gap}),
    updates=MappingProxyType({"E1": _e1, "E3": _rejected, "E4": _reset, "E5": _e5, "E6": _e6,
                              "E7.sample_none": _e7, "E7.gap": _e7, "E8": _rejected, "E9": _reset}),
)


def energy_step(state: CounterState, event: EnergyEvent, day: LocalDay, max_gap_s: float,
                limit_w: float) -> tuple[CounterState, tuple[Effect, ...]]:
    """Step one counter after the day pre-step, a sample above `limit_w` being a spike; the edge's effects."""
    # every time comes from the sample's stamp `event.at`; the effects are E4/E9's Persist
    if day.key > state.day_key:
        state = replace(state, today_kwh=0.0, day_key=day.key)
    if event.kind == "sample_valid" and event.power_w is not None and abs(event.power_w) > limit_w:
        event = replace(event, kind="sample_implausible")
    step = ENERGY_EXEC.step(state, event, max_gap_s)
    return step.state, step.effects


def reset_energy(state: DeviceState, counters: frozenset[str], now: Instant,
                 day: LocalDay) -> tuple[Snapshot, tuple[Effect, ...], ActionResult]:
    """Reset the chosen counters to zero (E4/E9) with one save; the outcome counts them."""
    energy, effects = dict(state.energy), ()
    chosen = sorted(key for key in counters if key in energy)
    for key in chosen:              # a reset integrates nothing, so the gap and the spike limit play no part
        energy[key], out = energy_step(energy[key], EnergyEvent("reset", now), day, 0.0, 0.0)
        effects += out
    save = any(isinstance(effect, Persist) for effect in effects)
    new = replace(state, seq=state.seq + 1, energy=MappingProxyType(energy),
                  saved_mono=now.mono if save else state.saved_mono,
                  shown_energy=MappingProxyType(energy) if save else state.shown_energy)
    result = ActionResult(ActionKind.RESET_ENERGY, Outcome.OK, MappingProxyType({"count": str(len(chosen))}))
    return Snapshot(new, (), now, day), (Persist(),) if save else (), result
