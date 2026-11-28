"""The static checks of the architecture's invariants, and the helpers they share (paths, file walks, AST)."""
from __future__ import annotations

import ast
import io
import tokenize
from collections.abc import Iterator
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "custom_components" / "hybrid_inverter"
SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def walk(base: Path, suffix: str | None = None) -> Iterator[Path]:
    """Yield the files under `base` (optionally with `suffix`), skipping caches and VCS folders, sorted."""
    if not base.exists():
        return
    for path in sorted(base.rglob("*")):
        if path.is_file() and not SKIP_DIRS & set(path.relative_to(base).parts):
            if suffix is None or path.suffix == suffix:
                yield path


def py_files(base: Path) -> list[Path]:
    """Return the .py files under `base`."""
    return list(walk(base, ".py"))


def package_files() -> list[Path]:
    """Return every .py file of the integration package."""
    return py_files(PACKAGE)


def glue_files() -> list[Path]:
    """Return the glue modules: the .py files at the top of the package."""
    return sorted(path for path in PACKAGE.glob("*.py") if path.is_file())


@cache
def parse(path: Path) -> ast.Module:
    """Parse a source file (cached for the session)."""
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def rel(path: Path) -> str:
    """Return a path relative to the repository root, for messages."""
    return path.relative_to(ROOT).as_posix()


def code_uses(path: Path, names: frozenset[str]) -> list[tuple[int, str]]:
    """(line, name) wherever code names one of `names`: an identifier, or a string literal equal to it.

    Comments and prose in docstrings do not count, so a module may say what it never does.
    """
    found = []
    for token in tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline):
        if token.type == tokenize.NAME and token.string in names:
            found.append((token.start[0], token.string))
        elif token.type == tokenize.STRING:
            try:
                value = ast.literal_eval(token.string)
            except (ValueError, SyntaxError):
                continue
            if value in names:
                found.append((token.start[0], value))
    return found


def call_name(node: ast.Call) -> str | None:
    """Return the called name: `f` for f(...) and `x.f(...)`, else None."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None
