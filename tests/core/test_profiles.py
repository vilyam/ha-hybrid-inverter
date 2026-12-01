"""The nine shipped profiles: they build, the models that write equal the golden write data, and the CVTE plan is
safe."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.catalogue import build_catalogue
from custom_components.hybrid_inverter.core.identity import resolve
from custom_components.hybrid_inverter.core.expr import keys
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import Identity
from custom_components.hybrid_inverter.core.types import SupportLevel, SupportReason
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Codec
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from tests.support.builders import fixture_regs

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
GOLDEN = json.loads((Path(__file__).with_name("golden_profiles.json")).read_text(encoding="utf-8"))
# the rows the CVTE vendor's own logger reads, from the pinned community map (DEVELOPING §4.10); 0x000B-0x000F (the
# serial lock among them) carry no logger mark, and 0x0054-0x0057 are absent from the map
LOGGER_ROWS = ((0x0000, 0x000A), (0x0010, 0x0025), (0x0038, 0x0053), (0x0058, 0x009D), (0x0140, 0x0144),
               (0x0150, 0x0150), (0x0176, 0x0178), (0x0260, 0x026E), (0x0330, 0x0334))
UNLISTED = (0x0054, 0x0057)
NEVER_TOUCHED = ((0x1000, 0x12FF), (0x4000, 0x41FF))
# the documented live registers of the SMG research map: 201-234 without the reserved 221/222, the undocumented
# 218/228/230 and the power-flow bit field 231
SMG_LIVE = set(range(201, 235)) - {218, 221, 222, 228, 230, 231}


@pytest.fixture(scope="module")
def docs() -> dict:
    """The shipped documents."""
    return read_profile_documents(PROFILES)


@pytest.fixture(scope="module")
def catalogue(docs: dict):
    """The shipped catalogue."""
    return build_catalogue(docs, EXTENSIONS)


def _all_blocks(profile: Profile):
    return (*profile.blocks, *profile.identity.blocks, *profile.probe_blocks)


def test_every_document_builds_as_its_kind(catalogue, docs: dict) -> None:
    """A family document is a family view; a model document a model of its family, with the support it declares."""
    by_kind = {kind: {doc["id"]: doc for doc in docs.values() if doc["kind"] == kind} for kind in ("family", "model")}
    assert set(catalogue.families) == set(by_kind["family"]) and set(catalogue.models) == set(by_kind["model"])
    for key, model in catalogue.models.items():
        doc = by_kind["model"][key]
        assert (model.support, model.family_id) == (SupportLevel(doc["support"]), doc["extends"])
    assert {key: view.probe_order for key, view in catalogue.families.items()} == {
        key: doc["probe_order"] for key, doc in by_kind["family"].items()}


@pytest.mark.parametrize("model_id", sorted(GOLDEN))
def test_writes_equal_the_golden_data(catalogue, model_id: str) -> None:
    """Tiers, ranges, values, LCD programs, risks, caps, notes and `verified` of every model that writes."""
    golden, model = GOLDEN[model_id], catalogue.models[model_id]
    writes = {key: spec.write for key, spec in model.settings.items() if spec.write is not None}
    assert sorted(k for k, w in writes.items() if w.tier == "control") == golden["control"]
    assert sorted(k for k, w in writes.items() if w.tier == "advanced") == golden["advanced"]
    assert sorted(k for k, w in writes.items() if w.verified) == golden["verified"]
    for key, expected in golden["settings"].items():
        w = writes[key]
        assert {"tier": w.tier, "range": None if w.range is None else [w.range.min, w.range.max, w.range.step],
                "values": None if w.values is None else list(w.values), "risk": w.risk, "cap": w.cap,
                "lcd_program": w.lcd_program, "verified": w.verified, "notes": sorted(w.notes)} == expected, key


def test_the_golden_counts() -> None:
    """Model 1: 6 control + 12 advanced, none verified; Model 2: 6 + 14, seven verified; the generic PI30 model 2 + 6
    and the PI18 one 4 + 5, none verified."""
    counts = {key: (len(g["control"]), len(g["advanced"]), len(g["verified"])) for key, g in GOLDEN.items()}
    assert counts == {"anl_4200t_24l_w": (6, 12, 0), "anj_4000w_24v_p1": (6, 14, 7), "pi30_generic": (2, 6, 0),
                      "pi18_generic": (4, 5, 0)}


@pytest.mark.parametrize("model_id", sorted(GOLDEN))
def test_rules_equal_the_golden_data(docs: dict, catalogue, model_id: str) -> None:
    """The rule and mode-rule texts are the golden ones, and each parsed rule names exactly the keys of its text."""
    golden, model = GOLDEN[model_id], catalogue.models[model_id]
    doc = docs[f"models/{model_id}.json"]
    assert {r["id"]: {"expr": r["expr"], "basis": r["basis"]} for r in doc.get("rules", ())} == golden["rules"]
    assert [rule.id for rule in model.rules] == list(golden["rules"])
    for rule in model.rules:
        text = golden["rules"][rule.id]["expr"]
        assert keys(rule.expr) == set(re.findall(r"\b[a-z][a-z0-9_]*\b", re.sub(r"'[^']*'", "", text))) - {"and", "or"}
        assert rule.basis == golden["rules"][rule.id]["basis"]
    own = {rule.id: rule for rule in model.mode_rules if rule.id in golden["mode_rules"]}
    texts = {rule["id"]: rule["require"] for rule in doc.get("mode_rules", ())}
    assert {i: {"settings": sorted(r.settings or ()), "require": texts.get(i)} for i, r in own.items()} == {
        i: {"settings": sorted(g["settings"]), "require": g["require"]} for i, g in golden["mode_rules"].items()}


def test_allow_list_and_never_write_are_disjoint(catalogue) -> None:
    """No written setting lies in a never-write range, in any profile (the engine's unwritable settings)."""
    for profile in catalogue.models.values():
        assert not {key for key, spec in profile.settings.items() if spec.write} & profile.unwritable, profile.id


def test_the_cvte_profiles_are_experimental_and_read_only(catalogue) -> None:
    """No CVTE setting has a write policy; the model declares experimental and the family falls back to it."""
    for profile in (catalogue.families["cvte_3ku_v1"], catalogue.models["cvte_3ku_6k5"]):
        assert all(spec.write is None for spec in profile.settings.values())
        assert [(f.when, f.support, f.reason) for f in profile.identity.fallbacks] == [
            (None, SupportLevel.EXPERIMENTAL, SupportReason.UNVERIFIED_FAMILY)]
    assert catalogue.models["cvte_3ku_6k5"].support == SupportLevel.EXPERIMENTAL


def test_the_cvte_profiles_resolve_experimental(catalogue) -> None:
    """identity.resolve: identifiers 0/0 give the 6.5K model, other identifiers the family view, both EXPERIMENTAL."""
    known = resolve(Identity("Z0000Z00000003", {"model_code": 0, "variant": 0}), catalogue, "cvte_3ku_v1")
    other = resolve(Identity("Z0000Z00000003", {"model_code": 16, "variant": 0}), catalogue, "cvte_3ku_v1")
    assert (known.support, known.reason, known.profile_id) == (SupportLevel.EXPERIMENTAL, SupportReason.EXACT,
                                                               "cvte_3ku_6k5")
    assert (other.support, other.reason, other.profile_id) == (SupportLevel.EXPERIMENTAL,
                                                               SupportReason.UNVERIFIED_FAMILY, "cvte_3ku_v1")


@pytest.mark.parametrize("profile_id", ["cvte_3ku_v1", "cvte_3ku_6k5"])
def test_every_cvte_block_lies_in_logger_rows(catalogue, profile_id: str) -> None:
    """Every block the CVTE plan reads is a row range the vendor's logger reads; none spans the unlisted rows."""
    profile = catalogue.families.get(profile_id) or catalogue.models[profile_id]
    for block in _all_blocks(profile):
        first, last = block.start, block.start + block.count - 1
        assert any(lo <= first and last <= hi for lo, hi in LOGGER_ROWS), block.key
        assert last < UNLISTED[0] or first > UNLISTED[1], block.key
        assert all(last < lo or first > hi for lo, hi in NEVER_TOUCHED), block.key


def test_the_cvte_ups_and_gen_windows_end_at_264_v(catalogue) -> None:
    """The vendor sheet fixes UPS's high point at 264 V; GEN is taken as UPS; APP keeps 90-280 V."""
    windows = dict(catalogue.families["cvte_3ku_v1"].grid.windows_v)
    assert windows == {"app": (90.0, 280.0), "ups": (170.0, 264.0), "gen": (170.0, 264.0)}
    assert dict(catalogue.families["smg_classic_v1"].grid.windows_v) == {
        "apl": (90.0, 280.0), "ups": (170.0, 280.0), "gen": (170.0, 280.0)}


def test_the_smg_family_carries_the_research_map(catalogue) -> None:
    """Every documented live register, every named fault code and warning bit of the research map, and warning
    bit 0, which the research map left reserved and hardware showed to be the grid's absence."""
    family = catalogue.families["smg_classic_v1"]
    assert {spec.at.address for spec in family.channels.values()} == SMG_LIVE
    fault, warning = (dict(word.bits) for word in family.status)
    assert set(fault) == set(range(1, 28)) - {17}             # code 17 is reserved and has no name
    assert set(warning) == set(range(0, 21)) - {2}            # bit 2 is reserved
    assert warning[0] == "grid_absent"
    assert {"inverter_current", "inverter_frequency"} <= family.channels.keys()
    assert {"buzzer_mode", "parallel_mode", "turn_on_mode", "remote_switch"} <= family.enums.keys()


def test_the_cvte_bits_are_every_named_bit_of_the_map(catalogue) -> None:
    """Fault codes 1 and 2 and alarm codes 1 and 2: every named bit, the reserved ones left unnamed."""
    fault, warning = (dict(word.bits) for word in catalogue.families["cvte_3ku_v1"].status)
    assert set(fault) == set(range(0, 29)) - {27}
    assert set(warning) == set(range(0, 28)) - {4}


@pytest.mark.parametrize("profile_id", ["smg_classic_v1", "cvte_3ku_v1"])
def test_bits_are_in_importance_order_with_the_noisy_bit_last(catalogue, profile_id: str) -> None:
    """The first bits are the dangerous ones as listed in the profile input; the one warning that is noise without
    panels (`warnings_without_pv`) never outranks another."""
    words = {word.key: word for word in catalogue.families[profile_id].status}
    first = {"smg_classic_v1": ("inverter_over_temperature", "output_overload", "output_short_circuit"),
             "cvte_3ku_v1": ("inverter_short_circuit", "bus_short_circuit", "overload")}[profile_id]
    assert tuple(key for _, key in words["fault"].bits[:3]) == first
    assert catalogue.families[profile_id].warnings_without_pv == {words["warning"].bits[-1][1]}


@pytest.mark.parametrize(("profile_id", "fixture"), [("anl_4200t_24l_w", "smg_m1"), ("anj_4000w_24v_p1", "smg_m2"),
                                                     ("cvte_3ku_6k5", "cvte_6k5")])
def test_each_fixture_answers_every_block(catalogue, profile_id: str, fixture: str) -> None:
    """The fixture of a model holds every register of its identity, live, status and settings blocks."""
    regs = fixture_regs(fixture)
    profile = catalogue.models[profile_id]
    for block in (*profile.blocks, *profile.identity.blocks):
        assert set(range(block.start, block.start + block.count)) <= regs.keys(), block.key
    identity = {name: regs[field.at.address] for name, field in profile.identity.fields.items()
                if field.at.codec == Codec.U16}
    assert {name: frozenset({identity[name]}) for name in profile.match} == dict(profile.match)
