"""The engine contract (DEVELOPING §2.4): what the framework asks of a device protocol, and the value arithmetic
that every engine shares.

An engine is a stateless class: every method is a pure function of its arguments, and one instance serves every
profile of its kind (a family document names it in `engine`). It owns its part of the profile documents (what a
block reads, where a value sits, its own top-level fields and catalogue rules), its requests and replies, and, for
the links that carry bytes, its frames. The core holds locations, blocks, requests and replies only as values it
hands back to the engine. A new protocol is a new subclass, registered by the composition root (`extensions.py`):
nothing in the core changes.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from .effects import Decoded, PlannedRequest, Request, Response
    from .expr import Pred
    from .profile import Block, ChannelSpec, EnumMap, Profile
    from .types import Cadence, Value

type Problem = tuple[str, str, str]                      # (rule, path, what) of one catalogue problem


class Location:
    """Where a value sits in what the blocks read: an engine's own frozen dataclass subclasses it."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Schema:
    """An engine's part of the profile documents (DEVELOPING §4.3), in the notation of the field reference."""

    block: str                                            # the fields of a block that say what it reads
    fields: str = ""                                      # the engine's own top-level fields
    objects: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))   # their object kinds
    location: str = "must be a location"                  # the V1 text of a location that does not parse


class Refused(Exception):
    """The device refused a request; `code` is its protocol's refusal code, None when the protocol has none."""

    def __init__(self, code: int | None = None) -> None:
        super().__init__("refused" if code is None else f"refused with code {code}")
        self.code = code


class Garbled(ValueError):
    """Bytes that are no reply to the request they followed."""


class Frames(ABC):
    """An engine's requests and replies as bytes, for the links that carry bytes (DEVELOPING §7.8); pure."""

    @abstractmethod
    def encode(self, request: Request, unit: int) -> bytes:
        """The bytes of `request` to the device at address `unit`."""

    @abstractmethod
    def size(self, request: Request, received: bytes) -> int | None:
        """The whole reply's length once the bytes received so far tell it; None while one more byte is needed."""

    @abstractmethod
    def decode(self, request: Request, unit: int, reply: bytes) -> Response:
        """The response a whole reply carries; Refused for the device's refusal, Garbled for anything else."""


class Engine(ABC):
    """A device protocol (DEVELOPING §2.4): a subclass sets the class attributes and implements the methods."""

    kind: ClassVar[str]                                    # the `engine` a family document names
    speaks: ClassVar[str]                                  # its requests' language: a link that maps a library's
    #                                                        requests carries the engines that speak its language
    schema: ClassVar[Schema]
    absent: ClassVar[frozenset[int | None]] = frozenset()  # refusal codes meaning «the device has no such block»
    frames: ClassVar[Frames | None] = None                 # None: only links that speak its requests carry it

    # ---------------------------------------------------------------- the profile documents
    @abstractmethod
    def location(self, value: Any) -> Location | None:
        """A location from its document form; None when it is malformed (V1)."""

    @abstractmethod
    def block(self, item: Mapping[str, Any], cadence: Cadence, canary: Pred | None) -> Block:
        """A block from its shape-valid document object, with its cadence and its parsed canary."""

    @abstractmethod
    def holders(self, at: Location, blocks: Iterable[Block]) -> list[str]:
        """The keys of the blocks that read every part of a location."""

    @abstractmethod
    def is_text(self, at: Location) -> bool:
        """Whether a location holds text rather than a number."""

    @abstractmethod
    def bits(self, at: Location) -> int:
        """How many bits a status word at this location has."""

    def specifics(self, document: Mapping[str, Any]) -> object:
        """The engine's own part of a built profile, from its own top-level fields; None when it has none."""
        return None

    def unwritable(self, profile: Profile) -> frozenset[str]:
        """The settings the engine never writes whatever their policy: a second line of defence (§8.2)."""
        return frozenset()

    def problems(self, profile: Profile) -> Iterator[Problem]:
        """The engine's own catalogue rules on a built profile."""
        return iter(())

    # ---------------------------------------------------------------- reading and writing
    @abstractmethod
    def plan(self, profile: Profile, keys: tuple[str, ...]) -> tuple[PlannedRequest, ...]:
        """Requests that read the named blocks whole, in the given order."""

    @abstractmethod
    def plausible(self, profile: Profile, planned: PlannedRequest, response: Response) -> bool:
        """Whether a reply fits its request: its size and its block's canary (a write's acknowledgement always)."""

    @abstractmethod
    def decode(self, profile: Profile, responses: Mapping[str, Response]) -> Decoded:
        """What the replies of whole blocks (by block key) decode to."""

    @abstractmethod
    def read_for(self, profile: Profile, key: str) -> PlannedRequest:
        """The request that reads a setting's block."""

    @abstractmethod
    def encode_write(self, profile: Profile, key: str, raw: int) -> Request:
        """The request that writes one setting's raw; ValueError when the raw cannot be sent."""

    # ---------------------------------------------------------------- what the core records and shows
    @abstractmethod
    def describe(self, request: Request) -> Mapping[str, int | str]:
        """A request as the diagnostics' request ring shows it."""

    def where(self, at: Location) -> Mapping[str, int | str]:
        """A location as the settings export shows it."""
        return MappingProxyType({})

    def dump(self, response: Response) -> Any:
        """A block's reply as the raw dump keeps it (JSON-ready)."""
        return response

    def redact(self, profile: Profile, key: str, dumped: Any, hidden: Iterable[Location]) -> Any:
        """A block's raw dump with whatever it holds at the `hidden` locations blanked."""
        return dumped


# ---------------------------------------------------------------- the value arithmetic every engine shares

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
