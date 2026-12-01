"""Links for the suites: each shipped transport's link with the families' usual settings, the unit first; a keyword
overrides a field. A link itself has no defaults: production builds it whole, from the entry data or the form."""
from __future__ import annotations

from collections.abc import Callable

from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.transports.collector import CollectorLink
from custom_components.hybrid_inverter.transports.ha_modbus import ModbusTcpLink, RtuOverTcpLink, SerialLink
from custom_components.hybrid_inverter.transports.serial_stream import StreamLink
from custom_components.hybrid_inverter.transports.usb_hid import HidLink


def serial_link(device_id: int = 1, *, port: str = "/dev/ttyUSB0", baudrate: int = 9600, bytesize: int = 8,
                parity: str = "N", stopbits: int = 1) -> SerialLink:
    return SerialLink(port=port, baudrate=baudrate, device_id=device_id, bytesize=bytesize, parity=parity,
                      stopbits=stopbits)


def serial_stream_link(*, port: str = "/dev/ttyUSB0", baudrate: int = 2400, bytesize: int = 8, parity: str = "N",
                       stopbits: int = 1) -> StreamLink:
    return StreamLink(port=port, baudrate=baudrate, bytesize=bytesize, parity=parity, stopbits=stopbits)


def usb_hid_link(*, port: str = "/dev/hidraw0") -> HidLink:
    return HidLink(port=port)


def rtu_over_tcp_link(device_id: int = 1, *, host: str = "converter.local", tcp_port: int = 8899) -> RtuOverTcpLink:
    return RtuOverTcpLink(host=host, tcp_port=tcp_port, device_id=device_id)


def modbus_tcp_link(device_id: int = 1, *, host: str = "gateway.local", tcp_port: int = 502) -> ModbusTcpLink:
    return ModbusTcpLink(host=host, tcp_port=tcp_port, device_id=device_id)


COLLECTOR_HOST = "192.0.2.10"                    # a documentation address (RFC 5737)


def collector_link(device_id: int = 1, *, tcp_port: int = 8899, host: str = COLLECTOR_HOST) -> CollectorLink:
    return CollectorLink(tcp_port=tcp_port, host=host, device_id=device_id)


LINKS: dict[str, Callable[..., Link]] = {"serial": serial_link, "serial_stream": serial_stream_link,
                                         "usb_hid": usb_hid_link, "rtu_over_tcp": rtu_over_tcp_link,
                                         "modbus_tcp": modbus_tcp_link, "collector": collector_link}
