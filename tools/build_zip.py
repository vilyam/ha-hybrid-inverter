"""Build the release archive hybrid_inverter-<version>.zip: the integration folder and nothing else.

Usage: python tools/build_zip.py [--out <folder>]   (default: the repository root, where .gitignore keeps *.zip out)

The archive holds custom_components/hybrid_inverter/ with its relative path, so it is extracted into the folder
that holds configuration.yaml; caches and compiled files stay out, and the version in its name is the manifest's.
Entries are sorted and carry a fixed date, so the same tree builds the same archive.
"""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "custom_components" / "hybrid_inverter"
_SKIPPED_DIRS = frozenset({"__pycache__"})
_SKIPPED_SUFFIXES = frozenset({".pyc", ".pyo"})
_DATE = (1980, 1, 1, 0, 0, 0)                  # the earliest date a ZIP entry can carry


def members() -> list[Path]:
    """Every file of the integration folder that the archive holds, sorted."""
    return sorted(path for path in FOLDER.rglob("*") if path.is_file()
                  and not _SKIPPED_DIRS & set(path.relative_to(FOLDER).parts)
                  and path.suffix not in _SKIPPED_SUFFIXES)


def build(out: Path) -> Path:
    """Write the archive into `out` and return its path."""
    version = json.loads((FOLDER / "manifest.json").read_text(encoding="utf-8"))["version"]
    target = out / f"hybrid_inverter-{version}.zip"
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w") as archive:
        for path in members():
            entry = zipfile.ZipInfo(path.relative_to(ROOT).as_posix(), date_time=_DATE)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16           # rw-r--r--
            archive.writestr(entry, path.read_bytes())
    return target


def main(argv: list[str] | None = None) -> int:
    """Build the archive and say where it is."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT, help="the folder for the archive")
    target = build(parser.parse_args(argv).out)
    print(f"written: {target} ({len(members())} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
