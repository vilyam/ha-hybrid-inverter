"""INV1: the per-directory import allow-list and the purity of core/ and engines/, checked on the AST.

- core/ imports only PURE (standard-library modules without I/O, clock, entropy or process access) and core.*;
  it calls no I/O, clock or code-loading builtin, never awaits, keeps no global state, and declares coroutines
  only in Protocol classes (the protocols the shell implements).
- engines/ (the device protocols) follow core/'s rules and import core.* and engines.* only.
- shell/ adds SHELL_ADDS (the event loop, logging, files, the clock, ids, introspection for the log decorators and
  the Modbus library), never homeassistant, and loads no code dynamically; it imports core.* and shell.* only.
- transports/ follow shell/'s rules, add TRANSPORT_ADDS (serialx, Home Assistant's serial layer, for a link that
  carries an engine's frames on a serial port), and import core.*, shell.*, engines.* (the requests they map) and
  transports.*.
- the glue may import everything. Relative imports resolve to their ring.
- nothing in the package imports the simulator or test tooling, and no test or tool needs hypothesis, PIL or PyYAML.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from . import PACKAGE, ROOT, package_files, parse, py_files, rel

PURE = frozenset({"__future__", "abc", "base64", "binascii", "bisect", "collections", "contextlib", "copy",
                  "dataclasses", "datetime", "decimal", "enum", "errno", "fractions", "functools", "graphlib",
                  "hashlib", "heapq", "ipaddress", "itertools", "json", "math", "numbers", "operator", "re",
                  "statistics", "string", "struct", "textwrap", "types", "typing", "unicodedata", "urllib.parse",
                  "zlib"})
SHELL_ADDS = frozenset({"asyncio", "inspect", "logging", "pathlib", "time", "uuid", "modbus_connection"})
TRANSPORT_ADDS = frozenset({"serialx"})
# what each ring's modules may import of the package, and which rings are pure (core/'s rules)
LANDS: dict[str, frozenset[str]] = {"core": frozenset({"core"}), "engines": frozenset({"core", "engines"}),
                                    "shell": frozenset({"core", "shell"}),
                                    "transports": frozenset({"core", "shell", "engines", "transports"})}
PURE_RINGS = frozenset({"core", "engines"})
CODE_LOADING = frozenset({"exec", "eval", "compile", "__import__", "breakpoint", "input", "print"})
CORE_BUILTINS = CODE_LOADING | {"open"}
CLOCK_CALLS = frozenset({"now", "utcnow", "today"})
NEVER_IN_PACKAGE = frozenset({"pymodbus", "pytest", "tests", "hypothesis", "yaml", "PIL"})
NEVER_IN_TESTS_OR_TOOLS = frozenset({"hypothesis", "yaml", "PIL"})
PKG = "custom_components.hybrid_inverter"


def imports(tree: ast.Module, ring: list[str]) -> list[tuple[int, str, tuple[str, ...]]]:
    """(line, module, names) of every import; a relative module is spelled `custom_components.hybrid_inverter.<…>`.

    `names` are the names of a `from <module> import …` (empty for `import <module>`).
    """
    found: list[tuple[int, str, tuple[str, ...]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name, ()) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = tuple(alias.name for alias in node.names)
            if node.level == 0:
                found.append((node.lineno, node.module or "", names))
            elif node.level - 1 > len(ring):
                found.append((node.lineno, "<above the package>", ()))
            elif node.module:
                found.append((node.lineno, ".".join([PKG, *ring[: len(ring) - (node.level - 1)], node.module]), ()))
            else:
                base = ring[: len(ring) - (node.level - 1)]
                found += [(node.lineno, ".".join([PKG, *base, name]), ()) for name in names]
    return found


def ring_of(target: str) -> str | None:
    """The package ring an import lands in (core, shell, or a glue module), or None outside the package."""
    if target == PKG or target.startswith(PKG + "."):
        return target[len(PKG) + 1:].split(".")[0] or "glue"
    return None


def _listed(module: str, allowed: frozenset[str]) -> bool:
    parts = module.split(".")
    return any(".".join(parts[:i]) in allowed for i in range(1, len(parts) + 1))


def permitted(module: str, names: tuple[str, ...], allowed: frozenset[str]) -> bool:
    """`module` (or each `module.name` of a from-import, e.g. `from urllib import parse`) is in `allowed`."""
    return _listed(module, allowed) or bool(names) and all(_listed(f"{module}.{name}", allowed) for name in names)


def import_problem(ring: list[str], module: str, names: tuple[str, ...]) -> str | None:
    """Why a module of `ring` may not import `module`, or None."""
    landed = ring_of(module)
    if module.split(".")[0] in NEVER_IN_PACKAGE:
        return "never imported by the package"
    if not ring or ring[0] not in LANDS:
        return None
    own = ring[0]
    if landed is not None:
        return None if landed in LANDS[own] else f"{own} imports only " + ", ".join(sorted(LANDS[own]))
    if own in PURE_RINGS:
        return None if permitted(module, names, PURE) else f"{own} imports only PURE"
    if own == "transports":
        allowed = PURE | SHELL_ADDS | TRANSPORT_ADDS
        return None if permitted(module, names, allowed) else f"{own} imports only PURE, SHELL_ADDS and TRANSPORT_ADDS"
    return None if permitted(module, names, PURE | SHELL_ADDS) else f"{own} imports only PURE and SHELL_ADDS"


def _protocol_coroutines(tree: ast.Module) -> set[ast.AST]:
    return {item for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
            and any((b.id if isinstance(b, ast.Name) else getattr(b, "attr", None)) == "Protocol" for b in node.bases)
            for item in node.body if isinstance(item, ast.AsyncFunctionDef)}


def _call_problem(node: ast.Call, builtins: frozenset[str], core: bool) -> str | None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in builtins:
        return f"calls {func.id}()"
    if not core or not isinstance(func, ast.Attribute):
        return None
    if func.attr in CLOCK_CALLS:
        return f"reads the clock (.{func.attr}())"
    local_tz = (func.attr == "fromtimestamp" and len(node.args) < 2 and not node.keywords) or (
        func.attr == "astimezone" and not node.args and not node.keywords)
    return f"uses the process time zone (.{func.attr}() without a tz)" if local_tz else None


def code_problems(ring: list[str], tree: ast.Module) -> list[tuple[int, str]]:
    """(line, why) for every call or statement the ring may not use (core, engines: purity; shell, transports: no
    code loading)."""
    if not ring or ring[0] not in LANDS:
        return []
    core = ring[0] in PURE_RINGS
    builtins = CORE_BUILTINS if core else CODE_LOADING
    protocol = _protocol_coroutines(tree) if core else set()
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (why := _call_problem(node, builtins, core)) is not None:
            found.append((node.lineno, why))
        elif core and isinstance(node, ast.Global):
            found.append((node.lineno, "keeps global state"))
        elif core and isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
            found.append((node.lineno, "awaits"))
        elif core and isinstance(node, ast.AsyncFunctionDef) and node not in protocol:
            found.append((node.lineno, f"defines the coroutine {node.name} outside a Protocol"))
    return found


def problems(path: Path) -> list[str]:
    """Every layering and purity problem of one package file."""
    ring = list(path.relative_to(PACKAGE).parts[:-1])
    tree = parse(path)
    found = [(line, f"{module}: {why}") for line, module, names in imports(tree, ring)
             if (why := import_problem(ring, module, names)) is not None]
    found += code_problems(ring, tree)
    return [f"{rel(path)}:{line}: {why}" for line, why in sorted(found)]


def test_package_layering() -> None:
    """Every import of the package respects its ring, and core/ and shell/ use only what their ring allows."""
    found = [problem for path in package_files() for problem in problems(path)]
    assert not found, "\n".join(found)


@pytest.mark.parametrize("ring, source", [
    ("core", "import time"), ("core", "import asyncio"), ("core", "import zoneinfo"), ("core", "import locale"),
    ("core", "import secrets"), ("core", "import os.path"), ("core", "from urllib import request"),
    ("core", "from ..shell import port"), ("core", "x = open('f')"), ("core", "print(1)"),
    ("core", "import datetime\nx = datetime.datetime.now()"), ("core", "from datetime import date\nx = date.today()"),
    ("core", "from datetime import datetime\nx = datetime.fromtimestamp(0)"),
    ("core", "def f(d):\n    return d.astimezone()"), ("core", "def f():\n    global X"),
    ("core", "async def f():\n    pass"), ("core", "def f(x):\n    return eval(x)"),
    ("shell", "import socket"), ("shell", "import subprocess"), ("shell", "import threading"),
    ("shell", "import importlib"), ("shell", "import homeassistant"), ("shell", "m = __import__('homeassistant')"),
    ("shell", "from .. import sensor"), ("shell", "import pymodbus"), ("shell", "from ..engines import modbus_blocks"),
    ("shell", "from ..transports import ha_modbus"), ("engines", "import asyncio"), ("engines", "from ..shell import port"),
    ("engines", "from ..transports import collector"), ("engines", "async def f():\n    pass"),
    ("transports", "import homeassistant"), ("transports", "from .. import sensor"), ("transports", "import socket"),
], ids=lambda value: value if value in LANDS else value.splitlines()[-1].strip()[:40])
def test_the_rules_catch_each_kind_of_violation(ring: str, source: str) -> None:
    """Each forbidden import, call or statement is reported (a self-test of the rules above)."""
    tree = ast.parse(source)
    found = [why for _, module, names in imports(tree, [ring])
             if (why := import_problem([ring], module, names)) is not None] + code_problems([ring], tree)
    assert found, source


@pytest.mark.parametrize("ring, source", [
    ("core", "import json, hashlib, re, math\nfrom collections.abc import Mapping\nfrom urllib.parse import quote"),
    ("core", "from datetime import datetime\ndef f(w, tz):\n    return datetime.fromtimestamp(w, tz)"),
    ("core", "from typing import Protocol\nclass Port(Protocol):\n    async def transact(self) -> None: ..."),
    ("core", "def f(ctx):\n    return ctx.now"),
    ("shell", "import asyncio, logging, time, uuid, json, errno\nfrom pathlib import Path\nimport modbus_connection"),
    ("shell", "from ..core.effects import Port\nwith open('profiles.json') as f:\n    pass"),
    ("engines", "from ..core.engine import Engine\nfrom . import rtu"),
    ("transports", "import asyncio, inspect\nfrom ..engines.modbus_blocks import registers\nfrom ..shell.carrier import Carrier"),
], ids=["core-pure", "core-tz-aware", "core-protocol", "core-field-now", "shell-adds", "shell-core-and-files",
        "engines-core-and-own", "transports-shell-and-engines"])
def test_the_rules_allow_what_the_ring_may_use(ring: str, source: str) -> None:
    """What a ring may use passes (a self-test of the rules above)."""
    tree = ast.parse(source)
    found = [why for _, module, names in imports(tree, [ring])
             if (why := import_problem([ring], module, names)) is not None] + code_problems([ring], tree)
    assert not found, found


@pytest.mark.parametrize("folder", ["tests", "tools"])
def test_no_unavailable_libraries(folder: str) -> None:
    """No test or tool imports hypothesis, PIL or PyYAML."""
    found = [f"{rel(path)}:{line}: {module}"
             for path in py_files(ROOT / folder)
             for line, module, _ in imports(parse(path), [])
             if module.split(".")[0] in NEVER_IN_TESTS_OR_TOOLS]
    assert not found, "\n".join(found)
