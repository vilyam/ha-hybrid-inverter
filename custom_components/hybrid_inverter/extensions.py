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
from .engines.voltronic import PI18, PI30
from .transports.collector import Collector
from .transports.ha_modbus import ModbusTcp, RtuOverTcp, Serial
from .transports.serial_stream import SerialStream
from .transports.usb_hid import UsbHid

if TYPE_CHECKING:
    from .shell.connect import Connector

EXTENSIONS: Extensions[Connector[Any]] = Extensions.of(
    engines=(MODBUS_BLOCKS, PI30, PI18),
    transports=(Serial(), SerialStream(), UsbHid(), RtuOverTcp(), ModbusTcp(), Collector()))
