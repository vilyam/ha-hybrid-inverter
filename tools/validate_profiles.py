"""Validate the shipped profiles (V1-V15); with --research, cross-check them against private research data (V16).

Usage: python tools/validate_profiles.py [--research <path to a model research JSON>]

V16 compares every full model with the research record of the same identity: the match values (fingerprints),
the raw values of every enum, and the write evidence (an FC16 write recorded for every written setting, a write
checked on the display for every verified one). Experimental and monitor models need no research record, and nor
does a model whose identity is not read from registers: the research records are register data, so V16 is Modbus by
nature. Without --research, as in CI, V16 is skipped with a notice. Exit 0 when nothing is wrong.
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
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, problems  # noqa: E402
from custom_components.hybrid_inverter.core.profile import Catalogue, Profile  # noqa: E402
from custom_components.hybrid_inverter.core.types import SupportLevel  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg  # noqa: E402
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents  # noqa: E402

PROFILES = Path(__file__).resolve().parents[1] / "custom_components" / "hybrid_inverter" / "profiles"
NOTICE = "V16 skipped: pass --research <path> to cross-check fingerprints, enum sets and write evidence"
FC16 = 16
DISPLAY_CHECKED = "lcd_verified_write"
_MATCHER = re.compile(r"reg_([0-9]+)_")


def _fingerprint(model: Profile, record: Mapping[str, Any]) -> dict[str, frozenset[int]]:
    """The record's identity matcher, by our identity field names (a matcher key names the register address)."""
    by_address = {field.at.address: name for name, field in model.identity.fields.items()}
    found = {}
    for key, values in (record.get("identity") or {}).get("matcher", {}).items():
        if (hit := _MATCHER.match(key)) and int(hit.group(1)) in by_address and isinstance(values, list):
            found[by_address[int(hit.group(1))]] = frozenset(values)
    return found


def _registers(record: Mapping[str, Any]) -> dict[int, Mapping[str, Any]]:
    entries = (*record.get("live_registers", ()), *record.get("settings", ()))
    return {entry["address"]: entry for entry in entries if isinstance(entry.get("address"), int)}


def _checks(model: Profile, record: Mapping[str, Any]) -> Iterator[str]:
    registers = _registers(record)
    for key, spec in (*model.channels.items(), *model.settings.items()):
        entry, table = registers.get(spec.at.address), model.enums.get(spec.enum or "")
        if table is not None and entry is not None and entry.get("values"):
            ours, theirs = {raw for raw, _ in table.values}, {value["raw"] for value in entry["values"]}
            if ours != theirs:
                yield f"{model.id}: V16 {key}: enum raws {sorted(ours)} differ from the research {sorted(theirs)}"
    for key, spec in model.settings.items():
        if spec.write is None:
            continue
        entry = registers.get(spec.at.address, {})
        if entry.get("write_function") != FC16:
            yield f"{model.id}: V16 {key}: written, but the research records no FC16 write of {spec.at.address}"
        checked = {proof.get("evidence") for proof in entry.get("confirmed_on", ())}
        if spec.write.verified is not None and DISPLAY_CHECKED not in checked:
            yield f"{model.id}: V16 {key}: verified, but the research records no write checked on the display"


def research_problems(catalogue: Catalogue, research: list[Mapping[str, Any]]) -> list[str]:
    """V16 for every full model of the catalogue whose identity fields are registers, against the research records."""
    found = []
    for model in catalogue.models.values():
        if not all(isinstance(field.at, Reg) for field in model.identity.fields.values()):
            continue                                  # no register research can hold it
        record = next((r for r in research if _fingerprint(model, r) == dict(model.match)), None)
        if record is None and model.support == SupportLevel.FULL:
            found.append(f"{model.id}: V16 no research record has this model's identity")
        elif record is not None:
            found += list(_checks(model, record))
    return found


def main(argv: list[str] | None = None) -> int:
    """Print every problem of the shipped profiles and return 1 when there is one."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--research", type=Path, help="a model research JSON (a list of model records)")
    args = parser.parse_args(argv)
    docs = read_profile_documents(PROFILES)
    found = list(problems(docs, EXTENSIONS))
    if args.research is None:
        print(NOTICE)
    elif not found:
        found += research_problems(build_catalogue(docs, EXTENSIONS), json.loads(args.research.read_text(encoding="utf-8")))
    for problem in found:
        print(problem)
    print(f"{len(docs)} profile documents: {len(found)} problems")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
