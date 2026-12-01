"""The wire of a collector link (transports/collector/frame.py, DEVELOPING §7.8): the callback command, the framed
protocol's header, heartbeat and forward frames, and the tunnels tried for a unit."""
from __future__ import annotations

import pytest

from custom_components.hybrid_inverter.transports.collector import frame as wire


def test_the_callback_command_comes_with_each_line_end_in_turn() -> None:
    assert [wire.callback("192.168.1.5", 8899, n) for n in range(4)] == [
        b"set>server=192.168.1.5:8899;", b"set>server=192.168.1.5:8899;\r\n", b"set>server=192.168.1.5:8899;\n",
        b"set>server=192.168.1.5:8899;"]


def test_a_heartbeat_carries_the_utc_time_and_our_interval() -> None:
    expected = bytes.fromhex("ff00 0000 000a 01 01 1a0b1d110509 003c")
    assert wire.heartbeat(0xFF00, 60, (2026, 11, 29, 17, 5, 9)) == expected


def test_a_forward_frame_decodes_to_its_tunnel_and_payload() -> None:
    frame = wire.forward(7, (258, 0xFF), b"\x01\x03\x00\xc9\x00\x22\x94\x2d")
    found = wire.header(frame[:wire.HEADER])
    assert (found.tid, found.device_code, found.address, found.function) == (7, 258, 0xFF, wire.FORWARD)
    assert found.total == len(frame) and frame[wire.HEADER:] == b"\x01\x03\x00\xc9\x00\x22\x94\x2d"


@pytest.mark.parametrize("data", [
    bytes.fromhex("0001 0001 0001 01 01"),      # a total of 7 bytes, shorter than the header
    bytes.fromhex("0001 0001 0ffb 01 04"),      # 4097 bytes
    bytes.fromhex("0001 0001 0002 01 09"),      # an unknown function
    bytes.fromhex("0001 0001 0002 01"),         # seven bytes
])
def test_bytes_that_cannot_start_a_frame_are_refused(data: bytes) -> None:
    with pytest.raises(wire.FrameError):
        wire.header(data)


def test_a_frame_longer_than_the_protocol_allows_is_not_built() -> None:
    with pytest.raises(wire.FrameError):
        wire.forward(1, (1, 0xFF), bytes(wire.MAX_FRAME))


@pytest.mark.parametrize("payload, number", [(b"Q0123456789ABC\x00\x00", "Q0123456789ABC"), (b"\x01\x02", ""),
                                             (b"\x00", "")])
def test_the_product_number_is_printable_text_or_nothing(payload: bytes, number: str) -> None:
    assert wire.product_number(payload) == number


@pytest.mark.parametrize("reported, unit, routes", [
    (0, 1, ((1, 0xFF), (1, 1), (258, 0xFF), (258, 1), (2452, 0xFF), (2452, 1))),
    (1, 1, ((1, 0xFF), (1, 1), (258, 0xFF), (258, 1), (2452, 0xFF), (2452, 1))),
    (258, 1, ((1, 0xFF), (1, 1), (258, 0xFF), (258, 1), (2452, 0xFF), (2452, 1))),
    (2452, 1, ((2452, 0xFF), (2452, 1), (1, 0xFF), (1, 1), (258, 0xFF), (258, 1))),
    (2376, 3, ((2376, 0xFF), (2376, 3), (1, 0xFF), (1, 3), (258, 0xFF), (258, 3), (2452, 0xFF), (2452, 3))),
    (1, 0xFF, ((1, 0xFF), (258, 0xFF), (2452, 0xFF))),
])
def test_the_tunnels_tried_for_a_unit(reported: int, unit: int, routes: tuple[wire.Route, ...]) -> None:
    """The Modbus tunnel first for the codes seen with it, else after the reported code; the text tunnels (258,
    2452) not tried yet after both; each code on the collector's serial port before the unit's own address."""
    assert wire.routes(reported, unit) == routes
