"""The rules V2-V15 and V17 (DEVELOPING §4.5) on a built profile and across the catalogue.

V1 is the shape check of the loader. Each rule group yields `(rule, path, what)` problems of one profile, read on the
built `Profile` and, where the built profile no longer shows it, on the null-free document; `catalogue_problems`
holds the rules across documents.
"""
from __future__ import annotations

import re
import string
from collections.abc import Iterator, Mapping
from typing import Any

from .canon import CANON, IDENTITY_FIELDS, SERIAL, Canon
from .expr import derive_bounds, keys
from .keys import DATA_BAUDRATE, DATA_BYTESIZE, DATA_STOPBITS, DATA_TCP_PORT
from .profile import Block, EnumMap, Profile, Reg, SettingSpec
from .state import LINK_RANGES, PARITIES, unit_ids
from .types import Cadence, Codec, Kind, Numbering, Platform, SupportLevel, SupportReason, TransportKind

type Problem = tuple[str, str, str]                      # (rule, path, what)


def holders(reg: Reg, blocks: tuple[Block, ...]) -> list[str]:
    """The keys of the blocks that hold every word of a location."""
    return [b.key for b in blocks if all(b.start <= word < b.start + b.count for word in reg.addresses)]


_PROSE = re.compile(r"(?<![A-Za-z])[a-z]{3,}")      # a lowercase word of prose; units (kW) and names (Classic) pass
_KEY = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")              # also a valid Home Assistant translation key
_SUMMARY_STATES = re.compile(r"ok|other|bit_[0-9]+")         # the fault and warning summaries' own states
_LIMITS = {Codec.U16: (0, 0xFFFF), Codec.S16: (-0x8000, 0x7FFF)}


def _twice(names: list[Any]) -> list[Any]:
    return sorted({name for name in names if names.count(name) > 1}, key=str)


def _slugs(table: EnumMap | None) -> set[str]:
    return set(table.slugs) if table is not None else set()


def _keys(p: Profile, d: Mapping[str, Any]) -> Iterator[Problem]:
    """V2 and V5: key patterns, one use of each key, every channel and setting key canonical or an extension."""
    names = [*(c["key"] for c in d["channels"]), *(s["key"] for s in d["settings"]), *(f.key for f in p.flags),
             *p.identity.fields, *(key for c in p.energy.counters for key in (c.key, c.daily_key))]
    yield from (("V2", name, "is not a key: words of a-z and 0-9 joined by '_'") for name in names
                if not _KEY.fullmatch(name))
    yield from (("V2", name, "is used twice in this profile") for name in _twice(names))
    for key, spec in {**p.channels, **p.settings}.items():
        canon, setting = CANON.get(key), isinstance(spec, SettingSpec)
        if canon is None and not spec.extension:
            yield "V2", key, "is neither a canonical key nor marked extension"
        elif canon is not None and spec.extension:
            yield "V2", key, "a canonical key is not an extension"
        elif canon is not None and _unlike_canon(canon, spec.enum is not None, setting):
            yield "V5", key, "does not match its canonical key (a sensor, an enum or not)"


def _unlike_canon(canon: Canon, has_enum: bool, setting: bool) -> bool:
    """A key whose platform or enum-ness differs from its canonical key's (a setting may be an enum sensor whatever
    its canonical unit; a setting whose canonical key is an enum must be one)."""
    enum_differs = (canon.device_class == "enum") != has_enum
    return canon.platform != Platform.SENSOR or (enum_differs and (not setting or canon.device_class == "enum"))


def _overlap(block: Block, other: Block) -> bool:
    return block.start < other.start + other.count and other.start < block.start + block.count


def _blocks_and_locations(p: Profile) -> Iterator[Problem]:
    """V1 cadences and V3: blocks of 1-125 registers that never overlap, every location inside exactly one block."""
    every, cadences = list(p.every_block), (Cadence.LIVE, Cadence.STATUS, Cadence.SETTINGS)
    yield from (("V1", f"blocks.{b.key}.cadence", "must be " + ", ".join(cadences)) for b in p.blocks
                if b.cadence not in cadences)
    for n, block in enumerate(every):
        if not 1 <= block.count <= 125 or block.start + block.count > 0x10000:
            yield "V3", f"blocks.{block.key}", "needs 1-125 registers within the addresses 0-65535"
        yield from (("V3", f"blocks.{block.key}", "a block key is used twice" if block.key == other.key
                     else f"overlaps {other.key}") for other in every[:n]
                    if block.key == other.key or _overlap(block, other))
    numbers, words = (Codec.U16, Codec.S16, Codec.U32), (Codec.U16, Codec.U32)
    located = [*((f"channels.{k}", c.at, p.blocks, numbers) for k, c in p.channels.items()),
               *((f"settings.{k}", s.at, p.blocks, numbers) for k, s in p.settings.items()),
               *((f"status_words.{w.key}", w.at, p.blocks, words) for w in p.status),
               *((f"identity.fields.{k}", f.at, p.identity.blocks, tuple(Codec)) for k, f in p.identity.fields.items())]
    for path, reg, blocks, codecs in located:
        if len(found := holders(reg, blocks)) != 1:
            yield "V3", path, "lies inside " + (", ".join(found) if found else "no block")
        if reg.codec not in codecs:
            yield "V1", path, "must be " + ", ".join(codecs)


def _enums(p: Profile, d: Mapping[str, Any]) -> Iterator[Problem]:
    """V4: enums, the specials of settings, flags, status bits and the warnings ignored without PV."""
    for name, table in p.enums.items():
        slugs = list(table.slugs)
        if not slugs or _twice(slugs) or _twice([raw for raw, _ in table.values]) \
                or not all(map(_KEY.fullmatch, slugs)):
            yield "V4", f"enums.{name}", "needs values with unique raws and unique slugs that are keys"
    for key, spec in {**p.channels, **p.settings}.items():
        if spec.enum is not None and spec.enum not in p.enums:
            yield "V4", f"{key}.enum", f"names no enum {spec.enum!r}"
    for s in d["settings"]:
        if not all(re.fullmatch(r"-?[0-9]+", raw) and _KEY.fullmatch(slug)
                   for raw, slug in s.get("special", {}).items()):
            yield "V4", f"settings.{s['key']}.special", "maps raw integers to slugs that are keys"
    for key, spec in p.settings.items():
        if (spec.kind == Kind.NUMBER) == (spec.enum is not None):
            yield "V4", f"settings.{key}.enum", "an enum or bool setting has an enum, a number has none"
        elif spec.kind == Kind.BOOL and spec.enum in p.enums and _slugs(p.enums[spec.enum]) != {"off", "on"}:
            yield "V4", f"settings.{key}.enum", "a bool setting's enum has exactly the slugs off and on"
        span = spec.write.range if spec.write else None
        if span is not None and any(span.min <= raw <= span.max for raw in spec.special):
            yield "V4", f"settings.{key}.special", "a special raw lies inside the range"
    for flag in p.flags:
        channel = p.channels.get(flag.channel)
        if channel is None or flag.slug not in _slugs(p.enums.get(channel.enum or "")):
            yield "V4", f"flags.{flag.key}", "needs an enum channel and one of its slugs"
    for word in p.status:
        first = 1 if word.numbering == Numbering.ONE_BASED else 0
        last = first + (31 if word.at.codec == Codec.U32 else 15)
        bits, names = [bit for bit, _ in word.bits], [key for _, key in word.bits]
        if word.key not in ("fault", "warning") or _twice(bits) or _twice(names) or any(not first <= b <= last
                                                                                         for b in bits):
            yield "V4", f"status_words.{word.key}", f"a fault or warning word, each bit {first}-{last} once"
        yield from (("V4", f"status_words.{word.key}.bits.{name}", "must be a key other than ok, other and bit_<n>")
                    for name in names if not _KEY.fullmatch(name) or _SUMMARY_STATES.fullmatch(name))
    if _twice([word.key for word in p.status]):
        yield "V4", "status_words", "one fault word and one warning word at most"
    if not p.warnings_without_pv <= set(p.warning_bits):
        yield "V4", "warnings_without_pv", "lists keys that are no warning bit"


def _writes(p: Profile, d: Mapping[str, Any], own: Mapping[str, Any] | None) -> Iterator[Problem]:
    """V6, V7 and the V10 write rule: write policies in models only, by kind, on one register, off never_write."""
    if own is None:
        yield from (("V6", f"settings.{s['key']}.write", "a family has no write policies")
                    for s in d["settings"] if "write" in s)
    sources = {s.get("id") for s in (own or {}).get("sources", ()) if isinstance(s, dict)}
    for key, spec in p.settings.items():
        if (w := spec.write) is None:
            continue
        low, high = _LIMITS.get(spec.at.codec, (0, -1))
        if spec.kind == Kind.NUMBER and (w.range is None or w.values is not None):
            yield "V6", f"settings.{key}.write", "a number needs a range and no values"
        elif spec.kind != Kind.NUMBER and (w.range is not None or not w.values
                                           or not set(w.values) <= _slugs(p.enums.get(spec.enum or ""))):
            yield "V6", f"settings.{key}.write", "an enum or bool needs values of its enum and no range"
        if spec.at.codec not in _LIMITS:
            yield "V6", f"settings.{key}.write", "a written setting is one register (u16 or s16)"
        elif w.range is not None and not (low <= w.range.min <= w.range.max <= high and w.range.step >= 1):
            yield "V6", f"settings.{key}.write.range", f"needs {low} <= min <= max <= {high} and a step of 1 or more"
        if w.verified is not None and w.verified not in sources:
            yield "V6", f"settings.{key}.write.verified", "names no source of this document"
        if any(lo <= word <= hi for lo, hi in p.never_write for word in spec.at.addresses):
            yield "V7", f"settings.{key}", "a written setting lies in never_write"
    if any(not 0 <= lo <= hi <= 0xFFFF for lo, hi in p.never_write):
        yield "V7", "never_write", "a range is [first, last] within 0-65535"
    written = any(s.write is not None for s in p.settings.values())
    if written and p.support in (SupportLevel.MONITOR, SupportLevel.EXPERIMENTAL):
        yield "V6", "settings", "a monitor or experimental model has no write policies"
    if not written and p.support == SupportLevel.FULL:
        yield "V10", "settings", "a full model writes at least one setting"


def _admitted(spec: SettingSpec, enums: Mapping[str, EnumMap]) -> list[int]:
    """The raws at the ends of what a write policy admits: its range's ends, or each value's raw."""
    w = spec.write
    if w is None:
        return []
    if w.range is not None:
        return [w.range.min, w.range.max]
    table = dict((slug, raw) for raw, slug in enums[spec.enum or ""].values) if spec.enum in enums else {}
    return [table[slug] for slug in w.values or () if slug in table]


def _canaries(p: Profile) -> Iterator[Problem]:
    """V17: every value a write policy admits keeps its block's canary true, so the write can be read back."""
    for block in p.blocks:
        if block.canary is None:
            continue
        for key in sorted(keys(block.canary)):
            spec = p.settings.get(key)
            if spec is None or spec.block != block.key or spec.write is None:
                continue
            low, high = derive_bounds(key, (block.canary,), {})
            if any((low is not None and raw < low) or (high is not None and raw > high)
                   for raw in _admitted(spec, p.enums)):
                yield "V17", f"settings.{key}.write", f"admits a value the canary of {block.key} rejects"


def _rule_ids(p: Profile, d: Mapping[str, Any]) -> Iterator[Problem]:
    """V8: the ids of rules and mode rules, and the settings a mode rule names."""
    for name in ("rules", "mode_rules"):
        ids = [item["id"] for item in d.get(name, ())]
        yield from (("V8", f"{name}.{i}", "is not a key, or is used twice") for i in sorted(set(ids))
                    if not _KEY.fullmatch(i) or ids.count(i) > 1)
    yield from (("V8", f"mode_rules.{rule.id}", "needs setting keys of this profile")
                for rule in p.mode_rules if not (rule.settings or set()) <= p.settings.keys())
    yield from (("V8", f"mode_rules.{m['id']}.settings", "must be '*' or a list of setting keys")
                for m in d.get("mode_rules", ()) if m["settings"] != "*" and not isinstance(m["settings"], list))


def _naming(p: Profile) -> Iterator[Problem]:
    """V9: the naming's placeholders are identity fields, and its texts are codes, units and names."""
    for name in ("manufacturer", "model", "model_id"):
        try:
            parts = list(string.Formatter().parse(getattr(p.naming, name) or ""))
        except ValueError:
            parts = [("", "?", "", None)]
        fields = {f for _, f, _, _ in parts if f is not None}
        yield from (("V9", f"naming.{name}", f"{{{f}}} is not an identity field")
                    for f in sorted(fields - set(p.identity.fields)))
        if _PROSE.search(" ".join(text for text, _, _, _ in parts)):
            yield "V9", f"naming.{name}", "holds a lowercase word: naming is codes, units and names, never translated"


def _identity_plan(p: Profile, d: Mapping[str, Any]) -> Iterator[Problem]:
    """V10: the identity plan, its fallbacks and the match; V1: the serial pattern and a model's declared support."""
    plan = p.identity
    serial = plan.fields.get(SERIAL)
    if serial is None or serial.at.codec != Codec.ASCII:
        yield "V10", f"identity.fields.{SERIAL}", "the serial is an ascii identity field"
    yield from (("V10", f"identity.fields.{name}", "is no identity field name: " + ", ".join(IDENTITY_FIELDS))
                for name in plan.fields if name not in IDENTITY_FIELDS)
    numeric = {name for name, field in plan.fields.items() if field.at.codec != Codec.ASCII}
    for name in ("empty_fields", "match_fields"):
        if not getattr(plan, name) or not set(getattr(plan, name)) <= numeric - {SERIAL}:
            yield "V10", f"identity.{name}", "must list numeric identity fields other than the serial"
    rows = d["identity"]["fallbacks"]
    if not rows or any((row.get("when") is not None) != (n < len(rows) - 1) for n, row in enumerate(rows)) \
            or any(f.support == SupportLevel.FULL or f.reason == SupportReason.EXACT for f in plan.fallbacks):
        yield "V10", "identity.fallbacks", "conditional rows, then one unconditional row; none full or exact"
    try:
        re.compile(plan.serial_pattern)
    except re.error as err:
        yield "V1", "identity.serial_pattern", f"is not a regular expression: {err}"
    if p.model_id is not None and (set(p.match) != set(plan.match_fields) or not all(p.match.values())):
        yield "V10", "match", "must give values for exactly the match fields: " + ", ".join(plan.match_fields)
    if p.support == SupportLevel.UNSUPPORTED:
        yield "V1", "document.support", "a model declares full, monitor or experimental"


def _within(value: int, limits: tuple[int, int]) -> bool:
    return limits[0] <= value <= limits[1]


def _link_and_timing(p: Profile, d: Mapping[str, Any], own: Mapping[str, Any] | None) -> Iterator[Problem]:
    """V1 line settings, exception codes and nominal raws; V11 link timing from families only; V12 the verify
    deadline; V13 slow slots."""
    link, t = p.link, p.timing
    line = {DATA_BAUDRATE: link.baudrate, DATA_BYTESIZE: link.bytesize, DATA_STOPBITS: link.stopbits}
    within = all(_within(value, LINK_RANGES[key]) for key, value in line.items()) \
        and all(_within(port, LINK_RANGES[DATA_TCP_PORT]) for port in link.tcp_ports.values())
    tcp_kinds = {str(kind) for kind in TransportKind if kind != TransportKind.SERIAL}
    if (link.parity not in PARITIES or not _within(link.device_id, unit_ids(TransportKind.SERIAL)) or not within
            or not p.transports or set(d["link"]["tcp_ports"]) - tcp_kinds):
        yield "V1", "link", "needs a known parity, a unit id an RTU line can address, line settings and TCP ports " \
                            "within the entry's limits, and a transport"
    # isdecimal, not isdigit: int() refuses digits such as «²», and the catalogue builds only the keys it takes
    if not all(code.isdecimal() and 1 <= int(code) <= 255 for code in d["exceptions"]):
        yield "V1", "exceptions", "an exception code is 1-255"
    if not all(raw.isdecimal() for raw in d["grid"]["nominal_by_raw"]):
        yield "V1", "grid.nominal_by_raw", "a key is a raw integer"
    yield from (("V11", f"timing.{name}", "link-level timing comes from the family only")
                for name in ("response_timeout_s", "message_spacing_s", "transport_allowance_s")
                if own is not None and name in own.get("timing", {}))
    for transport in sorted(p.transports):
        if transport not in t.transport_allowance_s:
            yield "V1", "timing.transport_allowance_s", f"has no allowance for {transport}"
            continue
        timeout = t.link_timeout(transport)
        if t.verify_deadline_s < t.quiet(timeout) + timeout:
            yield "V12", "timing.verify_deadline_s", f"{transport}: below the quiet gap plus the link timeout"
    if t.max_slow_per_cycle < 1:
        yield "V13", "timing.max_slow_per_cycle", "must be at least 1"


def _grid_and_energy(p: Profile) -> Iterator[Problem]:
    """V14: the grid and energy policies name keys of the profile; a battery source reads one block."""
    g, e = p.grid, p.energy
    ranged = p.settings.get(g.range_setting or "")
    range_names_windows = g.range_setting is None or set(g.windows_v) <= _slugs(
        p.enums.get(ranged.enum or "") if ranged else None)
    if g.voltage not in p.channels or g.frequency not in p.channels or g.unknown_window not in g.windows_v \
            or any(lo >= hi for lo, hi in g.windows_v.values()) or g.nominal_setting not in (None, *p.settings) \
            or not range_names_windows:
        yield "V14", "grid", "needs its channels, a range setting whose slugs name the windows (low < high) and " \
                             "an existing nominal setting"
    for c in e.counters:
        sign, _, channel = c.source.partition(":")
        if not (sign in ("positive", "negative") and channel in p.channels
                or c.source in ("battery_charge", "battery_discharge")):
            yield "V14", f"energy.counters.{c.key}", "the source names no channel, battery_charge or battery_discharge"
    for b in e.battery:
        names = b.channels
        if not all(name in p.channels for name in names):
            yield "V14", f"energy.battery.{b.kind}", "names no channel"
        elif len({p.channels[name].block for name in names}) > 1:      # the battery powers are FRESH on one block
            yield "V14", f"energy.battery.{b.kind}", "its channels lie in more than one block"
    kinds = [b.kind for b in e.battery]
    if e.default_battery not in kinds or _twice(kinds):
        yield "V14", "energy.default_battery", "is not one of the battery sources (each kind once)"


def profile_problems(profile: Profile, document: Mapping[str, Any],
                     own: Mapping[str, Any] | None) -> Iterator[Problem]:
    """Every problem of the rules V2-V14 and V17 on one built profile and its null-free document; `own`: a model's."""
    yield from _keys(profile, document)
    yield from _blocks_and_locations(profile)
    yield from _enums(profile, document)
    yield from _writes(profile, document, own)
    yield from _canaries(profile)
    yield from _rule_ids(profile, document)
    yield from _naming(profile)
    yield from _identity_plan(profile, document)
    yield from _link_and_timing(profile, document, own)
    yield from _grid_and_energy(profile)


def catalogue_problems(views: list[Profile], models: list[Profile]) -> list[str]:
    """V15: one probe order per family; V10: the matches of one family's models never overlap."""
    orders = [view.probe_order for view in views]
    found = [f"{v.id}: V15 document.probe_order: {v.probe_order} is used by another family" for v in views
             if orders.count(v.probe_order) > 1]
    for n, first in enumerate(models):
        found += [f"{first.id}: V10 match: overlaps the match of {second.id}" for second in models[:n]
                  if first.family_id == second.family_id and second.match
                  and all(first.match.get(name, frozenset()) & values for name, values in second.match.items())]
    return found
