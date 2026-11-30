"""The envelope both Voltronic dialects share (DEVELOPING §7.8): CRC-16/XMODEM with the vendor's escape, where a frame
starts and ends in what a link hands over, its CRC check and its fields; pure.

A frame is its text, two CRC bytes and a CR. The CRC is CRC-16/XMODEM (polynomial 0x1021, initial 0, high byte
first), and each of its bytes that equals "(", CR or LF is sent plus one, so the CRC never looks like a frame's start
or end. Some implementations send the raw CRC, some also bump a 0x00 byte; a reply is accepted in any of the three
forms, since the vendor's own CRC code is not published.
"""
from __future__ import annotations

import binascii

from ...core.engine import Garbled

_ESCAPED = frozenset(b"(\r\n")
_LEAD = b"\r\n"                         # what a previous reply leaves behind it, or a framed collector ahead of one


def _crc(data: bytes) -> bytes:
    return binascii.crc_hqx(data, 0).to_bytes(2, "big")


def _bumped(crc: bytes, escaped: frozenset[int]) -> bytes:
    return bytes(byte + 1 if byte in escaped else byte for byte in crc)


def checksum(data: bytes) -> bytes:
    """The two CRC bytes sent after `data`: each one equal to "(", CR or LF plus one."""
    return _bumped(_crc(data), _ESCAPED)


def valid(body: bytes, crc: bytes) -> bool:
    """Whether `crc` is the CRC of `body` as a unit may send it: escaped, raw, or with a 0x00 byte bumped as well."""
    raw = _crc(body)
    return crc in (_bumped(raw, _ESCAPED), raw, _bumped(raw, _ESCAPED | {0}))


def lead(received: bytes) -> int:
    """Where a frame starts in the bytes received: after the CR and LF bytes ahead of it."""
    return len(received) - len(received.lstrip(_LEAD))


def framed(reply: bytes, end: int | None) -> bytes:
    """The frame a whole reply holds, from `lead` to `end`, where its dialect's `size` ends it; the bytes after it (a
    framed collector's trailing LF) are ignored. Garbled when the reply ends before the frame does."""
    if end is None or end > len(reply):
        raise Garbled("the reply ends before its frame")
    return reply[lead(reply):end]


def checked(frame: bytes) -> bytes:
    """A frame's body, what its CRC covers, when the frame ends with a valid CRC and a CR; Garbled otherwise."""
    if len(frame) < 3 or frame[-1:] != b"\r" or not valid(frame[:-3], frame[-3:-1]):
        raise Garbled("a frame without a valid CRC")
    return frame[:-3]


def fields(data: bytes, separator: str) -> tuple[str, ...]:
    """A reply's fields: its text split at `separator`; Garbled for a byte that is no ASCII."""
    try:
        return tuple(data.decode("ascii").split(separator))
    except UnicodeDecodeError as err:
        raise Garbled("a reply byte that is no ASCII") from err
