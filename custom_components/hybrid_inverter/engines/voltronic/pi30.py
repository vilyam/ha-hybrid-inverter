"""PI30, the Voltronic dialect whose QPI answers «PI30» (DEVELOPING §2.4); pure.

A request is its text, its CRC and a CR. A reply is «(», its fields split by spaces, its CRC and a CR, and it ends at
its first CR; a setter is answered «(ACK» or refused «(NAK». Numbers are decimals in engineering units («230.0»,
«02.7»), read by `num` at the scale of their value. A refusal counts with its CRC or without, as the vendor documents
print it both ways; a reply that does not start with «(» is none, such as a cable that wires TX to RX echoing the
request.
"""
from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from types import MappingProxyType

from ...core.effects import Request, Response
from ...core.engine import Frames, Garbled, Refused
from .crc import checked, checksum, fields, framed, lead
from .engine import Voltronic, dialect_schema
from .locations import NAK, Bits, Char, Count, Diff, Digits, Flag, Kind, Num, Query, Setter, Text, payload


class Pi30Frames(Frames):
    """PI30's frames; a unit has no address on the wire, so `unit` is not used."""

    def encode(self, request: Request, unit: int) -> bytes:
        text = payload(request).encode("ascii")
        return text + checksum(text) + b"\r"

    def size(self, received: bytes) -> int | None:
        end = received.find(b"\r", lead(received))
        return None if end < 0 else end + 1

    def decode(self, request: Request, unit: int, reply: bytes) -> Response:
        frame = framed(reply, self.size(reply))
        if frame.startswith(b"(NAK"):
            raise Refused(NAK)
        body = checked(frame)
        match request:
            case Setter():
                if body != b"(ACK":
                    raise Garbled("a setter answered other than (ACK")
                return None
            case Query():
                if not body.startswith(b"(") or body == b"(ACK":
                    raise Garbled("a query answered without its data")
                return fields(body[1:], " ")
        raise TypeError(f"no PI30 request: {request!r}")


PI30_KINDS: Mapping[str, Kind] = MappingProxyType({
    "num": Kind(partial(Num, decimal=True), ("index",)), "diff": Kind(partial(Diff, decimal=True), ("index", "index")),
    "count": Kind(Count), "text": Kind(Text, ("index",)), "digits": Kind(Digits, ("index",)),
    "char": Kind(Char, ("index",)), "bits": Kind(Bits, ("index", "[positions]")), "flag": Kind(Flag, ("letter",))})


class Pi30(Voltronic):
    """The PI30 engine."""

    kind = "pi30"
    schema = dialect_schema(PI30_KINDS)
    frames = Pi30Frames()
    kinds = PI30_KINDS
    # the factory reset, the erase of energy data and logs, the factory test, the all-in-one settings line of REVO
    # units, the output mode, the battery calibration, an undocumented save, the battery type, its cut-off, bulk and
    # float voltage, the equalization voltage and start, and the output frequency and voltage
    never = ("PF", "RTEY", "RTDL", "ATE", "PSET", "POPM", "BTA", "PSAVE", "PBT", "PSDV", "PCVV", "PBFT", "PBEQV",
             "PBEQA", "F", "V")
