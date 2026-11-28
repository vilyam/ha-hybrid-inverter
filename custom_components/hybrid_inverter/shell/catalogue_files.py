"""The profile files: every family and model document under the profile folder, read as JSON (blocking I/O).

A file that is not readable as a JSON object raises CatalogueError, with every such problem at once, so the glue
handles a broken file and an invalid document alike.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.profile import CatalogueError

_FOLDERS = ("families", "models")


def read_profile_documents(root: Path) -> dict[str, dict[str, Any]]:
    """Every profile document under `root`, keyed by its relative path; blocking, so run it in the executor."""
    documents: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for path in sorted(p for folder in _FOLDERS for p in (root / folder).glob("*.json")):
        name = path.relative_to(root).as_posix()
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as err:
            problems.append(f"{name}: V1 not readable as JSON: {err}")
            continue
        if isinstance(document, dict):
            documents[name] = document
        else:
            problems.append(f"{name}: V1 the document must be a JSON object")
    if problems:
        raise CatalogueError(tuple(problems))
    return documents
