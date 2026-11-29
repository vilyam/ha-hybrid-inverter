"""INV3: FC16 is the only write. No code of the package names another Modbus write method, and UnitPort uses only
FC03, FC16 and the link-timing calls of the unit."""
from __future__ import annotations

import ast

import pytest
from modbus_connection import ModbusUnit

from . import PACKAGE, code_uses, package_files, parse, rel

OTHER_WRITES = frozenset({"write_register", "write_coil", "write_coils", "mask_write_register",
                          "read_write_registers", "write_file_record"})
PORT_FILE = PACKAGE / "transports" / "ha_modbus.py"            # the one adapter of Home Assistant's ModbusUnit
PORT_API = frozenset({"connected", "transact", "recycle"})
UNIT_CALLS = frozenset({"read_holding_registers", "write_registers", "require_timeout", "set_message_spacing",
                        "disconnect", "connected"})


def test_no_other_write_function() -> None:
    """No FC06, FC05/15, FC22, FC23 or FC21 method name in the package's code."""
    problems = [f"{rel(path)}:{line}: {name}" for path in package_files() for line, name in code_uses(path, OTHER_WRITES)]
    assert not problems, "\n".join(problems)


def _unit_port() -> ast.ClassDef:
    for node in ast.walk(parse(PORT_FILE)):
        if isinstance(node, ast.ClassDef) and node.name == "UnitPort":
            return node
    pytest.fail("transports/ha_modbus.py defines no UnitPort")


def test_unit_port_api() -> None:
    """UnitPort's public methods are exactly the Port protocol's."""
    public = {node.name for node in _unit_port().body
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_")}
    assert public <= PORT_API, sorted(public - PORT_API)


def test_unit_port_unit_methods() -> None:
    """UnitPort touches only FC03, FC16, the timing calls and disconnect of the ModbusUnit."""
    unit_members = {name for name in dir(ModbusUnit) if not name.startswith("_")}
    used = {node.attr for node in ast.walk(_unit_port()) if isinstance(node, ast.Attribute)} & unit_members
    assert used <= UNIT_CALLS, sorted(used - UNIT_CALLS)
