"""Turn a scrubbed register fixture into a model stub: support monitor, no write, the fixture's identity as match.

Usage: python tools/new_profile.py <fixture.json> --family <family id> --id <model id> --manufacturer <name>
                                   --model <name> [--out <path>]

The fixture is {"holding": {"<address>": <value>}}, such as tools/scrub.py makes from a diagnostics download. The
stub is written only when the catalogue with it builds (for instance, its identity matches no shipped model of the
family); the default path is the shipped profile folder, and an existing file is never overwritten. Promote writes
one setting at a time afterwards, each with its source.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    from _core import bootstrap
    bootstrap()

from custom_components.hybrid_inverter.extensions import EXTENSIONS  # noqa: E402
from custom_components.hybrid_inverter.core.catalogue import build_catalogue  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import location_raw  # noqa: E402
from custom_components.hybrid_inverter.core.profile import CatalogueError, Profile  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Codec  # noqa: E402
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents  # noqa: E402

PROFILES = Path(__file__).resolve().parents[1] / "custom_components" / "hybrid_inverter" / "profiles"
MODEL_ID = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")


def read_register(reg: Reg, registers: Mapping[int, int]) -> int:
    """The raw integer of a u16, s16 or u32 location, by the engine's codec; KeyError names a register it lacks."""
    if reg.codec == Codec.ASCII:
        raise ValueError(f"register {reg.address} is text, not a match value")
    missing = [address for address in reg.addresses if address not in registers]
    if missing:
        raise KeyError(missing[0])
    found = location_raw(reg, registers)
    assert isinstance(found, int)
    return found


def stub(family: Profile, model_id: str, manufacturer: str, model: str, registers: Mapping[int, int]) -> dict[str, Any]:
    """The model document for the identity in `registers`: support monitor and no write policy."""
    match = {name: [read_register(family.identity.fields[name].at, registers)] for name in family.identity.match_fields}
    return {"schema": 1, "kind": "model", "id": model_id, "version": 1, "extends": family.id, "support": "monitor",
            "match": match, "naming": {"manufacturer": manufacturer, "model": model}}


def main(argv: list[str] | None = None) -> int:
    """Write the stub, or print why it cannot be written; return 1 on a problem."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--family", required=True)
    parser.add_argument("--id", required=True, dest="model_id")
    parser.add_argument("--manufacturer", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    out = args.out or PROFILES / "models" / f"{args.model_id}.json"
    docs = read_profile_documents(PROFILES)
    family = build_catalogue(docs, EXTENSIONS).families.get(args.family)
    holding = json.loads(args.fixture.read_text(encoding="utf-8")).get("holding", {})
    registers = {int(address): int(value) for address, value in holding.items()}
    try:
        if family is None or not MODEL_ID.fullmatch(args.model_id) or out.exists():
            raise ValueError(f"needs a shipped family, a model id of a-z, 0-9 and '_', and a new file ({out})")
        document = stub(family, args.model_id, args.manufacturer, args.model, registers)
        build_catalogue({**docs, f"models/{args.model_id}.json": document}, EXTENSIONS)
    except KeyError as err:
        print(f"the fixture lacks register {err}")
        return 1
    except (ValueError, CatalogueError) as err:
        print(err)
        return 1
    out.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"written: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
