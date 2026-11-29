"""The Modbus block engine's own catalogue rules (DEVELOPING §4.5) on a built profile and its null-free document: V3
blocks of 1-125 registers that never overlap, V1 the register codecs each role takes, V6 one-register writes within
their codec, and V7 the never-write ranges; pure. Every block and location of the profile is the engine's own
(core/engine.py)."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, cast

from ...core.engine import Location, Problem
from ...core.profile import Profile
from .registers import LIMITS, SPAN, Codec, Reg, RegisterBlock, never_write

_NUMBERS, _WORDS = (Codec.U16, Codec.S16, Codec.U32), (Codec.U16, Codec.U32)


def _reg(at: Location) -> Reg:
    return cast(Reg, at)


def _overlap(block: RegisterBlock, other: RegisterBlock) -> bool:
    return block.start < other.start + other.count and other.start < block.start + block.count


def _blocks(p: Profile) -> Iterator[Problem]:
    """V3: each block 1-125 registers inside the address space, and no two blocks overlap."""
    every = [cast(RegisterBlock, block) for block in p.every_block]
    for n, block in enumerate(every):
        if not 1 <= block.count <= 125 or block.start + block.count > SPAN:
            yield "V3", f"blocks.{block.key}", "needs 1-125 registers within the addresses 0-65535"
        yield from (("V3", f"blocks.{block.key}", f"overlaps {other.key}") for other in every[:n]
                    if block.key != other.key and _overlap(block, other))


def _codecs(p: Profile) -> Iterator[Problem]:
    """V1: numbers for channels and settings, one or two words for a status word, any codec for identity fields."""
    located = [*((f"channels.{k}", c.at, _NUMBERS) for k, c in p.channels.items()),
               *((f"settings.{k}", s.at, _NUMBERS) for k, s in p.settings.items()),
               *((f"status_words.{w.key}", w.at, _WORDS) for w in p.status),
               *((f"identity.fields.{k}", f.at, tuple(Codec)) for k, f in p.identity.fields.items())]
    for path, at, codecs in located:
        if _reg(at).codec not in codecs:
            yield "V1", path, "must be " + ", ".join(codecs)


def _writes(p: Profile, ranges: tuple[tuple[int, int], ...]) -> Iterator[Problem]:
    """V6 and V7: a written setting is one u16 or s16 register, its range fits it, and it lies off never_write."""
    for key, spec in p.settings.items():
        if (w := spec.write) is None:
            continue
        at = _reg(spec.at)
        low, high = LIMITS.get(at.codec, (0, -1))
        if at.codec not in LIMITS:
            yield "V6", f"settings.{key}.write", "a written setting is one register (u16 or s16)"
        elif w.range is not None and not (low <= w.range.min <= w.range.max <= high and w.range.step >= 1):
            yield "V6", f"settings.{key}.write.range", f"needs {low} <= min <= max <= {high} and a step of 1 or more"
        if at.touches(ranges):
            yield "V7", f"settings.{key}", "a written setting lies in never_write"
    if any(not 0 <= first <= last < SPAN for first, last in ranges):
        yield "V7", "never_write", "a range is [first, last] within 0-65535"


def problems(p: Profile, document: Mapping[str, Any]) -> Iterator[Problem]:
    """Every problem of the engine's own rules on one built profile."""
    yield from _blocks(p)
    yield from _codecs(p)
    yield from _writes(p, never_write(document))
