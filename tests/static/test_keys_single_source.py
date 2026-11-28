"""The entry-data and option key names are spelled only in core/keys.py, and the Store's only in core/persist.py.

The key strings are common words ("port", "grid"), so a literal is flagged only where it is used as one of those
keys: an index or `get`/`pop`/`setdefault`/`in` on `.data`, `.options` or a variable named like entry data or
options; a dict literal passed as `data=`, `options=` or `data_updates=`; a dict literal with two or more such
keys; a form marker `Required("…")` / `Optional("…")`. A Home Assistant constant (`homeassistant.const`, such as
`CONF_PORT`) used as a key of entry data, options or a form is a second spelling and is flagged too (only in an
index, a lookup, a form marker or a `data=` / `options=` / `data_updates=` mapping). The glue and the shell treat
the persisted state as opaque and never index it or build it.
"""
from __future__ import annotations

import ast
from pathlib import Path

from . import PACKAGE, glue_files, package_files, parse, py_files, rel

KEYS_FILE = PACKAGE / "core" / "keys.py"
STORE_FILE = PACKAGE / "core" / "persist.py"     # the Store's key names
RECEIVER_NAMES = frozenset({"data", "options", "stored", "user_input", "entry_data", "entry_options"})
RECEIVER_ATTRS = frozenset({"data", "options"})
MAPPING_KEYWORDS = frozenset({"data", "options", "data_updates"})
LOOKUPS = frozenset({"get", "pop", "setdefault"})
HA_CONST = "homeassistant.const"
HA_KEY = "<homeassistant.const>"          # what a Home Assistant constant used as a key is reported as


def key_names(prefixes: tuple[str, ...], source: Path = KEYS_FILE) -> frozenset[str]:
    """The string values of the module-level constants of `source` whose names start with `prefixes`."""
    names = set()
    for node in parse(source).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = getattr(node, "value", None)
        if (isinstance(value, ast.Constant) and isinstance(value.value, str)
                and any(isinstance(t, ast.Name) and t.id.startswith(prefixes) for t in targets)):
            names.add(value.value)
    return frozenset(names)


def ha_constants(tree: ast.Module) -> tuple[frozenset[str], frozenset[str]]:
    """The local names bound to `homeassistant.const` names, and the local names of the module itself."""
    names, modules = set(), {HA_CONST}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == HA_CONST:
                names |= {alias.asname or alias.name for alias in node.names}
            elif node.module == "homeassistant":
                modules |= {alias.asname or alias.name for alias in node.names if alias.name == "const"}
        elif isinstance(node, ast.Import):
            modules |= {alias.asname for alias in node.names if alias.name == HA_CONST and alias.asname}
    return frozenset(names), frozenset(modules)


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (base := _dotted(node.value)) is not None:
        return f"{base}.{node.attr}"
    return None


def _key(node: ast.AST | None, ha: tuple[frozenset[str], frozenset[str]]) -> str | None:
    """A key literal's text, HA_KEY for a Home Assistant constant, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in ha[0]:
        return HA_KEY
    if isinstance(node, ast.Attribute) and _dotted(node.value) in ha[1]:
        return HA_KEY
    return None


def _receiver(node: ast.AST, any_receiver: bool) -> bool:
    return any_receiver or (isinstance(node, ast.Name) and node.id in RECEIVER_NAMES) or (
        isinstance(node, ast.Attribute) and node.attr in RECEIVER_ATTRS)


def spelled(path: Path, keys: frozenset[str], *, any_receiver: bool = False, ha_keys: bool = False) -> list[str]:
    """Every place in `path` where a literal of `keys` (or, with `ha_keys`, a Home Assistant constant) is a key."""
    tree = parse(path)
    ha = ha_constants(tree) if ha_keys else (frozenset(), frozenset())
    wanted = keys | {HA_KEY} if ha_keys else keys
    found: list[tuple[int, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _receiver(node.value, any_receiver):
            found.append((node.lineno, _key(node.slice, ha)))
        elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops) \
                and any(_receiver(c, any_receiver) for c in node.comparators):
            found.append((node.lineno, _key(node.left, ha)))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in LOOKUPS and node.args \
                    and _receiver(func.value, any_receiver):
                found.append((node.lineno, _key(node.args[0], ha)))
            if isinstance(func, (ast.Name, ast.Attribute)) and getattr(func, "id", getattr(func, "attr", "")) in (
                    "Required", "Optional") and node.args:
                found.append((node.lineno, _key(node.args[0], ha)))
            for keyword in node.keywords:
                if keyword.arg in MAPPING_KEYWORDS and isinstance(keyword.value, ast.Dict):
                    found += [(node.lineno, _key(key, ha)) for key in keyword.value.keys]
        elif isinstance(node, ast.Dict):  # only literals: HA constants key many dicts that are not entry data
            literals = [(node.lineno, _key(key, (frozenset(), frozenset()))) for key in node.keys]
            if any_receiver or sum(1 for _, text in literals if text in keys) >= 2:
                found += literals
    return [f"{rel(path)}:{line}: {text!r}" for line, text in sorted(set(found), key=str) if text in wanted]


def test_entry_and_option_keys() -> None:
    """No module but core/keys.py spells an entry-data or option key, and none uses an HA constant as one."""
    keys = key_names(("DATA_", "OPT_"))
    assert keys, "core/keys.py defines no DATA_ or OPT_ constants"
    problems = [problem for path in package_files() if path != KEYS_FILE
                for problem in spelled(path, keys, ha_keys=True)]
    assert not problems, "\n".join(problems)


def test_store_keys_stay_opaque() -> None:
    """The glue and the shell never index or build the persisted state by its key names."""
    keys = key_names(("STORE_",), STORE_FILE)
    assert keys, "core/persist.py defines no STORE_ constants"
    paths = [*glue_files(), *py_files(PACKAGE / "shell")]
    problems = [problem for path in paths for problem in spelled(path, keys, any_receiver=True)]
    assert not problems, "\n".join(problems)
