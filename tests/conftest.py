"""Root test configuration: the pure suites import the package without running its Home Assistant glue.

Importing ``custom_components.hybrid_inverter.core`` would execute the package ``__init__.py``, which imports
Home Assistant. When no ``homeassistant`` distribution is installed, the package is registered here as a bare
module whose ``__path__`` is the source folder, so ``core`` and ``shell`` import on any Python. The glue tests
load the real package later (``tests/support/stubkit.load_real_package``). With a real Home Assistant nothing
is changed. This file imports nothing from Home Assistant.
"""
from __future__ import annotations

import importlib
import importlib.machinery
import sys
import types

import pytest

from tests.support.stubkit import PACKAGE, PACKAGE_DIR, real_homeassistant

if not real_homeassistant() and PACKAGE not in sys.modules:
    _bare = types.ModuleType(PACKAGE, "The integration package, registered without running its __init__.py.")
    _bare.__path__ = [str(PACKAGE_DIR)]
    _bare.__package__ = PACKAGE
    _bare.__spec__ = importlib.machinery.ModuleSpec(PACKAGE, None, is_package=True)
    _bare.__spec__.submodule_search_locations = [str(PACKAGE_DIR)]
    sys.modules[PACKAGE] = _bare
    setattr(importlib.import_module("custom_components"), "hybrid_inverter", _bare)


@pytest.fixture(autouse=True)
def _wire_loopback(request: pytest.FixtureRequest) -> None:
    """A test marked `wire` talks TCP on 127.0.0.1: allow it under Home Assistant's test plugin, which blocks sockets."""
    if request.node.get_closest_marker("wire") is None:
        return
    try:
        request.getfixturevalue("socket_enabled")
    except pytest.FixtureLookupError:
        pass  # no socket blocker is installed: the core suites
