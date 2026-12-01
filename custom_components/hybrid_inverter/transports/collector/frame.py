"""The wire of a vendor Wi-Fi collector (DEVELOPING §7.8), apart from the engine's frames it carries.

Both protocols a collector may speak are re-pointed by one UDP command, `callback`. The framed one wraps every
packet in an eight-byte big-endian header: transaction id u16, device code u16, wire length u16 (the total length
minus 6), address u8, function u8. Function 1 is the heartbeat (we send the UTC time and our interval; the
collector answers with its product number and a device code), 2 and 3 manage the collector, and 4 forwards a
payload, an engine's frame (Modbus RTU, or a text protocol's), through a tunnel named by (device code, address);
its answer comes back under the same transaction id, so a late answer is told apart from the next one's.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

HEADER = 8
MAX_FRAME = 4096
HEARTBEAT, QUERY, SET, FORWARD = 1, 2, 3, 4
_FUNCTIONS = frozenset({HEARTBEAT, QUERY, SET, FORWARD})
_WIRE_OFFSET = 6
_CALLBACK_ENDS = (b"", b"\r\n", b"\n")      # collector firmware differs in the line end it expects

type Route = tuple[int, int]                # (device code, address) of a forwarding tunnel
UART = 0xFF                                 # the address of the collector's own serial port
_MODBUS_TUNNEL = 1                          # the device code of a Modbus tunnel to that port
_TUNNEL_REPORTS = (1, 258)                  # heartbeat device codes of collectors seen tunnelling Modbus
_TEXT_TUNNELS = (258, 2452)                 # device codes of tunnels seen carrying a text protocol (PI30, PI18)


class FrameError(ValueError):
    """Eight bytes that are not a header of the framed protocol: a length out of range or an unknown function."""


@dataclass(frozen=True, slots=True)
class Header:
    """One decoded header."""

    tid: int
    device_code: int
    total: int                 # header plus payload, in bytes
    address: int
    function: int

    @property
    def payload_length(self) -> int:
        return self.total - HEADER


def callback(address: str, port: int, variant: int) -> bytes:
    """The UDP command that points a collector at `address`:`port`; `variant` picks the line end."""
    return f"set>server={address}:{port};".encode("ascii") + _CALLBACK_ENDS[variant % len(_CALLBACK_ENDS)]


def callbacks(address: str, port: int) -> tuple[bytes, ...]:
    """The callback command in every line end, in the order `callback` tries them."""
    return tuple(callback(address, port, variant) for variant in range(len(_CALLBACK_ENDS)))


def _frame(tid: int, device_code: int, address: int, function: int, payload: bytes) -> bytes:
    total = HEADER + len(payload)
    if total > MAX_FRAME:
        raise FrameError(f"a frame of {total} bytes is longer than {MAX_FRAME}")
    return struct.pack(">HHHBB", tid & 0xFFFF, device_code, total - _WIRE_OFFSET, address, function) + payload


def heartbeat(tid: int, interval_s: int, utc: tuple[int, int, int, int, int, int]) -> bytes:
    """A heartbeat: the UTC time (year, month, day, hour, minute, second) and our interval in seconds."""
    year, month, day, hour, minute, second = utc
    return _frame(tid, 0, 1, HEARTBEAT,
                  bytes(((year - 2000) & 0xFF, month, day, hour, minute, second)) + struct.pack(">H", interval_s))


def forward(tid: int, route: Route, payload: bytes) -> bytes:
    """A payload for the device at the end of the tunnel `route`."""
    device_code, address = route
    return _frame(tid, device_code, address, FORWARD, payload)


def header(data: bytes) -> Header:
    """Decode a header; FrameError when it cannot start a frame of the protocol."""
    if len(data) != HEADER:
        raise FrameError(f"a header has {HEADER} bytes, not {len(data)}")
    tid, device_code, wire, address, function = struct.unpack(">HHHBB", data)
    found = Header(tid, device_code, wire + _WIRE_OFFSET, address, function)
    if not HEADER <= found.total <= MAX_FRAME or function not in _FUNCTIONS:
        raise FrameError(f"function {function}, {found.total} bytes")
    return found


def product_number(payload: bytes) -> str:
    """The product number in a heartbeat answer, or "" when it is not printable text."""
    raw = payload.rstrip(b"\x00 ")
    return raw.decode("ascii") if raw and all(0x20 <= byte <= 0x7E for byte in raw) else ""


def routes(reported: int, unit: int) -> tuple[Route, ...]:
    """The tunnels worth trying for unit `unit`, likeliest first. The device code a collector reports in its heartbeat
    names its tunnel only sometimes: the Modbus tunnel goes first for the codes seen with it and after the reported
    code for any other; the text tunnels not tried yet follow, so a Modbus unit reaches its tunnel as early as without
    them. Each code is tried on the collector's serial port before the unit's own address."""
    codes = [_MODBUS_TUNNEL] if reported in _TUNNEL_REPORTS else []
    codes += [reported] if 0 < reported <= 0xFFFF else []
    codes += [_MODBUS_TUNNEL, *_TEXT_TUNNELS]
    return tuple((code, address) for code in dict.fromkeys(codes) for address in dict.fromkeys((UART, unit)))
