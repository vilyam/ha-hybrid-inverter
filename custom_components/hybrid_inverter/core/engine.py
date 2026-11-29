"""The engine contract (DEVELOPING §2.4): what the framework asks of a device protocol.

An engine is a stateless class: one instance serves every profile of its kind (a family document names it in
`engine`), registered by the composition root (`extensions.py`); nothing in the core changes for a new one. It owns
its part of the profile documents (its block fields, its location grammar, its own top-level fields and catalogue
rules), the requests it sends and, for the links that carry bytes, its frames. Its values know themselves: a `Block`
its request and how to read its reply, a `Location` what it holds and how it is written. Every engine's replies are
then planned, judged and decoded the same way, in `core/blocks.py`.

Every block and location of a profile is made by its engine (`Engine.block_type`, `Engine.location`), so a block is
only ever asked about the locations of its own engine: the type parameter of `Block` names them.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from .effects import Request, Response
    from .expr import Pred
    from .profile import Profile
    from .types import Cadence

type Problem = tuple[str, str, str]                      # (rule, path, what) of one catalogue problem


@dataclass(frozen=True, slots=True)
class Location(ABC):
    """Where a value sits in what the blocks read: an engine's own frozen dataclass subclasses it, with `text` and
    `width` as properties (a dataclass field of either name would take the abstract property as its default).
    `str(location)` is how the documentation shows it."""

    @property
    @abstractmethod
    def text(self) -> bool:
        """Whether it holds text rather than a number (V10: the serial is text, a match field is not)."""

    @property
    @abstractmethod
    def width(self) -> int:
        """How many bits a status word at it has (V4)."""

    @abstractmethod
    def write(self, raw: int, scale: float, reply: Response) -> Request:
        """The request that writes `raw`, in units of `scale`, here; `reply` is the fresh reply of the setting's own
        block, for a setter that sends more than this one value. ValueError when it cannot be written."""


@dataclass(frozen=True, slots=True)
class Block[L: Location](ABC):
    """What one request reads: an engine's own frozen dataclass subclasses it, its own fields keyword-only and named
    as its documents name them (the catalogue fills them by name, `Schema.block` spells them)."""

    key: str
    cadence: Cadence
    optional: bool = False
    canary: Pred | None = None
    absent: ClassVar[frozenset[int]] = frozenset()       # the refusal codes that mean «the device has no such block»

    @abstractmethod
    def request(self) -> Request:
        """The one request that reads it."""

    @abstractmethod
    def fits(self, reply: Response) -> bool:
        """Whether a reply has its shape; `raw` is asked only about replies that fit."""

    @abstractmethod
    def holds(self, at: L) -> bool:
        """Whether every part of a location lies in what it reads."""

    @abstractmethod
    def raw(self, reply: Response, at: L, scale: float) -> int | str | None:
        """The raw at a location it holds, in units of `scale` (1.0 for a status word or an identity field); None
        when the reply does not carry it."""


@dataclass(frozen=True, slots=True)
class Schema:
    """An engine's part of the profile documents (DEVELOPING §4.3), in the notation of the field reference."""

    block: str                                            # its block type's own fields, as its documents spell them
    fields: str = ""                                      # the engine's own top-level fields
    objects: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))   # their object kinds
    location: str = "must be a location"                  # the V1 text of a location that does not parse


class Refused(Exception):
    """The device refused a request; `code` is its protocol's refusal code (a protocol with one refusal, as a text
    protocol's NAK, names it with a number of its own)."""

    def __init__(self, code: int) -> None:
        super().__init__(f"refused with code {code}")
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
    """A device protocol (DEVELOPING §2.4): a subclass sets the class attributes and parses its locations."""

    kind: ClassVar[str]                                    # the `engine` a family document names
    schema: ClassVar[Schema]
    block_type: ClassVar[type[Block[Any]]]                 # its blocks; the catalogue fills one per block object
    requests: ClassVar[frozenset[type[Request]]] = frozenset()   # the requests its blocks and locations send: a link
    #                                                        that maps a library's requests carries the engines whose
    #                                                        requests it maps
    frames: ClassVar[Frames | None] = None                 # its bytes on a byte link; None: only library links carry it

    @abstractmethod
    def location(self, value: Any) -> Location | None:
        """A location from its document form; None when it is malformed (V1)."""

    def unwritable(self, profile: Profile, document: Mapping[str, Any]) -> frozenset[str]:
        """The settings it never writes whatever their policy, from its own fields of the null-free document: a
        second line of defence (§8.2)."""
        return frozenset()

    def problems(self, profile: Profile, document: Mapping[str, Any]) -> Iterator[Problem]:
        """Its own catalogue rules on a built profile and its null-free document."""
        return iter(())
