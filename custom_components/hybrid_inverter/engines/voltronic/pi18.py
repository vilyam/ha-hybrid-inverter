"""PI18, the Voltronic dialect whose PI answers «18» (DEVELOPING §2.4); pure.

A request is «^P» (a query) or «^S» (a setter), the length of what follows in three digits, its text, its CRC and a
CR; the length is computed, so it counts the text, the CRC and the CR whatever a document's table prints. A data
reply is «^D», its length, its fields split by commas, its CRC and a CR; a setter is answered «^1» or refused «^0»,
each with a CRC and no length. Numbers are integers in fixed units («2300» is 230.0 V), read by `num` as they are.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from functools import partial
from types import MappingProxyType

from ...core.effects import Request, Response
from ...core.engine import Frames, Garbled, Refused
from .crc import checked, checksum, fields, framed, lead
from .engine import Voltronic, dialect_schema
from .locations import NAK, Code, Count, Diff, Flags, Kind, Num, Query, Setter, Sized, Sum, payload

_DATA = re.compile(rb"\^D([0-9]{3})")                   # a data reply's head and the length after it
_UNDECIDED = re.compile(rb"\^?|\^D[0-9]{0,2}")          # a head the next byte may still make one


class Pi18Frames(Frames):
    """PI18's frames; a unit has no address on the wire, so `unit` is not used."""

    def encode(self, request: Request, unit: int) -> bytes:
        text = payload(request)
        head = (b"^S" if isinstance(request, Setter) else b"^P") + f"{len(text) + 3:03d}{text}".encode("ascii")
        return head + checksum(head) + b"\r"

    def size(self, received: bytes) -> int | None:
        start = lead(received)
        head = received[start:start + 5]
        if head[:2] in (b"^0", b"^1"):
            return start + 5                            # an acknowledgement carries no length
        if (found := _DATA.fullmatch(head)) is not None:
            return start + 5 + int(found.group(1))
        if _UNDECIDED.fullmatch(head):
            return None
        end = received.find(b"\r", start)               # no PI18 frame: up to its CR, which decode refuses
        return None if end < 0 else end + 1

    def decode(self, request: Request, unit: int, reply: bytes) -> Response:
        body = checked(framed(reply, self.size(reply)))
        if body == b"^0":
            raise Refused(NAK)
        match request:
            case Setter():
                if body != b"^1":
                    raise Garbled("a setter answered other than ^1")
                return None
            case Query():
                if _DATA.match(body) is None:
                    raise Garbled("a query answered without its data")
                return fields(body[5:], ",")
        raise TypeError(f"no PI18 request: {request!r}")


PI18_KINDS: Mapping[str, Kind] = MappingProxyType({
    "num": Kind(partial(Num, decimal=False), ("index",)),
    "diff": Kind(partial(Diff, decimal=False), ("index", "index")),
    "sum": Kind(partial(Sum, decimal=False), ("[indices]",)), "count": Kind(Count), "sized": Kind(Sized, ("index",)),
    "code": Kind(Code, ("index",)), "flags": Kind(Flags, ("[indices]",))})


class Pi18(Voltronic):
    """The PI18 engine."""

    kind = "pi18"
    schema = dialect_schema(PI18_KINDS)
    frames = Pi18Frames()
    kinds = PI18_KINDS
    # the factory reset, the serial, the erase of energy data, the loads switched off, the output mode, the battery
    # type, its cut-off, bulk and float voltage, and the output frequency and voltage
    never = ("PF", "ID", "CLE", "LON", "POPM", "PBT", "PSDV", "MCHGV", "F", "V")
