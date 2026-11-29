"""The composition root (DEVELOPING §2.4): the engines and the transports this integration ships, registered once.

Nothing else names a concrete engine or transport: the glue hands `EXTENSIONS` to the core, the shell and the
flows, which find each by its kind. A new protocol or a new way to reach an inverter is a new class under
`engines/` or `transports/`, listed here; the setup menu shows the transports in this order. This module imports
no Home Assistant code, so the pure suites and the tools use it as they are.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .core.extensions import Extensions
from .engines.modbus_blocks import MODBUS_BLOCKS
from .transports.collector import Collector
from .transports.ha_modbus import ModbusTcp, RtuOverTcp, Serial

if TYPE_CHECKING:
    from .shell.connect import Connector

EXTENSIONS: Extensions[Connector[Any]] = Extensions.of(
    engines=(MODBUS_BLOCKS,), transports=(Serial(), RtuOverTcp(), ModbusTcp(), Collector()))
ENGINES = EXTENSIONS.engines
TRANSPORTS = EXTENSIONS.transports
