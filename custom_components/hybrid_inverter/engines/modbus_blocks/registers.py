"""Modbus registers (DEVELOPING §4.3): locations, the blocks that read them, the two requests, the register codecs and
the engine's own part of a profile; pure."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from ...core.engine import Location
from ...core.profile import Block


class Codec(StrEnum):
    """How a location's registers decode."""

    U16 = "u16"
    S16 = "s16"
    U32 = "u32"
    ASCII = "ascii"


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


@dataclass(frozen=True, slots=True)
class RegisterBlock(Block):
    """A block read as one FC03 request: `count` registers from `start`."""

    start: int = field(kw_only=True)
    count: int = field(kw_only=True)


@dataclass(frozen=True, slots=True)
class ReadRegisters:
    """FC03 of one whole declared block."""

    address: int
    count: int


@dataclass(frozen=True, slots=True)
class WriteRegisters:
    """FC16; one value per request."""

    address: int
    values: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class RegisterSpecifics:
    """The engine's own part of a profile: the register ranges no write may touch (`never_write`, sorted)."""

    never_write: tuple[tuple[int, int], ...] = ()

    def touches(self, at: Reg) -> bool:
        """Whether a location lies, in part, inside a never-write range."""
        return any(first <= word <= last for first, last in self.never_write for word in at.addresses)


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
    words = [regs.get(address) for address in reg.addresses]
    if None in words or reg.codec == Codec.U32 and len(words) != 2:
        return None
    if reg.codec == Codec.S16:
        return words[0] - 0x10000 if words[0] & 0x8000 else words[0]
    if reg.codec == Codec.U32:
        return words[0] << 16 | words[1]
    if reg.codec == Codec.ASCII:
        return ascii_text(words)
    return words[0]
