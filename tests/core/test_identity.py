"""Identity: classify, compare, resolve, resolve_pinned and every IDENTITY row."""
from __future__ import annotations

import dataclasses
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.effects import Log
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_words
from custom_components.hybrid_inverter.core.identity import (IDENTITY_EXEC, IdentityCtx, Resolution, classify,
                                                              compare, identity_step, resolve, resolve_pinned)
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile
from custom_components.hybrid_inverter.core.state import (Identity, IdentityEvent, IdentityKind, IdentityReading,
                                                          IdentityState, ReadingKind)
from custom_components.hybrid_inverter.core.types import Instant, SupportLevel, SupportReason
from tests.support.builders import fixture_regs
from tests.support.mini_profile import MINI_IDENTITY, MINI_PROFILE, MINI_REGISTERS, MINI_SERIAL
from tests.support.fixtures import shipped_catalogue, shipped_profile
from tests.support.schedule_sim import image_device

T = Instant(5_000.0, 1_795_800_000.0)
MINI_FAMILY = dataclasses.replace(MINI_PROFILE, id="mini_v1", model_id=None, support=None,
                                  match=MappingProxyType({}), hardware=None)
MINI_CATALOGUE = Catalogue(MappingProxyType({"mini_v1": MINI_FAMILY}), MappingProxyType({"mini_3000": MINI_PROFILE}))


def responses(profile: Profile, registers: dict[int, int]) -> dict[str, object]:
    """The identity group's replies of a register image."""
    device = image_device(registers)
    keys = tuple(b.key for b in profile.identity.blocks)
    return {planned.key: device(planned) for planned in MODBUS_BLOCKS.plan(profile, keys)}


def mini(**registers: int) -> IdentityReading:
    image = {**MINI_REGISTERS, **{int(k[1:]): v for k, v in registers.items()}}
    return classify(responses(MINI_PROFILE, image), MINI_PROFILE, MODBUS_BLOCKS)


def identity(serial: str = MINI_SERIAL, **fields: int | str) -> Identity:
    return Identity(serial, MappingProxyType(fields))


# --------------------------------------------------------------------- classify

def test_classify_valid() -> None:
    assert mini() == IdentityReading(ReadingKind.VALID, MINI_IDENTITY)


def test_classify_empty_on_zeros() -> None:
    assert classify(responses(MINI_PROFILE, {}), MINI_PROFILE, MODBUS_BLOCKS).kind == ReadingKind.EMPTY


@pytest.mark.parametrize("registers", [
    {f"r{i}": w for i, w in enumerate(ascii_words("mini000001", 5))},     # the serial fails its pattern
    {"r10": 300},                                                            # `accept` is false
    {f"r{i}": 0 for i in range(5)},                                          # no serial but a model code
], ids=["pattern", "accept", "no serial"])
def test_classify_implausible(registers: dict[str, int]) -> None:
    assert mini(**registers) == IdentityReading(ReadingKind.IMPLAUSIBLE, None)


def test_classify_without_a_field_is_implausible() -> None:
    replies = responses(MINI_PROFILE, dict(MINI_REGISTERS))
    del replies["id_info"]
    assert classify(replies, MINI_PROFILE, MODBUS_BLOCKS).kind == ReadingKind.IMPLAUSIBLE


@pytest.mark.parametrize("family", ["smg_classic_v1", "cvte_3ku_v1"])
def test_the_zeros_a_unit_answers_for_another_familys_rows_read_empty(family: str) -> None:
    profile = shipped_profile(family)
    assert classify(responses(profile, {}), profile, MODBUS_BLOCKS).kind == ReadingKind.EMPTY


def test_cvte_identifiers_above_255_are_implausible() -> None:
    profile = shipped_profile("cvte_3ku_v1")
    image = fixture_regs("cvte_6k5")
    assert classify(responses(profile, image), profile, MODBUS_BLOCKS).kind == ReadingKind.VALID
    for address in (56, 57):
        wrong = responses(profile, {**image, address: 256})
        assert classify(wrong, profile, MODBUS_BLOCKS).kind == ReadingKind.IMPLAUSIBLE


def test_the_shipped_fixtures_read_valid() -> None:
    reading = classify(responses(shipped_profile("smg_classic_v1"), fixture_regs("smg_m1")),
                       shipped_profile("smg_classic_v1"), MODBUS_BLOCKS)
    assert reading.kind == ReadingKind.VALID and reading.identity is not None
    assert dict(reading.identity.fields) == {"model_code": 30723, "variant": 11, "rated_power_w": 4200}
    assert reading.identity.serial.isdigit()


# --------------------------------------------------------------------- compare

def test_compare() -> None:
    plan = MINI_PROFILE.identity
    valid = IdentityReading(ReadingKind.VALID, MINI_IDENTITY)
    assert compare(valid, MINI_IDENTITY, plan) == "same"
    other = IdentityReading(ReadingKind.VALID, identity("MINI000002", model_code=42, rated_power_w=3000))
    assert compare(other, MINI_IDENTITY, plan) == "different"
    drift = IdentityReading(ReadingKind.VALID, identity(model_code=43, rated_power_w=3000))
    assert compare(drift, MINI_IDENTITY, plan) == "different"                     # same serial, another model
    assert compare(IdentityReading(ReadingKind.EMPTY, None), MINI_IDENTITY, plan) == "glitch"
    assert compare(IdentityReading(ReadingKind.IMPLAUSIBLE, None), MINI_IDENTITY, plan) == "glitch"
    extra = IdentityReading(ReadingKind.VALID, identity(model_code=42, rated_power_w=3000, firmware="V2"))
    assert compare(extra, MINI_IDENTITY, plan) == "same"                          # only the match fields count


# --------------------------------------------------------------------- resolve

def test_resolve_on_the_mini_catalogue() -> None:
    assert resolve(MINI_IDENTITY, MINI_CATALOGUE, "mini_v1") == Resolution(SupportLevel.FULL, SupportReason.EXACT,
                                                                           "mini_3000")
    assert resolve(identity(model_code=7, rated_power_w=3000), MINI_CATALOGUE, "mini_v1") == Resolution(
        SupportLevel.MONITOR, SupportReason.UNVERIFIED_VARIANT, "mini_v1")
    assert resolve(identity(model_code=200, rated_power_w=3000), MINI_CATALOGUE, "mini_v1") == Resolution(
        SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None)
    assert resolve(MINI_IDENTITY, MINI_CATALOGUE, "no_family") == Resolution(
        SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None)


SMG = "smg_classic_v1"


SMG_CASES = [
    ((30723, 11, 4200), (SupportLevel.FULL, SupportReason.EXACT, "anl_4200t_24l_w")),
    ((13569, 1, 4200), (SupportLevel.FULL, SupportReason.EXACT, "anj_4000w_24v_p1")),
    ((12345, 1, 4200), (SupportLevel.MONITOR, SupportReason.UNVERIFIED_VARIANT, SMG)),
    ((12345, 11, 6200), (SupportLevel.MONITOR, SupportReason.UNVERIFIED_VARIANT, SMG)),
    ((30723, 11, 6200), (SupportLevel.MONITOR, SupportReason.UNVERIFIED_VARIANT, SMG)),   # another rated power
    ((12345, 2, 4200), (SupportLevel.UNSUPPORTED, SupportReason.DIFFERENT_ENUMS, None)),
    *(((12345, variant, 4200), (SupportLevel.UNSUPPORTED, SupportReason.OTHER_REGISTER_MAP, None))
      for variant in (3, 4, 5, 6)),
    *(((12345, variant, 4200), (SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None))
      for variant in (0, 7, 12)),
]


@pytest.mark.parametrize("fields, expected", SMG_CASES, ids=["/".join(map(str, fields)) for fields, _ in SMG_CASES])
def test_resolve_smg(fields: tuple[int, int, int], expected: tuple[SupportLevel, SupportReason, str | None]) -> None:
    code, variant, rated = fields
    found = resolve(identity("123456", model_code=code, variant=variant, rated_power_w=rated), shipped_catalogue(), SMG)
    assert found == Resolution(*expected)


@pytest.mark.parametrize("code, variant, expected", [
    (0, 0, Resolution(SupportLevel.EXPERIMENTAL, SupportReason.EXACT, "cvte_3ku_6k5")),
    (0, 16, Resolution(SupportLevel.EXPERIMENTAL, SupportReason.UNVERIFIED_FAMILY, "cvte_3ku_v1")),
    (32, 0, Resolution(SupportLevel.EXPERIMENTAL, SupportReason.UNVERIFIED_FAMILY, "cvte_3ku_v1")),
])
def test_resolve_cvte(code: int, variant: int, expected: Resolution) -> None:
    assert resolve(identity("Z0000Z03", model_code=code, variant=variant), shipped_catalogue(),
                   "cvte_3ku_v1") == expected


def test_resolve_pinned() -> None:
    catalogue = MINI_CATALOGUE
    full = Resolution(SupportLevel.FULL, SupportReason.EXACT, "mini_3000")
    assert resolve_pinned(catalogue, "mini_v1", "mini_3000", MINI_IDENTITY) == full
    # a model keeps its declared support whatever the stored identity says now (never a new pin)
    assert resolve_pinned(catalogue, "mini_v1", "mini_3000", identity(model_code=7)) == full
    # a family view runs the fallbacks again on the stored identity
    assert resolve_pinned(catalogue, "mini_v1", "mini_v1", identity(model_code=7)) == Resolution(
        SupportLevel.MONITOR, SupportReason.UNVERIFIED_VARIANT, "mini_v1")
    assert resolve_pinned(catalogue, "mini_v1", "mini_v1", identity(model_code=200)) == Resolution(
        SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None)
    # an entry added for diagnostics stays diagnostics-only, even for an identity a model now matches
    assert resolve_pinned(catalogue, "mini_v1", None, MINI_IDENTITY) == Resolution(
        SupportLevel.UNSUPPORTED, SupportReason.UNVERIFIED_VARIANT, None)
    assert resolve_pinned(catalogue, "mini_v1", None, identity(model_code=200)) == Resolution(
        SupportLevel.UNSUPPORTED, SupportReason.UNKNOWN_LAYOUT, None)
    for family, pin in (("mini_v1", "gone"), ("gone", "mini_3000"), ("gone", None)):   # a missing pin
        assert resolve_pinned(catalogue, family, pin, MINI_IDENTITY) is None
    other = Catalogue(catalogue.families, MappingProxyType({"mini_3000": dataclasses.replace(
        MINI_PROFILE, family_id="other_v1")}))
    assert resolve_pinned(other, "mini_v1", "mini_3000", MINI_IDENTITY) is None     # a model of another family


def test_resolve_pinned_on_the_shipped_catalogue() -> None:
    catalogue = shipped_catalogue()
    monitor = identity("123456", model_code=12345, variant=11, rated_power_w=4200)
    assert resolve_pinned(catalogue, SMG, "anj_4000w_24v_p1", monitor) == Resolution(
        SupportLevel.FULL, SupportReason.EXACT, "anj_4000w_24v_p1")
    assert resolve_pinned(catalogue, SMG, SMG, monitor) == Resolution(
        SupportLevel.MONITOR, SupportReason.UNVERIFIED_VARIANT, SMG)
    assert resolve_pinned(catalogue, "cvte_3ku_v1", "cvte_3ku_6k5", identity("Z0000Z03", model_code=0, variant=0)) \
        == Resolution(SupportLevel.EXPERIMENTAL, SupportReason.EXACT, "cvte_3ku_6k5")
    assert resolve_pinned(catalogue, SMG, "no_such_model", monitor) is None


# --------------------------------------------------------------------- IDENTITY rows

OTHER = identity("MINI000002", model_code=42, rated_power_w=3000)
SAME = IdentityEvent("read_same", IdentityReading(ReadingKind.VALID, MINI_IDENTITY))
DIFFERENT = IdentityEvent("read_different", IdentityReading(ReadingKind.VALID, OTHER))
SESSION = IdentityEvent("session_started")
HOUR = T.mono + MINI_PROFILE.timing.identity_s
CTX = IdentityCtx(T, MINI_PROFILE.timing.identity_s)


def state(kind: IdentityKind, **fields: Any) -> IdentityState:
    return IdentityState(kind, MINI_IDENTITY, **fields)


def expect(kind: IdentityKind, event: IdentityEvent, edge: str, after: IdentityState,
           logs: tuple[str, ...] = (), **fields: Any) -> None:
    """identity_step from `kind` with `fields` takes `edge`, gives `after` and returns exactly `logs`."""
    before = state(kind, **fields)
    new, effects = identity_step(before, event, T, MINI_PROFILE)
    assert IDENTITY_EXEC.step(before, event, CTX).edge == edge
    assert new == after
    assert [e.code for e in effects if isinstance(e, Log)] == list(logs) and len(effects) == len(logs)


def test_unverified_rows() -> None:
    expect(IdentityKind.UNVERIFIED, SAME, "I1", state(IdentityKind.CONFIRMED, next_read_mono=HOUR))
    expect(IdentityKind.UNVERIFIED, DIFFERENT, "I2", state(IdentityKind.SUSPECT, strikes=1, observed=OTHER))
    for kind in ("read_glitch", "read_failed", "session_started"):
        expect(IdentityKind.UNVERIFIED, IdentityEvent(kind), f"I3.{kind}", state(IdentityKind.UNVERIFIED))


def test_confirmed_rows() -> None:
    expect(IdentityKind.CONFIRMED, SAME, "I4", state(IdentityKind.CONFIRMED, next_read_mono=HOUR))
    expect(IdentityKind.CONFIRMED, DIFFERENT, "I5", state(IdentityKind.SUSPECT, strikes=1, observed=OTHER),
           ("identity_suspect",))
    for kind in ("read_glitch", "read_failed"):        # a glitch never closes the gate; next_read stays due
        expect(IdentityKind.CONFIRMED, IdentityEvent(kind), f"I6.{kind}", state(IdentityKind.CONFIRMED))
    expect(IdentityKind.CONFIRMED, SESSION, "I7", state(IdentityKind.UNVERIFIED, next_read_mono=9.0),
           next_read_mono=9.0)


def test_suspect_rows() -> None:
    expect(IdentityKind.SUSPECT, SAME, "I8", state(IdentityKind.CONFIRMED, next_read_mono=HOUR, observed=OTHER),
           strikes=2, observed=OTHER)
    expect(IdentityKind.SUSPECT, DIFFERENT, "I9", state(IdentityKind.MISMATCH, strikes=2, observed=OTHER),
           ("identity_mismatch",), strikes=2, observed=OTHER, matches=1)
    expect(IdentityKind.SUSPECT, DIFFERENT, "I10", state(IdentityKind.SUSPECT, strikes=2, observed=OTHER), strikes=1)
    expect(IdentityKind.SUSPECT, SESSION, "I11", state(IdentityKind.UNVERIFIED), strikes=2, observed=OTHER)
    for kind in ("read_glitch", "read_failed"):
        expect(IdentityKind.SUSPECT, IdentityEvent(kind), f"I12.{kind}", state(IdentityKind.SUSPECT, strikes=1),
               strikes=1)


def test_mismatch_rows() -> None:
    expect(IdentityKind.MISMATCH, SAME, "I13", state(IdentityKind.CONFIRMED, next_read_mono=HOUR, observed=OTHER),
           ("identity_restored",), strikes=2, matches=1, observed=OTHER)
    expect(IdentityKind.MISMATCH, SAME, "I14", state(IdentityKind.MISMATCH, strikes=2, matches=1), strikes=2)
    newer = identity("MINI000003", model_code=42, rated_power_w=3000)
    expect(IdentityKind.MISMATCH, IdentityEvent("read_different", IdentityReading(ReadingKind.VALID, newer)), "I15",
           state(IdentityKind.MISMATCH, strikes=2, observed=newer), strikes=2, matches=1, observed=OTHER)
    expect(IdentityKind.MISMATCH, SESSION, "I16", state(IdentityKind.MISMATCH, strikes=2), strikes=2, matches=1)
    for kind in ("read_glitch", "read_failed"):
        expect(IdentityKind.MISMATCH, IdentityEvent(kind), f"I17.{kind}", state(IdentityKind.MISMATCH, matches=1),
               matches=1)


def test_three_strikes_and_two_matches() -> None:
    current = state(IdentityKind.CONFIRMED)
    kinds = []
    for event in (DIFFERENT, DIFFERENT, DIFFERENT, SAME, SAME):
        current, _ = identity_step(current, event, T, MINI_PROFILE)
        kinds.append(current.kind)
    assert kinds == [IdentityKind.SUSPECT, IdentityKind.SUSPECT, IdentityKind.MISMATCH, IdentityKind.MISMATCH,
                     IdentityKind.CONFIRMED]
