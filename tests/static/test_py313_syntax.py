"""INV23: no syntax newer than Python 3.13 in the package, the tools and the tests."""
from __future__ import annotations

import ast

from . import ROOT, rel, walk


def test_python_313_syntax() -> None:
    """Every .py file of the repository parses with the Python 3.13 grammar."""
    problems = []
    for path in walk(ROOT, ".py"):
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 13))
        except SyntaxError as err:
            problems.append(f"{rel(path)}:{err.lineno}: {err.msg}")
    assert not problems, "\n".join(problems)
