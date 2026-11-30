"""Generate translations/en.json, translations/uk.json and icons.json from tools/i18n and the profile catalogue.

Usage: python tools/gen_translations.py [--check]   (--check exits 1 when a generated file is stale)

The static texts come from tools/i18n/core.<lang>.json. Entity names, states and attributes follow the entity specs
of every shipped profile at every support level, control level and installation fact; enum labels, bit names,
specials, rule texts and extension keys come from tools/i18n/families/<family>.<lang>.json. Nothing is written when
a phrasebook or a phrase is missing in either language (a missing family phrase names the phrasebook entry to add), a
family phrase is used by no profile, two families disagree on one text, a value holds a URL, a key breaks hassfest's
pattern for its kind, or the two languages differ in keys or placeholders.
"""
from __future__ import annotations

import argparse
import json
import re
import string
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

if __name__ == "__main__":
    from _core import bootstrap
    bootstrap()

from custom_components.hybrid_inverter.extensions import EXTENSIONS  # noqa: E402
from custom_components.hybrid_inverter.core.catalogue import build_catalogue  # noqa: E402
from custom_components.hybrid_inverter.core.entities import build_specs, event_key, summary_key  # noqa: E402
from custom_components.hybrid_inverter.core.i18n import (ENERGY_COUNTER, SETTING_NAME, STATIC_KEYS,  # noqa: E402
                                                          WARNING_BIT, exception_key, extension_keys)
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile  # noqa: E402
from custom_components.hybrid_inverter.core.specs import EntitySpec, FromChannel, FromSetting, FromStatus  # noqa: E402
from custom_components.hybrid_inverter.core.state import InstallFacts, Refusal  # noqa: E402
from custom_components.hybrid_inverter.core.types import (ControlLevel, Platform, RefusalReason,  # noqa: E402
                                                          SupportLevel)
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "custom_components" / "hybrid_inverter"
PHRASES = Path(__file__).resolve().parent / "i18n"
LANGUAGES = ("en", "uk")
OUTPUTS = ("translations/en.json", "translations/uk.json", "icons.json")

# hassfest's patterns (script/hassfest/translations.py L25 and L28-32 at 2026.11.2); cv.slug for exception and
# entity-platform keys
RE_TRANSLATION_KEY = re.compile(r"^(?!.+[_-]{2})(?![_-])[a-z0-9-_]+(?<![_-])$")
RE_URL = re.compile(r"(((ftp|ftps|scp|http|https|mqtt|mqtts|socket|socks5):\/\/|www\.)"
                    r"[a-z0-9]+([\-\.]{1}[a-z0-9]+)*\.[a-z]{2,5}(:[0-9]{1,5})?(\/.*)?)", re.IGNORECASE)
RE_SLUG = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
RE_HTML = re.compile(r"<[a-zA-Z/][^>]*>")
RE_QUOTED_PLACEHOLDER = re.compile(r"'{\w+}'")

# entity key -> (default icon, state icons); a control entity takes the icon of its setting
ICONS: Mapping[str, tuple[str, Mapping[str, str]]] = {
    "mode": ("mdi:state-machine", {}), "charge_stage": ("mdi:battery-charging", {}),
    "faults": ("mdi:alert-circle", {"ok": "mdi:check-circle-outline"}),
    "warnings": ("mdi:alert", {"ok": "mdi:check-circle-outline"}),
    "grid": ("mdi:transmission-tower", {"off": "mdi:transmission-tower-off"}),
    "on_battery": ("mdi:home-battery", {"off": "mdi:transmission-tower"}),
    "grid_since": ("mdi:history", {}), "output_load": ("mdi:gauge", {}),
    "battery_charge_power": ("mdi:battery-arrow-up", {}), "battery_discharge_power": ("mdi:battery-arrow-down", {}),
    "grid_import_power": ("mdi:transmission-tower-import", {}),
    "grid_export_power": ("mdi:transmission-tower-export", {}),
    "pv_power": ("mdi:solar-power", {}), "pv_energy": ("mdi:solar-power", {}),
    "grid_event": ("mdi:transmission-tower", {}), "fault_event": ("mdi:alert-circle-outline", {}),
    "warning_event": ("mdi:alert-outline", {}), "setting_change": ("mdi:cog-transfer", {}),
    "output_source_priority": ("mdi:source-branch", {}), "charger_source_priority": ("mdi:battery-charging-high", {}),
    "ac_input_range": ("mdi:sine-wave", {}), "parallel_mode": ("mdi:set-split", {}),
    "battery_type": ("mdi:car-battery", {}), "buzzer_mode": ("mdi:volume-high", {}),
    "lcd_backlight": ("mdi:brightness-6", {}), "lcd_auto_return": ("mdi:monitor-arrow-down", {}),
    "overload_restart": ("mdi:restart", {}), "over_temperature_restart": ("mdi:thermometer-alert", {}),
    "turn_on_mode": ("mdi:power", {}), "remote_switch": ("mdi:power-settings", {}),
    "lithium_auto_activation": ("mdi:battery-sync", {}), "soc_back_to_grid": ("mdi:battery-low", {}),
    "soc_back_to_battery": ("mdi:battery-high", {}), "soc_cutoff": ("mdi:battery-alert", {}),
}

type Path_ = tuple[str, ...]


class Missing(NamedTuple):
    """A family phrase its phrasebook lacks: `entry` is where to add it."""

    entry: str


type Text = str | Missing | None          # a phrase; a missing family phrase; a missing core phrase


class GenerationError(Exception):
    """The phrasebooks or the catalogue cannot give complete, valid translations; `problems` lists every one."""

    def __init__(self, problems: list[str]) -> None:
        """Keep every problem."""
        super().__init__("\n".join(problems))
        self.problems = problems


# ------------------------------------------------------------------------------------------------- entity specs
def entity_specs(catalogue: Catalogue) -> list[tuple[Profile, EntitySpec]]:
    """Every (profile, spec) of `build_specs` at every support level, control level and installation fact, once."""
    found: dict[tuple[str, EntitySpec], tuple[Profile, EntitySpec]] = {}
    for profile in (*catalogue.families.values(), *catalogue.models.values()):
        for support in SupportLevel:
            for level in ControlLevel:
                for has_pv in (False, True):
                    for spec in build_specs(profile, support, level, InstallFacts(has_pv=has_pv)):
                        found.setdefault((profile.id, spec), (profile, spec))
    return list(found.values())


# ------------------------------------------------------------------------------------------------- the texts
class _Texts:
    """One language: the core phrasebook and the family phrasebooks, with the family phrases used so far."""

    def __init__(self, lang: str, families: list[str], problems: list[str]) -> None:
        self.lang = lang
        self.core = _load(PHRASES / f"core.{lang}.json")
        for kind in EXTENSIONS.transports:          # each transport brings its own texts (DEVELOPING §2.4)
            _join(self.core, _transport_book(kind, lang, problems), (), f"{lang}: transports/{kind}", problems)
        self.entities = self.core.pop("entities")
        self.families = {fid: _book(fid, lang, problems) for fid in families}
        self.used: set[Path_] = set()

    def family(self, profile: Profile, *path: str) -> str | Missing:
        """A family phrase by path (section, key[, field]), marked as used; Missing names the entry to add."""
        value: Any = self.families[profile.family_id]
        for part in path:
            value = value.get(part) if isinstance(value, dict) else None
        self.used.add((profile.family_id, *path))
        if isinstance(value, str):
            return value
        return Missing(f"tools/i18n/families/{profile.family_id}.{self.lang}.json: {'.'.join(path)}")

    def name(self, profile: Profile, key: str) -> str | Missing:
        """An entity name: canonical from the core phrasebook, an extension key from its family's."""
        if key in self.entities["names"]:
            return self.entities["names"][key]
        return self.family(profile, "extensions", key, "name")

    def unused(self) -> Iterator[str]:
        """Every family phrase that no profile used."""
        for fid, book in self.families.items():
            yield from (f"{self.lang}: families/{fid}: {'.'.join(path)} is used by no profile"
                        for path, _ in leaves(book) if (fid, *path) not in self.used)


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _transport_book(kind: str, lang: str, problems: list[str]) -> dict[str, Any]:
    """A transport's phrasebook: its step, menu entries, errors and choices; a missing one is a problem."""
    try:
        return _load(PHRASES / "transports" / f"{kind}.{lang}.json")
    except FileNotFoundError:
        problems.append(f"{lang}: tools/i18n/transports/{kind}.{lang}.json is missing")
    except json.JSONDecodeError as err:
        problems.append(f"{lang}: tools/i18n/transports/{kind}.{lang}.json is not valid JSON: {err}")
    return {}


def _join(tree: dict[str, Any], book: Mapping[str, Any], path: Path_, where: str, problems: list[str]) -> None:
    """Merge a phrasebook into the tree; two books with different texts for one path are a problem."""
    for key, value in book.items():
        if isinstance(value, Mapping) and isinstance(tree.get(key), dict):
            _join(tree[key], value, path + (key,), where, problems)
        elif key in tree and tree[key] != value:
            problems.append(f"{where}: {'.'.join(path + (key,))} differs from another book's text")
        else:
            tree[key] = json.loads(json.dumps(value))


def _book(family_id: str, lang: str, problems: list[str]) -> dict[str, Any]:
    """A family phrasebook; a missing or unreadable one is a problem, and lends no phrase."""
    name = f"families/{family_id}.{lang}.json"
    try:
        return _load(PHRASES / name)
    except FileNotFoundError:
        problems.append(f"{lang}: tools/i18n/{name} is missing")
    except json.JSONDecodeError as err:
        problems.append(f"{lang}: tools/i18n/{name} is not valid JSON: {err}")
    return {}


def _setting_key(spec: EntitySpec) -> str | None:
    return spec.write or (spec.value.key if isinstance(spec.value, FromSetting) else None)


def _enum_of(profile: Profile, spec: EntitySpec) -> str | None:
    if isinstance(spec.value, FromChannel) and spec.value.key in profile.channels:
        return profile.channels[spec.value.key].enum
    key = _setting_key(spec)
    return profile.settings[key].enum if key in profile.settings else None


def _state(texts: _Texts, profile: Profile, spec: EntitySpec, option: str) -> Text:
    fixed = texts.entities["states"].get(spec.key, {})
    if option in fixed:
        return fixed[option]
    if isinstance(spec.value, FromStatus):
        return texts.family(profile, "bits", spec.value.word, option)
    enum = _enum_of(profile, spec)
    return texts.family(profile, "enums", enum, option) if enum is not None else None


def _refused(reason: RefusalReason, rule_id: str) -> str:
    """The exception key of a refusal by a rule or a mode rule (core.i18n.exception_key owns its spelling)."""
    return exception_key(Refusal(reason, rule_id=rule_id))


def _event_states(texts: _Texts, profile: Profile, key: str, attr: str) -> Iterator[tuple[str, Text]]:
    """The labels of an event attribute whose values come from the profile: the setting a change wrote, the rule
    or mode rule behind a refusal, the status bit of a fault or warning event (the rest are the phrasebook's)."""
    if (key, attr) == ("setting_change", "setting"):
        yield from ((name, texts.name(profile, name)) for name, spec in profile.settings.items() if spec.write)
    elif (key, attr) == ("setting_change", "reason"):
        yield from ((_refused(RefusalReason.RULE, rule.id), texts.family(profile, "rules", rule.id))
                    for rule in profile.rules)
        yield from ((_refused(RefusalReason.MODE, mode.id), texts.family(profile, "mode_rules", mode.id))
                    for mode in profile.mode_rules)
    elif attr == "code":
        for word in (word for word in profile.status if event_key(word.key) == key):
            yield from ((bit, texts.family(profile, "bits", word.key, bit)) for _, bit in word.bits)
            yield "other", texts.entities["states"][summary_key(word.key)]["other"]


def _entity(texts: _Texts, profile: Profile, spec: EntitySpec) -> Iterator[tuple[Path_, Text]]:
    """(path, text) of every entity string of one spec; a text that is no str is a missing phrase."""
    base = ("entity", str(spec.platform), spec.key)
    name = texts.name(profile, spec.write or spec.key)
    yield base + ("name",), (texts.entities["control_name"].format(name=name)
                             if spec.write and isinstance(name, str) else name)
    for option in spec.options or ():
        yield base + ("state", option), _state(texts, profile, spec, option)
    if spec.platform == Platform.BINARY_SENSOR:
        yield from ((base + ("state", state), text)
                    for state, text in texts.entities["states"].get(spec.key, {}).items())
    for event_type in spec.event_types or ():
        yield (base + ("state_attributes", "event_type", "state", event_type),
               texts.entities["events"].get(spec.key, {}).get(event_type))
    for attr in spec.attributes:
        meta = texts.entities["attributes"].get(attr, {})
        yield base + ("state_attributes", attr, "name"), meta.get("name")
        yield from ((base + ("state_attributes", attr, "state", state), text)
                    for state, text in meta.get("state", {}).items())
        yield from ((base + ("state_attributes", attr, "state", state), text)
                    for state, text in _event_states(texts, profile, spec.key, attr))
        key = _setting_key(spec)
        for slug in profile.settings[key].special.values() if attr == "special" and key in profile.settings else ():
            yield base + ("state_attributes", attr, "state", slug), texts.family(profile, "special", slug)
    own = profile.channels.get(spec.key) or profile.settings.get(spec.key)
    if spec.platform == Platform.SENSOR and spec.unit is None and own is not None and own.extension:
        if isinstance(unit := texts.family(profile, "extensions", spec.key, "unit"), str):    # the unit is optional
            yield base + ("unit_of_measurement",), unit


def _profile_texts(texts: _Texts, profile: Profile) -> Iterator[tuple[Path_, Text]]:
    """The selector labels and refusal messages that a profile's data names."""
    for word in profile.status:
        for _, bit in word.bits if word.key == "warning" else ():
            yield ("selector", WARNING_BIT, "options", bit), texts.family(profile, "bits", "warning", bit)
    for counter in profile.energy.counters:
        yield ("selector", ENERGY_COUNTER, "options", counter.key), texts.name(profile, counter.key)
    for key, spec in profile.settings.items():
        if spec.write is not None:
            yield ("selector", SETTING_NAME, "options", key), texts.name(profile, key)
    for rule in profile.rules:
        yield ("exceptions", _refused(RefusalReason.RULE, rule.id), "message"), texts.family(profile, "rules", rule.id)
    for mode in profile.mode_rules:
        yield (("exceptions", _refused(RefusalReason.MODE, mode.id), "message"),
               texts.family(profile, "mode_rules", mode.id))


def _put(tree: dict[str, Any], path: Path_, text: Text, lang: str, problems: list[str]) -> None:
    where = ".".join(path)
    if not isinstance(text, str):
        problems.append(f"{lang}: {where}: no phrase" + (f"; add {text.entry}" if isinstance(text, Missing) else ""))
        return
    node = tree
    for part in path[:-1]:
        node = node.setdefault(part, {})
    if node.get(path[-1], text) != text:
        problems.append(f"{lang}: {where}: two families give different texts ({node[path[-1]]!r}, {text!r})")
    node[path[-1]] = text


def translation(lang: str, catalogue: Catalogue, specs: list[tuple[Profile, EntitySpec]],
                problems: list[str]) -> dict[str, Any]:
    """The translation tree of one language; its problems are appended to `problems`."""
    texts = _Texts(lang, sorted(catalogue.families), problems)
    tree = texts.core
    for profile, spec in specs:
        for path, text in _entity(texts, profile, spec):
            _put(tree, path, text, lang, problems)
    for profile in (*catalogue.families.values(), *catalogue.models.values()):
        for path, text in _profile_texts(texts, profile):
            _put(tree, path, text, lang, problems)
    problems.extend(texts.unused())
    return tree


# ------------------------------------------------------------------------------------------------- the checks
def leaves(tree: Mapping[str, Any], path: Path_ = ()) -> Iterator[tuple[Path_, Any]]:
    """Every (path, value) leaf of a nested mapping."""
    for key, value in tree.items():
        if isinstance(value, Mapping):
            yield from leaves(value, path + (key,))
        else:
            yield path + (key,), value


def placeholders(text: str) -> set[str]:
    """The placeholder names of a text."""
    return {field for _, field, _, _ in string.Formatter().parse(text) if field is not None}


def _key_problems(path: Path_) -> Iterator[str]:
    head = path[0]
    checks: list[tuple[int, re.Pattern[str]]] = []
    if head == "entity":
        checks = [(1, RE_SLUG), *((i, RE_TRANSLATION_KEY) for i in range(2, len(path)) if path[i - 1] in (
            "state", "state_attributes") or i == 2)]
    elif head == "selector":
        checks = [(1, RE_SLUG), (3, RE_TRANSLATION_KEY)]
    elif head == "exceptions":
        checks = [(1, RE_SLUG)]
    elif head == "device":
        checks = [(1, RE_TRANSLATION_KEY)]
    for at, pattern in checks:
        if at < len(path) and not pattern.match(path[at]):
            yield f"the key {path[at]!r} breaks hassfest's pattern"


def _value_problems(path: Path_, text: Any) -> Iterator[str]:
    if not isinstance(text, str) or not text:
        yield "is not a non-empty string"
        return
    if text != text.strip():
        yield "has leading or trailing spaces"
    if RE_URL.search(text):
        yield "holds a URL (use a placeholder)"
    if RE_HTML.search(text) or RE_QUOTED_PLACEHOLDER.search(text):
        yield "holds HTML or a placeholder in single quotes"
    try:
        found = placeholders(text)
    except ValueError as err:
        yield f"has a malformed placeholder: {err}"
        return
    if not all(name.isidentifier() for name in found):
        yield "has a placeholder that is not an identifier"
    if found and path[0] == "entity" and path[3:] != ("name",):     # only an entity's name may hold placeholders
        yield "may not hold placeholders"


def _flow_problems(tree: Mapping[str, Any], lang: str) -> Iterator[str]:
    for flow in ("config", "options"):
        for step_id, step in tree.get(flow, {}).get("step", {}).items():
            parts = [((step_id,), step), *(((step_id, "sections", name), section)
                                           for name, section in step.get("sections", {}).items())]
            for where, part in parts:
                extra = set(part.get("data_description", {})) - set(part.get("data", {}))
                if extra:
                    yield f"{lang}: {flow}.step.{'.'.join(where)}: data_description without data: {sorted(extra)}"


def _has(tree: Mapping[str, Any], dotted: str) -> bool:
    node: Any = tree
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return False
        node = node[part]
    return True


def check_trees(trees: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Every problem of the translation trees: hassfest's rules, the static keys, and parity between languages."""
    found: list[str] = []
    flat = {lang: dict(leaves(tree)) for lang, tree in trees.items()}
    for lang, values in flat.items():
        for path, text in values.items():
            found += [f"{lang}: {'.'.join(path)}: {what}"
                      for what in (*_key_problems(path), *_value_problems(path, text))]
        found += [f"{lang}: {key}: missing (a static key of core.i18n)"
                  for key in sorted(STATIC_KEYS | extension_keys(EXTENSIONS.transports.values()))
                  if not _has(trees[lang], key)]
        found += list(_flow_problems(trees[lang], lang))
    en, uk = flat["en"], flat["uk"]
    found += [f"uk: {'.'.join(path)}: only in en" for path in sorted(en.keys() - uk.keys())]
    found += [f"en: {'.'.join(path)}: only in uk" for path in sorted(uk.keys() - en.keys())]
    for path in sorted(en.keys() & uk.keys()):
        try:
            if placeholders(en[path]) != placeholders(uk[path]):
                found.append(f"uk: {'.'.join(path)}: placeholders differ from en")
        except (ValueError, TypeError):
            continue                                          # reported by the value check
    return found


def icons(specs: list[tuple[Profile, EntitySpec]]) -> dict[str, Any]:
    """icons.json: the icon of every entity key that has one, with its state icons."""
    tree: dict[str, Any] = {}
    for _, spec in specs:
        if (key := spec.write or spec.key) in ICONS:
            default, states = ICONS[key]
            valid = set(spec.options or ()) | ({"on", "off"} if spec.platform == Platform.BINARY_SENSOR else set())
            entry: dict[str, Any] = {"default": default}
            if own := {state: icon for state, icon in states.items() if state in valid}:
                entry["state"] = own
            tree.setdefault("entity", {}).setdefault(str(spec.platform), {})[spec.key] = entry
    return tree


def _dump(tree: Mapping[str, Any]) -> str:
    return json.dumps(tree, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def outputs() -> dict[str, str]:
    """Every generated file as text, by its path in the integration package; raises GenerationError."""
    catalogue = build_catalogue(read_profile_documents(PACKAGE / "profiles"), EXTENSIONS)
    specs = entity_specs(catalogue)
    problems: list[str] = []
    trees = {lang: translation(lang, catalogue, specs, problems) for lang in LANGUAGES}
    problems += check_trees(trees)
    if problems:
        raise GenerationError(problems)
    return {"translations/en.json": _dump(trees["en"]), "translations/uk.json": _dump(trees["uk"]),
            "icons.json": _dump(icons(specs))}


def main(argv: list[str] | None = None) -> int:
    """Write the generated files, or with --check report the stale ones; return 1 on a problem or a stale file."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    check = parser.parse_args(argv).check
    try:
        wanted = outputs()
    except GenerationError as err:
        print("\n".join(err.problems))
        print(f"{len(err.problems)} problems; nothing written")
        return 1
    stale = [name for name, text in wanted.items()
             if not (PACKAGE / name).is_file() or (PACKAGE / name).read_text(encoding="utf-8") != text]
    if check:
        for name in stale:
            print(f"stale: custom_components/hybrid_inverter/{name}")
        if stale:
            print("run: python tools/gen_translations.py")
            return 1
        print(f"translations and icons: {len(wanted)} files up to date")
        return 0
    for name in stale:
        (PACKAGE / name).parent.mkdir(parents=True, exist_ok=True)
        (PACKAGE / name).write_text(wanted[name], encoding="utf-8")
    print(f"translations and icons: {len(stale)} written, {len(wanted) - len(stale)} unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
