"""What the composition root hands the core (DEVELOPING §2.4): the engines and the transports, each by its kind.

The core never imports an engine or a transport; the functions that need them take an `Extensions`, and the
composition root (`extensions.py` at the top of the package) builds the one the integration ships, of connectors
(`shell.connect.Connector`), which the core sees as transports.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Generic, TypeVar

if TYPE_CHECKING:
    from .engine import Engine
    from .transport import Link, Transport

# covariant, so a registry of connectors is one of transports too; declared, because a dataclass on Python 3.13 has
# a generated __replace__, which makes an inferred type parameter invariant
T_co = TypeVar("T_co", bound="Transport[Any]", covariant=True)


def _by_kind[T](items: Iterable[T], what: str) -> Mapping[str, T]:
    found: dict[str, T] = {}
    for item in items:
        kind: Any = getattr(item, "kind")
        if kind in found:
            raise ValueError(f"two {what}s of the kind {kind!r}")
        found[kind] = item
    return MappingProxyType(found)


@dataclass(frozen=True, slots=True)
class Extensions(Generic[T_co]):
    """The registered engines and transports, by kind."""

    engines: Mapping[str, Engine]
    transports: Mapping[str, T_co]

    @classmethod
    def of[U: Transport[Any]](cls, engines: Iterable[Engine], transports: Iterable[U]) -> Extensions[U]:
        """The extensions of these instances; ValueError when two share a kind."""
        return Extensions(_by_kind(engines, "engine"), _by_kind(transports, "transport"))

    def transport_of(self, link: Link) -> T_co:
        """The registered transport a link belongs to."""
        return self.transports[link.transport]
