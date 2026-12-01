"""A vendor Wi-Fi collector's link (DEVELOPING §7.8): the TCP listener a collector dials, the UDP command that points
it here, and `CollectorCarrier`, the carrier that `shell.carrier.CodecPort` sends an engine's frames through.

A collector is a TCP client: the callback command sent to its UDP port 58899 re-points it at us, and it dials in
within about a second. It speaks one of two protocols on that socket, told apart when the connection opens.

- AT text lines and the device's bare frames, with no transaction id: the reply to a request is the next frame, so a
  frame that does not answer the request, or a request that timed out, whose reply could still arrive, ends the
  session. The collector's own AT lines are skipped, and the first request drops what the line already holds: the
  heartbeat that told the protocols apart went on to the inverter, and a text inverter may have answered it.
- The framed protocol of `frame.py`: each request goes through a tunnel under a transaction id, so a late answer is
  told apart. The carrier tries the likely tunnels once and keeps the one that answers; heartbeats tell a silent
  inverter from a collector that is gone.

A collector told to re-point while it is connected redials, so the announce goes out only while no session is up
and no connection is being told apart, and an ended session waits for the next request's announce. The announce
goes to the collector's own address; only a setup search broadcasts. The listener refuses a connection from any
address its holders did not name, and a session is a new link session until a request of ours goes out on it. One
listener per port serves one collector: several collectors need a port each. For this transport the carrier is the
link library, so the link timeout is the carrier's (INV13). DEVELOPING §7.8 cites the measurements behind these
facts.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from ...core.effects import PortError, Response
from ...core.types import LinkError, LinkTiming
from ...shell.carrier import Carrier
from ...shell.log import logged
from ..common import discard_input, port_error, read_frame
from . import frame as wire

ANNOUNCE_PORT = 58899                  # the collector's fixed command port
ANNOUNCE_EVERY_S = 3.0                 # while a request waits for a collector, never while one is connected
CONNECT_WAIT_S = 10.0                  # how long a request waits for a session (Collector.opening_s)
IDENTIFY_S = 2.0                       # how long a new connection has to show the framed protocol
HEARTBEAT_EVERY_S = 60.0               # framed protocol: our heartbeat interval, which each heartbeat states
BEAT_WAIT_S = 10.0                     # framed protocol: silence after a heartbeat that ends the session
SEARCH_S = 5.0                         # a setup search: how long it lists the collectors that dial in
BROADCAST = "255.255.255.255"
_PROBE_TID = 0xFF00                    # passed on by a bare collector, it reads as unit 255, function 0: ignored
_LOGGER = logging.getLogger(__name__)    # the read loop's events, which have no function of their own to decorate

type Advertise = Callable[[str | None], Awaitable[str]]    # our address as the collector at that target reaches it


def _utc() -> tuple[int, int, int, int, int, int]:
    now = time.gmtime()
    return now.tm_year, now.tm_mon, now.tm_mday, now.tm_hour, now.tm_min, now.tm_sec


def _heartbeat(tid: int) -> bytes:
    return wire.heartbeat(tid, max(1, round(HEARTBEAT_EVERY_S)), _utc())


def _peer(writer: asyncio.StreamWriter) -> str:
    """The address a connection comes from."""
    peer = writer.get_extra_info("peername")
    return str(peer[0]) if peer else ""


async def _send(command: bytes, target: str, *, broadcast: bool) -> None:
    """One datagram to the collectors' command port. Only a search sets SO_BROADCAST: without it the kernel refuses
    a broadcast address, so an entry's address can never re-point every collector."""
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        asyncio.DatagramProtocol, local_addr=("0.0.0.0", 0), allow_broadcast=broadcast)
    try:
        transport.sendto(command, (target, ANNOUNCE_PORT))
    finally:
        transport.close()


class _Session:
    """One collector connection: one exchange at a time, our spacing between exchanges."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader, self._writer = reader, writer
        self.lock = asyncio.Lock()
        self._idle_from = 0.0
        self.peer = _peer(writer)                      # the collector's address
        self.used = False                              # a request of ours went out on it: no new link session now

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


class _Bare(_Session):
    """AT text lines and the device's bare frames: the reply to a request is the next frame."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        super().__init__(reader, writer)
        self._fresh = True                             # no request went out yet: the line may hold stale input

    def __str__(self) -> str:
        return "AT lines and bare frames"

    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None], timeout_s: float,
                       spacing_s: float) -> bytes:
        """Send one request and return the next frame, whose end `size` finds; the caller holds `lock`. The first
        request drops what the line holds before it goes out, an answer to the identifying heartbeat that would pass
        for its reply; a collector that closed its side meanwhile ends it there with ConnectionResetError, since the
        socket still looks open."""
        await self._begin(spacing_s)
        try:
            if self._fresh:
                self._fresh = False
                await discard_input(self._reader)
            self._writer.write(payload)
            async with asyncio.timeout(timeout_s):
                await self._writer.drain()
                head = await self._reader.readexactly(3)
                while head == b"AT+":                 # a control line of the collector's own, never our reply
                    await self._reader.readuntil(b"\n")
                    head = await self._reader.readexactly(3)
                return await read_frame(self._reader, size, head)
        finally:
            self._idle_from = asyncio.get_running_loop().time()


class _Framed(_Session):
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

    def __str__(self) -> str:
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

    async def forward(self, payload: bytes, route: wire.Route, wait_s: float, spacing_s: float) -> bytes:
        """Send one request through `route` and return the payload of its answer; the caller holds `lock`."""
        await self._begin(spacing_s)
        tid = self._next_tid()
        answer: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._pending[tid] = (route, answer)
        try:
            self._writer.write(wire.forward(tid, route, payload))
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
                if pending is None or pending[1].done():      # a late answer, or the collector's own management
                    _LOGGER.debug("Discarded a collector frame: function %s, transaction %s", head.function, head.tid)
                    continue
                route, answer = pending
                if (head.device_code, head.address) == route:
                    answer.set_result(payload)
                else:                                     # an answer through another tunnel: no reply to this one
                    answer.set_exception(PortError(LinkError.PROTOCOL))
        except (OSError, asyncio.IncompleteReadError, wire.FrameError) as err:
            _LOGGER.debug("The collector connection ended: %r", err)
        finally:
            self.close()

    @logged("The collector stopped answering heartbeats")
    def _gone(self) -> None:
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
            self._gone()


async def _identify(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> _Bare | _Framed:
    """The protocol a new connection speaks. A heartbeat goes out first, as the framed protocol expects; a framed
    collector answers it or speaks first, AT lines possibly ahead of its first frame. Nothing framed within
    IDENTIFY_S means AT lines and bare frames: the heartbeat went on to the inverter, which ignores it, or may refuse
    it if it speaks a text protocol (`_Bare` drops that answer)."""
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
    """The TCP listener on one port. It takes connections only from the collectors its holders named; the newest one
    from such a collector is the session."""

    def __init__(self, port: int, advertise: Advertise) -> None:
        self.port, self._advertise = port, advertise
        self._server: asyncio.Server | None = None
        self._starting = asyncio.Lock()                        # one start of the server at a time
        self._session: _Bare | _Framed | None = None
        self._arrived = asyncio.Event()
        self._holders: dict[str, str | None] = {}              # holder -> its collector's address (None: a search)
        self._searches: list[list[str]] = []                   # the addresses each running search heard from
        self._newest = 0                                       # the connection that may become the session
        self._opening = 0                                      # connections being told apart: announce none
        self._variant = self._announced = 0                    # the callback line ends, tried in turn
        self._routes: dict[tuple[int, int], wire.Route] = {}   # (device code, unit) -> the tunnel that answered

    def _live(self, target: str) -> _Bare | _Framed | None:
        """The session, while it is up and comes from the collector at `target`."""
        session = self._session
        return session if session is not None and session.alive and session.peer == target else None

    def connected_to(self, target: str) -> bool:
        """Whether the collector at `target` has a session that a request of ours already went out on. A new
        connection is a new link session until then, so the endpoint's epoch advances once for it (shell/port.py),
        whichever holder's request comes first."""
        session = self._live(target)
        return session is not None and session.used

    @logged("Collector on port {self.port} from {session.peer}: {session}")
    def _adopt(self, session: _Bare | _Framed) -> None:
        self._session, self._variant = session, self._announced
        session.start()
        self._arrived.set()

    @logged("Refused a connection to port {self.port} from {peer}: no entry names that collector")
    def _refuse(self, writer: asyncio.StreamWriter, peer: str) -> None:
        writer.close()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = _peer(writer)
        for heard in self._searches:
            if peer not in heard:
                heard.append(peer)
        if peer not in self._holders.values():        # refused before it can touch the session
            self._refuse(writer, peer)
            return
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
        self._adopt(session)

    async def _ensure_started(self) -> None:
        async with self._starting:
            if self._server is not None:
                return
            try:
                self._server = await asyncio.start_server(self._accept, host="0.0.0.0", port=self.port,
                                                          reuse_address=True)
            except OSError as err:                    # the port is in use, or not ours to take
                raise port_error(err) from err

    @logged("Announced port {self.port} to {target}")
    async def _announce(self, target: str) -> None:
        """Tell the collector at `target` to dial this port, in the next line end."""
        command = wire.callback(await self._advertise(target), self.port, self._variant)
        self._announced, self._variant = self._variant, self._variant + 1
        await _send(command, target, broadcast=False)

    @logged("Searched port {self.port} for collectors: {result}")
    async def search(self, wait_s: float) -> tuple[str, ...]:
        """The addresses of the collectors that dial in within `wait_s` of a broadcast of the callback command in each
        line end, in the order they came (a setup search, DEVELOPING §7.8). Every collector that hears it dials here
        for the moment, and one that no holder named is refused; the runtime's line-end state stays as it was."""
        await self._ensure_started()
        heard: list[str] = []
        self._searches.append(heard)
        try:
            commands = wire.callbacks(await self._advertise(None), self.port)
            for command in commands:
                await _send(command, BROADCAST, broadcast=True)
                await asyncio.sleep(wait_s / len(commands))
        finally:
            self._searches.remove(heard)
        return tuple(heard)

    async def session(self, target: str, wait_s: float) -> _Bare | _Framed:
        """The live session of the collector at `target`, marked as used; while there is none, announce to it and
        wait up to `wait_s` for it to dial in (PortError CLOSED when it does not). No announce goes out while a
        connection is being told apart: re-pointed then, the collector would redial."""
        await self._ensure_started()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while (session := self._live(target)) is None:
            if loop.time() >= deadline:
                raise PortError(LinkError.CLOSED)
            self._arrived.clear()
            if not self._opening:
                await self._announce(target)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(min(ANNOUNCE_EVERY_S, deadline - loop.time())):
                    await self._arrived.wait()
        session.used = True
        return session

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

    def join(self, user: str, address: str | None) -> None:
        """`user` holds the listener for the collector at `address`; a search holds it for none."""
        self._holders[user] = address

    async def async_leave(self, user: str) -> None:
        """The last holder closes the session and the listener."""
        self._holders.pop(user, None)
        if self._holders:
            return
        session, self._session = self._session, None
        if session is not None:
            await session.aclose()
        if self._server is not None:
            server, self._server = self._server, None
            server.close()
            await server.wait_closed()


class CollectorCarrier(Carrier):
    """The carrier of one unit behind the collector at `target`, on the endpoint's link timing."""

    def __init__(self, line: CollectorListener, unit: int, target: str, timing: LinkTiming) -> None:
        self._line, self._unit, self._target, self._timing = line, unit, target, timing

    @property
    def connected(self) -> bool:
        return self._line.connected_to(self._target)

    async def recycle(self) -> None:
        self._line.drop()

    async def exchange(self, payload: bytes, size: Callable[[bytes], int | None],
                       decode: Callable[[bytes], Response]) -> Response:
        session = await self._line.session(self._target, CONNECT_WAIT_S)
        async with session.lock:
            if isinstance(session, _Framed):
                return await self._framed(session, payload, decode)
            return await self._bare(session, payload, size, decode)

    async def _bare(self, session: _Bare, payload: bytes, size: Callable[[bytes], int | None],
                    decode: Callable[[bytes], Response]) -> Response:
        try:
            reply = await session.exchange(payload, size, self._timing.timeout_s, self._timing.spacing_s)
        except TimeoutError as err:                   # its reply may still come and pass for the next one's
            self._line.drop()
            raise PortError(LinkError.TIMEOUT) from err
        except asyncio.LimitOverrunError as err:
            self._line.drop()
            raise PortError(LinkError.PROTOCOL) from err
        except (OSError, asyncio.IncompleteReadError) as err:
            self._line.drop()
            raise PortError(LinkError.CONNECTION) from err
        try:
            return decode(reply)
        except PortError as err:
            if err.kind == LinkError.PROTOCOL:        # bytes that are no reply: the next frame cannot be trusted
                self._line.drop()
            raise

    async def _framed(self, session: _Framed, payload: bytes, decode: Callable[[bytes], Response]) -> Response:
        """Through the tunnel that answered before, or else each likely one in turn: a reply, even a refusal, proves
        a tunnel. A tunnel with more to try after it waits out its own late answer first, which the collector, busy
        on its serial port until then, would otherwise lose the next request to."""
        known = self._line.route(session.code, self._unit)
        routes = (known,) if known else wire.routes(session.code, self._unit)
        failure = LinkError.UNKNOWN
        for index, route in enumerate(routes):
            wait_s = self._timing.timeout_s * (1 if index == len(routes) - 1 else 2)
            try:
                result = decode(await session.forward(payload, route, wait_s, self._timing.spacing_s))
            except TimeoutError:                      # before OSError, its base class
                failure = LinkError.TIMEOUT
            except (OSError, asyncio.IncompleteReadError) as err:
                self._line.drop()
                raise PortError(LinkError.CONNECTION) from err
            except PortError as err:
                if err.kind != LinkError.REJECTED:    # garbage, or an answer through another tunnel: the next one
                    failure = err.kind
                    continue
                self._line.learn(session.code, self._unit, route)       # a refusal proves the tunnel
                raise
            else:
                self._line.learn(session.code, self._unit, route)
                return result
        if failure == LinkError.TIMEOUT:
            session.doubt()
        raise PortError(failure)
