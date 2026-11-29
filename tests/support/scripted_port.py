"""A Port whose replies the test scripts per request: value, delay, PortError or hold-until-gate; with a call log."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field

from custom_components.hybrid_inverter.core.effects import Clock, Port, PortError, Request, Response
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.core.types import Instant, LinkError

FROM_REGISTERS = object()  # Reply.value default: answer from the port's register map


@dataclass(slots=True)
class Reply:
    """One scripted reaction to one request; the steps run in order: gate, delay, then error or value."""

    value: Response | object = FROM_REGISTERS
    error: PortError | None = None
    delay_s: float = 0.0
    gate: asyncio.Event | None = None
    disconnect: bool = False  # the link drops after this reply (the next request reconnects)


@dataclass(slots=True)
class PortCall:
    """One request as the port saw it."""

    request: Request
    started: Instant | None
    reconnected: bool  # the request started while the port was disconnected
    ended: Instant | None = None
    outcome: str = "pending"  # ok | error:<kind> | cancelled
    response: Response = None


@dataclass(slots=True)
class ScriptedPort(Port):
    """Answers from `registers` unless a request has scripted replies; `default_error` makes it silent."""

    registers: dict[int, int] = field(default_factory=dict)
    clock: Clock | None = None
    default_error: LinkError | None = None
    calls: list[PortCall] = field(default_factory=list, init=False)
    recycles: int = field(default=0, init=False)
    _connected: bool = field(default=True, init=False)
    _scripts: dict[Request, deque[Reply]] = field(default_factory=dict, init=False)

    @classmethod
    def from_registers(cls, registers: Mapping[int | str, int], **kwargs: object) -> ScriptedPort:
        """Build a port over a register map such as a fixture's `holding` section."""
        return cls(registers={int(address): int(value) for address, value in registers.items()}, **kwargs)

    @property
    def connected(self) -> bool:
        """True until recycle() or a reply scripted with `disconnect`; the next request reconnects."""
        return self._connected

    def script(self, request: Request, *replies: Reply) -> None:
        """Queue replies for `request`; each matching request consumes the next one."""
        self._scripts.setdefault(request, deque()).extend(replies)

    def fail(self, request: Request, kind: LinkError, code: int | None = None, *, times: int = 1) -> None:
        """Make the next `times` matching requests raise PortError(kind, code)."""
        self.script(request, *(Reply(error=PortError(kind, code)) for _ in range(times)))

    def requests(self) -> list[Request]:
        """Return every request received, in order."""
        return [call.request for call in self.calls]

    def writes(self) -> list[WriteRegisters]:
        """Return every FC16 request received, in order."""
        return [call.request for call in self.calls if isinstance(call.request, WriteRegisters)]

    async def transact(self, request: Request) -> Response:
        """Play the next scripted reply for `request`, or answer from the register map."""
        call = PortCall(request, self._now(), reconnected=not self._connected)
        self.calls.append(call)
        self._connected = True
        queue = self._scripts.get(request)
        reply = queue.popleft() if queue else Reply()
        try:
            if reply.gate is not None:
                await reply.gate.wait()
            if reply.delay_s > 0:
                await self._sleep(reply.delay_s)
            error = reply.error
            if error is None and reply.value is FROM_REGISTERS and self.default_error is not None:
                error = PortError(self.default_error)
            if error is not None:
                raise error
            call.response = self._answer(request) if reply.value is FROM_REGISTERS else reply.value  # type: ignore[assignment]
            call.outcome = "ok"
            return call.response
        except PortError as err:
            call.outcome = f"error:{err.kind}"
            raise
        except asyncio.CancelledError:
            call.outcome = "cancelled"
            raise
        finally:
            call.ended = self._now()
            if reply.disconnect:
                self._connected = False

    async def recycle(self) -> None:
        """Drop the link; the next request reconnects."""
        self.recycles += 1
        self._connected = False

    def _answer(self, request: Request) -> Response:
        if isinstance(request, ReadRegisters):
            return tuple(self.registers.get(request.address + i, 0) for i in range(request.count))
        if isinstance(request, WriteRegisters):
            for offset, value in enumerate(request.values):
                self.registers[request.address + offset] = value
            return None
        raise PortError(LinkError.UNKNOWN)

    def _now(self) -> Instant | None:
        return self.clock.now() if self.clock is not None else None

    async def _sleep(self, seconds: float) -> None:
        if self.clock is not None:
            await self.clock.sleep_until(self.clock.now().mono + seconds)
        else:
            await asyncio.sleep(seconds)
