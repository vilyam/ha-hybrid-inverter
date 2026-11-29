"""Identity: classify and compare readings, resolve support and the IDENTITY machine (DEVELOPING §4.6, §6.4)."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal

from .canon import RATED_POWER, SERIAL
from .effects import Effect, Log, Response
from .engine import Engine
from .fsm import Executable
from .expr import evaluate
from .profile import Catalogue, IdentityPlan, Profile
from .state import Identity, IdentityEvent, IdentityKind, IdentityReading, IdentityState, ReadingKind
from .tables import IDENTITY
from .types import Instant, SupportLevel, SupportReason

_STRIKES = 3     # different readings in a row that confirm a mismatch
_MATCHES = 2     # same readings in a row that end a mismatch
_EMPTY = IdentityReading(ReadingKind.EMPTY, None)
_IMPLAUSIBLE = IdentityReading(ReadingKind.IMPLAUSIBLE, None)
_NO_PARAMS: Mapping[str, str | int | float] = MappingProxyType({})


def _numbers(fields: Mapping[str, int | str]) -> dict[str, int]:
    return {name: value for name, value in fields.items() if isinstance(value, int)}


def classify(responses: Mapping[str, Response], profile: Profile, engine: Engine) -> IdentityReading:
    """Classify the identity group's replies, decoded by the profile's engine: EMPTY, IMPLAUSIBLE (pattern, `accept`,
    a field unread) or VALID."""
    plan = profile.identity
    fields = engine.decode(profile, responses).identity
    serial = fields.get(SERIAL)
    serial = serial if isinstance(serial, str) else ""
    if not serial and all(fields.get(name) == 0 for name in plan.empty_fields):
        return _EMPTY
    if (set(plan.fields) - set(fields) or not re.fullmatch(plan.serial_pattern, serial)
            or plan.accept is not None and evaluate(plan.accept, _numbers(fields)) is not True):
        return _IMPLAUSIBLE
    return IdentityReading(ReadingKind.VALID, Identity.of({**fields, SERIAL: serial}))


def compare(reading: IdentityReading, expected: Identity, plan: IdentityPlan) -> Literal["same", "different", "glitch"]:
    """Compare a reading with the expected identity on the serial and the match fields; drift is different."""
    observed = reading.identity
    if reading.kind != ReadingKind.VALID or observed is None:
        return "glitch"
    same = observed.serial == expected.serial and all(
        observed.fields.get(name) == expected.fields.get(name) for name in plan.match_fields)
    return "same" if same else "different"


@dataclass(frozen=True, slots=True)
class Resolution:
    """A support decision: the level, why, and the profile to pin (None: diagnostics-only on the family view)."""

    support: SupportLevel
    reason: SupportReason
    profile_id: str | None


def _matches(model: Profile, identity: Identity) -> bool:
    return all(identity.fields.get(name) in model.match.get(name, ()) for name in model.identity.match_fields)


def _fallback(family: Profile, identity: Identity) -> Resolution:
    numbers = _numbers(identity.fields)
    for row in family.identity.fallbacks:
        if row.when is None or evaluate(row.when, numbers) is True:
            pin = None if row.support == SupportLevel.UNSUPPORTED else family.id
            return Resolution(row.support, row.reason, pin)
    return Resolution(SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None)


def rated_power(identity: Identity, profile: Profile) -> int | None:
    """The rated power in W: the identity's own, else the model's hardware; None when neither says it."""
    rated = identity.fields.get(RATED_POWER)
    if isinstance(rated, int) and rated > 0:
        return rated
    return None if profile.hardware is None else profile.hardware.rated_power_w


def resolve(identity: Identity, catalogue: Catalogue, family_id: str) -> Resolution:
    """The support of a valid identity in its family: an exact model, else the first fallback that holds."""
    for model in catalogue.models.values():
        if model.family_id == family_id and _matches(model, identity):
            return Resolution(model.support, SupportReason.EXACT, model.id)
    family = catalogue.families.get(family_id)
    if family is None:
        return Resolution(SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None)
    return _fallback(family, identity)


def resolve_pinned(catalogue: Catalogue, family_id: str, profile_id: str | None,
                   identity: Identity) -> Resolution | None:
    """The support of a stored pin at setup: the model's own, or the family's fallbacks again; None if it is gone."""
    family = catalogue.families.get(family_id)
    if family is None:
        return None
    if profile_id is None:                      # an entry added for diagnostics stays diagnostics-only
        return Resolution(SupportLevel.UNSUPPORTED, _fallback(family, identity).reason, None)
    if profile_id == family_id:
        return _fallback(family, identity)
    model = catalogue.models.get(profile_id)
    if model is None or model.family_id != family_id:
        return None
    return Resolution(model.support, SupportReason.EXACT, model.id)


@dataclass(frozen=True, slots=True)
class IdentityCtx:
    """One IDENTITY step: the time and the hourly re-check interval."""

    now: Instant
    identity_s: float


type _Update = tuple[IdentityState, tuple[Effect, ...]]


def _observed(e: IdentityEvent) -> Identity | None:
    return None if e.reading is None else e.reading.identity


def _next_read(c: IdentityCtx) -> float:
    return c.now.mono + c.identity_s


def _mismatch_confirmed(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> bool:
    return s.strikes + 1 >= _STRIKES


def _return_confirmed(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> bool:
    return s.matches + 1 >= _MATCHES


def _confirm(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    """I1 and I4."""
    return replace(s, kind=IdentityKind.CONFIRMED, next_read_mono=_next_read(c)), ()


def _i2(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, kind=IdentityKind.SUSPECT, strikes=1, observed=_observed(e)), ()


def _i5(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return _i2(s, e, c)[0], (Log("warning", "identity_suspect", _NO_PARAMS),)


def _i7(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, kind=IdentityKind.UNVERIFIED), ()


def _i8(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, kind=IdentityKind.CONFIRMED, strikes=0, next_read_mono=_next_read(c)), ()


def _i9(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, kind=IdentityKind.MISMATCH, matches=0), (Log("error", "identity_mismatch", _NO_PARAMS),)


def _i10(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, strikes=s.strikes + 1, observed=_observed(e)), ()


def _i11(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, kind=IdentityKind.UNVERIFIED, strikes=0, observed=None), ()


def _i13(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    new = replace(s, kind=IdentityKind.CONFIRMED, matches=0, strikes=0, next_read_mono=_next_read(c))
    return new, (Log("info", "identity_restored", _NO_PARAMS),)


def _i14(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, matches=s.matches + 1), ()


def _i15(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, observed=_observed(e), matches=0), ()


def _i16(s: IdentityState, e: IdentityEvent, c: IdentityCtx) -> _Update:
    return replace(s, matches=0), ()


IDENTITY_EXEC: Executable[IdentityState, IdentityEvent, IdentityCtx] = Executable(
    IDENTITY,
    guards=MappingProxyType({"mismatch_confirmed": _mismatch_confirmed, "return_confirmed": _return_confirmed}),
    updates=MappingProxyType({"I1": _confirm, "I2": _i2, "I4": _confirm, "I5": _i5, "I7": _i7, "I8": _i8,
                              "I9": _i9, "I10": _i10, "I11": _i11, "I13": _i13, "I14": _i14, "I15": _i15,
                              "I16": _i16}),
)


def identity_step(state: IdentityState, event: IdentityEvent, now: Instant,
                  profile: Profile) -> tuple[IdentityState, tuple[Effect, ...]]:
    """Step IDENTITY with one reading or a session start; the effects of the edge taken."""
    step = IDENTITY_EXEC.step(state, event, IdentityCtx(now, profile.timing.identity_s))
    return step.state, step.effects
