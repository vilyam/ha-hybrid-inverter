"""Modbus RTU frames for a collector link (DEVELOPING §7.8): CRC-16/MODBUS, our two requests and their replies.

A vendor Wi-Fi collector carries bare RTU with no transaction id and strictly one exchange at a time, so the reply to
a request is the next frame on the socket. `reply_length` says how long that frame is once its head is in; `read_reply`
and `write_reply` accept it only when it answers the request exactly. Anything else is an `RtuError`, and the caller
ends the session: a frame that does not answer the request cannot be attributed to any other.
"""
from __future__ import annotations

from collections.abc import Sequence

READ, WRITE = 0x03, 0x10              # the only functions we send (INV3)
_EXCEPTION = 0x80


class RtuError(ValueError):
    """A frame that does not answer our request: a bad CRC, another unit or function, or the wrong size."""


class RtuException(Exception):
    """The inverter answered our request with a Modbus exception response."""

    def __init__(self, code: int) -> None:
        """Keep the exception code."""
        super().__init__(f"exception code {code}")
        self.code = code


def crc16(data: bytes) -> int:
    """CRC-16/MODBUS (polynomial 0xA001 reflected, initial 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _framed(body: bytes) -> bytes:
    return body + crc16(body).to_bytes(2, "little")


def read_frame(unit: int, address: int, count: int) -> bytes:
    """FC03: read `count` holding registers from `address`."""
    return _framed(bytes((unit, READ)) + address.to_bytes(2, "big") + count.to_bytes(2, "big"))


def write_frame(unit: int, address: int, values: Sequence[int]) -> bytes:
    """FC16: write `values` to consecutive holding registers from `address`."""
    data = b"".join(value.to_bytes(2, "big") for value in values)
    return _framed(bytes((unit, WRITE)) + address.to_bytes(2, "big") + len(values).to_bytes(2, "big")
                   + bytes((len(data),)) + data)


def reply_length(head: bytes) -> int | None:
    """The whole length of the reply that starts with `head`, or None while too little of it is in."""
    if len(head) < 2:
        return None
    if head[1] & _EXCEPTION:
        return 5                                      # unit, function, code, CRC
    if head[1] == WRITE:
        return 8                                      # unit, function, address, count, CRC
    return None if len(head) < 3 else 5 + head[2]     # unit, function, byte count, data, CRC


def _checked(frame: bytes, unit: int, function: int) -> bytes:
    """The frame's body after the CRC, unit and function checks; an exception response raises RtuException."""
    if len(frame) < 5 or crc16(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
        raise RtuError("bad CRC")
    if frame[0] != unit:
        raise RtuError(f"unit {frame[0]} answered, {unit} was asked")
    if frame[1] == function | _EXCEPTION:
        raise RtuException(frame[2])
    if frame[1] != function:
        raise RtuError(f"function {frame[1]} answered, {function} was asked")
    return frame[2:-2]


def read_reply(frame: bytes, unit: int, count: int) -> list[int]:
    """The register words of an FC03 reply to a read of `count` registers."""
    body = _checked(frame, unit, READ)
    if body[0] != 2 * count or len(body) != 1 + 2 * count:
        raise RtuError(f"{body[0]} bytes answered, {2 * count} were asked")
    return [int.from_bytes(body[1 + 2 * i:3 + 2 * i], "big") for i in range(count)]


def write_reply(frame: bytes, unit: int, address: int, count: int) -> None:
    """Accept an FC16 reply only when it echoes the request's address and register count."""
    if _checked(frame, unit, WRITE) != address.to_bytes(2, "big") + count.to_bytes(2, "big"):
        raise RtuError("the reply echoes another write")
