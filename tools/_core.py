"""The one bootstrap of the tools that import the pure core: put the repository on sys.path and register the
integration package without running its Home Assistant ``__init__.py``.

A tool imports it only when it runs as a script (``python tools/<tool>.py`` puts this folder on sys.path):

    if __name__ == "__main__":
        from _core import bootstrap
        bootstrap()
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "custom_components.hybrid_inverter"


def bootstrap() -> None:
    """Make ``custom_components.hybrid_inverter.core`` importable without Home Assistant."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if PACKAGE not in sys.modules:
        package = types.ModuleType(PACKAGE)
        package.__path__ = [str(ROOT / "custom_components" / "hybrid_inverter")]
        sys.modules[PACKAGE] = package
