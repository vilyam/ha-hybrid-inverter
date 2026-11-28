"""INV2: no vendor token in core/ or shell/ (code, comments and docstrings), and both use relative imports only."""
from __future__ import annotations

import ast

from . import PACKAGE, parse, py_files, rel

TOKENS = ("anenji", "smg", "eybond", "voltronic", "pi30", "cvte", "jsdsolar", "maxhub", "easun")
RINGS = (PACKAGE / "core", PACKAGE / "shell")


def test_no_vendor_tokens() -> None:
    """No core or shell file names a vendor, in any case."""
    problems = [f"{rel(path)}: {token}"
                for ring in RINGS for path in py_files(ring)
                for token in TOKENS if token in path.read_text(encoding="utf-8").lower()]
    assert not problems, "\n".join(problems)


def test_relative_imports_only() -> None:
    """Core and shell reach the package through relative imports only."""
    problems = []
    for ring in RINGS:
        for path in py_files(ring):
            for node in ast.walk(parse(path)):
                names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else [])
                problems += [f"{rel(path)}:{node.lineno}: {name}" for name in names
                             if name.split(".")[0] == "custom_components"]
    assert not problems, "\n".join(problems)
