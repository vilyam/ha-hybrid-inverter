"""The catalogue: merge rules 1-5, every validation rule (V1-V15, V17) reported at once, the digest and profile_of."""
from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core.engine import Block
from custom_components.hybrid_inverter.core import profile
from custom_components.hybrid_inverter.core.catalogue import (FLOAT_ANNOTATIONS, SCHEMA, build_catalogue, merge_overlay,
                                                              problems, profile_of)
from custom_components.hybrid_inverter.core.profile import CatalogueError
from custom_components.hybrid_inverter.core.types import SupportLevel
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import never_write
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
SMG, M1, M2 = "families/smg_classic_v1.json", "models/anl_4200t_24l_w.json", "models/anj_4000w_24v_p1.json"
CVTE, CVTE_MODEL = "families/cvte_3ku_v1.json", "models/cvte_3ku_6k5.json"
type Docs = dict[str, dict[str, Any]]


@pytest.fixture(scope="module")
def shipped() -> Docs:
    """The shipped profile documents, read once."""
    return read_profile_documents(PROFILES)


@pytest.fixture
def docs(shipped: Docs) -> Docs:
    """A private copy of the shipped documents that a test may break."""
    return copy.deepcopy(shipped)


def _entry(items: list[dict[str, Any]], key: str) -> dict[str, Any]:
    return next(item for item in items if item.get("key", item.get("id")) == key)


# ------------------------------------------------------------------------------------------------ merge rules
# the schema objects that `_make` fills a dataclass from, with the fields a class derives instead of reading
_BUILT = {"source": profile.Source, "naming": profile.Naming, "hardware": profile.Hardware,
          "port_note": profile.PortNote, "timing": profile.Timing,
          "flag": profile.FlagSpec, "grid": profile.GridPolicy, "energy": profile.EnergyPolicy,
          "counter": profile.Counter, "battery_source": profile.BatterySourceSpec, "block": Block,
          "range": profile.Range, "write": profile.WritePolicy, "identity_plan": profile.IdentityPlan,
          "fallback": profile.Fallback, "rule": profile.Rule, "mode_rule": profile.ModeRule,
          "channel": profile.ChannelSpec, "setting": profile.SettingSpec, "status": profile.StatusWord}
_DERIVED = {"channel": {"block"}, "setting": {"block"}, "status": {"block"}}     # the block its location lies in


@pytest.mark.parametrize("name", sorted(_BUILT))
def test_each_schema_object_names_exactly_its_dataclass_s_fields(name: str) -> None:
    """A document field the dataclass lacked would be dropped silently, and a missing one would never be read; the
    schema's `num` fields are the ones the dataclass annotates `float`, which `_make` stores as floats."""
    fields = {field.name: field.type for field in dataclasses.fields(_BUILT[name])}
    assert set(SCHEMA[name]) == set(fields) - _DERIVED.get(name, set())
    numbers = {field for field, (kind, _) in SCHEMA[name].items() if kind == "num"}
    assert numbers == {field for field, annotation in fields.items() if annotation in FLOAT_ANNOTATIONS}


def test_merge_objects_recursively() -> None:
    """Rule 1: objects merge key by key, at any depth."""
    base = {"naming": {"manufacturer": "A", "model": "B"}, "timing": {"settle_s": 0.3, "status_s": 15}}
    merged = merge_overlay(base, {"naming": {"model": "C"}, "timing": {"settle_s": 0.5}})
    assert merged == {"naming": {"manufacturer": "A", "model": "C"}, "timing": {"settle_s": 0.5, "status_s": 15}}


def test_merge_keyed_arrays_by_identifier() -> None:
    """Rule 2: arrays of objects merge by `key` (by `id` for rules, mode_rules and sources); new ones are appended."""
    base = {"settings": [{"key": "a", "kind": "number"}, {"key": "b", "kind": "enum"}],
            "sources": [{"id": "s1", "title": "one"}], "rules": [{"id": "r1", "expr": "a < 1"}]}
    overlay = {"settings": [{"key": "b", "enum": "e"}, {"key": "c", "kind": "bool"}],
               "sources": [{"id": "s2", "title": "two"}, {"id": "s1", "title": "uno"}],
               "rules": [{"id": "r1", "basis": "manual"}]}
    merged = merge_overlay(base, overlay)
    assert merged["settings"] == [{"key": "a", "kind": "number"}, {"key": "b", "kind": "enum", "enum": "e"},
                                  {"key": "c", "kind": "bool"}]
    assert merged["sources"] == [{"id": "s1", "title": "uno"}, {"id": "s2", "title": "two"}]
    assert merged["rules"] == [{"id": "r1", "expr": "a < 1", "basis": "manual"}]


def test_merge_replaces_other_arrays() -> None:
    """Rule 3: any other array (values, match lists, transports, ranges) replaces the inherited one."""
    base = {"transports": ["serial", "modbus_tcp"], "write": {"values": ["a", "b", "c"]}, "match": {"x": [1, 2]}}
    merged = merge_overlay(base, {"transports": ["serial"], "write": {"values": ["b"]}, "match": {"x": [3]}})
    assert merged == {"transports": ["serial"], "write": {"values": ["b"]}, "match": {"x": [3]}}


def test_merge_null_deletes_an_inherited_field() -> None:
    """Rule 4: JSON null deletes the inherited field, at any depth; a null for a field not inherited is dropped."""
    base = {"hardware": {"ports": []}, "naming": {"manufacturer": "A", "model": "B", "model_id": "1/2"}}
    merged = merge_overlay(base, {"hardware": None, "naming": {"model_id": None}, "new": None})
    assert merged == {"naming": {"manufacturer": "A", "model": "B"}}


def test_merge_remove_marker_deletes_an_inherited_entry() -> None:
    """Rule 5: {"key": k, "remove": true} deletes the inherited entry; a remove of an unknown entry stays visible."""
    base = {"channels": [{"key": "a"}, {"key": "b"}, {"key": "c"}]}
    merged = merge_overlay(base, {"channels": [{"key": "b", "remove": True}, {"key": "z", "remove": True}]})
    assert merged == {"channels": [{"key": "a"}, {"key": "c"}, {"key": "z", "remove": True}]}


def test_merge_never_inherits_metadata() -> None:
    """Metadata (schema, kind, id, version, extends) comes from the overlay only; the inputs stay unchanged."""
    base = {"schema": 1, "kind": "family", "id": "fam", "version": 3, "engine": "e", "blocks": [{"key": "x"}]}
    overlay = {"schema": 1, "kind": "model", "id": "mod", "version": 1, "extends": "fam"}
    frozen = json.dumps([base, overlay], sort_keys=True)
    assert merge_overlay(base, overlay) == {"engine": "e", "blocks": [{"key": "x"}], **overlay}
    assert merge_overlay(base, {}) == {"engine": "e", "blocks": [{"key": "x"}]}
    assert json.dumps([base, overlay], sort_keys=True) == frozen


def test_a_model_removes_an_inherited_channel(docs: Docs) -> None:
    """A model may drop a family channel with a remove marker, and a typo in one is an unknown field."""
    docs[M2]["channels"] = [{"key": "pv_charging_current", "remove": True}]
    catalogue = build_catalogue(docs, EXTENSIONS)
    assert "pv_charging_current" not in catalogue.models["anj_4000w_24v_p1"].channels
    assert "pv_charging_current" in catalogue.families["smg_classic_v1"].channels
    docs[M2]["channels"] = [{"key": "pv_charging_curent", "remove": True}]
    assert any("V1 document.channels.pv_charging_curent.remove: unknown field" in p for p in problems(docs, EXTENSIONS))


# ------------------------------------------------------------------------------------------------ the shipped data
def test_the_shipped_documents_build(shipped: Docs) -> None:
    """The shipped documents have no problem; the catalogue holds a view of every family and every model."""
    assert problems(shipped, EXTENSIONS) == ()
    catalogue = build_catalogue(shipped, EXTENSIONS)
    assert set(catalogue.families) == {doc["id"] for doc in shipped.values() if doc["kind"] == "family"}
    assert set(catalogue.models) == {doc["id"] for doc in shipped.values() if doc["kind"] == "model"}


def test_profile_of_finds_models_and_family_views(shipped: Docs) -> None:
    """profile_of gives a model with its declared support, a family read view without one, or None."""
    catalogue = build_catalogue(shipped, EXTENSIONS)
    model, view = profile_of(catalogue, "anj_4000w_24v_p1"), profile_of(catalogue, "smg_classic_v1")
    assert model is not None and model.support == SupportLevel.FULL and model.family_id == "smg_classic_v1"
    assert model.model_id == "anj_4000w_24v_p1" and model.match["model_code"] == frozenset({13569})
    assert view is not None and view.support is None and view.model_id is None and view.match == {}
    assert view.hardware is None and view.rules == ()
    assert profile_of(catalogue, "no_such_profile") is None


def test_a_model_view_carries_its_overlays(shipped: Docs) -> None:
    """The merged Model 2: enum overlays on 320/321, added 330/338/339, its rules and its mode rule."""
    model = build_catalogue(shipped, EXTENSIONS).models["anj_4000w_24v_p1"]
    assert model.settings["rated_output_voltage"].enum == "rated_output_voltage"
    assert model.settings["rated_output_voltage"].scale == 1.0
    assert {"cv_stage_time", "auto_bypass", "lithium_auto_activation"} <= model.settings.keys()
    assert model.settings["max_discharge_current"].special == {0: "off"}
    assert [rule.id for rule in model.mode_rules] == ["fault_mode", "standby_only"]
    ranges = never_write(merge_overlay(shipped[SMG], shipped[M2]))     # the engine's own field, merged
    assert ranges[0] == (100, 109) and (344, 350) in ranges
    assert model.unwritable == {key for key, spec in model.settings.items() if spec.at.touches(ranges)}


def test_locations_know_their_block(shipped: Docs) -> None:
    """Every channel, setting and status word carries the key of the block that holds it."""
    model = build_catalogue(shipped, EXTENSIONS).models["cvte_3ku_6k5"]
    assert model.channels["pv_power"].block == "pv_total"
    assert model.settings["battery_type"].block == "battery_info"
    assert {word.key: word.block for word in model.status} == {"fault": "status_grid", "warning": "status_grid"}
    assert model.status[0].at.address == 71 and model.status[0].at.low == 70


# ------------------------------------------------------------------------------------------------ the digest
def _reordered(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _reordered(value[key]) for key in reversed(list(value))}
    if isinstance(value, list):
        return [_reordered(item) for item in value]
    return value


def test_the_digest_is_stable_under_key_order(shipped: Docs) -> None:
    """Reordering the keys of every object changes no digest; a changed value changes the profile's digest."""
    first, again = build_catalogue(shipped, EXTENSIONS), build_catalogue({name: _reordered(doc) for name, doc in shipped.items()}, EXTENSIONS)
    assert {k: p.digest for k, p in first.models.items()} == {k: p.digest for k, p in again.models.items()}
    assert all(len(p.digest) == 64 for p in (*first.families.values(), *first.models.values()))
    changed = copy.deepcopy(shipped)
    changed[M1]["naming"]["model"] = "ANL-4200T-24L-W · B"
    other = build_catalogue(changed, EXTENSIONS)
    assert other.models["anl_4200t_24l_w"].digest != first.models["anl_4200t_24l_w"].digest
    assert other.models["anj_4000w_24v_p1"].digest == first.models["anj_4000w_24v_p1"].digest


# ------------------------------------------------------------------------------------------------ the rules
def _set(path: str, value: Any) -> Callable[[Docs], None]:
    """A mutation that sets `docs[file]...[field] = value`; path = 'file:field.field', list entries by key or id."""
    name, _, fields = path.partition(":")

    def mutate(docs: Docs) -> None:
        target: Any = docs[name]
        *parents, last = fields.split(".")
        for part in parents:
            target = _entry(target, part) if isinstance(target, list) else target[part]
        target[last] = value
    return mutate


def _add(name: str, field: str, item: dict[str, Any]) -> Callable[[Docs], None]:
    def mutate(docs: Docs) -> None:
        docs[name].setdefault(field, []).append(item)
    return mutate


CASES: list[tuple[str, Callable[[Docs], None], str]] = [
    ("schema", _set(f"{SMG}:schema", 2), "smg_classic_v1: V1 document.schema: must be 1"),
    ("unknown top field", _set(f"{SMG}:colour", "red"), "smg_classic_v1: V1 document.colour: unknown field"),
    ("unknown nested field", _set(f"{CVTE}:grid.colour", 1), "cvte_3ku_v1: V1 document.grid.colour: unknown field"),
    ("wrong type", _set(f"{CVTE}:timing.status_s", "15"),
     "cvte_3ku_v1: V1 document.timing.status_s: must be of type num"),
    ("missing field", _set(f"{CVTE}:link", {"baudrate": 9600}),
     "cvte_3ku_v1: V1 link: the link defaults do not suit serial"),
    ("link stop bits", _set(f"{CVTE}:link.stopbits", 3), "cvte_3ku_v1: V1 link: the link defaults do not suit serial"),
    ("link unit id", _set(f"{SMG}:link.device_id", 248),
     "smg_classic_v1: V1 link: the link defaults do not suit rtu_over_tcp"),
    ("link parity", _set(f"{SMG}:link.parity", "n"), "smg_classic_v1: V1 link: the link defaults do not suit serial"),
    ("link port range", _set(f"{SMG}:link.tcp_ports.modbus_tcp", 0),
     "smg_classic_v1: V1 link: the link defaults do not suit modbus_tcp"),
    ("unlisted port", _set(f"{CVTE}:link.tcp_ports.collector", 8899),
     "cvte_3ku_v1: V1 link.tcp_ports: names a transport the family does not list, or one that takes no port"),
    ("nominal raw", _set(f"{SMG}:grid.nominal_by_raw", {"5000": 50, "60 Hz": 60}),
     "smg_classic_v1: V1 grid.nominal_by_raw: a key is a raw integer"),
    ("nominal raw digit", _set(f"{SMG}:grid.nominal_by_raw", {"5000": 50, "²": 60}),  # a digit int() refuses
     "smg_classic_v1: V1 grid.nominal_by_raw: a key is a raw integer"),
    ("exception code digit", _set(f"{SMG}:exceptions.²", "uncertain"),
     "smg_classic_v1: V1 exceptions: an exception code is 1-255"),
    ("naming prose", _set(f"{CVTE}:naming.model", "3KU map, variant {variant}"),
     "cvte_3ku_v1: V9 naming.model: holds a lowercase word"),
    ("bad choice", _set(f"{CVTE}:transports", ["usb"]), "V1 document.transports[0]: 'usb' is not one of"),
    ("bad location", _set(f"{CVTE}:channels.pv_power.at", {"u16": 70000}), "V1 document.channels.pv_power.at: must be"),
    ("family-only field in a model", _set(f"{M1}:engine", "other"),
     "anl_4200t_24l_w: V1 document.engine: comes from the family only"),
    ("extends", _set(f"{M1}:extends", "no_family"), "anl_4200t_24l_w: V1 document.extends: names no family"),
    ("depth 2", _set(f"{M1}:extends", "cvte_3ku_6k5"), "anl_4200t_24l_w: V1 document.extends: names no family"),
    ("an id twice", _set(f"{CVTE_MODEL}:id", "anl_4200t_24l_w"), "V1 document.id: is used by two documents"),
    ("key pattern", _set(f"{CVTE}:channels.bms_soc.key", "BMS-SoC"), "V2 BMS-SoC: is not a key"),
    ("key used twice", _add(CVTE, "flags", {"key": "pv_power", "channel": "mode", "slug": "fault"}),
     "cvte_3ku_v1: V2 pv_power: is used twice"),
    ("not canonical", _set(f"{CVTE}:channels.bms_soc.key", "bms_state_of_charge"),
     "V2 bms_state_of_charge: is neither a canonical key nor marked extension"),
    ("canonical marked extension", _set(f"{CVTE}:channels.pv_power.extension", True),
     "V2 pv_power: a canonical key is not an extension"),
    ("block overlap", _add(CVTE, "probe_blocks", {"key": "more", "start": 80, "count": 2}),
     "cvte_3ku_v1: V3 blocks.more: overlaps status_grid"),
    ("block size", _set(f"{CVTE}:blocks.pv_total.count", 126), "V3 blocks.pv_total: needs 1-125 registers"),
    ("location outside blocks", _set(f"{CVTE}:channels.pv_power.at", {"s16": 700}),
     "cvte_3ku_v1: V3 channels.pv_power: lies inside no block"),
    ("u32 across blocks", _set(f"{SMG}:status_words.warning.at", {"u32": [109, 201]}),
     "V3 status_words.warning: lies inside no block"),
    ("identity field outside", _set(f"{SMG}:identity.fields.variant", {"u16": 185}),
     "V3 identity.fields.variant: lies inside no block"),
    ("cadence", _set(f"{CVTE}:blocks.battery_info.cadence", "identity"),
     "V1 blocks.battery_info.cadence: must be live, status, settings"),
    ("text channel", _set(f"{CVTE}:channels.pv_power.at", {"ascii": [611, 1]}),
     "cvte_3ku_v1: V1 channels.pv_power: must be u16, s16, u32"),
    ("signed status word", _set(f"{SMG}:status_words.fault.at", {"s16": 100}),
     "smg_classic_v1: V1 status_words.fault: must be u16, u32"),
    ("unsupported model", _set(f"{M1}:support", "unsupported"),
     "anl_4200t_24l_w: V1 document.support: a model declares full, monitor or experimental"),
    ("text match field", _set(f"{CVTE}:identity.match_fields", ["model_code", "serial"]),
     "cvte_3ku_v1: V10 identity.match_fields: must list numeric identity fields other than the serial"),
    ("serial in an expression", _set(f"{CVTE}:identity.accept", "serial <= 255"),
     "cvte_3ku_v1: V9 identity.accept: 'serial <= 255': unknown key 'serial'"),
    ("missing enum", _set(f"{CVTE}:channels.mode.enum", "modes"), "cvte_3ku_v1: V4 mode.enum: names no enum 'modes'"),
    ("enum slugs", _set(f"{CVTE}:enums.charge_stage", [{"raw": 0, "key": "idle"}, {"raw": 1, "key": "idle"}]),
     "V4 enums.charge_stage: needs values with unique raws and unique slugs"),
    ("special in range", _set(f"{M1}:settings.back_to_battery_voltage.write.range", {"min": 0, "max": 320}),
     "anl_4200t_24l_w: V4 settings.back_to_battery_voltage.special: a special raw lies inside the range"),
    ("bool enum", _set(f"{SMG}:enums.bool", [{"raw": 0, "key": "no"}, {"raw": 1, "key": "yes"}]),
     "V4 settings.lcd_backlight.enum: a bool setting's enum has exactly the slugs off and on"),
    ("flag slug", _set(f"{CVTE}:flags.on_battery.slug", "on_battery"), "V4 flags.on_battery: needs an enum channel"),
    ("bit number", _set(f"{CVTE}:status_words.fault.bits.overload.bit", 32),
     "V4 status_words.fault: a fault or warning word, each bit 0-31 once"),
    ("bit key", _set(f"{CVTE}:status_words.fault.bits.overload.key", "other"),
     "V4 status_words.fault.bits.other: must be a key other than ok, other and bit_<n>"),
    ("warnings without pv", _set(f"{CVTE}:warnings_without_pv", ["pv_strong"]),
     "V4 warnings_without_pv: lists keys that are no warning bit"),
    ("canonical enum", _set(f"{CVTE}:channels.charge_stage.enum", None), "V5 charge_stage: does not match"),
    ("canonical number", _set(f"{CVTE}:channels.grid_voltage.enum", "mode"), "V5 grid_voltage: does not match"),
    ("family write", _set(f"{CVTE}:settings.battery_type.write", {"tier": "advanced", "values": ["custom"]}),
     "cvte_3ku_v1: V6 settings.battery_type.write: a family has no write policies"),
    ("experimental write", _add(CVTE_MODEL, "settings", {"key": "battery_type",
                                                         "write": {"tier": "advanced", "values": ["custom"]}}),
     "cvte_3ku_6k5: V6 settings: a monitor or experimental model has no write policies"),
    ("monitor write", _set(f"{M1}:support", "monitor"),
     "anl_4200t_24l_w: V6 settings: a monitor or experimental model has no write policies"),
    ("values outside the enum", _set(f"{M1}:settings.ac_input_range.write.values", ["apl", "app"]),
     "V6 settings.ac_input_range.write: an enum or bool needs values of its enum"),
    ("number without range", _set(f"{M1}:settings.soc_cutoff.write.range", None),
     "V6 settings.soc_cutoff.write: a number needs a range"),
    ("range beyond u16", _set(f"{M1}:settings.soc_cutoff.write.range", {"min": -1, "max": 30}),
     "V6 settings.soc_cutoff.write.range: needs 0 <= min <= max <= 65535"),
    ("verified source", _set(f"{M2}:settings.soc_cutoff.write.verified", "manual_m1"),
     "anj_4000w_24v_p1: V6 settings.soc_cutoff.write.verified: names no source of this document"),
    ("verified family source", _set(f"{M2}:settings.soc_cutoff.write.verified", "esphome_smg_ii"),
     "V6 settings.soc_cutoff.write.verified: names no source of this document"),
    ("never write", _add(M1, "never_write", {"key": "oops", "ranges": [[341, 341]], "reason": "test"}),
     "anl_4200t_24l_w: V7 settings.soc_back_to_grid: a written setting lies in never_write"),
    ("never write range", _add(M1, "never_write", {"key": "oops", "ranges": [[400, 399]], "reason": "test"}),
     "V7 never_write: a range is [first, last]"),
    ("rule expression", _add(M1, "rules", {"id": "bad", "expr": "soc_cutoff < max_charge_current"}),
     "anl_4200t_24l_w: V8 rules.bad.expr: 'soc_cutoff < max_charge_current': soc_cutoff < max_charge_current: "
     "compared keys need the same scale and unit"),
    ("rule id", _add(M1, "rules", {"id": "Bad-Rule", "expr": "soc_cutoff < 10"}), "V8 rules.Bad-Rule: is not a key"),
    ("mode rule settings", _set(f"{M2}:mode_rules", [{"id": "standby_only", "settings": ["nope"],
                                                      "require": "mode == 'standby'"}]),
     "V8 mode_rules.standby_only: needs setting keys of this profile"),
    ("canary outside its block", _set(f"{CVTE}:blocks.battery_pv.canary", "battery_soc <= 1000 and mode <= 10"),
     "cvte_3ku_v1: V9 blocks.battery_pv.canary:"),
    ("accept on a setting", _set(f"{CVTE}:identity.accept", "model_code <= 255 and battery_type <= 4"),
     "cvte_3ku_v1: V9 identity.accept:"),
    ("naming placeholder", _set(f"{CVTE}:naming.model", "3KU map, variant {varient}"),
     "cvte_3ku_v1: V9 naming.model: {varient} is not an identity field"),
    ("fallbacks end", _set(f"{SMG}:identity.fallbacks", [{"when": "variant == 1", "support": "monitor",
                                                          "reason": "unverified_variant"}]),
     "smg_classic_v1: V10 identity.fallbacks: conditional rows, then one unconditional row"),
    ("full fallback", _set(f"{CVTE}:identity.fallbacks", [{"support": "full", "reason": "unverified_family"}]),
     "cvte_3ku_v1: V10 identity.fallbacks"),
    ("serial field", _set(f"{CVTE}:identity.fields.serial", {"u16": 0}),
     "V10 identity.fields.serial: the serial is a text identity field"),
    ("identity vocabulary", _set(f"{CVTE}:identity.fields.hw_rev", {"u16": 57}),
     "V10 identity.fields.hw_rev: is no identity field name: serial, model_code, variant, rated_power_w"),
    ("match fields", _set(f"{CVTE_MODEL}:match", {"model_code": [0]}),
     "cvte_3ku_6k5: V10 match: must give values for exactly the match fields"),
    ("match overlap", _set(f"{M2}:match", {"model_code": [13569, 30723], "variant": [1, 11], "rated_power_w": [4200]}),
     "V10 match: overlaps the match of"),
    ("full without writes", _set(f"{CVTE_MODEL}:support", "full"),
     "cvte_3ku_6k5: V10 settings: a full model writes at least one setting"),
    ("link timing in a model", _set(f"{M1}:timing", {"response_timeout_s": 3.0}),
     "anl_4200t_24l_w: V11 timing.response_timeout_s: link-level timing comes from the family only"),
    ("spacing in a model", _set(f"{CVTE_MODEL}:timing", {"message_spacing_s": 0.5, "settle_s": 0.4}),
     "cvte_3ku_6k5: V11 timing.message_spacing_s"),
    ("verify deadline", _set(f"{SMG}:timing.verify_deadline_s", 4.9),
     "smg_classic_v1: V12 timing.verify_deadline_s: rtu_over_tcp: below the quiet gap plus the link timeout"),
    ("slow slots", _set(f"{CVTE}:timing.max_slow_per_cycle", 0), "V13 timing.max_slow_per_cycle: must be at least 1"),
    ("counter source", _set(f"{CVTE}:energy.counters.pv_energy.source", "positive:pv3_power"),
     "cvte_3ku_v1: V14 energy.counters.pv_energy: the source names no channel"),
    ("battery source", _set(f"{SMG}:energy.battery", [{"kind": "battery_power", "power": "pack_power",
                                                      "positive_is_charge": True, "deadband_w": 20}]),
     "V14 energy.battery.battery_power: names no channel"),
    ("battery source blocks", _set(f"{CVTE}:energy.battery", [{"kind": "voltage_x_current", "voltage": "battery_voltage",
                                                               "current": "output_power", "positive_is_charge": True,
                                                               "deadband_w": 0}]),
     "cvte_3ku_v1: V14 energy.battery.voltage_x_current: its channels lie in more than one block"),
    ("grid window", _set(f"{CVTE}:grid.unknown_window", "apl"), "cvte_3ku_v1: V14 grid:"),
    ("probe order", _set(f"{CVTE}:probe_order", 10), "V15 document.probe_order: 10 is used by another family"),
    ("canary against a written value",                     # the writable `sub` (raw 3) would fail the config canary
     _set(f"{SMG}:blocks.config.canary", "output_source_priority <= 2 and rated_output_frequency >= 4000"),
     "anj_4000w_24v_p1: V17 settings.output_source_priority.write: admits a value the canary of config rejects"),
]


@pytest.mark.parametrize(("mutate", "expected"), [(m, e) for _, m, e in CASES], ids=[c[0] for c in CASES])
def test_each_rule_reports_its_problem(docs: Docs, mutate: Callable[[Docs], None], expected: str) -> None:
    """Every rule of DEVELOPING §4.5 fires on a document that breaks it, and build_catalogue refuses the catalogue."""
    mutate(docs)
    found = problems(docs, EXTENSIONS)
    assert any(expected in problem for problem in found), "\n".join(found)
    with pytest.raises(CatalogueError) as info:
        build_catalogue(docs, EXTENSIONS)
    assert info.value.problems == found


def test_every_problem_is_reported_at_once(docs: Docs) -> None:
    """Problems of several documents and rules come back together, and a model does not repeat its family's."""
    _set(f"{CVTE}:timing.status_s", "15")(docs)                                       # V1, CVTE family
    _set(f"{M1}:timing", {"response_timeout_s": 3.0})(docs)                           # V11, Model 1
    _set(f"{M2}:settings.soc_cutoff.write.verified", "nobody")(docs)                  # V6, Model 2
    _set(f"{SMG}:timing.verify_deadline_s", 4.9)(docs)                                # V12, SMG family
    found = problems(docs, EXTENSIONS)
    for expected in ("cvte_3ku_v1: V1 document.timing.status_s", "smg_classic_v1: V12 timing.verify_deadline_s",
                     "anl_4200t_24l_w: V11 timing.response_timeout_s", "anj_4000w_24v_p1: V6 settings.soc_cutoff"):
        assert sum(problem.startswith(expected) for problem in found) >= 1, (expected, found)
    assert not any(p.startswith(("cvte_3ku_6k5:", "anj_4000w_24v_p1: V12")) for p in found), found
    assert len(found) == len(set(found))
    with pytest.raises(CatalogueError) as info:
        build_catalogue(docs, EXTENSIONS)
    assert info.value.problems == found and str(info.value) == "; ".join(found)


def test_a_broken_document_is_refused_without_breaking_the_others(docs: Docs) -> None:
    """A document that is no object, or lacks its kind and id, is one problem; problems() never raises."""
    docs["models/broken.json"] = {"kind": "model"}
    docs["models/list.json"] = ["not", "an", "object"]               # type: ignore[assignment]
    assert problems(docs, EXTENSIONS) == ("models/broken.json: V1 document: needs the kind family or model, and an id",
                              "models/list.json: V1 document: needs the kind family or model, and an id")
