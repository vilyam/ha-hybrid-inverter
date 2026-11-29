"""The shipped transports by name, for the suites: the instances the composition root registers, and the link
fields their diagnostics hide."""
from __future__ import annotations

from custom_components.hybrid_inverter.core.diagnostics import private_fields
from custom_components.hybrid_inverter.extensions import TRANSPORTS

SERIAL, RTU_OVER_TCP, MODBUS_TCP, COLLECTOR = (TRANSPORTS[kind] for kind in
                                               ("serial", "rtu_over_tcp", "modbus_tcp", "collector"))
PRIVATE = private_fields(TRANSPORTS.values())
