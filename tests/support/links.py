"""Links for the suites: each shipped transport's link with the families' usual settings, the unit first; a keyword
overrides a field. A link itself has no defaults: production builds it whole, from the entry data or the form."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.transports.collector import CollectorLink
from custom_components.hybrid_inverter.transports.ha_modbus import ModbusTcpLink, RtuOverTcpLink, SerialLink


def serial_link(device_id: int = 1, *, port: str = "/dev/ttyUSB0", baudrate: int = 9600, bytesize: int = 8,
                parity: str = "N", stopbits: int = 1) -> SerialLink:
    return SerialLink(port=port, baudrate=baudrate, device_id=device_id, bytesize=bytesize, parity=parity,
                      stopbits=stopbits)


def rtu_over_tcp_link(device_id: int = 1, *, host: str = "converter.local", tcp_port: int = 8899) -> RtuOverTcpLink:
    return RtuOverTcpLink(host=host, tcp_port=tcp_port, device_id=device_id)


def modbus_tcp_link(device_id: int = 1, *, host: str = "gateway.local", tcp_port: int = 502) -> ModbusTcpLink:
    return ModbusTcpLink(host=host, tcp_port=tcp_port, device_id=device_id)


def collector_link(device_id: int = 1, *, tcp_port: int = 8899, host: str | None = None) -> CollectorLink:
    return CollectorLink(tcp_port=tcp_port, host=host, device_id=device_id)


LINKS: dict[str, Callable[..., Link]] = {"serial": serial_link, "rtu_over_tcp": rtu_over_tcp_link,
                                         "modbus_tcp": modbus_tcp_link, "collector": collector_link}


def link_of(kind: str, device_id: int = 1, **given: Any) -> Link:
    """The usual link of a transport kind."""
    return LINKS[kind](device_id, **given)
