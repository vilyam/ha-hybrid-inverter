"""Turn a diagnostics download or a register dump into a repository fixture whose serial number is synthetic.

Usage: python tools/scrub.py <input.json> [--profile <id>] [--serial <text>] [--out <fixture.json>]

The input is the diagnostics file Home Assistant downloads for an entry (its `raw` section: every identity block,
block and probe block the integration read, by block key) or a register document {"holding": {"<address>": <value>}}
such as tools/dump_registers.py writes. The profile (--profile, else the one the input names) places the blocks and
the serial registers. The output is a fixture {"holding": ...}, after the input's `about` if it has one:
- the serial registers hold a synthetic serial in the real one's format (every digit 0 but the last, which is 1;
  every letter Z, or z for a lower-case one; other characters kept), or the --serial given, which a diagnostics
  download needs because the integration blanks the serial's block in it;
- every text copy of the real serial in `about` becomes the synthetic one, and `about` then goes through the one
  redaction policy of the diagnostics (core.diagnostics.redact: serials masked, hosts and ports hidden, user ids
  dropped).
Scrubbing a scrubbed file changes nothing. Without --out the fixture is printed. Exit 1 on an input it cannot use.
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
from custom_components.hybrid_inverter.core.canon import SERIAL  # noqa: E402
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, profile_of  # noqa: E402
from custom_components.hybrid_inverter.core.diagnostics import private_fields, redact  # noqa: E402
from custom_components.hybrid_inverter.core.profile import CatalogueError, Profile  # noqa: E402
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_text, ascii_words  # noqa: E402

PROFILES = Path(__file__).resolve().parents[1] / "custom_components" / "hybrid_inverter" / "profiles"


def synthetic(serial: str) -> str:
    """A serial with the format of `serial` and none of its information; synthetic(synthetic(s)) == synthetic(s)."""
    chars = ["0" if c.isdigit() else "Z" if c.isupper() else "z" if c.islower() else c for c in serial]
    if digits := [i for i, c in enumerate(chars) if c == "0"]:
        chars[digits[-1]] = "1"
    return "".join(chars)


def _profile_id(document: Mapping[str, Any]) -> str:
    """The profile a register dump or a diagnostics download names: its model, else its family."""
    data = document.get("data") or {}
    entry = (data.get("entry") or {}).get("data") or {}
    for found in ((document.get("about") or {}).get("profile"), (data.get("profile") or {}).get("id"),
                  entry.get("profile_id"), entry.get("family_id")):
        if isinstance(found, str) and found:
            return found
    raise ValueError("the input names no profile: pass --profile <family or model id>")


def registers(document: Mapping[str, Any], profile: Profile) -> dict[int, int]:
    """The input's registers: a dump's `holding`, or a diagnostics download's `raw` blocks placed by the profile."""
    if "holding" in document:
        return {int(address): int(value) for address, value in document["holding"].items()}
    raw = (document.get("data") or document).get("raw")
    if not isinstance(raw, Mapping):
        raise ValueError("neither a register document nor a diagnostics file with a raw dump")
    starts = {b.key: b.start for b in profile.every_block}
    found: dict[int, int] = {}
    for key, words in raw.items():
        if key not in starts:
            raise ValueError(f"the dump has a block {key!r} that profile {profile.id} does not have")
        if isinstance(words, list):                   # an exception_NN block or the blanked serial's: no registers
            found.update((starts[key] + i, int(word)) for i, word in enumerate(words))
    return found


def scrub(document: Mapping[str, Any], profile: Profile, serial: str | None = None) -> dict[str, Any]:
    """The fixture of a dump or a download: a synthetic serial in its registers and its text, `about` redacted."""
    found = registers(document, profile)
    at = profile.identity.fields[SERIAL].at
    span = range(at.address, at.address + at.words)
    real = ascii_text(found.get(address, 0) for address in span)
    new = serial or (synthetic(real) if real else None)
    if new is None:
        raise ValueError("the serial registers are zero, as in a diagnostics download: pass --serial <synthetic>")
    if not re.fullmatch(profile.identity.serial_pattern, new):
        raise ValueError(f"{new!r} does not have the serial format of {profile.id} ({profile.identity.serial_pattern})")
    found.update(zip(span, ascii_words(new, at.words), strict=True))
    fixture: dict[str, Any] = {}
    if about := document.get("about"):
        text = json.dumps(about, ensure_ascii=False)
        fixture["about"] = redact(json.loads(text.replace(real, new) if real else text),
                                  private_fields(EXTENSIONS.transports.values()))
    fixture["holding"] = {str(address): found[address] for address in sorted(found)}
    return fixture


def main(argv: list[str] | None = None) -> int:
    """Write or print the fixture; return 1 when the input cannot be scrubbed."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("input", type=Path, help="a diagnostics download or a register dump (JSON)")
    parser.add_argument("--profile", help="the family or model id (default: the one the input names)")
    parser.add_argument("--serial", help="the synthetic serial to put in (needed for a diagnostics download)")
    parser.add_argument("--out", type=Path, help="the fixture to write (default: print it)")
    args = parser.parse_args(argv)
    try:
        document = json.loads(args.input.read_text(encoding="utf-8"))
        wanted = args.profile or _profile_id(document)
        if (profile := profile_of(build_catalogue(read_profile_documents(PROFILES), EXTENSIONS), wanted)) is None:
            raise ValueError(f"no shipped profile is called {wanted!r}")
        text = json.dumps(scrub(document, profile, args.serial), ensure_ascii=False, indent=2) + "\n"
    except (OSError, ValueError, CatalogueError) as err:
        print(err, file=sys.stderr)
        return 1
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8")
        print(f"written: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
