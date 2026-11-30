"""Profile documents: merged by the rules of DEVELOPING §4.2, validated (V1-V15, V17, every problem at once) and parsed.

A family document alone is its read view; a model document is merged onto its family. Validation has three steps:
the shape of every field against the field reference of DEVELOPING §4.3 (V1), the construction of the Profile with its
expressions (V8, V9), and the rules V2-V15 and V17 on the built profile (core/validation.py). A document with a shape
problem is not built. A problem reads `<document id>: <rule> <path>: <what>`, and a model does not repeat its
family's problems. V16, the cross-check against private research, belongs to tools/validate_profiles.py.

The family's engine owns its part of every document (DEVELOPING §2.4): what a block reads, what a location looks
like, its own top-level fields and rules; the transports own the link fields they read. Both come from the composition
root, as `Extensions`.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .blocks import holders
from .canon import CANON, SERIAL
from .engine import Block, Engine, Location, Problem
from .expr import ExprError, KeyInfo, Pred, parse as parse_expr
from .extensions import Extensions
from .profile import (BatterySourceSpec, Catalogue, CatalogueError, ChannelSpec, Counter, EnergyPolicy, EnumMap,
                      Fallback, FlagSpec, GridPolicy, Hardware, IdentityPlan, IdField, LinkDefaults, ModeRule, Naming,
                      PortNote, Profile, Range, Rule, SettingSpec, Source, StatusWord, Timing, WritePolicy)
from .types import (BatterySource, Cadence, Cap, Kind, Note, Numbering, RejectMeaning, Risk, SupportLevel,
                    SupportReason, Tier, is_int)
from .validation import catalogue_problems, profile_problems

if TYPE_CHECKING:
    from .transport import Transport

_METADATA = frozenset({"schema", "kind", "id", "version", "extends"})
_BY_ID = frozenset({"rules", "mode_rules", "sources"})          # arrays merged by `id`; the other arrays by `key`


def merge_overlay(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a model document onto its family (DEVELOPING §4.2 rules 1-5); metadata comes from the overlay only."""
    return _merge_object({name: value for name, value in base.items() if name not in _METADATA}, overlay)


def _merge_object(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for name, value in overlay.items():
        if value is None:
            merged.pop(name, None)                                                    # rule 4
        else:
            merged[name] = _merge_value(name, merged[name], value) if name in merged else value
    return merged


def _merge_value(name: str, old: Any, new: Any) -> Any:
    if isinstance(old, dict) and isinstance(new, dict):
        return _merge_object(old, new)                                                # rule 1
    ident = "id" if name in _BY_ID else "key"
    if not (isinstance(old, list) and isinstance(new, list)
            and all(isinstance(item, dict) and ident in item for item in (*old, *new))):
        return new                                                                    # rule 3
    merged = list(old)                                                                # rule 2
    for item in new:
        at = next((i for i, entry in enumerate(merged) if entry[ident] == item[ident]), None)
        if at is None:
            merged.append(item)            # a `remove` of an unknown entry stays and is reported as an unknown field
        elif item.get("remove") is True:
            del merged[at]                                                            # rule 5
        else:
            merged[at] = _merge_object(merged[at], item)
    return merged


# ------------------------------------------------------------ the field reference (DEVELOPING §4.3) and its V1 check
_PRIMITIVES: Mapping[str, Callable[[Any], bool]] = MappingProxyType({
    "int": is_int, "num": lambda v: is_int(v) or isinstance(v, float), "bool": lambda v: isinstance(v, bool),
    "str": lambda v: isinstance(v, str) and v != "", "any": lambda v: True,
    "pair": lambda v: isinstance(v, list) and len(v) == 2 and all(is_int(x) or isinstance(x, float) for x in v),
    "span": lambda v: isinstance(v, list) and len(v) == 2 and all(is_int(x) for x in v)})
_LOCATION = "loc"                                   # the field kind whose check and V1 text are the engine's
_CHOICES: Mapping[str, tuple[str, ...]] = MappingProxyType({name: tuple(choice) for name, choice in {
    "cadence": Cadence, "kind": Kind, "tier": Tier, "risk": Risk, "cap": Cap, "note": Note, "numbering": Numbering,
    "support": SupportLevel, "reason": SupportReason, "battery": BatterySource, "meaning": RejectMeaning}.items()})
_TRANSPORT_KIND = "transport_kind"                  # a choice of the registered transports' kinds
_SHARED = ("naming:naming timing:timing blocks:[block] enums:{[value]} channels:[channel] settings:[setting] "
           "sources:[source]? probe_blocks:[fixed_block]? status_words:[status]? flags:[flag]? mode_rules:[mode_rule]? "
           "warnings_without_pv:[str]?")
_FAMILY = ("schema:int kind:str id:str version:int engine:str probe_order:int transports:[transport_kind] link:link "
           "identity:identity_plan grid:grid energy:energy exceptions:{meaning} " + _SHARED)
_MODEL_OWN = "extends:str support:support match:{[int]} hardware:hardware? rules:[rule]?"
_TEXTS = {
    "family": _FAMILY, "merged": f"{_FAMILY} {_MODEL_OWN}",
    "source": "id:str title:str url:str? licence:str?", "naming": "manufacturer:str model:str model_id:str?",
    "link": "tcp_ports:{int}?",                     # and the value fields of the transports' links (Field.family)
    "timing": "message_spacing_s:num response_timeout_s:num transport_allowance_s:{num} quiet_after_failure_s:num? "
              "settle_s:num readback_attempts:int readback_gap_s:num verify_deadline_s:num write_spacing_s:num "
              "status_s:num identity_s:num stop_grace_s:num max_slow_per_cycle:int healthy_cycle_s:num",
    "identity_plan": "blocks:[fixed_block] fields:{loc} serial_pattern:str empty_fields:[str] "
                     "match_fields:[str] accept:str? fallbacks:[fallback]",
    "fallback": "when:str? support:support reason:reason",
    "block": "key:str cadence:cadence optional:bool? canary:str?",      # and what it reads: Engine.schema.block
    "fixed_block": "key:str",          # an identity or probe block: its cadence is its place; and what it reads
    "value": "raw:int key:str lcd:str?",
    "channel": "key:str at:loc scale:num? enum:str? extension:bool?",
    "setting": "key:str at:loc kind:kind scale:num? enum:str? special:{str}? extension:bool? write:write?",
    "write": "tier:tier range:range? values:[str]? risk:risk? cap:cap? lcd_program:str? verified:str? notes:[note]?",
    "range": "min:int max:int step:int?",
    "status": "key:str at:loc numbering:numbering bits:[bit]", "bit": "bit:int key:str",
    "flag": "key:str channel:str slug:str", "rule": "id:str expr:str basis:str?",
    "mode_rule": "id:str settings:any require:str",
    "grid": "voltage:str frequency:str range_setting:str? windows_v:{pair} unknown_window:str nominal_setting:str? "
            "nominal_by_raw:{num} nominal_default_hz:num tolerance_hz:num loss_samples:int restore_after_s:num",
    "energy": "plausible_factor:num max_power_w:int default_battery:battery battery:[battery_source] "
              "counters:[counter]",
    "battery_source": "kind:battery power:str? voltage:str? current:str? positive_is_charge:bool deadband_w:num",
    "counter": "key:str source:str",
    "hardware": "rated_power_w:int battery_nominal_v:int ac_outputs:int ports:[port_note]",
    "port_note": "key:str level:str pins:{str} notes:[str]?"}
type Schema = Mapping[str, Mapping[str, tuple[str, bool]]]


def _objects(texts: Mapping[str, str]) -> Schema:
    """Each object's fields with their kind and whether they may be left out."""
    return MappingProxyType({name: MappingProxyType({field: (kind.rstrip("?"), kind.endswith("?"))
                                                     for field, kind in (item.split(":", 1) for item in text.split())})
                             for name, text in texts.items()})


SCHEMA: Schema = _objects(_TEXTS)                # the engine-neutral document schema
FLOAT_ANNOTATIONS = ("float", "float | None")   # the annotations (a string: PEP 563) of a float field


def document_schema(engine: Engine, extensions: Extensions[Transport[Any]]) -> Schema:
    """The whole document schema of a family of `engine`: its blocks' and its own fields joined in, and the `link`
    values every registered transport's link reads, each optional (the transports judge them, V1; §2.4)."""
    own = engine.schema
    reads = {name: "int" if field.kind == "number" else "str" for transport in extensions.transports.values()
             for name, field in transport.link.fields() if field.family == "value"}
    texts = {**_TEXTS, **own.objects,
             "block": f"{_TEXTS['block']} {own.block}", "fixed_block": f"{_TEXTS['fixed_block']} {own.block}",
             "family": f"{_TEXTS['family']} {own.fields}", "merged": f"{_TEXTS['merged']} {own.fields}",
             "link": " ".join((_TEXTS["link"], *(f"{name}:{kind}?" for name, kind in reads.items())))}
    return _objects(texts)


def _model_fields(engine: Engine) -> frozenset[str]:
    """The top-level fields a model document may set itself."""
    return _METADATA | {item.split(":")[0] for item in f"{_SHARED} {_MODEL_OWN} {engine.schema.fields}".split()}


def _shape(value: Any, kind: str, path: str, schema: Schema, engine: Engine,
           choices: Mapping[str, tuple[str, ...]]) -> Iterator[tuple[str, str]]:
    """(path, what) for every V1 problem of `value` as the field-reference type `kind`."""
    if kind[0] in "[{":
        listed = kind[0] == "["
        if not isinstance(value, list if listed else dict):
            yield path, "must be a list" if listed else "must be an object"
            return
        for name, item in enumerate(value) if listed else value.items():
            tag = (item.get("key") or item.get("id")) if listed and isinstance(item, dict) else None
            yield from _shape(item, kind[1:-1], f"{path}.{tag}" if isinstance(tag, str)
                              else f"{path}[{name}]" if listed else f"{path}.{name}", schema, engine, choices)
    elif kind in choices:
        if value not in choices[kind]:
            yield path, f"{value!r} is not one of {', '.join(choices[kind])}"
    elif kind == _LOCATION:
        if engine.location(value) is None:
            yield path, engine.schema.location
    elif kind in _PRIMITIVES:
        if not _PRIMITIVES[kind](value):
            yield path, f"must be of type {kind}"
    elif not isinstance(value, dict):
        yield path, "must be an object"
    else:
        for name in sorted(set(value) - set(schema[kind])):
            yield f"{path}.{name}", "unknown field"
        for name, (field, optional) in schema[kind].items():
            if value.get(name) is not None:
                yield from _shape(value[name], field, f"{path}.{name}", schema, engine, choices)
            elif not optional:
                yield f"{path}.{name}", "missing"


# -------------------------------------------------------------------------------------------------- construction
def _make[T](cls: type[T], obj: Mapping[str, Any], **given: Any) -> T:
    """Fill the dataclass `cls` from a document object with its field names; `given` wins. A field annotated `float`
    takes a JSON integer as a float (the schema calls it `num`; tests/core/test_catalogue.py keeps each schema object
    naming exactly its dataclass's fields, with the same numbers as floats)."""
    values = dict(given)
    for field in dataclasses.fields(cls):
        if field.name not in values and (field.name in obj or field.default is dataclasses.MISSING):
            value = obj.get(field.name)
            values[field.name] = float(value) if value is not None and field.type in FLOAT_ANNOTATIONS else value
    return cls(**values)


def _frozen(mapping: Mapping[Any, Any]) -> Mapping[Any, Any]:
    return MappingProxyType(dict(mapping))


def _present(value: Any) -> Any:
    """The document without its nulls: a null field is an absent one (merge rule 4 and the optional fields)."""
    if isinstance(value, dict):
        return {name: _present(item) for name, item in value.items() if item is not None}
    return [_present(item) for item in value] if isinstance(value, list) else value


def _holder(at: Location, blocks: tuple[Block[Any], ...]) -> str:
    """The one block that holds a location, "" for none or several (V3 reports both)."""
    found = holders(at, blocks)
    return found[0] if len(found) == 1 else ""


def _located[T](engine: Engine, cls: type[T], item: Mapping[str, Any], blocks: tuple[Block[Any], ...],
                **given: Any) -> T:
    at = engine.location(item["at"])
    assert at is not None                         # V1 passed: the engine parses every location of the document
    return _make(cls, item, at=at, block=_holder(at, blocks), **given)


def _blocks(engine: Engine, items: Any,
            canaries: Mapping[str, Pred | None] | None = None) -> tuple[Block[Any], ...]:
    return tuple(_make(engine.block_type, b, cadence=Cadence(b["cadence"]), canary=(canaries or {}).get(b["key"]))
                 for b in items)


def _fixed_blocks(engine: Engine, items: Any, cadence: Cadence) -> tuple[Block[Any], ...]:
    """Identity or probe blocks: read whole, with the cadence of their place and no canary."""
    return tuple(_make(engine.block_type, b, cadence=cadence, canary=None) for b in items)


def _setting(engine: Engine, s: Mapping[str, Any], blocks: tuple[Block[Any], ...]) -> SettingSpec:
    w = s.get("write")
    write = None if w is None else _make(
        WritePolicy, w, tier=Tier(w["tier"]), risk=Risk(w.get("risk", "none")),
        cap=Cap(w["cap"]) if "cap" in w else None, range=_make(Range, w["range"]) if "range" in w else None,
        values=tuple(w["values"]) if "values" in w else None, notes=frozenset(map(Note, w.get("notes", ()))))
    special = {int(raw): slug for raw, slug in s.get("special", {}).items() if re.fullmatch(r"-?[0-9]+", raw)}
    return _located(engine, SettingSpec, s, blocks, kind=Kind(s["kind"]), special=_frozen(special), write=write)


def _info(key: str, spec: ChannelSpec | SettingSpec, enums: Mapping[str, EnumMap]) -> KeyInfo:
    table = enums.get(spec.enum) if spec.enum is not None else None
    numeric = table is None and key in CANON and (isinstance(spec, ChannelSpec) or spec.kind == Kind.NUMBER)
    return KeyInfo(spec.scale, CANON[key].unit if numeric else None,
                   None if table is None else {slug: raw for raw, slug in table.values})


type _Parse = Callable[[str, str | None, Mapping[str, KeyInfo], str], Pred | None]


def _parser(out: list[Problem]) -> _Parse:
    """Parse an expression under its rule: None when it is absent, or when it does not parse (then reported)."""
    def parse(rule: str, src: str | None, keys: Mapping[str, KeyInfo], path: str) -> Pred | None:
        try:
            return None if src is None else parse_expr(src, keys=keys)
        except ExprError as err:
            out.append((rule, path, str(err)))
            return None
    return parse


def _enum_maps(d: Mapping[str, Any]) -> dict[str, EnumMap]:
    return {name: EnumMap(name, tuple((v["raw"], v["key"]) for v in values),
                          _frozen({v["key"]: v["lcd"] for v in values if "lcd" in v}))
            for name, values in d["enums"].items()}


def _identity_plan(engine: Engine, plan: Mapping[str, Any], parse: _Parse) -> IdentityPlan:
    """The identity plan; `accept` and the fallbacks' `when` read the numeric identity fields only (V9)."""
    numeric = {name: KeyInfo(1.0, None, None) for name in plan["fields"] if name != SERIAL}
    accept = parse("V9", plan.get("accept"), numeric, "identity.accept")
    fallbacks = tuple(Fallback(parse("V9", f.get("when"), numeric, f"identity.fallbacks[{n}].when"),
                               SupportLevel(f["support"]), SupportReason(f["reason"]))
                      for n, f in enumerate(plan["fallbacks"]))
    blocks = _fixed_blocks(engine, plan["blocks"], Cadence.IDENTITY)
    fields = {name: IdField(name, at, _holder(at, blocks)) for name, raw in plan["fields"].items()
              if (at := engine.location(raw)) is not None}
    return _make(IdentityPlan, plan, blocks=blocks, empty_fields=tuple(plan["empty_fields"]),
                 match_fields=tuple(plan["match_fields"]), accept=accept, fields=_frozen(fields), fallbacks=fallbacks)


def _hardware(hardware: Mapping[str, Any] | None) -> Hardware | None:
    if hardware is None:
        return None
    ports = tuple(_make(PortNote, p, pins=_frozen(p["pins"]), notes=tuple(p.get("notes", ())))
                  for p in hardware["ports"])
    return _make(Hardware, hardware, ports=ports)


def _per_transport(values: Mapping[str, Any], convert: Callable[[Any], Any],
                   kinds: Iterable[str]) -> Mapping[str, Any]:
    """A `{transport kind: value}` object of the document, for the registered kinds."""
    known = set(kinds)
    return _frozen({name: convert(value) for name, value in values.items() if name in known})


def _status_words(engine: Engine, d: Mapping[str, Any], bare: tuple[Block[Any], ...]) -> tuple[StatusWord, ...]:
    return tuple(_located(engine, StatusWord, w, bare, numbering=Numbering(w["numbering"]),
                          bits=tuple((b["bit"], b["key"]) for b in w["bits"]))
                 for w in d.get("status_words", ()))


def _rules(d: Mapping[str, Any], values: Mapping[str, KeyInfo], parse: _Parse) -> tuple[Rule, ...]:
    """The cross-setting rules whose expressions parse (V8)."""
    found = ((r, parse("V8", r["expr"], values, f"rules.{r['id']}.expr")) for r in d.get("rules", ()))
    return tuple(Rule(r["id"], pred, r.get("basis", "")) for r, pred in found if pred is not None)


def _mode_rules(d: Mapping[str, Any], values: Mapping[str, KeyInfo], parse: _Parse) -> tuple[ModeRule, ...]:
    """The mode rules with `*` or a list of settings and a requirement that parses (V8)."""
    rules = []
    for m in d.get("mode_rules", ()):
        if m["settings"] != "*" and not isinstance(m["settings"], list):
            continue
        pred = parse("V8", m["require"], values, f"mode_rules.{m['id']}.require")
        if pred is not None:
            rules.append(ModeRule(m["id"], None if m["settings"] == "*" else frozenset(m["settings"]), pred))
    return tuple(rules)


def _grid(grid: Mapping[str, Any]) -> GridPolicy:
    windows = {slug: (float(low), float(high)) for slug, (low, high) in grid["windows_v"].items()}
    nominal = {int(raw): float(hz) for raw, hz in grid["nominal_by_raw"].items() if raw.isdecimal()}
    return _make(GridPolicy, grid, windows_v=_frozen(windows), nominal_by_raw=_frozen(nominal))


def _energy(energy: Mapping[str, Any]) -> EnergyPolicy:
    battery = tuple(_make(BatterySourceSpec, b, kind=BatterySource(b["kind"])) for b in energy["battery"])
    return _make(EnergyPolicy, energy, counters=tuple(_make(Counter, c) for c in energy["counters"]), battery=battery,
                 default_battery=BatterySource(energy["default_battery"]))


def _construct(engine: Engine, d: Mapping[str, Any], digest: str, model: bool, out: list[Problem],
               kinds: Iterable[str]) -> Profile:
    """The Profile of a shape-valid document; an expression that does not parse is reported (V8, V9)."""
    parse, bare, enums = _parser(out), _blocks(engine, d["blocks"]), _enum_maps(d)
    channels = {c["key"]: _located(engine, ChannelSpec, c, bare) for c in d["channels"]}
    settings = {s["key"]: _setting(engine, s, bare) for s in d["settings"]}
    specs: dict[str, ChannelSpec | SettingSpec] = {**channels, **settings}
    values = {key: _info(key, spec, enums) for key, spec in specs.items()}
    canaries = {b.key: parse("V9", raw.get("canary"), {k: v for k, v in values.items() if specs[k].block == b.key},
                             f"blocks.{b.key}.canary") for b, raw in zip(bare, d["blocks"])}
    link, timing = d["link"], d["timing"]
    built = Profile(
        id=d["id"], version=d["version"], digest=digest, family_id=d.get("extends", d["id"]),
        model_id=d["id"] if model else None, support=SupportLevel(d["support"]) if model else None,
        engine=d["engine"], probe_order=d["probe_order"], transports=frozenset(d["transports"]),
        sources=tuple(_make(Source, s) for s in d.get("sources", ())), naming=_make(Naming, d["naming"]),
        hardware=_hardware(d.get("hardware")),
        link=LinkDefaults(_frozen({name: value for name, value in link.items() if name != "tcp_ports"}),
                          _per_transport(link.get("tcp_ports", {}), int, kinds)),
        timing=_make(Timing, timing,
                     transport_allowance_s=_per_transport(timing["transport_allowance_s"], float, kinds)),
        identity=_identity_plan(engine, d["identity"], parse),
        match=_frozen({name: frozenset(v) for name, v in d["match"].items()} if model else {}),
        blocks=_blocks(engine, d["blocks"], canaries),
        probe_blocks=_fixed_blocks(engine, d.get("probe_blocks", ()), Cadence.DIAGNOSTIC), enums=_frozen(enums),
        channels=_frozen(channels), settings=_frozen(settings), status=_status_words(engine, d, bare),
        flags=tuple(_make(FlagSpec, f) for f in d.get("flags", ())), rules=_rules(d, values, parse),
        mode_rules=_mode_rules(d, values, parse), grid=_grid(d["grid"]), energy=_energy(d["energy"]),
        exceptions=_frozen({int(code): RejectMeaning(m) for code, m in d["exceptions"].items() if code.isdecimal()}),
        warnings_without_pv=frozenset(d.get("warnings_without_pv", ())))
    return dataclasses.replace(built, unwritable=engine.unwritable(built, d))


# ---------------------------------------------------------------------------------------------------- catalogue
def _digest(document: Mapping[str, Any]) -> str:
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read(doc: Mapping[str, Any], own: Mapping[str, Any] | None, extensions: Extensions[Transport[Any]],
          named: Any) -> tuple[Profile | None, list[Problem]]:
    """A family view (own None) or a merged model (`own` its document), and its problems. The family's engine,
    `named`, comes first, since the rest of the document is read the way it says (a model cannot change it)."""
    engine = extensions.engines.get(named) if isinstance(named, str) else None
    if engine is None:
        return None, [("V1", "document.engine", "names no engine" if named is not None else "missing")]
    kind, schema = "family" if own is None else "merged", document_schema(engine, extensions)
    choices = {**_CHOICES, _TRANSPORT_KIND: tuple(extensions.transports)}
    found: list[Problem] = [("V1", path, what) for path, what in _shape(doc, kind, "document", schema, engine,
                                                                         choices)]
    found += [("V1", f"document.{name}", "comes from the family only")
              for name in sorted(set(own or ()) - _model_fields(engine)) if name in schema["family"]]
    if doc.get("schema", 1) != 1:
        found.append(("V1", "document.schema", "must be 1"))
    if found:
        return None, found
    plain = _present(doc)
    profile = _construct(engine, plain, _digest(doc), own is not None, found, extensions.transports)
    return profile, [*found, *profile_problems(profile, plain, own and _present(own), engine, extensions)]


def _build(docs: Mapping[str, Mapping[str, Any]],
           extensions: Extensions[Transport[Any]]) -> tuple[Catalogue, tuple[str, ...]]:
    out: list[str] = []
    by_id: dict[str, Mapping[str, Any]] = {}
    for name, doc in docs.items():
        if not isinstance(doc, Mapping) or doc.get("kind") not in ("family", "model") \
                or not isinstance(doc.get("id"), str):
            out.append(f"{name}: V1 document: needs the kind family or model, and an id")
        elif doc["id"] in by_id:
            out.append(f"{doc['id']}: V1 document.id: is used by two documents")
        else:
            by_id[doc["id"]] = doc
    families = {key: _read(doc, None, extensions, doc.get("engine")) for key, doc in by_id.items()
                if doc["kind"] == "family"}
    models: dict[str, Profile | None] = {}
    for key, doc in by_id.items():
        if doc["kind"] == "family":
            out += [f"{key}: {rule} {path}: {what}" for rule, path, what in families[key][1]]
        elif doc.get("extends") not in families:
            out.append(f"{key}: V1 document.extends: names no family")
        else:
            family = by_id[doc["extends"]]
            models[key], found = _read(merge_overlay(family, doc), doc, extensions, family.get("engine"))
            inherited = set(families[doc["extends"]][1])
            out += [f"{key}: {rule} {path}: {what}" for rule, path, what in found
                    if (rule, path, what) not in inherited]
    views = {key: view for key, (view, _) in families.items() if view is not None}
    built = {key: model for key, model in models.items() if model is not None}
    out += catalogue_problems(list(views.values()), list(built.values()))
    return Catalogue(_frozen(views), _frozen(built)), tuple(dict.fromkeys(out))


def problems(docs: Mapping[str, Mapping[str, Any]], extensions: Extensions[Transport[Any]]) -> tuple[str, ...]:
    """Every problem of the profile documents (V1-V15, V17), all at once; () when the catalogue builds."""
    return _build(docs, extensions)[1]


def build_catalogue(docs: Mapping[str, Mapping[str, Any]], extensions: Extensions[Transport[Any]]) -> Catalogue:
    """The catalogue of every family view and model profile; raises CatalogueError with every problem."""
    catalogue, found = _build(docs, extensions)
    if found:
        raise CatalogueError(found)
    return catalogue


def profile_of(catalogue: Catalogue, profile_id: str) -> Profile | None:
    """The model profile, or the family read view, with this id; None when the catalogue has neither."""
    return catalogue.models.get(profile_id) or catalogue.families.get(profile_id)
