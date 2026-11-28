"""Fetch, read-only, the Home Assistant modules tools/check_ha_api.py needs, at one tag, into a folder.

Usage: python tools/fetch_ha_modules.py --tag 2026.11.2 --out <folder>
Then:  HA_SRC_ROOT=<folder> python tools/check_ha_api.py

The checker runs once with a loader that downloads every module it reads from the tag's raw files (a module file,
else a package's __init__.py) and keeps it under <folder>/homeassistant/, so exactly the targeted modules and the
ones their classes are defined in are fetched. Nothing but GET requests to raw.githubusercontent.com is made.
"""
from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
from pathlib import Path

from check_ha_api import Loader, Source, Tree, problems

RAW = "https://raw.githubusercontent.com/home-assistant/core/{tag}/{path}"


def _get(url: str) -> str | None:
    """The text at `url`, or None for a file the tag does not have."""
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return response.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def fetching_loader(tag: str, out: Path) -> Loader:
    """A loader that reads a module from `out`, fetching it at `tag` first when it is not there yet."""
    def load(module: str) -> Source | None:
        parts = module.split(".")
        for relative, package in (("/".join(parts) + ".py", False), ("/".join(parts) + "/__init__.py", True)):
            target = out / relative
            if not target.is_file():
                if (text := _get(RAW.format(tag=tag, path=relative))) is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            return target.read_text(encoding="utf-8"), package
        return None
    return load


def main() -> int:
    """Fetch the modules and say what the check would find."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", required=True, help="a Home Assistant release tag, e.g. 2026.11.2")
    parser.add_argument("--out", required=True, type=Path, help="the folder to put the homeassistant package in")
    args = parser.parse_args()
    found = problems(Tree(fetching_loader(args.tag, args.out)))
    fetched = sum(1 for _ in (args.out / "homeassistant").rglob("*.py")) if (args.out / "homeassistant").is_dir() else 0
    print(f"{fetched} modules of {args.tag} in {args.out}; {len(found)} names missing")
    return 0


if __name__ == "__main__":
    sys.exit(main())
