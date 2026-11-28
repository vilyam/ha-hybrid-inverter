"""INV16: every Home Assistant error the glue builds names `translation_domain=DOMAIN` and a `translation_key`.

The error classes are HA's well-known ones, every name the glue imports from `homeassistant.exceptions` (its
public names are all `HomeAssistantError` subclasses), the coordinator's `UpdateFailed`, and every glue class
derived from any of them. Catching an error is not building one.
"""
from __future__ import annotations

import ast

from . import call_name, glue_files, parse, rel

HA_ERRORS = frozenset({"HomeAssistantError", "ServiceValidationError", "IntegrationError", "PlatformNotReady",
                       "ConfigEntryError", "ConfigEntryNotReady", "ConfigEntryAuthFailed", "Unauthorized",
                       "UpdateFailed"})
ERROR_MODULES = frozenset({"homeassistant.exceptions"})


def imported_errors(tree: ast.Module) -> set[str]:
    """The names a module imports from `homeassistant.exceptions` (under their local names)."""
    return {alias.asname or alias.name for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in ERROR_MODULES
            for alias in node.names}


def error_classes(trees: list[ast.Module]) -> frozenset[str]:
    """The error classes plus every glue class derived from one of them (to a fixed point)."""
    names = set(HA_ERRORS).union(*(imported_errors(tree) for tree in trees))
    changed = True
    while changed:
        changed = False
        for tree in trees:
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name not in names and any(
                        (base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)) in names
                        for base in node.bases):
                    names.add(node.name)
                    changed = True
    return frozenset(names)


def _domain_ok(value: ast.AST) -> bool:
    return (isinstance(value, ast.Name) and value.id == "DOMAIN") or (
        isinstance(value, ast.Attribute) and value.attr == "DOMAIN")


def problems(tree: ast.Module, classes: frozenset[str]) -> list[tuple[int, str]]:
    """(line, why) for every error raised bare or built without translation_domain=DOMAIN and a translation_key."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and isinstance(node.exc, (ast.Name, ast.Attribute)) and (
                getattr(node.exc, "id", None) or getattr(node.exc, "attr", None)) in classes:
            found.append((node.lineno, "raised without a translation"))
        if not (isinstance(node, ast.Call) and call_name(node) in classes):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        if None in keywords:  # **kwargs: checked where they are built
            continue
        if not ("translation_key" in keywords and "translation_domain" in keywords
                and _domain_ok(keywords["translation_domain"])):
            found.append((node.lineno, f"{call_name(node)} without translation_domain=DOMAIN and translation_key"))
    return found


def test_errors_are_translated() -> None:
    """Every error call passes translation_domain=DOMAIN and translation_key; no error class is raised bare."""
    paths = glue_files()
    classes = error_classes([parse(path) for path in paths])
    found = [f"{rel(path)}:{line}: {why}" for path in paths for line, why in problems(parse(path), classes)]
    assert not found, "\n".join(found)
