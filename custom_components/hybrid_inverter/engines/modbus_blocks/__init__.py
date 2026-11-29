"""The Modbus block engine: whole-block FC03 plans, block canaries, register decoding and one-word FC16 writes.

A profile names every location by register; the engine turns block replies into raw integers (the codec), raws into
engineering values (raw x scale, or an enum slug), and settings into one-register FC16 requests. Raws are signed
for s16 and joined high word first for u32, whatever the address order of the two words. On a link that carries
bytes its frames are Modbus RTU (`rtu.py`). Stateless: `MODBUS_BLOCKS` is the one instance.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from types import MappingProxyType
from typing import Any

from ...core.effects import Decoded, PlannedRequest, Request, Response
from ...core.engine import Engine, Frames, Garbled, Location, Problem, Refused, Schema, channel_value
from ...core.expr import Pred, evaluate
from ...core.profile import Block, Profile
from ...core.types import Cadence
from . import rtu, rules
from .registers import Codec, ReadRegisters, Reg, RegisterBlock, RegisterSpecifics, WriteRegisters, location_raw

_SPAN = 0xFFFF                                  # the highest register address


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _address(value: Any) -> bool:
    return _is_int(value) and 0 <= value <= _SPAN


class RtuFrames(Frames):
    """Modbus RTU frames: FC03 and FC16 requests, and their replies checked against them (rtu.py)."""

    def encode(self, request: Request, unit: int) -> bytes:
        if isinstance(request, ReadRegisters):
            return rtu.read_frame(unit, request.address, request.count)
        if isinstance(request, WriteRegisters):
            return rtu.write_frame(unit, request.address, list(request.values))
        raise TypeError(f"no Modbus request: {request!r}")

    def size(self, request: Request, received: bytes) -> int | None:
        return rtu.reply_length(received)

    def decode(self, request: Request, unit: int, reply: bytes) -> Response:
        try:
            if isinstance(request, ReadRegisters):
                return tuple(rtu.read_reply(reply, unit, request.count))
            if isinstance(request, WriteRegisters):
                rtu.write_reply(reply, unit, request.address, len(request.values))
                return None
        except rtu.RtuException as err:
            raise Refused(err.code) from err
        except rtu.RtuError as err:
            raise Garbled(str(err)) from err
        raise TypeError(f"no Modbus request: {request!r}")


class ModbusBlocks(Engine):
    """Modbus holding registers read as whole blocks (FC03) and written one register at a time (FC16)."""

    kind = "modbus_blocks"
    speaks = "modbus"                           # ReadRegisters and WriteRegisters (registers.py)
    schema = Schema(block="start:int count:int", fields="never_write:[never]?",
                    objects=MappingProxyType({"never": "key:str ranges:[span] reason:str"}),
                    location="must be {u16|s16: n}, {u32: [high, low]} or {ascii: [start, words]} within 0-65535")
    absent = frozenset({2})                     # ILLEGAL DATA ADDRESS: an optional block this model does not have
    frames = RtuFrames()

    # ---------------------------------------------------------------- the profile documents
    def location(self, value: Any) -> Reg | None:
        if not isinstance(value, dict) or len(value) != 1:
            return None
        (codec, spec), = value.items()
        pair = isinstance(spec, list) and len(spec) == 2 and all(map(_address, spec))
        if codec in ("u16", "s16") and _address(spec):
            return Reg(spec, Codec(codec))
        if codec == "u32" and pair and spec[0] != spec[1]:
            return Reg(spec[0], Codec.U32, low=spec[1])
        if codec == "ascii" and pair and 1 <= spec[1] <= 0x10000 - spec[0]:
            return Reg(spec[0], Codec.ASCII, spec[1])
        return None

    def block(self, item: Mapping[str, Any], cadence: Cadence, canary: Pred | None) -> RegisterBlock:
        return RegisterBlock(item["key"], cadence, item.get("optional", False), canary,
                             start=item["start"], count=item["count"])

    def holders(self, at: Location, blocks: Iterable[Block]) -> list[str]:
        if not isinstance(at, Reg):
            return []
        return [b.key for b in blocks if isinstance(b, RegisterBlock)
                and all(b.start <= word < b.start + b.count for word in at.addresses)]

    def is_text(self, at: Location) -> bool:
        return isinstance(at, Reg) and at.codec == Codec.ASCII

    def bits(self, at: Location) -> int:
        return 32 if isinstance(at, Reg) and at.codec == Codec.U32 else 16

    def specifics(self, document: Mapping[str, Any]) -> RegisterSpecifics:
        return RegisterSpecifics(tuple(sorted((low, high) for item in document.get("never_write", ())
                                              for low, high in item["ranges"])))

    def unwritable(self, profile: Profile) -> frozenset[str]:
        specifics = profile.specifics
        if not isinstance(specifics, RegisterSpecifics):
            return frozenset()
        return frozenset(key for key, spec in profile.settings.items()
                         if isinstance(spec.at, Reg) and specifics.touches(spec.at))

    def problems(self, profile: Profile) -> Iterator[Problem]:
        return rules.problems(profile)

    # ---------------------------------------------------------------- reading and writing
    @staticmethod
    def _blocks(profile: Profile) -> dict[str, RegisterBlock]:
        return {b.key: b for b in profile.every_block if isinstance(b, RegisterBlock)}

    @staticmethod
    def _request(block: RegisterBlock) -> PlannedRequest:
        return PlannedRequest(block.key, ReadRegisters(block.start, block.count))

    @staticmethod
    def _registers(blocks: Mapping[str, RegisterBlock], responses: Mapping[str, Response]) -> dict[int, int]:
        regs: dict[int, int] = {}
        for key, words in responses.items():
            if key in blocks and isinstance(words, list | tuple):
                regs.update(enumerate(words, blocks[key].start))
        return regs

    @staticmethod
    def _block_raws(profile: Profile, key: str, regs: Mapping[int, int]) -> dict[str, int]:
        """The raws of the channels and settings located in one block: what its canary sees."""
        specs = (*profile.channels.values(), *profile.settings.values())
        return {spec.key: found for spec in specs
                if spec.block == key and isinstance(spec.at, Reg)
                and isinstance(found := location_raw(spec.at, regs), int)}

    def plan(self, profile: Profile, keys: tuple[str, ...]) -> tuple[PlannedRequest, ...]:
        blocks = self._blocks(profile)
        return tuple(self._request(blocks[key]) for key in keys)

    def plausible(self, profile: Profile, planned: PlannedRequest, response: Response) -> bool:
        request = planned.request
        if not isinstance(request, ReadRegisters):
            return True
        if not isinstance(response, list | tuple) or len(response) != request.count:
            return False
        block = self._blocks(profile).get(planned.key)
        if block is None or block.canary is None:
            return True
        regs = dict(enumerate(response, block.start))
        return evaluate(block.canary, self._block_raws(profile, block.key, regs)) is True

    def decode(self, profile: Profile, responses: Mapping[str, Response]) -> Decoded:
        regs = self._registers(self._blocks(profile), responses)

        def raw(at: Location) -> int | str | None:
            return location_raw(at, regs) if isinstance(at, Reg) else None

        values = {key: channel_value(spec, found, profile.enums)
                  for key, spec in profile.channels.items() if (found := raw(spec.at)) is not None}
        settings = {key: found for key, spec in profile.settings.items() if isinstance(found := raw(spec.at), int)}
        status = {word.key: found for word in profile.status if isinstance(found := raw(word.at), int)}
        identity = {name: found for name, field in profile.identity.fields.items()
                    if (found := raw(field.at)) is not None}
        return Decoded(MappingProxyType(values), MappingProxyType(settings), MappingProxyType(status),
                       MappingProxyType(identity))

    def read_for(self, profile: Profile, key: str) -> PlannedRequest:
        return self._request(self._blocks(profile)[profile.settings[key].block])

    def encode_write(self, profile: Profile, key: str, raw: int) -> WriteRegisters:
        at = profile.settings[key].at
        if not isinstance(at, Reg):
            raise ValueError(f"{key}: no register location")
        bounds = rules.LIMITS.get(at.codec)
        if bounds is None or not bounds[0] <= raw <= bounds[1]:
            raise ValueError(f"{key}: the raw {raw} does not fit one {at.codec} register")
        return WriteRegisters(at.address, (raw & 0xFFFF,))

    # ---------------------------------------------------------------- what the core records and shows
    def describe(self, request: Request) -> Mapping[str, int | str]:
        if isinstance(request, ReadRegisters):
            return MappingProxyType({"fc": 3, "address": request.address, "count": request.count})
        if isinstance(request, WriteRegisters):
            return MappingProxyType({"fc": 16, "address": request.address, "count": len(request.values)})
        return MappingProxyType({})

    def where(self, at: Location) -> Mapping[str, int | str]:
        return MappingProxyType({"address": at.address}) if isinstance(at, Reg) else MappingProxyType({})

    def dump(self, response: Response) -> Any:
        return list(response) if isinstance(response, list | tuple) else []

    def redact(self, profile: Profile, key: str, dumped: Any, hidden: Iterable[Location]) -> Any:
        block = self._blocks(profile).get(key)
        if block is None or not isinstance(dumped, list | tuple):
            return dumped
        masked = {address for at in hidden if isinstance(at, Reg) for address in at.addresses}
        return [0 if block.start + i in masked else word for i, word in enumerate(dumped)]


MODBUS_BLOCKS = ModbusBlocks()
