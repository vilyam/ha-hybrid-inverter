"""What the composition root hands the core (DEVELOPING §2.4): the engines and the transports, each by its kind.

The core never imports an engine or a transport; the functions that need them take an `Extensions`, and the
composition root (`extensions.py` at the top of the package) builds the one the integration ships.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from .engine import Engine

if TYPE_CHECKING:
    from .transport import Transport


def _by_kind[T](items: Iterable[T], what: str) -> Mapping[str, T]:
    found: dict[str, T] = {}
    for item in items:
        kind: Any = getattr(item, "kind")
        if kind in found:
            raise ValueError(f"two {what}s of the kind {kind!r}")
        found[kind] = item
    return MappingProxyType(found)


@dataclass(frozen=True, slots=True)
class Extensions:
    """The registered engines and transports, by kind."""

    engines: Mapping[str, Engine]
    transports: Mapping[str, Transport]

    @classmethod
    def of(cls, engines: Iterable[Engine], transports: Iterable[Transport]) -> Extensions:
        """The extensions of these instances; ValueError when two share a kind."""
        return cls(_by_kind(engines, "engine"), _by_kind(transports, "transport"))
