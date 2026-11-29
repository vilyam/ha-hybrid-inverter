"""A vendor Wi-Fi collector link (DEVELOPING §7.8): the TCP listener a collector dials, the UDP command that points
it here, and `CollectorUnit`, the part of a ModbusUnit that `UnitPort` uses.

A collector is a TCP client: the callback command sent to its UDP port 58899 re-points it at us, and it dials in
within about a second. It speaks one of two protocols on that socket, told apart when the connection opens.

- AT text lines and bare Modbus RTU, with no transaction id: the reply to a request is the next RTU frame, so a frame
  that does not answer the request, or a request that timed out, whose reply could still arrive, ends the session.
- The framed protocol of core.collector_frame: each request goes through a tunnel under a transaction id, so a late
  answer is told apart. The unit tries the likely tunnels once and keeps the one that answers; heartbeats tell a
  silent inverter from a collector that is gone.

A collector told to re-point while it is connected redials, so the announce goes out only while no session is up,
and an ended session waits for the next request's announce. One listener per port serves one collector: several
collectors need an address and a port each. For this transport the unit is the link library, so the link timeout
is the unit's (INV13). DEVELOPING §7.8 cites the measurements behind these facts.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from modbus_connection import (ClientClosedError, ModbusConnectionError, ModbusExceptionError, ModbusProtocolError,
                               ModbusTimeoutError)

from ..core import collector_frame as wire
from ..core import rtu

_LOGGER = logging.getLogger(__name__)
ANNOUNCE_PORT = 58899                  # the collector's fixed command port
ANNOUNCE_EVERY_S = 3.0                 # while a request waits for a collector, never while one is connected
CONNECT_WAIT_S = 10.0                  # how long a request waits for a session (core.entry._OPEN_S)
IDENTIFY_S = 2.0                       # how long a new connection has to show the framed protocol
HEARTBEAT_EVERY_S = 60.0               # framed protocol: our heartbeat interval, which each heartbeat states
BEAT_WAIT_S = 10.0                     # framed protocol: silence after a heartbeat that ends the session
BROADCAST = "255.255.255.255"
_PROBE_TID = 0xFF00                    # passed on by a bare collector, it reads as unit 255, function 0: ignored

type Advertise = Callable[[str | None], Awaitable[str]]    # our address as the collector at that target reaches it


def _utc() -> tuple[int, int, int, int, int, int]:
    now = time.gmtime()
    return now.tm_year, now.tm_mon, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec


def _heartbeat(tid: int) -> bytes:
    return wire.heartbeat(tid, max(1, round(HEARTBEAT_EVERY_S)), _utc())


class _Link:
    """One collector connection: one exchange at a time, our spacing between exchanges."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader, self._writer = reader, writer
        self.lock = asyncio.Lock()
        self._idle_from = 0.0

    @property
    def alive(self) -> bool:
        return not self._writer.is_closing()

    def start(self) -> None:
        """Begin the session's own work, once it is the listener's session."""

    def close(self) -> None:
        self._writer.close()

    async def aclose(self) -> None:
        self.close()

    async def _begin(self, spacing_s: float) -> None:
        if not self.alive:
            raise ConnectionResetError("the collector hung up")
        loop = asyncio.get_running_loop()
        await asyncio.sleep(max(0.0, self._idle_from + spacing_s - loop.time()))


class _Bare(_Link):
    """AT text lines and bare Modbus RTU: the reply to a request is the next RTU frame."""

    def describe(self) -> str:
        return "AT lines and bare RTU"

    async def exchange(self, request: bytes, timeout_s: float, spacing_s: float) -> bytes:
        """Send one request and return the next RTU frame; the caller holds `lock` and checks the frame."""
        await self._begin(spacing_s)
        try:
            self._writer.write(request)
            async with asyncio.timeout(timeout_s):
                await self._writer.drain()
                head = await self._reader.readexactly(3)
                while head == b"AT+":                 # a control line of the collector's own, never our reply
                    await self._reader.readuntil(b"\n")
                    head = await self._reader.readexactly(3)
                length = rtu.reply_length(head)
                if length is None:
                    raise rtu.RtuError("a reply too short to frame")
                return head + await self._reader.readexactly(length - 3)
        finally:
            self._idle_from = asyncio.get_running_loop().time()


class _Framed(_Link):
    """The framed protocol: a request goes through a tunnel under a transaction id, which its answer carries back."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, first: wire.Header,
                 payload: bytes) -> None:
        super().__init__(reader, writer)
        beat = first.function == wire.HEARTBEAT
        self.code = first.device_code if beat else 0           # the device code of the collector's heartbeats
        self.product = wire.product_number(payload) if beat else ""
        self._tid = 0
        self._pending: dict[int, tuple[wire.Route, asyncio.Future[bytes]]] = {}
        self._heard, self._doubt = asyncio.Event(), asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def describe(self) -> str:
        return f"framed, product number {self.product or '?'}, device code {self.code}"

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._read(), name="collector read"),
                       loop.create_task(self._beat(), name="collector heartbeat")]

    def close(self) -> None:
        super().close()
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        for _, answer in self._pending.values():
            if not answer.done():
                answer.set_exception(ConnectionResetError("the collector hung up"))

    async def aclose(self) -> None:
        self.close()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def doubt(self) -> None:
        """A request went unanswered: a heartbeat now ends the session if the collector itself is gone."""
        self._doubt.set()

    def _next_tid(self) -> int:
        self._tid = self._tid % 0xFFFF + 1
        return self._tid

    async def forward(self, request: bytes, route: wire.Route, wait_s: float, spacing_s: float) -> bytes:
        """Send one request through `route` and return the payload of its answer; the caller holds `lock`."""
        await self._begin(spacing_s)
        tid = self._next_tid()
        answer: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._pending[tid] = (route, answer)
        try:
            self._writer.write(wire.forward(tid, route, request))
            async with asyncio.timeout(wait_s):
                await self._writer.drain()
                return await answer
        finally:
            del self._pending[tid]
            self._idle_from = asyncio.get_running_loop().time()

    async def _read(self) -> None:
        """Hand each answer to its request; heartbeats and late or foreign frames only show that the collector is up."""
        try:
            while True:
                head = wire.header(await self._reader.readexactly(wire.HEADER))
                payload = await self._reader.readexactly(head.payload_length)
                self._heard.set()
                if head.function == wire.HEARTBEAT:
                    self.code = head.device_code
                    continue
                pending = self._pending.get(head.tid) if head.function == wire.FORWARD else None
                if pending is None or pending[1].done():
                    _LOGGER.debug("Discarded a collector frame: function %s, transaction %s", head.function, head.tid)
                    continue
                route, answer = pending
                if (head.device_code, head.address) == route:
                    answer.set_result(payload)
                else:
                    answer.set_exception(rtu.RtuError(f"an answer through tunnel {head.device_code}/{head.address}"))
        except (OSError, asyncio.IncompleteReadError, wire.FrameError) as err:
            _LOGGER.debug("The collector connection ended: %r", err)
        finally:
            self.close()

    async def _beat(self) -> None:
        """A heartbeat every HEARTBEAT_EVERY_S, and one at once after an unanswered request; when nothing comes back
        within BEAT_WAIT_S, the collector is gone and the session ends."""
        try:
            while True:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(HEARTBEAT_EVERY_S):
                        await self._doubt.wait()
                self._doubt.clear()
                self._heard.clear()
                self._writer.write(_heartbeat(self._next_tid()))
                async with asyncio.timeout(BEAT_WAIT_S):
                    await self._writer.drain()
                    await self._heard.wait()
        except (OSError, TimeoutError):
            _LOGGER.debug("The collector stopped answering heartbeats")
            self.close()


async def _identify(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> _Bare | _Framed:
    """The protocol a new connection speaks. A heartbeat goes out first, as the framed protocol expects; a framed
    collector answers it or speaks first, AT lines possibly ahead of its first frame. Nothing framed within
    IDENTIFY_S means AT lines and bare RTU: the heartbeat went on to the inverter, which ignores it."""
    writer.write(_heartbeat(_PROBE_TID))
    try:
        async with asyncio.timeout(IDENTIFY_S):
            await writer.drain()
            while True:
                lead = await reader.readexactly(1)
                if lead in (b"\r", b"\n"):
                    continue
                if lead == b"A":
                    lead += await reader.readexactly(2)
                    if lead == b"AT+":
                        await reader.readuntil(b"\n")
                        continue
                head = wire.header(lead + await reader.readexactly(wire.HEADER - len(lead)))
                return _Framed(reader, writer, head, await reader.readexactly(head.payload_length))
    except (TimeoutError, wire.FrameError, asyncio.LimitOverrunError):
        return _Bare(reader, writer)


class CollectorListener:
    """The TCP listener on one port; the newest connection is the collector's session."""

    def __init__(self, port: int, advertise: Advertise) -> None:
        self.port, self._advertise = port, advertise
        self._server: asyncio.Server | None = None
        self._session: _Bare | _Framed | None = None
        self._arrived = asyncio.Event()
        self._users: set[str] = set()
        self._newest = 0                                       # the connection that may become the session
        self._opening = 0                                      # connections being told apart: announce none
        self._variant = self._announced = 0                    # the callback line ends, tried in turn
        self._routes: dict[tuple[int, int], wire.Route] = {}   # (device code, unit) → the tunnel that answered

    @property
    def connected(self) -> bool:
        return self._session is not None and self._session.alive

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._newest += 1
        mine = self._newest
        self.drop()                                   # a collector that redials leaves its old socket behind
        self._opening += 1
        try:
            session = await _identify(reader, writer)
        except (OSError, asyncio.IncompleteReadError):
            writer.close()
            return
        finally:
            self._opening -= 1
        if mine != self._newest or self._server is None:     # a newer connection came, or the listener closed
            await session.aclose()
            return
        self._session, self._variant = session, self._announced
        session.start()
        _LOGGER.debug("Collector on port %s from %s: %s", self.port, writer.get_extra_info("peername"),
                      session.describe())
        self._arrived.set()

    async def _ensure_started(self) -> None:
        if self._server is None:                      # OSError (the port is in use) reaches the caller
            self._server = await asyncio.start_server(self._accept, port=self.port, reuse_address=True)

    async def _announce(self, target: str | None) -> None:
        """Tell the collector (or, without its address, every collector on the network) to dial this port."""
        payload = wire.callback(await self._advertise(target), self.port, self._variant)
        self._announced, self._variant = self._variant, self._variant + 1
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, local_addr=("0.0.0.0", 0),
                                                           allow_broadcast=True)
        try:
            transport.sendto(payload, (target or BROADCAST, ANNOUNCE_PORT))
        finally:
            transport.close()
        _LOGGER.debug("Announced %s to %s", payload, target or BROADCAST)

    async def session(self, target: str | None, wait_s: float) -> _Bare | _Framed:
        """The collector's live session; while there is none, announce and wait up to `wait_s` for it to dial in.
        No announce goes out while a connection is being told apart: re-pointed then, the collector would redial."""
        await self._ensure_started()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while not self.connected:
            if loop.time() >= deadline:
                raise ClientClosedError(f"no collector dialled in to port {self.port}")
            self._arrived.clear()
            if not self._opening:
                await self._announce(target)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(min(ANNOUNCE_EVERY_S, deadline - loop.time())):
                    await self._arrived.wait()
        assert self._session is not None
        return self._session

    def route(self, code: int, unit: int) -> wire.Route | None:
        """The tunnel that answered for `unit` behind a collector reporting `code`."""
        return self._routes.get((code, unit))

    def learn(self, code: int, unit: int, route: wire.Route) -> None:
        self._routes[(code, unit)] = route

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
        session, self._session = self._session, None
        if session is not None:
            await session.aclose()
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
        return await self._request(rtu.read_frame(self._device_id, address, count),
                                   lambda reply: rtu.read_reply(reply, self._device_id, count))

    async def write_registers(self, address: int, values: list[int]) -> None:
        await self._request(rtu.write_frame(self._device_id, address, values),
                            lambda reply: rtu.write_reply(reply, self._device_id, address, len(values)))

    async def _request[T](self, request: bytes, parse: Callable[[bytes], T]) -> T:
        session = await self._line.session(self._target, CONNECT_WAIT_S)
        async with session.lock:
            if isinstance(session, _Framed):
                return await self._framed(session, request, parse)
            return await self._bare(session, request, parse)

    async def _bare[T](self, session: _Bare, request: bytes, parse: Callable[[bytes], T]) -> T:
        try:
            return parse(await session.exchange(request, self._timeout_s, self._spacing_s))
        except rtu.RtuException as err:
            raise ModbusExceptionError.from_code(err.code) from err
        except TimeoutError as err:                   # its reply may still come and pass for the next one's
            self._line.drop()
            raise ModbusTimeoutError(f"the collector on port {self._line.port} did not answer") from err
        except (rtu.RtuError, asyncio.LimitOverrunError) as err:
            self._line.drop()
            raise ModbusProtocolError(str(err)) from err
        except (OSError, asyncio.IncompleteReadError) as err:
            self._line.drop()
            raise ModbusConnectionError(f"the collector on port {self._line.port} hung up") from err

    async def _framed[T](self, session: _Framed, request: bytes, parse: Callable[[bytes], T]) -> T:
        """Through the tunnel that answered before, or else each likely one in turn: a reply, even a refusal, proves
        a tunnel. A tunnel with more to try after it waits out its own late answer first, which the collector, busy
        on its serial port until then, would otherwise lose the next request to."""
        known = self._line.route(session.code, self._device_id)
        routes = (known,) if known else wire.routes(session.code, self._device_id)
        failure: ModbusTimeoutError | ModbusProtocolError | None = None
        for index, route in enumerate(routes):
            wait_s = self._timeout_s * (1 if index == len(routes) - 1 else 2)
            try:
                result = parse(await session.forward(request, route, wait_s, self._spacing_s))
            except rtu.RtuException as err:
                self._line.learn(session.code, self._device_id, route)
                raise ModbusExceptionError.from_code(err.code) from err
            except TimeoutError as err:               # before OSError, its base class
                failure = ModbusTimeoutError(f"no answer through the collector on port {self._line.port}")
                failure.__cause__ = err
            except (OSError, asyncio.IncompleteReadError) as err:
                self._line.drop()
                raise ModbusConnectionError(f"the collector on port {self._line.port} hung up") from err
            except rtu.RtuError as err:
                failure = ModbusProtocolError(str(err))
                failure.__cause__ = err
            else:
                self._line.learn(session.code, self._device_id, route)
                return result
        assert failure is not None
        if isinstance(failure, ModbusTimeoutError):
            session.doubt()
        raise failure
