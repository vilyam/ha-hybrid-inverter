"""Write the support matrix from the shipped profiles, or compare it with --check.

Usage: python tools/gen_support_matrix.py [--check]   (--check exits 1 when a table is stale or its markers are gone)

The summary table goes between the `<!-- support-matrix:start -->` and `<!-- support-matrix:end -->` markers of
README.md (English) and README.uk.md (Ukrainian); docs/support-matrix.md holds it in full: every family with its
line, identity registers, the identities no model matches and its sources, and every model with its ports and its
writable settings. Everything comes from the profiles (and the English setting names from the translations), so a
new family or model appears here by data alone.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    from _core import bootstrap
    bootstrap()

from custom_components.hybrid_inverter.extensions import EXTENSIONS  # noqa: E402
from custom_components.hybrid_inverter.core.canon import CANON  # noqa: E402
from custom_components.hybrid_inverter.core.catalogue import build_catalogue  # noqa: E402
from custom_components.hybrid_inverter.core.guard import writable_keys  # noqa: E402
from custom_components.hybrid_inverter.core.i18n import NO_VALUE, fmt_setting  # noqa: E402
from custom_components.hybrid_inverter.core.profile import (  # noqa: E402
    Catalogue, CatalogueError, Profile, SettingSpec, WritePolicy)
from custom_components.hybrid_inverter.core.types import ControlLevel, SupportLevel, Tier  # noqa: E402
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "custom_components" / "hybrid_inverter"
MATRIX = ROOT / "docs" / "support-matrix.md"
READMES = {"README.md": "en", "README.uk.md": "uk"}
START, END = "<!-- support-matrix:start -->", "<!-- support-matrix:end -->"
_BLOCK = re.compile(rf"({re.escape(START)}\n)(.*?)({re.escape(END)})", re.DOTALL)

type Documents = Mapping[str, Mapping[str, Any]]      # profile documents by their id

TEXT: Mapping[str, Mapping[str, Any]] = {
    "en": {"header": ("Inverter", "Profile", "Identity", "Support", "Writes", "Verified settings"),
           "support": {"full": "**FULL**", "monitor": "**MONITOR** (read-only)",
                       "experimental": "**EXPERIMENTAL** (read-only, not verified on hardware)",
                       "unsupported": "**UNSUPPORTED** (diagnostics only)"},
           "writes": "{control} control + {advanced} advanced; {owner} at the owner level",
           "unverified": "none yet", "other": "Other {maker} inverters", "any": "any other identity"},
    "uk": {"header": ("Інвертор", "Профіль", "Ідентифікація", "Підтримка", "Запис", "Перевірені налаштування"),
           "support": {"full": "**FULL** (повна)", "monitor": "**MONITOR** (лише читання)",
                       "experimental": "**EXPERIMENTAL** (лише читання, не перевірено на обладнанні)",
                       "unsupported": "**UNSUPPORTED** (лише діагностика)"},
           "writes": "{control} основних + {advanced} додаткових; на рівні «Власник» — {owner}",
           "unverified": "поки немає", "other": "Інші інвертори: {maker}", "any": "будь-яка інша ідентифікація"},
}


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> list[str]:
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header), *("| " + " | ".join(r) + " |" for r in rows)]


def _families(catalogue: Catalogue) -> list[Profile]:
    return sorted(catalogue.families.values(), key=lambda family: family.probe_order)


def _models(catalogue: Catalogue, family: Profile) -> list[Profile]:
    return sorted((m for m in catalogue.models.values() if m.family_id == family.id), key=lambda model: model.id)


def _writable(profile: Profile) -> list[tuple[str, SettingSpec, WritePolicy]]:
    """The settings a FULL model may write at the expert level, with their write policy."""
    keys = writable_keys(profile, SupportLevel.FULL, ControlLevel.EXPERT)
    return [(key, spec, spec.write) for key, spec in sorted(profile.settings.items())
            if key in keys and spec.write is not None]


def _conditions(documents: Documents, family: Profile) -> list[str | None]:
    """The `when` expression of each fallback row of a family, as its document spells it."""
    return [row.get("when") for row in documents[family.id]["identity"]["fallbacks"]]


def _identity(model: Profile) -> str:
    """A model's match values, in the order of its family's identity plan."""
    return " · ".join(f"`{name}` " + ", ".join(map(str, sorted(model.match[name])))
                      for name in model.identity.match_fields if name in model.match)


def _writes(model: Profile, words: Mapping[str, Any]) -> tuple[str, str]:
    """The writes cell (per tier, and how many the owner level offers) and the verified cell of a model."""
    if model.support != SupportLevel.FULL:
        return NO_VALUE, NO_VALUE
    policies = [write for _, _, write in _writable(model)]
    tiers = {tier: sum(1 for write in policies if write.tier == tier) for tier in Tier}
    owner = len(writable_keys(model, SupportLevel.FULL, ControlLevel.OWNER))
    cell = words["writes"].format(control=tiers[Tier.CONTROL], advanced=tiers[Tier.ADVANCED], owner=owner)
    sources = sorted({write.verified for write in policies if write.verified is not None})
    count = sum(1 for write in policies if write.verified is not None)
    if not count:
        return cell, words["unverified"]
    return cell, f"{count} (" + ", ".join(f"`{source}`" for source in sources) + ")"


def summary(catalogue: Catalogue, documents: Documents, language: str) -> list[str]:
    """The summary table in one language: every model, then the identities of each family that no model matches."""
    words, rows = TEXT[language], []
    for family in _families(catalogue):
        for model in _models(catalogue, family):
            rows.append((f"{model.naming.manufacturer} {model.naming.model}", f"`{model.id}`", _identity(model),
                         words["support"][model.support], *_writes(model, words)))
        for row, when in zip(family.identity.fallbacks, _conditions(documents, family), strict=True):
            rows.append((words["other"].format(maker=family.naming.manufacturer), f"`{family.id}`",
                         words["any"] if when is None else f"`{when}`", words["support"][row.support],
                         NO_VALUE, NO_VALUE))
    return _table(words["header"], rows)


def _values(spec: SettingSpec, write: WritePolicy, profile: Profile) -> str:
    """A writable setting's values as the display shows them, or its range and step in engineering units."""
    if write.values is not None:
        lcd = profile.enums[spec.enum].lcd if spec.enum in profile.enums else {}
        return ", ".join(lcd.get(slug, slug) for slug in write.values)
    if write.range is None:
        return NO_VALUE
    unit = f" {canon.unit}" if (canon := CANON.get(spec.key)) is not None and canon.unit else ""
    low, high, step = (fmt_setting(spec, raw, profile.enums)
                       for raw in (write.range.min, write.range.max, write.range.step))
    return f"{low}–{high}{unit}, step {step}{unit}"


def _settings(model: Profile, names: Mapping[str, str]) -> list[str]:
    rows = []
    for key, spec, write in _writable(model):
        notes = ([] if write.cap is None else [f"cap `{write.cap}`"]) + [f"`{note}`" for note in sorted(write.notes)]
        rows.append((f"{names.get(key, key)} (`{key}`)", str(write.tier), _values(spec, write, model),
                     f"`{write.risk}`", write.lcd_program or NO_VALUE,
                     f"`{write.verified}`" if write.verified else NO_VALUE, "; ".join(notes) or NO_VALUE))
    return _table(("Writable setting", "Tier", "Values or range", "Risk", "Display program", "Verified by", "Notes"),
                  rows)


def _sources(profile: Profile, inherited: frozenset[str] = frozenset()) -> list[str]:
    return [f"- `{source.id}`: {source.title}" + (f" (licence: {source.licence})" if source.licence else "")
            + (f", {source.url}" if source.url else "") for source in profile.sources if source.id not in inherited]


def _locations(family: Profile) -> str:
    """The identity fields where they sit, as the family's engine shows its locations (`str`)."""
    return ", ".join(f"`{name}` {field.at}" for name, field in family.identity.fields.items())


def _line(link: Mapping[str, Any]) -> str:
    """The family's serial line settings and address, from the link defaults it gives."""
    serial = ("baudrate", "bytesize", "parity", "stopbits")
    parts = ([f"line {link['baudrate']} {link['bytesize']}{link['parity']}{link['stopbits']}"]
             if all(name in link for name in serial) else [])
    return ", ".join([*parts, *([f"address {link['device_id']}"] if "device_id" in link else [])])


def _family(family: Profile, documents: Documents) -> list[str]:
    link, en = family.link.values, TEXT["en"]
    ports = ", ".join(f"{kind} {port}" for kind, port in sorted(family.link.ports.items()))
    fallbacks = [("any other identity" if when is None else f"`{when}`", en["support"][row.support], f"`{row.reason}`")
                 for row, when in zip(family.identity.fallbacks, _conditions(documents, family), strict=True)]
    return [f"## `{family.id}`: {family.naming.manufacturer}", "",
            " · ".join([f"Probe order {family.probe_order}", f"transports: {', '.join(sorted(family.transports))}",
                        *([_line(link)] if _line(link) else []), *([f"TCP ports: {ports}"] if ports else [])]) + ".",
            "",
            f"Identity registers: {_locations(family)}.", "",
            *_table(("Identity that no model matches (the first row that holds wins)", "Support", "Reason"), fallbacks),
            "", "Sources:", "", *_sources(family), ""]


def _model(model: Profile, family: Profile, names: Mapping[str, str]) -> Iterator[str]:
    hardware, support = model.hardware, TEXT["en"]["support"][model.support]
    facts = [f"Identity {_identity(model)}", f"support {support}"]
    if hardware is not None:
        facts.append(f"{hardware.rated_power_w} W, {hardware.battery_nominal_v} V battery, "
                     f"AC outputs: {hardware.ac_outputs}")
    yield from (f"### `{model.id}`: {model.naming.manufacturer} {model.naming.model}", "", " · ".join(facts) + ".", "")
    if hardware is not None and hardware.ports:
        yield from ("Ports:", "")
        for port in hardware.ports:
            pins = ", ".join(f"pin {pin} `{signal}`" for pin, signal in port.pins.items()) or "pins not listed"
            yield f"- `{port.key}` ({port.level}): {pins}" + "".join(f"; `{note}`" for note in port.notes)
        yield ""
    if model.support == SupportLevel.FULL:
        yield from (*_settings(model, names), "")
    else:
        yield from (f"No writable setting: {support}.", "")
    if own := _sources(model, frozenset(source.id for source in family.sources)):
        yield from ("Sources of this model:", "", *own, "")


def full(catalogue: Catalogue, documents: Documents, names: Mapping[str, str]) -> str:
    """docs/support-matrix.md: the summary, then every family and its models."""
    lines = ["# Support matrix", "",
             "Generated by `tools/gen_support_matrix.py` from the profiles in "
             "`custom_components/hybrid_inverter/profiles/`: change a profile and run the tool instead of editing "
             "this page. The README explains the support levels (FULL, MONITOR, EXPERIMENTAL, UNSUPPORTED) and the "
             "control levels (monitor only, owner, expert).", "",
             *summary(catalogue, documents, "en"), ""]
    for family in _families(catalogue):
        lines += _family(family, documents)
        for model in _models(catalogue, family):
            lines += _model(model, family, names)
    return "\n".join(lines).rstrip("\n") + "\n"


def _names() -> dict[str, str]:
    """The English name of every sensor, by key."""
    sensors = json.loads((PACKAGE / "translations" / "en.json").read_text(encoding="utf-8"))["entity"]["sensor"]
    return {key: entry["name"] for key, entry in sensors.items() if "name" in entry}


def outputs() -> dict[Path, str]:
    """The wanted text of every generated file: the README pair with fresh tables, and the full page."""
    raw = read_profile_documents(PACKAGE / "profiles")
    documents = {document["id"]: document for document in raw.values()}
    catalogue = build_catalogue(raw, EXTENSIONS)
    wanted = {MATRIX: full(catalogue, documents, _names())}
    for name, language in READMES.items():
        text = (ROOT / name).read_text(encoding="utf-8")
        if not _BLOCK.search(text):
            raise ValueError(f"{name}: the support-matrix markers are missing")
        table = "\n".join(summary(catalogue, documents, language)) + "\n"
        wanted[ROOT / name] = _BLOCK.sub(lambda match: match[1] + table + match[3], text, count=1)
    return wanted


def main(argv: list[str] | None = None) -> int:
    """Write the tables, or with --check report the stale ones; return 1 when --check finds any."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare instead of writing")
    check = parser.parse_args(argv).check
    try:
        wanted = outputs()
    except (OSError, ValueError, CatalogueError) as err:
        print(err)
        return 1
    stale = [path for path, text in wanted.items() if not path.is_file() or path.read_text(encoding="utf-8") != text]
    if check:
        for path in stale:
            print(f"stale: {path.relative_to(ROOT).as_posix()}")
        if stale:
            print("run: python tools/gen_support_matrix.py")
            return 1
        print(f"support matrix: {len(wanted)} files up to date")
        return 0
    for path in stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(wanted[path], encoding="utf-8")
    print(f"support matrix: {len(stale)} written, {len(wanted) - len(stale)} unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
