"""A vendor Wi-Fi collector link (DEVELOPING §7.8): the TCP listener a collector dials, the UDP announce that points
it here, and `CollectorUnit`, the part of a ModbusUnit that `UnitPort` uses.

The collector is a TCP client: `set>server=<address>:<port>;` sent to its UDP port 58899 re-points it at us, and it
dials in within about a second. Its socket carries bare Modbus RTU with no transaction id, one exchange at a time, so
the reply to a request is the next frame, and a frame that does not answer the request (or a request that timed out,
whose reply could still arrive) ends the session; the collector redials after the next announce. A collector told to
re-point while it is connected redials, so the announce goes out only while no session is up. One listener per port
serves one collector: several collectors need an address and a port each. For this transport the unit is the link
library, so the link timeout is the unit's (INV13). DEVELOPING §7.8 cites the measurements behind these facts.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

from modbus_connection import (ClientClosedError, ModbusConnectionError, ModbusExceptionError, ModbusProtocolError,
                               ModbusTimeoutError)

from ..core import rtu

_LOGGER = logging.getLogger(__name__)
ANNOUNCE_PORT = 58899                  # the collector's fixed command port
ANNOUNCE_EVERY_S = 3.0                 # while a request waits for a collector, never while one is connected
CONNECT_WAIT_S = 10.0                  # how long a request waits for a collector to dial in (core.entry._OPEN_S)
BROADCAST = "255.255.255.255"

type Advertise = Callable[[str | None], Awaitable[str]]    # our address as the collector at that target reaches it


class _Session:
    """One collector's TCP connection: one exchange at a time, our spacing between exchanges."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader, self._writer = reader, writer
        self.lock = asyncio.Lock()
        self._idle_from = 0.0

    @property
    def alive(self) -> bool:
        return not self._writer.is_closing()

    def close(self) -> None:
        self._writer.close()

    async def exchange(self, frame: bytes, timeout_s: float, spacing_s: float) -> bytes:
        """Send one request and return the next frame; the caller holds `lock` and checks the frame."""
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0.0, self._idle_from + spacing_s - loop.time()))
        try:
            self._writer.write(frame)
            async with asyncio.timeout(timeout_s):
                await self._writer.drain()
                head = await self._reader.readexactly(3)
                if head.startswith(b"AT+"):           # we never send AT, so its reply cannot be ours
                    raise rtu.RtuError("an AT line where a Modbus reply belongs")
                length = rtu.reply_length(head)
                if length is None:
                    raise rtu.RtuError("a reply too short to frame")
                return head + await self._reader.readexactly(length - 3)
        finally:
            self._idle_from = loop.time()


class CollectorListener:
    """The TCP listener on one port; the newest connection is the collector's session."""

    def __init__(self, port: int, advertise: Advertise) -> None:
        self.port, self._advertise = port, advertise
        self._server: asyncio.Server | None = None
        self._session: _Session | None = None
        self._arrived = asyncio.Event()
        self._users: set[str] = set()

    @property
    def connected(self) -> bool:
        return self._session is not None and self._session.alive

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._session is not None:
            self._session.close()                     # a collector that redials leaves its old socket behind
        self._session = _Session(reader, writer)
        _LOGGER.debug("Collector connected to port %s from %s", self.port, writer.get_extra_info("peername"))
        self._arrived.set()

    async def _ensure_started(self) -> None:
        if self._server is None:                      # OSError (the port is in use) reaches the caller
            self._server = await asyncio.start_server(self._accept, port=self.port, reuse_address=True)

    async def _announce(self, target: str | None) -> None:
        """Tell the collector (or, without its address, every collector on the network) to dial this port."""
        payload = f"set>server={await self._advertise(target)}:{self.port};".encode("ascii")
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, local_addr=("0.0.0.0", 0),
                                                           allow_broadcast=True)
        try:
            transport.sendto(payload, (target or BROADCAST, ANNOUNCE_PORT))
        finally:
            transport.close()
        _LOGGER.debug("Announced %s to %s", payload, target or BROADCAST)

    async def session(self, target: str | None, wait_s: float) -> _Session:
        """The collector's live session; while there is none, announce and wait up to `wait_s` for it to dial in."""
        await self._ensure_started()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while not self.connected:
            if loop.time() >= deadline:
                raise ClientClosedError(f"no collector dialled in to port {self.port}")
            self._arrived.clear()
            await self._announce(target)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(min(ANNOUNCE_EVERY_S, deadline - loop.time())):
                    await self._arrived.wait()
        assert self._session is not None
        return self._session

    def drop(self) -> None:
        """End the session; the collector redials after the next announce."""
        if self._session is not None:
            self._session.close()
            self._session = None

    def join(self, user: str) -> None:
        self._users.add(user)

    async def async_leave(self, user: str) -> None:
        """The last user closes the session and the listener."""
        self._users.discard(user)
        if self._users:
            return
        self.drop()
        if self._server is not None:
            server, self._server = self._server, None
            server.close()
            await server.wait_closed()


class CollectorUnit:
    """The part of a ModbusUnit that `UnitPort` uses, over a collector session: FC03 and FC16 only."""

    def __init__(self, line: CollectorListener, device_id: int, target: str | None) -> None:
        self._line, self._device_id, self._target = line, device_id, target
        self._timeout_s, self._spacing_s = 3.0, 0.0

    @property
    def connected(self) -> bool:
        return self._line.connected

    def require_timeout(self, seconds: float | None) -> None:
        if seconds is not None:
            self._timeout_s = seconds

    def set_message_spacing(self, seconds: float) -> None:
        self._spacing_s = seconds

    async def disconnect(self) -> None:
        self._line.drop()

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        reply = await self._exchange(rtu.read_frame(self._device_id, address, count))
        return self._parsed(lambda: rtu.read_reply(reply, self._device_id, count))

    async def write_registers(self, address: int, values: list[int]) -> None:
        reply = await self._exchange(rtu.write_frame(self._device_id, address, values))
        self._parsed(lambda: rtu.write_reply(reply, self._device_id, address, len(values)))

    async def _exchange(self, frame: bytes) -> bytes:
        session = await self._line.session(self._target, CONNECT_WAIT_S)
        async with session.lock:
            try:
                return await session.exchange(frame, self._timeout_s, self._spacing_s)
            except TimeoutError as err:               # its reply may still come and pass for the next one's
                self._line.drop()
                raise ModbusTimeoutError(f"the collector on port {self._line.port} did not answer") from err
            except rtu.RtuError as err:
                self._line.drop()
                raise ModbusProtocolError(str(err)) from err
            except (OSError, asyncio.IncompleteReadError) as err:
                self._line.drop()
                raise ModbusConnectionError(f"the collector on port {self._line.port} hung up") from err

    def _parsed[T](self, parse: Callable[[], T]) -> T:
        try:
            return parse()
        except rtu.RtuException as err:
            raise ModbusExceptionError.from_code(err.code) from err
        except rtu.RtuError as err:
            self._line.drop()
            raise ModbusProtocolError(str(err)) from err
