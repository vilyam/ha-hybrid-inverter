"""Check every Home Assistant name the glue imports against an HA source tree, at the import path the glue uses.

Usage: HA_SRC_ROOT=<the homeassistant package folder, or the folder holding it> python tools/check_ha_api.py

Each `from homeassistant.<module> import <name>` of the glue (the .py files at the top of the integration package)
must name a module of the tree, and the name must be bound in that module: defined there, assigned, or imported
into it (a submodule counts). The names the integration is built on are checked even before the glue imports them
(REQUIRED), and the members it calls or overrides are checked in their class or its bases (MEMBERS). A missing
module, name or member fails (exit 1). The tree comes from tools/fetch_ha_modules.py, which reuses `Tree`; a module
missing from it most often means a tree fetched before the glue imported that module, so the checker then prints
the fetch command that completes the tree (the fetcher adds only what is missing).
"""
from __future__ import annotations

import ast
import os
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GLUE = ROOT / "custom_components" / "hybrid_inverter"
HA = "homeassistant"
# Python 3.14 lets an except clause list its classes without parentheses (PEP 758); older parsers need them
_BARE_EXCEPT = re.compile(r"^(\s*except\*?)\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)+)\s*:", re.MULTILINE)

REQUIRED: tuple[tuple[str, str], ...] = (
    ("homeassistant.components.modbus", "async_get_unit"),
    ("homeassistant.components.modbus", "async_get_temporary_unit"),
    ("homeassistant.components.usb", "async_is_serial_port_present"),
    ("homeassistant.components.usb", "get_serial_by_id"),
    ("homeassistant.config_entries", "OptionsFlowWithReload"),
    ("homeassistant.components.repairs", "ConfirmRepairFlow"),
    ("homeassistant.helpers.selector", "SerialPortSelector"),
    ("homeassistant.helpers.issue_registry", "async_refresh_issues"),
    ("homeassistant.helpers.entity_registry", "async_entries_for_config_entry"),
    ("homeassistant.helpers.storage", "Store"),
)
MEMBERS: tuple[tuple[str, str, str], ...] = (
    ("homeassistant.helpers.entity_registry", "EntityRegistry", "async_remove"),
    ("homeassistant.helpers.update_coordinator", "DataUpdateCoordinator", "_async_refresh_finished"),
    ("homeassistant.helpers.update_coordinator", "DataUpdateCoordinator", "async_update_listeners"),
    ("homeassistant.helpers.update_coordinator", "DataUpdateCoordinator", "async_config_entry_first_refresh"),
    ("homeassistant.helpers.update_coordinator", "CoordinatorEntity", "_handle_coordinator_update"),
    ("homeassistant.components.event", "EventEntity", "_trigger_event"),
    ("homeassistant.core", "HomeAssistant", "async_add_shutdown_job"),
    ("homeassistant.config_entries", "ConfigEntries", "async_unload_platforms_or_raise"),
    ("homeassistant.config_entries", "ConfigEntry", "async_create_background_task"),
    ("homeassistant.helpers.storage", "Store", "async_delay_save"),
    ("homeassistant.helpers.entity", "Entity", "async_set_context"),
)

type Source = tuple[str, bool]                 # a module's text, and whether it is a package (__init__.py)
type Loader = Callable[[str], Source | None]   # a dotted module name → its source, or None outside the tree


def file_loader(root: Path) -> Loader:
    """A loader that reads `<root>/homeassistant/...` (a module file or a package's __init__.py)."""
    def load(module: str) -> Source | None:
        base = root.joinpath(*module.split("."))
        for path, package in ((base.with_suffix(".py"), False), (base / "__init__.py", True)):
            if path.is_file():
                return path.read_text(encoding="utf-8"), package
        return None
    return load


def _parse(source: str, name: str) -> ast.Module:
    """Parse a module of the tree; on a parser older than the tree, with its PEP 758 except clauses parenthesized."""
    try:
        return ast.parse(source, filename=name)
    except SyntaxError:
        return ast.parse(_BARE_EXCEPT.sub(r"\1 (\2):", source), filename=name)


def _top_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """A module's statements, the ones nested in top-level if/try/with blocks included."""
    for node in body:
        yield node
        for block in ("body", "orelse", "finalbody"):
            yield from _top_level(getattr(node, block, []) if isinstance(node, ast.If | ast.Try | ast.With) else [])
        for handler in getattr(node, "handlers", []):
            yield from _top_level(handler.body)


def _bindings(node: ast.stmt) -> Iterator[str]:
    """The names a top-level statement binds."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        yield node.name
    elif isinstance(node, ast.Assign):
        yield from (target.id for target in node.targets if isinstance(target, ast.Name))
    elif isinstance(node, ast.AnnAssign | ast.AugAssign) and isinstance(node.target, ast.Name):
        yield node.target.id
    elif isinstance(node, ast.TypeAlias):
        yield node.name.id
    elif isinstance(node, ast.Import | ast.ImportFrom):
        yield from ((alias.asname or alias.name.split(".")[0]) for alias in node.names if alias.name != "*")


class Tree:
    """An HA source tree read through a loader: modules, the names they bind, classes and their members."""

    def __init__(self, load: Loader) -> None:
        """Read modules on demand."""
        self._load = load
        self._parsed: dict[str, tuple[ast.Module, bool] | None] = {}

    def module(self, name: str) -> tuple[ast.Module, bool] | None:
        """The parsed module and whether it is a package, or None outside the tree."""
        if name not in self._parsed:
            found = self._load(name)
            self._parsed[name] = None if found is None else (_parse(found[0], name), found[1])
        return self._parsed[name]

    def _absolute(self, module: str, node: ast.ImportFrom) -> str:
        """The module a from-import names, relative ones resolved against `module`."""
        if not node.level:
            return node.module or ""
        package = module if (found := self.module(module)) is not None and found[1] else module.rpartition(".")[0]
        base = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
        return f"{base}.{node.module}" if node.module else base

    def bound(self, module: str, name: str) -> bool:
        """True when `name` is bound in `module`: defined, assigned or imported there, or a submodule of it."""
        found = self.module(module)
        if found is None:
            return False
        if any(name in _bindings(node) for node in _top_level(found[0].body)):
            return True
        return found[1] and self.module(f"{module}.{name}") is not None

    def class_def(self, module: str, name: str, depth: int = 0) -> tuple[str, ast.ClassDef] | None:
        """The class `name` as `module` binds it, followed through imports to the module that defines it."""
        found = self.module(module)
        if found is None or depth > 8:
            return None
        for node in _top_level(found[0].body):
            if isinstance(node, ast.ClassDef) and node.name == name:
                return module, node
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if (alias.asname or alias.name) == name:
                        return self.class_def(self._absolute(module, node), alias.name, depth + 1)
        return None

    def has_member(self, module: str, cls: str, member: str, depth: int = 0) -> bool:
        """True when the class, or one of its bases, defines `member` in its body."""
        found = self.class_def(module, cls)
        if found is None or depth > 8:
            return False
        where, node = found
        if any(member in _bindings(item) for item in node.body):
            return True
        bases = [base.value if isinstance(base, ast.Subscript) else base for base in node.bases]
        return any(self.has_member(where, base.id, member, depth + 1) for base in bases if isinstance(base, ast.Name))


def glue_imports(glue: Path = GLUE) -> list[tuple[str, str]]:
    """(module, name) of every `from homeassistant... import name` in the glue, sorted."""
    found: set[tuple[str, str]] = set()
    for path in sorted(glue.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == HA:
                found.update((node.module or "", alias.name) for alias in node.names)
    return sorted(found)


def problems(tree: Tree, glue: Path = GLUE) -> list[str]:
    """Every missing module, name or member."""
    names = sorted({*glue_imports(glue), *REQUIRED})
    found = [f"{module}: no such module" for module in sorted({m for m, _ in names}) if tree.module(module) is None]
    found += [f"{module}.{name}: not bound in {module}" for module, name in names
              if tree.module(module) is not None and not tree.bound(module, name)]
    found += [f"{module}.{cls}.{member}: no such member" for module, cls, member in MEMBERS
              if not tree.has_member(module, cls, member)]
    return found


def tree_root(value: str | None) -> Path | None:
    """The folder that holds the homeassistant package: HA_SRC_ROOT, or its parent when it names the package."""
    if not value:
        return None
    root = Path(value)
    if (root / HA).is_dir():
        return root
    return root.parent if root.name == HA and root.is_dir() else None


def main() -> int:
    """Run the check against HA_SRC_ROOT and report it."""
    root = tree_root(os.environ.get("HA_SRC_ROOT"))
    if root is None:
        print("HA_SRC_ROOT must name the homeassistant package folder or a folder that holds it", file=sys.stderr)
        return 2
    found = problems(Tree(file_loader(root)))
    checked = len({*glue_imports(), *REQUIRED}) + len(MEMBERS)
    for problem in found:
        print(f"MISSING {problem}")
    print(f"{checked} Home Assistant names checked, {len(found)} missing")
    if any(problem.endswith("no such module") for problem in found):   # a tree fetched before the glue imported it
        print(f"a fetched tree is completed by: python tools/fetch_ha_modules.py --tag <its tag> --out {root}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
