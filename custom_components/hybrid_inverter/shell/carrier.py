"""A port over a link that carries bytes (DEVELOPING §7.8): an engine's frames on a carrier.

A carrier moves one request's bytes and brings back its reply's, by its link's own rules: which bytes are the
reply, when a session must end, what a failure of the link is. `CodecPort` is the `core.effects.Port` of any engine
with frames over any carrier, so an engine and a byte link meet without knowing each other; it alone turns the
engine's refusals and garbage into the `PortError`s every link raises.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from ..core.effects import PortError
from ..core.engine import Garbled, Refused
from ..core.types import LinkError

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
        """Send `payload` and return what `decode` makes of its reply, whose end `size` finds. `decode` raises the
        PortError of the device's refusal (REJECTED, with its code) or of bytes that are no reply (PROTOCOL); the
        carrier raises the PortError of its link's own failures. The link timeout is the carrier's (INV13)."""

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
        return await self._carrier.exchange(self._frames.encode(request, self._unit), self._frames.size,
                                            partial(self._decode, request))

    def _decode(self, request: Request, reply: bytes) -> Response:
        """The engine's response to a whole reply; its refusal and its garbage as the PortErrors of every link."""
        try:
            return self._frames.decode(request, self._unit, reply)
        except Refused as err:
            raise PortError(LinkError.REJECTED, err.code) from err
        except Garbled as err:
            raise PortError(LinkError.PROTOCOL) from err

    async def recycle(self) -> None:
        await self._carrier.recycle()
