"""Install Home Assistant stub modules for the glue tests and load the real integration package.

The stub files (``tests/glue/stubs_kernel.py``, then ``tests/glue/stubs_runtime.py`` and
``tests/glue/stubs_flows.py``) each export ``MODULES``, a tuple of modules built with ``module()``.
``tests/glue/conftest.py`` installs them in that order, only without a real Home Assistant, and then loads the real
package. A missing stub file or module fails at collection; nothing here skips.
"""
from __future__ import annotations

import importlib.machinery
import importlib.metadata
import importlib.util
import sys
import types
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "custom_components.hybrid_inverter"
PACKAGE_DIR = ROOT / "custom_components" / "hybrid_inverter"

_defined: dict[str, str] = {}   # module name → the stub file (origin) that defined it
_implicit: set[str] = set()     # parent packages created by install() without a definition
_origins: set[str] = set()      # the stub files installed so far ("kernel", "runtime", "flows")


class StubConflict(RuntimeError):
    """A module is defined by two stub files, or a stub would shadow a real module."""


def real_homeassistant() -> bool:
    """Return True when a real Home Assistant distribution is installed."""
    try:
        importlib.metadata.distribution("homeassistant")
    except importlib.metadata.PackageNotFoundError:
        return False
    return True


def module(name: str, /, **attrs: object) -> types.ModuleType:
    """Build a stub module named `name` whose namespace holds `attrs`."""
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    return mod


def _ensure_package(name: str) -> types.ModuleType:
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        _implicit.add(name)
    if not hasattr(mod, "__path__"):
        mod.__path__ = []
        mod.__spec__ = importlib.machinery.ModuleSpec(name, None, is_package=True)
    return mod


def install(modules: Iterable[types.ModuleType], *, origin: str) -> None:
    """Put stub modules into sys.modules, creating missing parent packages; refuse a module defined twice."""
    for mod in modules:
        name = mod.__name__
        if name in _defined:
            raise StubConflict(f"{name} is defined by {_defined[name]} and again by {origin}")
        if name in sys.modules and name not in _implicit:
            raise StubConflict(f"{name} is already imported; a stub must not shadow it ({origin})")
        previous = sys.modules.get(name)
        if previous is not None:  # an implicit parent: keep the children bound to it
            for key, value in vars(previous).items():
                if isinstance(value, types.ModuleType) and value.__name__ == f"{name}.{key}":
                    setattr(mod, key, value)
            if not hasattr(mod, "__path__"):
                mod.__path__ = []
            _implicit.discard(name)
        if getattr(mod, "__spec__", None) is None:
            mod.__spec__ = importlib.machinery.ModuleSpec(name, None, is_package=hasattr(mod, "__path__"))
        sys.modules[name] = mod
        _defined[name] = origin
        parts = name.split(".")
        for depth in range(1, len(parts)):  # bind every level to its parent package
            child = mod if depth + 1 == len(parts) else _ensure_package(".".join(parts[: depth + 1]))
            setattr(_ensure_package(".".join(parts[:depth])), parts[depth], child)
    _origins.add(origin)


def installed(origin: str) -> bool:
    """Return True when the stub file `origin` ("kernel", "runtime", "flows") has been installed."""
    return origin in _origins


def load_real_package() -> types.ModuleType:
    """Replace the bare package that tests/conftest.py registered with the real one (its __init__.py runs)."""
    current = sys.modules.get(PACKAGE)
    if current is not None and getattr(current, "__file__", None):
        return current
    init = PACKAGE_DIR / "__init__.py"
    if not init.is_file():
        raise ModuleNotFoundError(f"No module named {PACKAGE!r} (no __init__.py)", name=PACKAGE)
    spec = importlib.util.spec_from_file_location(PACKAGE, init, submodule_search_locations=[str(PACKAGE_DIR)])
    assert spec is not None and spec.loader is not None
    real = importlib.util.module_from_spec(spec)
    for key, value in list(sys.modules.items()):  # submodules imported under the bare package stay valid
        parent, _, child = key.rpartition(".")
        if parent == PACKAGE:
            setattr(real, child, value)
    sys.modules[PACKAGE] = real
    try:
        spec.loader.exec_module(real)
    except BaseException:
        if current is None:
            del sys.modules[PACKAGE]
        else:
            sys.modules[PACKAGE] = current
        raise
    if (namespace := sys.modules.get("custom_components")) is not None:
        setattr(namespace, "hybrid_inverter", real)
    return real

