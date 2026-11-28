"""INV11: no entity defines Home Assistant's add or remove hooks; events use _handle_coordinator_update.

The package's code names no hook at all, as an identifier or as a string: that covers a method, a class attribute
bound to a function and a setattr. Comments and docstrings may still mention them.
"""
from __future__ import annotations

from . import code_uses, package_files, rel

HOOKS = frozenset({"async_added_to_hass", "async_will_remove_from_hass", "async_prepare_to_add_to_hass"})


def test_no_lifecycle_hooks() -> None:
    """No code of the package names an entity lifecycle hook."""
    problems = [f"{rel(path)}:{line}: {name}" for path in package_files() for line, name in code_uses(path, HOOKS)]
    assert not problems, "\n".join(problems)
