"""Reading through any engine's blocks (DEVELOPING §2.4): which blocks hold a location, the requests that read
blocks, whether a reply is plausible, what replies decode to, and the arithmetic of raws; pure.

An engine's own values do the protocol's part (`Block.request`, `fits`, `holds`, `raw`); everything here is the same
for every engine.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .effects import Decoded, PlannedRequest
from .expr import evaluate

if TYPE_CHECKING:
    from .effects import Response
    from .engine import Block, Location
    from .profile import ChannelSpec, EnumMap, Profile, SettingSpec
    from .types import Value


def holders(at: Location, blocks: Iterable[Block[Any]]) -> list[str]:
    """The keys of the blocks that hold every part of a location."""
    return [block.key for block in blocks if block.holds(at)]


def _known(profile: Profile, key: str) -> Block[Any]:
    found = profile.block(key)
    if found is None:
        raise KeyError(f"no block {key!r}")
    return found


def plan(profile: Profile, keys: tuple[str, ...]) -> tuple[PlannedRequest, ...]:
    """The requests that read the named blocks, in the given order."""
    return tuple(PlannedRequest(key, _known(profile, key).request()) for key in keys)


def plausible(profile: Profile, planned: PlannedRequest, reply: Response) -> bool:
    """Whether a reply fits its block and passes the block's canary on the raws of the channels and settings it
    holds; a write's acknowledgement (its key names no block) always is."""
    block = profile.block(planned.key)
    if block is None:
        return True
    if not block.fits(reply):
        return False
    if block.canary is None:
        return True
    specs: tuple[ChannelSpec | SettingSpec, ...] = (*profile.channels.values(), *profile.settings.values())
    raws = {spec.key: found for spec in specs
            if spec.block == block.key and isinstance(found := block.raw(reply, spec.at, spec.scale), int)}
    return evaluate(block.canary, raws) is True


def decode(profile: Profile, replies: Mapping[str, Response]) -> Decoded:
    """What the replies of whole blocks (by block key) decode to: each value from its own block's reply, a reply that
    does not fit its block ignored."""
    fitting = {block.key: (block, replies[block.key]) for block in profile.every_block
               if block.key in replies and block.fits(replies[block.key])}

    def raw(at: Location, key: str, scale: float = 1.0) -> int | str | None:
        found = fitting.get(key)
        return None if found is None else found[0].raw(found[1], at, scale)

    values = {key: channel_value(spec, found, profile.enums) for key, spec in profile.channels.items()
              if (found := raw(spec.at, spec.block, spec.scale)) is not None}
    settings = {key: found for key, spec in profile.settings.items()
                if isinstance(found := raw(spec.at, spec.block, spec.scale), int)}
    status: dict[str, int] = {word.key: found for word in profile.status
                              if isinstance(found := raw(word.at, word.block), int)}
    identity = {name: found for name, field in profile.identity.fields.items()
                if (found := raw(field.at, field.block)) is not None}
    return Decoded(MappingProxyType(values), MappingProxyType(settings), MappingProxyType(status),
                   MappingProxyType(identity))


# ---------------------------------------------------------------- the arithmetic of raws

def scale_places(scale: float) -> int:
    """The decimals of a scale: 0.1 has one, 0.01 two, an integral scale none."""
    exponent = Decimal(str(scale)).normalize().as_tuple().exponent
    return -exponent if isinstance(exponent, int) and exponent < 0 else 0


def scaled(raw: int, scale: float) -> int | float:
    """raw x scale with exactly the decimals of the scale (0.1 gives one); an integral scale gives an int."""
    places = scale_places(scale)
    return round(raw * scale, places) if places else round(raw * scale)


def channel_value(spec: ChannelSpec, found: int | str, enums: Mapping[str, EnumMap]) -> Value:
    """A channel's engineering value of a raw: a text as it is, an enum's slug (None unmapped), else raw x scale."""
    if isinstance(found, str):
        return found
    if spec.enum is not None:
        table = enums.get(spec.enum)
        return table.slug(found) if table is not None else None
    return scaled(found, spec.scale)
