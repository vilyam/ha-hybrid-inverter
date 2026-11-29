"""The RTU frames of a collector link (engines/modbus_blocks/rtu.py, DEVELOPING §7.8): our two requests, the reply lengths and the checks
that let a reply through only when it answers the request."""
from __future__ import annotations

import pytest

from custom_components.hybrid_inverter.engines.modbus_blocks import rtu


def _reply(body: bytes) -> bytes:
    return body + rtu.crc16(body).to_bytes(2, "little")


def test_the_crc_of_the_standard_example() -> None:
    """01 03 00 00 00 01 carries the CRC bytes 84 0A."""
    assert rtu.read_frame(1, 0, 1) == bytes.fromhex("010300000001840a")


def test_the_requests_are_fc03_and_fc16() -> None:
    assert rtu.read_frame(1, 201, 34)[:6] == bytes.fromhex("010300c90022")
    write = rtu.write_frame(1, 320, [2, 0x1234])
    assert write[:-2] == bytes.fromhex("0110014000020400021234")
    assert rtu.crc16(write[:-2]).to_bytes(2, "little") == write[-2:]


@pytest.mark.parametrize("head, length", [
    (b"\x01", None), (b"\x01\x03", None), (b"\x01\x03\x04", 9), (b"\x01\x10", 8), (b"\x01\x83", 5)])
def test_the_reply_length_follows_the_head(head: bytes, length: int | None) -> None:
    assert rtu.reply_length(head) == length


def test_a_read_reply_gives_the_words() -> None:
    assert rtu.read_reply(_reply(bytes.fromhex("010304000a1234")), 1, 2) == [10, 0x1234]


def test_a_write_reply_must_echo_the_request() -> None:
    rtu.write_reply(_reply(bytes.fromhex("011001400002")), 1, 320, 2)
    with pytest.raises(rtu.RtuError):
        rtu.write_reply(_reply(bytes.fromhex("011001410002")), 1, 320, 2)


def test_an_exception_reply_carries_its_code() -> None:
    with pytest.raises(rtu.RtuException) as raised:
        rtu.read_reply(_reply(bytes.fromhex("018302")), 1, 2)
    assert raised.value.code == 2


@pytest.mark.parametrize("frame", [
    bytes.fromhex("010304000a1234") + b"\x00\x00",           # a bad CRC
    _reply(bytes.fromhex("020304000a1234")),                 # another unit answered
    _reply(bytes.fromhex("010404000a1234")),                 # another function answered
    _reply(bytes.fromhex("0103020001")),                     # fewer words than asked
])
def test_a_reply_that_does_not_answer_the_request_is_refused(frame: bytes) -> None:
    with pytest.raises(rtu.RtuError):
        rtu.read_reply(frame, 1, 2)
