"""Every raw a location can hold renders a state Home Assistant accepts (DEVELOPING §5.5).

A sensor with a unit, a class or a precision needs a number, an enum sensor a state in its options, a binary sensor
or a switch a bool, a select one of its options (HA:components/sensor/entity.py L575-580, L622-667); None (unknown)
always passes. The test walks every raw of every 16-bit word of every number location of a setting or channel, read
unsigned and signed, since a location says only its width (each decode shape once: two locations with the same
width, scale, enum and specials render alike; a text location is no number), and every bit of every status word:

- a setting goes through its sensor and its control entity for every raw: a special gives None and `special`, an
  unmapped enum raw None and `raw`;
- a channel's sensor gets every value the engine decodes from a word: the scaled number, or the enum slug or None
  (an enum channel's raw is not in the snapshot, so it shows None alone), the engine spot-checked on a register
  image (a text reply is checked by its engine's own tests and the conformance kit's fixtures);
- a status word gives a named bit, `other` with `bit_<n>`, or `ok`.
"""
from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import replace
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import entities
from custom_components.hybrid_inverter.core.engine import Location
from custom_components.hybrid_inverter.core.profile import ChannelSpec, Profile
from custom_components.hybrid_inverter.core.specs import EntitySpec, FromChannel, FromSetting, FromStatus
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, IdentityKind,
                                                          InstallFacts, LinkKind, LinkState)
from custom_components.hybrid_inverter.core.types import ControlLevel, Numbering, Platform, SupportLevel, Value
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Codec, RegisterBlock
from custom_components.hybrid_inverter.shell import catalogue_files
from tests.support.builders import START, make_ctx, make_snapshot, make_state
from tests.support.mini_profile import MINI_PROFILE
from custom_components.hybrid_inverter.core.blocks import decode

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
WORDS = range(0x10000)


@cache
def every_profile() -> tuple[Profile, ...]:
    """The shipped models and family views, and the synthetic profile."""
    catalogue = catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PROFILES), EXTENSIONS)
    return (*catalogue.families.values(), *catalogue.models.values(), MINI_PROFILE)


def accepted(spec: EntitySpec, state: Value) -> bool:
    """Whether HA writes this state for the spec without raising."""
    if state is None:
        return True
    if spec.platform in (Platform.BINARY_SENSOR, Platform.SWITCH):
        return isinstance(state, bool)
    if spec.options is not None:
        return state in spec.options
    return isinstance(state, int | float) and not isinstance(state, bool) and math.isfinite(state)


def specs_of(profile: Profile) -> tuple[EntitySpec, ...]:
    """Every spec a profile can have: full support at the expert level gives the control entities too."""
    return entities.build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, InstallFacts(has_pv=True))


def live_snapshot(profile: Profile, **live: dict[str, Any]):
    """A confirmed, fresh snapshot whose values, settings or status read through the given (mutable) dicts."""
    proxies = {name: MappingProxyType(found) for name, found in live.items()}
    base = make_state(profile)
    state = replace(base, link=LinkState(LinkKind.UP), identity=replace(base.identity, kind=IdentityKind.CONFIRMED),
                    blocks=MappingProxyType({b.key: BlockState(BlockKind.WAITING, ok_mono=START.mono)
                                             for b in profile.blocks}), status_baseline=True, **proxies)
    return make_snapshot(state)


def _signed(word: int) -> int:
    return word - 0x10000 if word & 0x8000 else word


def raws(at: Location) -> Iterator[int]:
    """Every raw a location of its width gives for each 16-bit word, unsigned and in two's complement (a 32-bit one:
    each of its two words, the other one zero)."""
    top = 1 << at.width
    for raw in (word << shift for shift in range(0, at.width, 16) for word in WORDS):
        yield raw
        if raw >= top >> 1:
            yield raw - top


def _cases(kind: str) -> list[tuple[Profile, str]]:
    """One (profile, key) per decode shape of a number location; a setting's shape prefers a profile that writes it."""
    seen: dict[tuple[Any, ...], tuple[Profile, str]] = {}
    for profile in every_profile():
        for key, spec in (profile.settings if kind == "setting" else profile.channels).items():
            if spec.at.text:
                continue
            table = profile.enums[spec.enum].values if spec.enum else None
            special = tuple(sorted(getattr(spec, "special", {}).items()))
            shape = (getattr(spec, "kind", None), spec.at.width, spec.scale, table, special)
            if shape not in seen or getattr(spec, "write", None) is not None:
                seen[shape] = (profile, key)
    return list(seen.values())


def _id(case: object) -> str:
    return getattr(case, "id", str(case))


def _setting_problem(sensor: EntitySpec, controls: list[EntitySpec], snap, ctx, raw: int, special: dict[int, str],
                     mapped: dict[int, str] | None) -> str | None:
    """Why the setting's entities do not render this raw as DEVELOPING §5.5 says, or None (no assert: a hot loop)."""
    state = entities.value(sensor, snap, ctx)
    if not accepted(sensor, state):
        return f"sensor state {state!r}"
    for control in controls:
        shown = entities.value(control, snap, ctx)
        if not accepted(control, shown) or shown != (state if state is None or control.platform != Platform.SWITCH
                                                     else state == "on"):
            return f"{control.platform} state {shown!r}"
    if raw in special:
        wanted: tuple[Value, object] = (None, {"special": special[raw]})
    elif mapped is None:
        return None if state is not None else "a number gave None"
    else:
        wanted = (mapped[raw], None) if raw in mapped else (None, {"raw": raw})
    found = entities.attributes(sensor, snap, ctx)
    return None if (state, None if found is None else dict(found)) == wanted else f"{state!r} {found!r}"


@pytest.mark.parametrize(("profile", "key"), _cases("setting"), ids=_id)
def test_every_raw_of_a_setting(profile: Profile, key: str) -> None:
    """The sensor and the control entity of a setting accept every raw; specials and unmapped raws say why."""
    setting = profile.settings[key]
    mapped = dict(profile.enums[setting.enum].values) if setting.enum else None
    settings: dict[str, int] = {}
    snap, ctx = live_snapshot(profile, settings=settings), make_ctx(profile)
    sensor, *controls = [s for s in specs_of(profile) if isinstance(s.value, FromSetting) and s.value.key == key]
    assert sensor.platform == Platform.SENSOR and len(controls) == (setting.write is not None)
    problems, special = [], dict(setting.special)
    for raw in raws(setting.at):
        settings[key] = raw
        if (problem := _setting_problem(sensor, controls, snap, ctx, raw, special, mapped)) is not None:
            problems.append((raw, problem))
    assert problems == []
    assert all(entities.is_available(spec, snap, ctx) for spec in (sensor, *controls))
    settings[key] = next(raw for raw in raws(setting.at) if raw not in setting.special)
    assert mapped is not None or entities.attributes(sensor, snap, ctx) is None


def _decoded(channel: ChannelSpec, raw: int, profile: Profile) -> Value:
    """What the engine decodes from a raw: the enum slug or None, else raw x scale."""
    if channel.enum is not None:
        return dict(profile.enums[channel.enum].values).get(raw)
    return raw * channel.scale


@pytest.mark.parametrize(("profile", "key"), _cases("channel"), ids=_id)
def test_every_value_of_a_channel(profile: Profile, key: str) -> None:
    """A channel's sensor accepts every value its location decodes to, as the engine decodes it."""
    channel = profile.channels[key]
    values: dict[str, Value] = {}
    snap, ctx = live_snapshot(profile, values=values), make_ctx(profile)
    spec = next(s for s in specs_of(profile) if isinstance(s.value, FromChannel) and s.value.key == key)
    for raw in raws(channel.at):
        values[key] = _decoded(channel, raw, profile)
        state = entities.value(spec, snap, ctx)
        assert accepted(spec, state) and state == values[key], (key, raw, state)
    block = next(b for b in profile.blocks if b.key == channel.block)
    if not isinstance(block, RegisterBlock):         # the spot check needs a register image
        return
    enum_raws = tuple(raw for raw, _ in profile.enums[channel.enum].values) if channel.enum else ()
    for word in (0, 1, 0x7FFF, 0x8000, 0xFFFF, *enum_raws):
        regs = [word if block.start + i in (channel.at.address, channel.at.low) else 0 for i in range(block.count)]
        found = decode(profile, {block.key: tuple(regs)}).values[key]
        raw = word << 16 | word if channel.at.codec == Codec.U32 else _signed(word) if channel.at.codec == Codec.S16 \
            else word
        assert found == pytest.approx(_decoded(channel, raw, profile)), (key, word)


def _words() -> list[tuple[Profile, str]]:
    return [(profile, word.key) for profile in every_profile() for word in profile.status]


@pytest.mark.parametrize(("profile", "key"), _words(), ids=_id)
def test_every_bit_of_a_status_word(profile: Profile, key: str) -> None:
    """Each bit alone, none and all: the summary is a named bit, `other` or `ok`; the binaries are bools."""
    word = next(w for w in profile.status if w.key == key)
    status: dict[str, int] = {}
    snap, ctx = live_snapshot(profile, status=status, values={}), make_ctx(profile)
    specs = [s for s in specs_of(profile) if isinstance(s.value, FromStatus) and s.value.word == key
             or s.key == "fault" == key]
    assert specs
    named = dict(word.bits)
    width = word.at.width
    offset = 1 if word.numbering == Numbering.ONE_BASED else 0
    for raw in (0, (1 << width) - 1, *(1 << position for position in range(width))):
        status[key] = raw
        bits = [position + offset for position in range(width) if raw >> position & 1]
        for spec in specs:
            state = entities.value(spec, snap, ctx)
            assert accepted(spec, state), (spec.key, raw, state)
            if spec.platform == Platform.BINARY_SENSOR:
                assert state is bool(bits), (spec.key, raw)
                continue
            extra = entities.attributes(spec, snap, ctx)
            if not bits:
                assert state == "ok" and extra["active"] == () and extra["count"] == 0
            elif len(bits) == 1:
                bit = bits[0]
                assert state == named.get(bit, "other"), (spec.key, bit)
                assert extra["active"] == (named[bit] if bit in named else f"bit_{bit}",)
            else:
                assert state == word.bits[0][1] and extra["count"] == width
