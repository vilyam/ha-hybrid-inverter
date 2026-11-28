"""Fixtures for the scenarios on a real Home Assistant (pytest-homeassistant; CI only).

Without the plugin nothing here is collected. The patch targets are the dotted paths of the ``ha_port`` contract (its
module-level imports of the shared Modbus unit); the domain is spelled literally, so this file imports no module of the integration.
"""
from __future__ import annotations

import importlib.util
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

DOMAIN = "hybrid_inverter"
HA_PORT = "custom_components.hybrid_inverter.ha_port"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

if importlib.util.find_spec("pytest_homeassistant") is None:
    collect_ignore_glob = ["test_*.py"]
else:
    from modbus_connection.mock import MockModbusConnection
    from pytest_homeassistant.common import MockConfigEntry

    @pytest.fixture
    def mock_connection() -> MockModbusConnection:
        """An in-memory Modbus connection shared by every unit handle the integration gets."""
        return MockModbusConnection()

    @pytest.fixture
    def load_registers(mock_connection: MockModbusConnection) -> Callable[[str, int], None]:
        """Return a loader: load_registers(fixture_name, unit_id) fills that unit from tests/fixtures/<name>.json."""
        def _load(name: str, unit_id: int = 1) -> None:
            raw = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
            mock_connection.for_unit(unit_id).load_raw(raw)
        return _load

    @pytest.fixture
    def mock_get_unit(mock_connection: MockModbusConnection) -> Iterator[None]:
        """Patch ha_port.async_get_unit to hand out units of `mock_connection`."""
        with patch(f"{HA_PORT}.async_get_unit",
                   side_effect=lambda hass, entry, params, unit_id: mock_connection.for_unit(unit_id)):
            yield

    @pytest.fixture
    def mock_temporary_unit(mock_connection: MockModbusConnection) -> Iterator[None]:
        """Patch ha_port.async_get_temporary_unit (the flows' probe) to use `mock_connection`."""
        @asynccontextmanager
        async def _temporary(hass: Any, params: Any, unit_id: int) -> AsyncIterator[Any]:
            yield mock_connection.for_unit(unit_id)

        with patch(f"{HA_PORT}.async_get_temporary_unit", side_effect=_temporary):
            yield

    @pytest.fixture
    def entry_factory() -> Callable[..., MockConfigEntry]:
        """Return a factory of MockConfigEntry objects of our domain at version 1.1."""
        def _make(*, data: dict[str, Any], options: dict[str, Any], unique_id: str, title: str = "Inverter",
                  **kwargs: Any) -> MockConfigEntry:
            return MockConfigEntry(domain=DOMAIN, version=1, minor_version=1, data=data, options=options,
                                   unique_id=unique_id, title=title, **kwargs)
        return _make
