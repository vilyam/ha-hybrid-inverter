"""The repository cites only its own documents: no private design document, plan, decision or change-request id.

The code and the docs cite `docs/DEVELOPING.md` sections (`DEVELOPING §n`, or a bare `§n` in a module that names
the document). The public names that look alike stay: LOCK's edge ids K1–K5, the checker's properties C1–C9 and
the K05 sequencing measurement.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import ROOT, rel, walk

_BINARY = frozenset({".png", ".zip"})
_SELF = Path(__file__).resolve()
_PRIVATE = re.compile(
    r"\bARCH\b|\bPLAN\b|\bDELTA\b|\bO-UX\b|\bO-MV\b"     # the private documents
    r"|\bWP[0-9]|(?:\b|_)(?:wp[0-9]_|arch_[0-9])"        # the work packages and sections, inside identifiers too
    r"|\bK(?:[6-9]|[1-9][0-9])\b"                       # owner decisions beyond LOCK's edge ids K1-K5
    r"|\bCR-[A-Z]|\bC(?:1[0-9]|[2-9][0-9])\b")           # change requests and contract changes beyond C1-C9


def test_no_private_citations() -> None:
    """No text file of the repository cites a private document or id."""
    found = [f"{rel(path)}:{number}: {match.group(0)}"
             for path in walk(ROOT) if path.suffix not in _BINARY and path != _SELF
             for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
             for match in _PRIVATE.finditer(line)]
    assert not found, "private citations:\n" + "\n".join(found)


def test_the_scan_finds_each_kind() -> None:
    """Each kind of citation is found, and the public look-alikes are not."""
    for cited in ("(ARCH 9.9)", "PLAN Q9", "DELTA 9", "O-UX 9.9", "K99", "C99", "CR-ZZ1",
                  "test_x_of_arch_9_9", "wp9_tool_x"):
        assert _PRIVATE.search(cited), cited
    for public in ("DEVELOPING §7.5", "K1", "K5", "K05", "C1-C9", "C9", "the plan", "WRITE", "research_2"):
        assert not _PRIVATE.search(public), public
