"""Modbus registers (DEVELOPING §4.3): the register locations, the blocks that read them, the two requests, the
register codecs and a document's never-write ranges; pure."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, cast

from ...core.effects import Request, Response
from ...core.engine import Block, Location

SPAN = 0x10000                                   # the register addresses run from 0 to SPAN - 1


class Codec(StrEnum):
    """How a location's registers decode."""

    U16 = "u16"
    S16 = "s16"
    U32 = "u32"
    ASCII = "ascii"


# the raws one written register holds, by codec: a setting written with FC16 is one u16 or s16 register
LIMITS: Mapping[Codec, tuple[int, int]] = {Codec.U16: (0, 0xFFFF), Codec.S16: (-0x8000, 0x7FFF)}


@dataclass(frozen=True, slots=True)
class ReadRegisters(Request):
    """FC03 of one whole declared block."""

    address: int
    count: int


@dataclass(frozen=True, slots=True)
class WriteRegisters(Request):
    """FC16; one value per request."""

    address: int
    values: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Reg(Location):
    """A register location: u32 has `address` = high word and `low` = low-word address (its `words` stays 1); ascii
    has `words` registers."""

    address: int
    codec: Codec = Codec.U16
    words: int = 1
    low: int | None = None

    @property
    def addresses(self) -> tuple[int, ...]:
        """Every register the location reads: a u32's high and low word, an ascii text's words, else its one."""
        if self.codec == Codec.U32 and self.low is not None:
            return self.address, self.low
        return tuple(range(self.address, self.address + (self.words if self.codec == Codec.ASCII else 1)))

    @property
    def text(self) -> bool:
        return self.codec == Codec.ASCII

    @property
    def width(self) -> int:
        return 32 if self.codec == Codec.U32 else 16

    def write(self, raw: int, scale: float, reply: Response) -> WriteRegisters:
        """FC16 of its one register (the raw is already in register units); ValueError for a raw one register of its
        codec cannot hold."""
        bounds = LIMITS.get(self.codec)
        if bounds is None or not bounds[0] <= raw <= bounds[1]:
            raise ValueError(f"the raw {raw} does not fit one {self.codec} register")
        return WriteRegisters(self.address, (raw & 0xFFFF,))

    def touches(self, ranges: Iterable[tuple[int, int]]) -> bool:
        """Whether it lies, in part, inside one of the [first, last] ranges."""
        return any(first <= word <= last for first, last in ranges for word in self.addresses)

    def __str__(self) -> str:
        """As the documentation shows it: its address, and a text's register count."""
        return f"{self.address} ({self.words} registers of text)" if self.text else str(self.address)


@dataclass(frozen=True, slots=True)
class RegisterBlock(Block[Reg]):
    """A block read as one FC03 request: `count` registers from `start`."""

    start: int = field(kw_only=True)
    count: int = field(kw_only=True)
    absent: ClassVar[frozenset[int]] = frozenset({2})   # ILLEGAL DATA ADDRESS: an optional block this model lacks

    def request(self) -> ReadRegisters:
        return ReadRegisters(self.start, self.count)

    def fits(self, reply: Response) -> bool:
        return isinstance(reply, tuple | list) and len(reply) == self.count

    def holds(self, at: Reg) -> bool:
        return all(self.start <= word < self.start + self.count for word in at.addresses)

    def raw(self, reply: Response, at: Reg, scale: float) -> int | str | None:
        words = cast("Sequence[int]", reply)                 # only the location's own words, not the whole reply
        return location_raw(at, {address: words[address - self.start] for address in at.addresses
                                 if 0 <= address - self.start < len(words)})


def never_write(document: Mapping[str, Any]) -> tuple[tuple[int, int], ...]:
    """A document's never-write ranges, [first, last] and sorted: no write may touch them (V7, §8.2)."""
    return tuple(sorted((low, high) for item in document.get("never_write", ()) for low, high in item["ranges"]))


def ascii_text(words: Iterable[int]) -> str:
    """The text of ascii registers: two characters per register, high byte first, NUL and space padding dropped."""
    data = bytes(byte for word in words for byte in ((word >> 8) & 0xFF, word & 0xFF))
    return data.decode("ascii", "replace").strip("\0 ")


def ascii_words(text: str, count: int) -> tuple[int, ...]:
    """The `count` ascii registers that hold `text`, padded with NUL; ValueError when it does not fit."""
    data = text.encode("ascii")
    if len(data) > 2 * count:
        raise ValueError(f"{len(data)} characters do not fit into {count} registers")
    data = data.ljust(2 * count, b"\0")
    return tuple(data[i] << 8 | data[i + 1] for i in range(0, 2 * count, 2))


def location_raw(reg: Reg, regs: Mapping[int, int]) -> int | str | None:
    """The raw of a location (the one codec of every reader), or None when one of its registers was not read."""
    found = [regs.get(address) for address in reg.addresses]
    if None in found or reg.codec == Codec.U32 and len(found) != 2:
        return None
    words = cast("list[int]", found)
    if reg.codec == Codec.S16:
        return words[0] - 0x10000 if words[0] & 0x8000 else words[0]
    if reg.codec == Codec.U32:
        return words[0] << 16 | words[1]
    if reg.codec == Codec.ASCII:
        return ascii_text(words)
    return words[0]
