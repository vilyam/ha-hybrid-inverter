"""A port over a link that carries bytes (DEVELOPING §7.8): an engine's frames on a carrier.

A carrier moves one request's bytes and brings back its reply's, by its link's own rules: which bytes are the
reply, when a session must end, what a failure is. `CodecPort` is the `core.effects.Port` of any engine with frames
over any carrier, so an engine and a byte link meet without knowing each other.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.effects import Request, Response
    from ..core.engine import Frames


class Carrier(ABC):
    """The shell's side of a byte link."""

    @property
    @abstractmethod
    def connected(self) -> bool:
        """True while the link's session is up."""

    @abstractmethod
    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None],
                       decode: Callable[[bytes], Response]) -> Response:
        """Send `payload` and return what `decode` makes of its reply, whose end `size` finds; `PortError` on a
        failure (the engine's `Refused` as REJECTED with its code). The link timeout is the carrier's (INV13)."""

    @abstractmethod
    async def recycle(self) -> None:
        """End the session; the next request opens a new one."""


class CodecPort:
    """core.effects.Port over a carrier, in an engine's frames to the device at address `unit`."""

    def __init__(self, carrier: Carrier, frames: Frames, unit: int) -> None:
        self._carrier, self._frames, self._unit = carrier, frames, unit

    @property
    def connected(self) -> bool:
        return self._carrier.connected

    async def transact(self, request: Request) -> Response:
        return await self._carrier.exchange(self._frames.encode(request, self._unit),
                                            partial(self._frames.size, request),
                                            partial(self._frames.decode, request, self._unit))

    async def recycle(self) -> None:
        await self._carrier.recycle()
