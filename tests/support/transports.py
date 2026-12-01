"""The shipped registry for the suites: its engines and transports by kind, the transports by name, and the link
fields their diagnostics hide."""
from __future__ import annotations

from custom_components.hybrid_inverter.core.diagnostics import private_fields
from custom_components.hybrid_inverter.extensions import EXTENSIONS

ENGINES, TRANSPORTS = EXTENSIONS.engines, EXTENSIONS.transports
SERIAL, SERIAL_STREAM, USB_HID, RTU_OVER_TCP, MODBUS_TCP, COLLECTOR = (
    TRANSPORTS[kind] for kind in ("serial", "serial_stream", "usb_hid", "rtu_over_tcp", "modbus_tcp", "collector"))
PRIVATE = private_fields(TRANSPORTS.values())
