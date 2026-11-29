"""The Modbus block engine: whole-block FC03 reads, one-register FC16 writes, the register codecs, and Modbus RTU
frames on a link that carries bytes.

A profile names every location by register (`registers.py`): a block reads its registers with one FC03 request, a
location turns its words into a raw (signed for s16, the high word first for u32, whatever the address order of the
two words) and writes one register with FC16. On a byte link its frames are Modbus RTU (`rtu.py`). Stateless:
`MODBUS_BLOCKS` is the one instance.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Any, cast

from ...core.effects import Request, Response
from ...core.engine import Engine, Frames, Garbled, Problem, Refused, Schema
from ...core.profile import Profile
from ...core.types import is_int
from . import rtu, rules
from .registers import SPAN, Codec, ReadRegisters, Reg, RegisterBlock, WriteRegisters, never_write


def _address(value: Any) -> bool:
    return is_int(value) and 0 <= value < SPAN


class RtuFrames(Frames):
    """Modbus RTU frames: FC03 and FC16 requests, and their replies checked against them (rtu.py)."""

    def encode(self, request: Request, unit: int) -> bytes:
        match request:
            case ReadRegisters(address, count):
                return rtu.read_frame(unit, address, count)
            case WriteRegisters(address, values):
                return rtu.write_frame(unit, address, list(values))
        raise TypeError(f"no Modbus request: {request!r}")

    def size(self, request: Request, received: bytes) -> int | None:
        return rtu.reply_length(received)

    def decode(self, request: Request, unit: int, reply: bytes) -> Response:
        try:
            match request:
                case ReadRegisters(_, count):
                    return tuple(rtu.read_reply(reply, unit, count))
                case WriteRegisters(address, values):
                    rtu.write_reply(reply, unit, address, len(values))
                    return None
        except rtu.RtuException as err:
            raise Refused(err.code) from err
        except rtu.RtuError as err:
            raise Garbled(str(err)) from err
        raise TypeError(f"no Modbus request: {request!r}")


class ModbusBlocks(Engine):
    """Modbus holding registers read as whole blocks (FC03) and written one register at a time (FC16)."""

    kind = "modbus_blocks"
    schema = Schema(block="start:int count:int", fields="never_write:[never]?",
                    objects=MappingProxyType({"never": "key:str ranges:[span] reason:str"}),
                    location="must be {u16|s16: n}, {u32: [high, low]} or {ascii: [start, words]} within 0-65535")
    block_type = RegisterBlock
    requests = frozenset({ReadRegisters, WriteRegisters})
    frames = RtuFrames()

    def location(self, value: Any) -> Reg | None:
        if not isinstance(value, dict) or len(value) != 1:
            return None
        (codec, spec), = value.items()
        pair = isinstance(spec, list) and len(spec) == 2 and all(map(_address, spec))
        if codec in ("u16", "s16") and _address(spec):
            return Reg(spec, Codec(codec))
        if codec == "u32" and pair and spec[0] != spec[1]:
            return Reg(spec[0], Codec.U32, low=spec[1])
        if codec == "ascii" and pair and 1 <= spec[1] <= SPAN - spec[0]:
            return Reg(spec[0], Codec.ASCII, spec[1])
        return None

    def unwritable(self, profile: Profile, document: Mapping[str, Any]) -> frozenset[str]:
        ranges = never_write(document)
        return frozenset(key for key, spec in profile.settings.items() if cast(Reg, spec.at).touches(ranges))

    def problems(self, profile: Profile, document: Mapping[str, Any]) -> Iterator[Problem]:
        return rules.problems(profile, document)


MODBUS_BLOCKS = ModbusBlocks()
