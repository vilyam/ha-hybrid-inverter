"""The conformance kit: every shipped profile, model or family view, passes the same checks, and stays data.

A new inverter is data: a profile document (a family, or a model of one), its phrasebook entries, and a register
fixture in `tests/fixtures` (a simulator oracle beside it serves the wire suites). Every test here is parametrised over
the profiles of the catalogue, so a new document goes through the kit as soon as it exists:
- it validates with its family's document alone;
- its fixtures read as this profile and decode completely: the identity, every canary, channel, setting and word;
- its entities are unique and translated in en and uk for every support, control level and installation fact;
- its rules hold on its fixtures, and each mode rule can be evaluated there;
- every value a setting can show encodes back to its raw;
- every raw its data names, and every status bit, renders a state Home Assistant accepts;
- a fresh install enables the default set as far as the profile maps its sources (22 entities, 24 with PV, for a
  profile that maps them all), no control entity;
- the schedule keeps every slow block fresh at live intervals of 3, 5, 10, 30 and 60 s (V13).
Last, no module of the package names a family or model id: the CVTE family reaches the user through data alone.
"""
from __future__ import annotations

import json
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.canon import CANON
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, problems
from custom_components.hybrid_inverter.core.effects import PlannedRequest
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.core.engine import channel_value
from custom_components.hybrid_inverter.extensions import ENGINES
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import location_raw
from custom_components.hybrid_inverter.core.entities import build_specs, value, wanted_registry
from custom_components.hybrid_inverter.core.guard import decode_setting, encode
from custom_components.hybrid_inverter.core.expr import evaluate
from custom_components.hybrid_inverter.core.profile import Profile, SettingSpec
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.core.specs import EntitySpec, FromChannel, FromSetting, FromStatus
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, IdentityKind, InstallFacts, LinkKind,
                                                          LinkState, Snapshot)
from custom_components.hybrid_inverter.core.types import ControlLevel, Numbering, Platform, SupportLevel, Value
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Codec
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from tests.support.builders import START, fixture_regs, make_ctx, make_snapshot, make_state
from tests.support.fixtures import fixtures_of, responses
from tests.support.schedule_sim import simulate

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "custom_components" / "hybrid_inverter"
FIXTURES = ROOT / "tests" / "fixtures"
DOCUMENTS = read_profile_documents(PACKAGE / "profiles")
CATALOGUE = build_catalogue(DOCUMENTS, EXTENSIONS)
PROFILES: Mapping[str, Profile] = MappingProxyType({**CATALOGUE.families, **CATALOGUE.models})
PROFILE_IDS = sorted(PROFILES)
TEXTS = {lang: json.loads((PACKAGE / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
         for lang in ("en", "uk")}
FACTS = (InstallFacts(has_pv=False), InstallFacts(has_pv=True))
LIVE_S = (3, 5, 10, 30, 60)
DEFAULT_ENABLED = {False: 22, True: 24}                 # a fresh install, without and with PV


def accepted(spec: EntitySpec, state: Value) -> bool:
    """Whether Home Assistant writes `state` for the spec: unknown, a bool, one of its options, or a number."""
    if state is None:
        return True
    if spec.platform in (Platform.BINARY_SENSOR, Platform.SWITCH):
        return isinstance(state, bool)
    if spec.options is not None:
        return state in spec.options
    return isinstance(state, int | float) and not isinstance(state, bool) and math.isfinite(state)


def natural_support(profile: Profile) -> SupportLevel:
    """A model's declared support; a family view's first fallback (an SMG variant 1/11, any CVTE reading)."""
    return profile.support or profile.identity.fallbacks[0].support


def raw_of(at: Reg, fixture: str) -> int | str | None:
    """A location's raw on a fixture, decoded by the engine's own codec (a register the image lacks reads 0)."""
    regs = fixture_regs(fixture)
    return location_raw(at, {address: regs.get(address, 0) for address in at.addresses})


def raws(profile: Profile, fixture: str) -> dict[str, int]:
    """The raw of every numeric channel and setting of a profile on a fixture: what rules are evaluated on."""
    specs = (*profile.channels.values(), *profile.settings.values())
    return {spec.key: found for spec in specs if isinstance(found := raw_of(spec.at, fixture), int)}


# ---------------------------------------------------------------- documents, fixtures, entities, rules

@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_it_validates_with_its_familys_document_alone(profile_id: str) -> None:
    """The profile's own documents, its family's and its model's, build with no problem (V1-V15)."""
    profile = PROFILES[profile_id]
    own = {path: doc for path, doc in DOCUMENTS.items() if doc["id"] in {profile.family_id, profile.id}}
    assert len(own) == (1 if profile.id == profile.family_id else 2)
    assert problems(own, EXTENSIONS) == ()


@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_its_fixtures_read_as_it_and_decode_completely(profile_id: str) -> None:
    """The profile has a fixture; every block passes its canary; every channel, setting and word decodes."""
    profile = PROFILES[profile_id]
    engine = ENGINES[profile.engine]
    assert fixtures_of(profile), "add a register fixture of this profile to tests/fixtures (tools/scrub.py)"
    for fixture in fixtures_of(profile):
        replies = responses(profile, fixture)
        assert [b.key for b in profile.blocks if not engine.plausible(
            profile, PlannedRequest(b.key, ReadRegisters(b.start, b.count)), replies[b.key])] == []
        out = engine.decode(profile, replies)
        assert [key for key in profile.channels if out.values.get(key) is None] == [], fixture
        shown = {key: decode_setting(spec, out.settings[key], profile.enums) for key, spec in profile.settings.items()}
        assert [key for key, (state, extra) in shown.items() if state is None and "special" not in extra] == [], fixture
        assert set(out.status) == {word.key for word in profile.status}, fixture


def _lookup(tree: Mapping[str, Any], dotted: str) -> Any:
    node: Any = tree
    for part in dotted.split("."):
        node = node.get(part) if isinstance(node, Mapping) else None
    return node


@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_its_entities_are_unique_and_translated_everywhere(profile_id: str) -> None:
    """For every support, level and fact: unique registry ids, and a name, states and event types in en and uk."""
    profile = PROFILES[profile_id]
    missing: set[str] = set()
    for support, level, facts in product(SupportLevel, ControlLevel, FACTS):
        specs = build_specs(profile, support, level, facts)
        assert len(wanted_registry(specs, "serial")) == len(specs), (support, level, facts)
        for spec, (lang, tree) in product(specs, TEXTS.items()):
            entity = tree["entity"].get(str(spec.platform), {}).get(spec.key, {})
            wanted = ["name", *(f"state.{o}" for o in spec.options or ()),
                      *(f"state_attributes.event_type.state.{t}" for t in spec.event_types or ())]
            missing |= {f"{lang}: entity.{spec.platform}.{spec.key}.{path}" for path in wanted
                        if _lookup(entity, path) is None}
    assert sorted(missing) == []


@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_its_rules_hold_on_its_fixtures(profile_id: str) -> None:
    """A real unit's settings meet its model's rules, and every mode rule names keys the fixture has."""
    profile = PROFILES[profile_id]
    for fixture in fixtures_of(profile):
        current = raws(profile, fixture)
        assert [rule.id for rule in profile.rules if evaluate(rule.expr, current) is not True] == [], fixture
        assert [rule.id for rule in profile.mode_rules if evaluate(rule.require, current) is None] == [], fixture


def _shown_raws(spec: SettingSpec, profile: Profile) -> set[int]:
    """The raws a setting may show but a special: its fixtures', its enum's, and its writable range."""
    found = {raw for fixture in fixtures_of(profile) if isinstance(raw := raw_of(spec.at, fixture), int)}
    if spec.enum is not None:
        found |= {raw for raw, _ in profile.enums[spec.enum].values}
    if spec.write is not None and spec.write.range is not None:
        found |= set(range(spec.write.range.min, spec.write.range.max + 1, spec.write.range.step))
    return found - set(spec.special)


@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_every_setting_value_encodes_back_to_its_raw(profile_id: str) -> None:
    """decode_setting then encode gives the raw back, for every raw a setting may show."""
    profile = PROFILES[profile_id]
    broken = [(key, raw) for key, spec in profile.settings.items() for raw in sorted(_shown_raws(spec, profile))
              if encode(spec, decode_setting(spec, raw, profile.enums)[0], profile.enums) != raw]
    assert broken == []


# ---------------------------------------------------------------- what the entities show

def _fresh(profile: Profile, fixture: str) -> Snapshot:
    """A healthy snapshot of the fixture: link up, identity confirmed, every block read now."""
    out = ENGINES[profile.engine].decode(profile, responses(profile, fixture))
    base = make_state(profile)
    state = replace(base, link=LinkState(LinkKind.UP), identity=replace(base.identity, kind=IdentityKind.CONFIRMED),
                    blocks=MappingProxyType({b.key: BlockState(BlockKind.WAITING, ok_mono=START.mono)
                                             for b in profile.blocks}),
                    values=out.values, settings=out.settings, status=out.status, status_baseline=True)
    return make_snapshot(state)


def _render_raws(known: Iterable[int], at: Reg) -> set[int]:
    """The raws a location's data names, one unnamed raw past them, and the extremes of its codec."""
    named = set(known)
    extremes = {Codec.S16: (-0x8000, 0x7FFF), Codec.U32: (0, 0xFFFF_FFFF)}.get(at.codec, (0, 0xFFFF))
    return named | {max(named, default=0) + 1, *extremes}


def _variants(profile: Profile) -> Iterator[tuple[str, str, int, Value]]:
    """(state field, key, raw, stored value): every raw a profile's data names, and every status bit alone."""
    for key, spec in profile.settings.items():
        enum = profile.enums[spec.enum].values if spec.enum else ()
        for raw in _render_raws((*(r for r, _ in enum), *spec.special), spec.at):
            yield "settings", key, raw, raw
    for key, channel in profile.channels.items():
        enum = profile.enums[channel.enum].values if channel.enum else ()
        for raw in _render_raws((r for r, _ in enum), channel.at) if channel.at.codec != Codec.ASCII else ():
            yield "values", key, raw, channel_value(channel, raw, profile.enums)
    for word in profile.status:
        width = 32 if word.at.codec == Codec.U32 else 16
        for raw in (0, (1 << width) - 1, *(1 << bit for bit in range(width))):
            yield "status", word.key, raw, raw


def _source(spec: EntitySpec) -> tuple[str, str] | None:
    """The state field and key an entity shows: a setting, a channel or a status word (the fault binary shows the
    fault word); None for an entity that shows none of them."""
    if isinstance(spec.value, FromSetting):
        return "settings", spec.value.key
    if isinstance(spec.value, FromChannel):
        return "values", spec.value.key
    if isinstance(spec.value, FromStatus):
        return "status", spec.value.word
    return ("status", spec.key) if spec.key == "fault" else None


@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_every_named_raw_and_status_bit_renders_a_state_ha_accepts(profile_id: str) -> None:
    """Settings, channels and status words, raw by raw on a healthy snapshot: no state HA would refuse."""
    profile = PROFILES[profile_id]
    base, ctx = _fresh(profile, fixtures_of(profile)[0]), make_ctx(profile, control=ControlLevel.EXPERT)
    shown_by: dict[tuple[str, str], list[EntitySpec]] = {}
    for spec in build_specs(profile, SupportLevel.FULL, ControlLevel.EXPERT, FACTS[1]):
        if (source := _source(spec)) is not None:
            shown_by.setdefault(source, []).append(spec)
    refused = []
    for field, key, raw, stored in _variants(profile):
        state = replace(base.state, **{field: MappingProxyType({**getattr(base.state, field), key: stored})})
        snap = replace(base, state=state)
        refused += [(f"{spec.platform}.{spec.key}", raw, shown) for spec in shown_by.get((field, key), ())
                    if not accepted(spec, shown := value(spec, snap, ctx))]
    assert refused == []


@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_status_bits_name_their_summary_state(profile_id: str) -> None:
    """A word's bit alone shows its key, an unnamed one `other`, none `ok`, counted from the word's first bit."""
    profile = PROFILES[profile_id]
    base, ctx = _fresh(profile, fixtures_of(profile)[0]), make_ctx(profile)
    specs = build_specs(profile, natural_support(profile), ControlLevel.MONITOR, FACTS[1])
    for word in profile.status:
        summary = next(s for s in specs if isinstance(s.value, FromStatus) and s.value.word == word.key
                       and s.value.summary)
        named, offset = dict(word.bits), 1 if word.numbering == Numbering.ONE_BASED else 0
        width = 32 if word.at.codec == Codec.U32 else 16
        for position in (None, *range(width)):
            raw = 0 if position is None else 1 << position
            snap = replace(base, state=replace(base.state, status={**base.state.status, word.key: raw}))
            wanted = "ok" if position is None else named.get(position + offset, "other")
            assert value(summary, snap, ctx) == wanted, (word.key, position)


# ---------------------------------------------------------------- the entity budget and the schedule

@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_a_fresh_install_enables_the_default_set(profile_id: str) -> None:
    """At the monitor level: every entity of the default set the profile has is enabled, nothing else, no control
    entity; the PV pair only with PV. A profile that maps every source has 18 and 20 (DEVELOPING §5.3)."""
    profile = PROFILES[profile_id]
    enabled, provided = {}, set()
    for facts in FACTS:
        specs = build_specs(profile, natural_support(profile), ControlLevel.MONITOR, facts)
        assert not any(spec.write for spec in specs)
        enabled[facts.has_pv] = {(spec.platform, spec.key) for spec in specs if spec.enabled_default}
        provided |= {(spec.platform, spec.key) for spec in specs}
    defaults = {(canon.platform, key) for key, canon in CANON.items() if canon.enabled_default
                and key != "setting_change"}                          # enabled once control entities appear
    pv = {(canon.platform, key) for key, canon in CANON.items() if canon.pv and canon.enabled_default}
    assert enabled[True] == defaults & provided and enabled[False] == (defaults - pv) & provided
    if defaults <= provided:
        assert {has_pv: len(keys) for has_pv, keys in enabled.items()} == DEFAULT_ENABLED


@pytest.mark.parametrize("live_s", LIVE_S)
@pytest.mark.parametrize("profile_id", PROFILE_IDS)
def test_the_schedule_keeps_every_slow_block_fresh(profile_id: str, live_s: int) -> None:
    """One hour of the real plan and reduce on a healthy unit: no slow block loses freshness in steady state (V13)."""
    report = simulate(PROFILES[profile_id], live_s, 60, hours=1)
    assert report.stale == () and all(report.reads.values()), report


# ---------------------------------------------------------------- a new inverter is data

def spelled(paths: Iterable[Path], names: Iterable[str]) -> list[str]:
    """`file: id` for every id that a file spells, in any case."""
    return [f"{path.name}: {name}" for path in paths for name in names
            if name in path.read_text(encoding="utf-8").lower()]


def test_no_module_of_the_package_names_a_family_or_a_model() -> None:
    """No .py file of the integration spells a family or model id of the catalogue: the families reach the user
    through their documents alone."""
    modules = [path for path in sorted(PACKAGE.rglob("*.py")) if "__pycache__" not in path.parts]
    assert len(modules) > 50 and spelled(modules, PROFILES) == []


def test_the_scan_finds_an_id_in_any_case(tmp_path: Path) -> None:
    """A self-test of the scan: an id planted in upper case is found, a module without one is not."""
    planted, clean = tmp_path / "planted.py", tmp_path / "clean.py"
    planted.write_text(f'PROFILE = "{PROFILE_IDS[0].upper()}"\n', encoding="utf-8")
    clean.write_text('PROFILE = "data"\n', encoding="utf-8")
    assert spelled([planted, clean], PROFILES) == [f"planted.py: {PROFILE_IDS[0]}"]
