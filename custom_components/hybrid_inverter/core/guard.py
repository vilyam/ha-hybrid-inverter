"""Write admission (DEVELOPING §8.2-§8.5): values to raws and back, the writable set, and the static and dynamic checks.

Each check reads the `WriteCtx` built for its step, so a request queued behind another is judged on the state of
its own moment and link session. The pre-read reads every block the dynamic rows judge (`admission_blocks`), so a
rule or mode-rule key takes its raw from that read under the device lock; only the snapshot's bounds take it from
the state while its block is FRESH (`specs.block_fresh`, as entity availability). An unknown value is refused,
never guessed. Refusal placeholders carry values only (`core.i18n` formatters).
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Literal

from .budget import budget_check, next_allowed_wall
from .canon import CANON
from .engine import scaled
from .i18n import fmt_local_time, fmt_setting, lcd_program
from .expr import Pred, derive_bounds, evaluate, keys
from .profile import ChannelSpec, EnumMap, ModeRule, Profile, Reg, Rule, SettingSpec
from .specs import block_fresh
from .state import (BlockKind, DeviceState, EffectiveOptions, IdentityKind, LinkKind, LockKind, Refusal, WriteCtx,
                    WriteRequest)
from .types import Actor, Cadence, Cap, ControlLevel, Kind, RefusalReason, SupportLevel, Tier, Value

_TOLERANCE = 1e-6                    # float noise in raw units: 28.8 / 0.1 is 287.99999999999997
_NONE: Mapping[str, Value] = MappingProxyType({})
_R = RefusalReason

type _Check = Refusal | None


class EncodeError(ValueError):
    """The value is no raw of its setting: not a number on its scale, not a slug of its enum, not a bool."""


# ---------------------------------------------------------------- values and raws

def _raw_of_slug(table: EnumMap | None, slug: object) -> int | None:
    return None if table is None else table.raw(slug)


def _slug(spec: SettingSpec, raw: int, enums: Mapping[str, EnumMap]) -> str | None:
    table = enums.get(spec.enum or "")
    return None if table is None else table.slug(raw)


def _number(spec: SettingSpec, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EncodeError(f"{spec.key}: {value!r} is not a number")
    try:
        number = float(value) / spec.scale
    except OverflowError as err:
        raise EncodeError(f"{spec.key}: {value!r} is out of every range") from err
    if not math.isfinite(number):
        raise EncodeError(f"{spec.key}: {value!r} is not a finite number")
    return number


def encode(spec: SettingSpec, value: float | int | str | bool, enums: Mapping[str, EnumMap]) -> int:
    """The raw that writes `value`: a number on the scale's grid, an enum slug's raw, or a bool's on/off raw."""
    if spec.kind == Kind.NUMBER:
        exact = _number(spec, value)
        if abs(exact - round(exact)) > _TOLERANCE:
            raise EncodeError(f"{spec.key}: {value!r} lies between two steps of {spec.scale}")
        return round(exact)
    slug = ("on" if value else "off") if spec.kind == Kind.BOOL and isinstance(value, bool) else value
    raw = _raw_of_slug(enums.get(spec.enum or ""), slug) if isinstance(slug, str) else None
    if raw is None:
        raise EncodeError(f"{spec.key}: {value!r} is no value of its enum")
    return raw


def decode_setting(spec: SettingSpec, raw: int, enums: Mapping[str, EnumMap]) -> tuple[Value, Mapping[str, Value]]:
    """A setting's value (a number, or an enum or bool slug) and attributes; specials and unmapped raws give None."""
    # DEVELOPING §5.5: a special raw gives {"special": slug}, an enum raw without a slug {"raw": raw}
    if raw in spec.special:
        return None, MappingProxyType({"special": spec.special[raw]})
    if spec.kind == Kind.NUMBER:
        return scaled(raw, spec.scale), _NONE
    slug = _slug(spec, raw, enums)
    return (slug, _NONE) if slug is not None else (None, MappingProxyType({"raw": raw}))


# ---------------------------------------------------------------- who may write what (DEVELOPING §8.5)

def _in_never_write(at: Reg, profile: Profile) -> bool:
    """A location inside the family's never-write ranges. V7 keeps every written setting of a loaded catalogue out of
    them, so this is a deliberate second line of defence on the FC16 path (DEVELOPING §8.2 row 2), not a rule."""
    return any(first <= word <= last for first, last in profile.never_write for word in at.addresses)


def _writable(spec: SettingSpec, profile: Profile) -> bool:
    """A write policy on a location outside never_write."""
    return spec.write is not None and not _in_never_write(spec.at, profile)


def automation_writable(spec: SettingSpec) -> bool:
    """A control-tier setting verified on this model: what owners and automations may write."""
    return spec.write is not None and spec.write.tier == Tier.CONTROL and spec.write.verified is not None


def writable_keys(profile: Profile, support: SupportLevel, level: ControlLevel) -> frozenset[str]:
    """The settings writable at this support and control level: none, the verified control tier, or all (§8.5)."""
    if support != SupportLevel.FULL or level == ControlLevel.MONITOR:
        return frozenset()
    return frozenset(key for key, spec in profile.settings.items()
                     if _writable(spec, profile) and (level == ControlLevel.EXPERT or automation_writable(spec)))


# ---------------------------------------------------------------- the current raws behind rules and bounds

def _channel_raw(spec: ChannelSpec, value: Value, enums: Mapping[str, EnumMap]) -> int | None:
    """The raw behind a channel's engineering value: an enum slug's raw, or the value divided by the scale."""
    if spec.enum is not None:
        return _raw_of_slug(enums.get(spec.enum), value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(value / spec.scale)


def _current(key: str, fresh: Mapping[str, int], values: Mapping[str, Value], c: WriteCtx) -> int | None:
    """A key's raw: the pre-read's setting or channel, else the state's while its block is FRESH; None if unknown."""
    profile, state = c.runtime.profile, c.state
    spec = profile.settings.get(key) or profile.channels.get(key)
    if key in fresh:
        return fresh[key]
    if isinstance(spec, ChannelSpec) and key in values:
        return _channel_raw(spec, values[key], profile.enums)
    if spec is None or not block_fresh(state, spec.block, c.now, c.runtime):
        return None
    if isinstance(spec, SettingSpec):
        return state.settings.get(key)
    return _channel_raw(spec, state.values.get(key), profile.enums)


def _view(preds: Iterable[Pred], fresh: Mapping[str, int], values: Mapping[str, Value],
          c: WriteCtx) -> Mapping[str, int | None]:
    return {key: _current(key, fresh, values, c) for pred in preds for key in keys(pred)}


def _judged(profile: Profile, key: str) -> tuple[tuple[ModeRule, ...], tuple[Rule, ...]]:
    """The mode rules that cover a setting, and the rules that name it: what the dynamic rows judge."""
    return (tuple(rule for rule in profile.mode_rules if rule.settings is None or key in rule.settings),
            tuple(rule for rule in profile.rules if key in keys(rule.expr)))


def admission_blocks(profile: Profile, key: str) -> tuple[str, ...]:
    """The blocks a write's pre-read reads: those of every key its mode rules and rules judge, its own block last."""
    modes, rules = _judged(profile, key)
    named = {spec.block for pred in (*(m.require for m in modes), *(r.expr for r in rules)) for name in keys(pred)
             if (spec := profile.settings.get(name) or profile.channels.get(name)) is not None}
    home = profile.settings[key].block
    return (*(block.key for block in profile.blocks if block.key in named - {home}), home)


def _cap(spec: SettingSpec, options: EffectiveOptions) -> int | None:
    """A written setting's installation cap in raws, rounded down so that no value above the cap passes."""
    limits = {Cap.CHARGE_VOLTAGE: options.charge_voltage_max_v, Cap.CHARGE_CURRENT: options.charge_current_max_a}
    limit = limits.get(spec.write.cap)                 # no cap, or the option is not set: None
    return None if limit is None else math.floor(limit / spec.scale + _TOLERANCE)


def _top(spec: SettingSpec, high: int, options: EffectiveOptions) -> int:
    cap = _cap(spec, options)
    return high if cap is None else min(high, cap)


def bounds(key: str, ctx: WriteCtx, fresh: Mapping[str, int]) -> tuple[int, int, int] | None:
    """A number setting's raw (min, max, step): static range ∩ cap ∩ the bounds its rules derive (DEVELOPING §8.4)."""
    # None without a numeric range; the interval may be empty (min > max). `fresh` is the pre-read, or {} for the
    # snapshot alone: a rule key absent from it comes from the state while its block is FRESH
    spec = ctx.runtime.profile.settings.get(key)
    if spec is None or spec.write is None or spec.write.range is None:
        return None
    rules = [rule.expr for rule in _judged(ctx.runtime.profile, key)[1]]
    low, high = derive_bounds(key, rules, _view(rules, fresh, _NONE, ctx))   # an unknown key bounds nothing
    static = spec.write.range
    top = _top(spec, static.max, ctx.runtime.options)
    return (static.min if low is None else max(static.min, low), top if high is None else min(top, high), static.step)


# ---------------------------------------------------------------- the static rows (DEVELOPING §8.2)

def _values(**values: str) -> Mapping[str, str]:
    return MappingProxyType(values)


def _out_of_range(spec: SettingSpec, low: int, high: int, enums: Mapping[str, EnumMap]) -> Refusal:
    canon = CANON.get(spec.key)
    unit = canon.unit if canon is not None and canon.unit else ""
    return Refusal(_R.OUT_OF_RANGE, placeholders=_values(min=fmt_setting(spec, low, enums),
                                                         max=fmt_setting(spec, high, enums), unit=unit))


def _permission(req: WriteRequest, spec: SettingSpec, c: WriteCtx) -> _Check:
    """Rows 3-5: the support level, the control level, and who asks."""
    ctx = c.runtime
    if ctx.support != SupportLevel.FULL:
        return Refusal(_R.SUPPORT_LEVEL)
    if req.key not in writable_keys(ctx.profile, ctx.support, ctx.options.control):
        return Refusal(_R.CONTROL_LEVEL)
    if req.actor == Actor.USER:
        return Refusal(_R.ACTOR)
    if req.actor == Actor.SYSTEM and not ctx.options.allow_automations:
        return Refusal(_R.AUTOMATIONS_OFF)
    if req.actor == Actor.SYSTEM and not automation_writable(spec):
        return Refusal(_R.ACTOR)
    return None


def _device(req: WriteRequest, spec: SettingSpec, c: WriteCtx, arrival: bool) -> _Check:
    """Rows 6-8: identity confirmed in this link session, the setting unlocked, on arrival no unfinished request."""
    state = c.state
    if state.identity.kind != IdentityKind.CONFIRMED or c.epoch != state.epoch_seen:     # a session since the poll
        return Refusal(_R.IDENTITY)
    lock = state.locks.get(req.key)                  # a key without a LOCK counts as unlocked
    if lock is not None and lock.kind == LockKind.LOCKED:
        return Refusal(_R.LOCKED, placeholders=_values(program=lcd_program(spec)))
    if arrival and req.key in state.writing:
        return Refusal(_R.BUSY)
    return None


def _value(req: WriteRequest, spec: SettingSpec, raw: int | None, c: WriteCtx) -> _Check:
    """Rows 9-10: the value encodes to a writable slug, or to a number inside range ∩ cap on its step."""
    enums, write = c.runtime.profile.enums, spec.write
    if raw is None:
        return Refusal(_R.INVALID_VALUE, placeholders=_values(value=str(req.value)))
    if write.values is not None and _slug(spec, raw, enums) not in write.values:
        return Refusal(_R.INVALID_VALUE, placeholders=_values(value=fmt_setting(spec, raw, enums)))
    if write.range is not None:
        low, high = write.range.min, _top(spec, write.range.max, c.runtime.options)
        if not low <= raw <= high or (raw - low) % write.range.step:
            return _out_of_range(spec, low, high, enums)
    return None


def _unsupported(state: DeviceState, block: str) -> bool:
    read = state.blocks.get(block)
    return read is not None and read.kind == BlockKind.UNSUPPORTED


def _link(c: WriteCtx) -> _Check:
    """Rows 11-12: LINK up, and every live block FRESH (an optional block the device does not have aside)."""
    state = c.state
    if state.link.kind != LinkKind.UP:
        return Refusal(_R.LINK_DOWN)
    live = [b.key for b in c.runtime.profile.blocks if b.cadence == Cadence.LIVE and not _unsupported(state, b.key)]
    return None if all(block_fresh(state, key, c.now, c.runtime) for key in live) else Refusal(_R.LIVE_STALE)


def _budget(req: WriteRequest, c: WriteCtx) -> _Check:
    """Rows 13-14, with the local time of the next allowed write."""
    budget, opts = c.state.budget, c.runtime.options
    refusal = budget_check(budget, req.key, c.now, opts)
    if refusal is None:
        return None
    retry = next_allowed_wall(budget, req.key, c.now, opts)          # a time whenever a budget row refuses
    return replace(refusal, placeholders=MappingProxyType(
        {**refusal.placeholders, "retry_at": fmt_local_time(retry, c.runtime.tz)}))


def static_check(req: WriteRequest, raw: int | None, ctx: WriteCtx, *, arrival: bool) -> Refusal | None:
    """The static rows of DEVELOPING §8.2 on the state of this step; the first failure wins (`busy` on arrival only)."""
    spec = ctx.runtime.profile.settings.get(req.key)
    if ctx.closing:
        return Refusal(_R.SHUTTING_DOWN)
    if spec is None or not _writable(spec, ctx.runtime.profile):
        return Refusal(_R.NOT_WRITABLE)
    return (_permission(req, spec, ctx) or _device(req, spec, ctx, arrival) or _value(req, spec, raw, ctx)
            or _link(ctx) or _budget(req, ctx))


# ---------------------------------------------------------------- the dynamic rows (DEVELOPING §8.3)

def _formatted(names: Iterable[str], view: Mapping[str, int | None], profile: Profile) -> Mapping[str, str]:
    """The current values of a rule's settings as the owner reads them."""
    return MappingProxyType({key: fmt_setting(profile.settings[key], raw, profile.enums) for key in sorted(names)
                             if key in profile.settings and (raw := view.get(key)) is not None})


def dynamic_check(req: WriteRequest, raw: int, fresh: Mapping[str, int], values: Mapping[str, Value],
                  ctx: WriteCtx) -> Refusal | None | Literal["skip"]:
    """DEVELOPING §8.3 on the fresh pre-read (setting raws, channel values): static rows, mode rules, unknowns, rules;
    "skip" if already set."""
    # the derived bounds are necessary conditions of the rules checked here, on the same values (DEVELOPING §8.4)
    refusal = static_check(req, raw, ctx, arrival=False)              # row 15: every static row but `busy`
    if refusal is not None:
        return refusal
    profile = ctx.runtime.profile
    modes, rules = _judged(profile, req.key)
    view = _view((*(rule.require for rule in modes), *(rule.expr for rule in rules)), fresh, values, ctx)
    failed = next((rule for rule in modes if evaluate(rule.require, view) is False), None)   # None: unknown
    if failed is not None:
        return Refusal(_R.MODE, failed.id)
    if None in view.values():
        return Refusal(_R.UNKNOWN_CURRENT)
    broken = next((rule for rule in rules if not evaluate(rule.expr, {**view, req.key: raw})), None)
    if broken is not None:
        return Refusal(_R.RULE, broken.id, _formatted(keys(broken.expr), view, profile))
    return "skip" if fresh.get(req.key) == raw else None
