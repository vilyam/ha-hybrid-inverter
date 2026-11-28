"""The Modbus block engine: whole-block FC03 plans, block canaries, register decoding and one-word FC16 writes.

A profile names every location by register; the engine turns block replies into raw integers (the codec), raws
into engineering values (raw x scale, or an enum slug), and settings into one-register FC16 requests. Raws are
signed for s16 and joined high word first for u32, whatever the address order of the two words.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
from types import MappingProxyType

from .effects import Decoded, Engine, PlannedRequest, ReadRegisters, Request, Response, WriteRegisters
from .expr import evaluate
from .profile import Block, ChannelSpec, EnumMap, Profile, Reg
from .types import Codec, Value

_ONE_WORD: Mapping[Codec, tuple[int, int]] = {Codec.U16: (0, 0xFFFF), Codec.S16: (-0x8000, 0x7FFF)}


def _blocks(profile: Profile) -> dict[str, Block]:
    return {b.key: b for b in profile.every_block}


def _request(block: Block) -> PlannedRequest:
    return PlannedRequest(block.key, ReadRegisters(block.start, block.count))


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


def _registers(blocks: Mapping[str, Block], responses: Mapping[str, Response]) -> dict[int, int]:
    regs: dict[int, int] = {}
    for key, words in responses.items():
        if key in blocks and words is not None:
            regs.update(enumerate(words, blocks[key].start))
    return regs


def _block_raws(profile: Profile, key: str, regs: Mapping[int, int]) -> dict[str, int]:
    """The raws of the channels and settings located in one block: what its canary sees."""
    specs = (*profile.channels.values(), *profile.settings.values())
    return {spec.key: found for spec in specs
            if spec.block == key and isinstance(found := location_raw(spec.at, regs), int)}


def _plan(profile: Profile, keys: tuple[str, ...]) -> tuple[PlannedRequest, ...]:
    """Requests that read the named blocks whole, in the given order."""
    blocks = _blocks(profile)
    return tuple(_request(blocks[key]) for key in keys)


def _plausible(profile: Profile, planned: PlannedRequest, response: Response) -> bool:
    """True when a read reply has the block's length and passes its canary; an FC16 ack always is."""
    request = planned.request
    if not isinstance(request, ReadRegisters):
        return True
    if response is None or len(response) != request.count:
        return False
    block = _blocks(profile).get(planned.key)
    if block is None or block.canary is None:
        return True
    regs = dict(enumerate(response, block.start))
    return evaluate(block.canary, _block_raws(profile, block.key, regs)) is True


def _decode(profile: Profile, responses: Mapping[str, Response]) -> Decoded:
    """Decode the replies of whole blocks (by block key) into values, setting raws, status raws and identity."""
    regs = _registers(_blocks(profile), responses)
    values = {key: channel_value(spec, found, profile.enums)
              for key, spec in profile.channels.items() if (found := location_raw(spec.at, regs)) is not None}
    settings = {key: found for key, spec in profile.settings.items()
                if isinstance(found := location_raw(spec.at, regs), int)}
    status = {word.key: found for word in profile.status
              if isinstance(found := location_raw(word.at, regs), int)}
    identity = {name: found for name, field in profile.identity.fields.items()
                if (found := location_raw(field.at, regs)) is not None}
    return Decoded(MappingProxyType(values), MappingProxyType(settings), MappingProxyType(status),
                   MappingProxyType(identity))


def _read_for(profile: Profile, key: str) -> PlannedRequest:
    """The request that reads a setting's containing block."""
    return _request(_blocks(profile)[profile.settings[key].block])


def _encode_write(profile: Profile, key: str, raw: int) -> Request:
    """The FC16 request that writes one setting's raw into its single register."""
    at = profile.settings[key].at
    bounds = _ONE_WORD.get(at.codec)
    if bounds is None or not bounds[0] <= raw <= bounds[1]:
        raise ValueError(f"{key}: the raw {raw} does not fit one {at.codec} register")
    return WriteRegisters(at.address, (raw & 0xFFFF,))


MODBUS_BLOCKS = Engine("modbus_blocks", _plan, _plausible, _decode, _read_for, _encode_write)
ENGINES: Mapping[str, Engine] = MappingProxyType({MODBUS_BLOCKS.kind: MODBUS_BLOCKS})
