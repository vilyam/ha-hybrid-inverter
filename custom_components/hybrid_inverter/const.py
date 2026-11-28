"""The integration's constants: its domain, platforms, Store key and repository (key names live in core/keys.py)."""
from __future__ import annotations

from .core.types import Platform

DOMAIN = "hybrid_inverter"
PLATFORMS: tuple[Platform, ...] = tuple(Platform)
STORE_KEY = f"{DOMAIN}.state.{{entry_id}}"
REPOSITORY = "vilyam/ha-hybrid-inverter"
