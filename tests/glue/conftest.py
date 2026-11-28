"""Install the Home Assistant stubs for the glue tests and load the real package, at import time and only without
a real Home Assistant.

``stubs_kernel.py``, ``stubs_runtime.py`` and ``stubs_flows.py`` of this directory go in that order; each
exports ``MODULES``. The integration's own ``__init__.py`` then replaces the bare package of
``tests/conftest.py``. With a real Home Assistant nothing here is collected: ``tests/ha`` runs the same scenario tables
on it.
"""
from __future__ import annotations

import importlib

from tests.support import stubkit

if stubkit.real_homeassistant():
    collect_ignore_glob = ["test_*.py"]
elif not stubkit.installed("kernel"):
    for _name in ("kernel", "runtime", "flows"):
        stubkit.install(importlib.import_module(f"tests.glue.stubs_{_name}").MODULES, origin=_name)
    stubkit.load_real_package()
