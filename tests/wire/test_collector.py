"""The collector link over real sockets (DEVELOPING §7.8): an engine's frames, through `CodecPort`, over our listener
and callback, against a fake collector that hears `set>server=…;` on a UDP port, dials the address and, in either
protocol, passes the requests to an inverter: a Modbus one with a fixture's registers, or a PI30 or PI18 one that
answers from a text fixture."""
from __future__ import annotations

import asyncio
import contextlib
import socket
import struct
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import pytest
from custom_components.hybrid_inverter.core.effects import PortError
from custom_components.hybrid_inverter.core.engine import Engine
from custom_components.hybrid_inverter.core.transport import EntryError
from custom_components.hybrid_inverter.core.types import LinkError
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS, rtu
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from custom_components.hybrid_inverter.engines.voltronic.locations import Query
from custom_components.hybrid_inverter.shell.carrier import CodecPort
from custom_components.hybrid_inverter.transports.collector import CollectorLink
from custom_components.hybrid_inverter.transports.collector import frame as wire
from custom_components.hybrid_inverter.transports.collector import link as collector
from tests.support.builders import fixture_replies
from tests.support.links import collector_link
from tests.support.simulator import load
from tests.support.text_inverter import TextInverter
from custom_components.hybrid_inverter.core.types import LinkTiming

pytestmark = pytest.mark.wire
T = 0.5                                     # the link timeout on the loopback, seconds
LOOPBACK = "127.0.0.1"
STRANGER = "127.0.0.2"                      # another host: Linux answers the whole 127/8 on the loopback
PN = b"Q0123456789ABC"
AT_LINE = b"AT+DTUPN:Q0123456789ABC\r\n"

type Inverter = Callable[[bytes], bytes | None]      # the device on the collector's serial port: a request's reply


@pytest.fixture(autouse=True)
def _quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "IDENTIFY_S", 0.2)
    monkeypatch.setattr(collector, "BEAT_WAIT_S", 0.2)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


async def _here(target: str | None) -> str:
    return LOOPBACK


def _frame(tid: int, code: int, function: int, payload: bytes) -> bytes:
    return struct.pack(">HHHBB", tid, code, len(payload) + 2, 1, function) + payload


class ModbusInverter:
    """A Modbus inverter, unit 1, with a fixture's registers: it ignores anything but a valid request of its own and
    refuses an address from 60000 on."""

    def __init__(self, registers: dict[int, int]) -> None:
        self.registers = registers

    def __call__(self, request: bytes) -> bytes | None:
        """The reply to an RTU request, or None for bytes it ignores."""
        if len(request) < 8 or request[0] != 1 or rtu.crc16(request[:-2]).to_bytes(2, "little") != request[-2:]:
            return None
        function, address, count = request[1], int.from_bytes(request[2:4], "big"), int.from_bytes(request[4:6], "big")
        if address >= 60000:                                  # an address the inverter refuses
            body = bytes((1, function | 0x80, 2))
        elif function == rtu.READ:
            words = b"".join(self.registers.get(address + i, 0).to_bytes(2, "big") for i in range(count))
            body = bytes((1, function, len(words))) + words
        else:
            for i in range(count):
                self.registers[address + i] = int.from_bytes(request[7 + 2 * i:9 + 2 * i], "big")
            body = request[:6]
        return body + rtu.crc16(body).to_bytes(2, "little")

    def words(self, address: int, count: int) -> list[int]:
        return [self.registers.get(address + i, 0) for i in range(count)]


@pytest.fixture
def modbus() -> ModbusInverter:
    return ModbusInverter(load("smg_m1")[0])


class FakeCollector(asyncio.DatagramProtocol):
    """A collector: hears the callback command with one of `ends`, dials the address it names and sends `opening`.
    Bare, it passes each chunk to `inverter`; framed, it answers heartbeats with device code `code` and passes on to
    `inverter` only what comes through the tunnel `route`."""

    def __init__(self, inverter: Inverter, *, framed: bool = False, code: int = 1, route: wire.Route = (1, 0xFF),
                 ends: tuple[bytes, ...] = (b"", b"\r\n", b"\n"), opening: bytes = b"") -> None:
        self.inverter, self.framed, self.code, self.route, self.ends = inverter, framed, code, route, ends
        self.opening = opening
        self.heard = self.announces = self.dials = self.forwards = 0
        self.silent_once = self.garbled_once = self.late_once = self.at_line_once = self.deaf = False
        self.hangs_up = False                 # bare: a connection made now closes its side once it is told apart
        self.unanswered: bytes | None = None  # what that connection received until the listener closed it as well
        self.answers_beats = True
        self._held = b""
        self._tasks: set[asyncio.Task[None]] = set()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.heard += 1
        command, _, end = data.partition(b";")
        assert command.startswith(b"set>server=")
        if end in self.ends:
            host, port = command[len(b"set>server="):].decode("ascii").rsplit(":", 1)
            self.announces += 1
            self._spawn(self._dial(host, int(port)))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _dial(self, host: str, port: int) -> None:
        reader, writer = await asyncio.open_connection(host, port)
        self.dials += 1
        writer.write(self.opening)
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError, wire.FrameError):
            await (self._serve_framed(reader, writer) if self.framed else self._serve_bare(reader, writer))
        writer.close()

    async def _serve_bare(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.hangs_up:                     # silent until the listener has told it apart, then it closes its side
            await asyncio.sleep(2 * collector.IDENTIFY_S)
            writer.write_eof()
            self.unanswered = await reader.read()
            return
        while chunk := await reader.read(4096):
            reply = self._reply(chunk)
            if reply is None or self._silent():
                continue
            if self.at_line_once:
                self.at_line_once = False
                writer.write(b"AT+UPTIME:12345\r\n")
            writer.write(reply)

    async def _serve_framed(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            head = wire.header(await reader.readexactly(wire.HEADER))
            payload = await reader.readexactly(head.payload_length)
            if self.deaf:
                continue
            if head.function == wire.HEARTBEAT:
                if self.answers_beats:
                    writer.write(_frame(head.tid, self.code, wire.HEARTBEAT, PN))
                continue
            self.forwards += 1
            reply = self._reply(payload) if (head.device_code, head.address) == self.route else None
            if reply is None or self._silent():
                continue
            answer, self._held = self._held + wire.forward(head.tid, self.route, reply), b""
            if self.late_once:                        # held back, it reaches us just ahead of the next answer
                self.late_once, self._held = False, answer
                continue
            writer.write(answer)

    def _silent(self) -> bool:
        silent, self.silent_once = self.silent_once, False
        return silent

    def _reply(self, request: bytes) -> bytes | None:
        """The inverter's reply to a request, or None for bytes it ignores; garbled once when asked."""
        reply = self.inverter(request)
        if reply is not None and self.garbled_once:
            self.garbled_once = False
            reply = reply[:-1] + bytes((reply[-1] ^ 0xFF,))
        return reply


@contextlib.asynccontextmanager
async def _collector(monkeypatch: pytest.MonkeyPatch, inverter: Inverter,
                     **kind: Any) -> AsyncIterator[FakeCollector]:
    fake = FakeCollector(inverter, **kind)
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: fake, local_addr=(LOOPBACK, 0))
    monkeypatch.setattr(collector, "ANNOUNCE_PORT", transport.get_extra_info("sockname")[1])
    try:
        yield fake
    finally:
        transport.close()
        await fake.aclose()


@contextlib.asynccontextmanager
async def _line(target: str | None) -> AsyncIterator[collector.CollectorListener]:
    """A listener on a free port, held for the collector at `target` (None: as a search holds it)."""
    line = collector.CollectorListener(_free_port(), _here)
    line.join("test", target)
    try:
        yield line
    finally:
        await line.async_leave("test")


def _codec(line: collector.CollectorListener, target: str = LOOPBACK, timeout_s: float = T,
           spacing_s: float = 0.0, engine: Engine = MODBUS_BLOCKS) -> CodecPort:
    """The engine's port to unit 1 behind the collector at `target`, through `line`."""
    assert engine.frames is not None
    carrier = collector.CollectorCarrier(line, 1, target, LinkTiming(timeout_s, spacing_s))
    return CodecPort(carrier, engine.frames, 1)


@contextlib.asynccontextmanager
async def _port(timeout_s: float = T, spacing_s: float = 0.0,
                engine: Engine = MODBUS_BLOCKS) -> AsyncIterator[CodecPort]:
    """The engine's port to unit 1 behind the collector on the loopback, on a free listener port."""
    async with _line(LOOPBACK) as line:
        yield _codec(line, LOOPBACK, timeout_s, spacing_s, engine)


async def _read(port: CodecPort, address: int, count: int) -> list[int]:
    return list(await port.transact(ReadRegisters(address, count)))


async def _until(condition: Any) -> None:
    async with asyncio.timeout(2.0):
        while not condition():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("framed", [False, True])
async def test_a_collector_dials_in_after_one_announce_and_answers(monkeypatch: pytest.MonkeyPatch,
                                                                   modbus: ModbusInverter, framed: bool) -> None:
    """Reads and a write go through; the announce went out once, before the collector was connected."""
    async with _collector(monkeypatch, modbus, framed=framed) as fake, _port() as port:
        for _ in range(4):
            assert await _read(port, 201, 4) == modbus.words(201, 4)
        assert await port.transact(WriteRegisters(320, (2,))) is None
        assert modbus.registers[320] == 2 and port.connected
        assert (fake.announces, fake.dials) == (1, 1)
        assert fake.forwards == (5 if framed else 0)     # the first tunnel answered: nothing else was tried


@pytest.mark.parametrize("framed", [False, True])
async def test_the_port_keeps_its_spacing(monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter,
                                          framed: bool) -> None:
    """The endpoint's message spacing holds between two requests (INV14)."""
    async with _collector(monkeypatch, modbus, framed=framed), _port(spacing_s=0.05) as port:
        assert await _read(port, 201, 2) == modbus.words(201, 2)
        started = asyncio.get_running_loop().time()
        await port.transact(WriteRegisters(320, (1,)))
        assert asyncio.get_running_loop().time() - started >= 0.05 and modbus.registers[320] == 1


@pytest.mark.parametrize("framed", [False, True])
async def test_an_exception_reply_is_a_refusal_and_keeps_the_session(monkeypatch: pytest.MonkeyPatch,
                                                                     modbus: ModbusInverter, framed: bool) -> None:
    async with _collector(monkeypatch, modbus, framed=framed), _port() as port:
        with pytest.raises(PortError) as raised:
            await _read(port, 60000, 1)
        assert (raised.value.kind, raised.value.code) == (LinkError.REJECTED, 2) and port.connected


@pytest.mark.parametrize("fault, error", [("silent_once", LinkError.TIMEOUT), ("garbled_once", LinkError.PROTOCOL)])
async def test_a_bare_reply_that_cannot_be_ours_ends_the_session_and_the_collector_redials(
        monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter, fault: str, error: LinkError) -> None:
    """A silent request or a garbled reply drops the session; the next request announces again and works."""
    async with _collector(monkeypatch, modbus) as fake, _port() as port:
        await _read(port, 201, 1)
        setattr(fake, fault, True)
        with pytest.raises(PortError) as raised:
            await _read(port, 201, 1)
        assert raised.value.kind == error and not port.connected
        assert await _read(port, 201, 1) == modbus.words(201, 1)
        assert (fake.announces, fake.dials) == (2, 2)


async def test_a_bare_collector_may_speak_first_and_add_at_lines(monkeypatch: pytest.MonkeyPatch,
                                                                 modbus: ModbusInverter) -> None:
    """AT lines on connecting and ahead of a reply are the collector's own: skipped, and the session stays."""
    async with _collector(monkeypatch, modbus, opening=AT_LINE) as fake, _port() as port:
        fake.at_line_once = True
        assert await _read(port, 201, 3) == modbus.words(201, 3)
        assert await _read(port, 210, 2) == modbus.words(210, 2)
        assert fake.dials == 1 and port.connected


async def test_a_framed_collector_that_speaks_first_is_known_by_its_own_frame(monkeypatch: pytest.MonkeyPatch,
                                                                              modbus: ModbusInverter) -> None:
    """An AT line and the collector's own heartbeat on connecting: framed, though it never answers ours."""
    async with _collector(monkeypatch, modbus, framed=True, opening=AT_LINE + _frame(1, 1, wire.HEARTBEAT, PN)) \
            as fake, _port() as port:
        fake.answers_beats = False
        assert await _read(port, 201, 2) == modbus.words(201, 2)
        assert fake.forwards == 1


async def test_the_tunnel_is_found_once_and_kept(monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter) -> None:
    """A collector reporting 258 that answers only through (258, unit 1): the fourth tunnel tried, and kept."""
    async with _collector(monkeypatch, modbus, framed=True, code=258, route=(258, 1)) as fake, _port(0.1) as port:
        assert await _read(port, 201, 2) == modbus.words(201, 2)
        assert fake.forwards == 4
        await port.recycle()                         # a new session of the same collector keeps the tunnel
        assert await _read(port, 201, 2) == modbus.words(201, 2)
        assert fake.forwards == 5 and fake.dials == 2


async def test_a_framed_timeout_keeps_the_session_and_a_late_answer_is_not_taken_for_the_next(
        monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter) -> None:
    async with _collector(monkeypatch, modbus, framed=True) as fake, _port() as port:
        await _read(port, 201, 1)
        fake.late_once = True
        with pytest.raises(PortError) as raised:
            await _read(port, 201, 2)
        assert raised.value.kind == LinkError.TIMEOUT and port.connected
        assert await _read(port, 210, 3) == modbus.words(210, 3)
        assert fake.dials == 1


async def test_a_framed_collector_that_is_gone_ends_the_session(monkeypatch: pytest.MonkeyPatch,
                                                                modbus: ModbusInverter) -> None:
    """A request goes unanswered and so does the heartbeat after it: the session ends, and the collector, back,
    dials in again with the next request."""
    async with _collector(monkeypatch, modbus, framed=True) as fake, _port() as port:
        await _read(port, 201, 1)
        fake.deaf = True
        with pytest.raises(PortError):
            await _read(port, 201, 1)
        await _until(lambda: not port.connected)
        fake.deaf = False
        assert await _read(port, 201, 1) == modbus.words(201, 1)
        assert fake.dials == 2


async def test_the_callback_line_ends_are_tried_in_turn_and_the_one_that_worked_is_kept(
        monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter) -> None:
    monkeypatch.setattr(collector, "ANNOUNCE_EVERY_S", 0.1)
    async with _collector(monkeypatch, modbus, ends=(b"\n",)) as fake, _port() as port:
        await _read(port, 201, 1)
        assert (fake.heard, fake.dials) == (3, 1)
        await port.recycle()
        await _read(port, 201, 1)
        assert (fake.heard, fake.dials) == (4, 2)


async def test_without_a_collector_a_request_gives_up_after_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "CONNECT_WAIT_S", 0.3)
    monkeypatch.setattr(collector, "ANNOUNCE_EVERY_S", 0.1)
    monkeypatch.setattr(collector, "ANNOUNCE_PORT", _free_port())    # nobody hears it
    async with _port() as port:
        with pytest.raises(PortError) as raised:
            await _read(port, 201, 1)
    assert raised.value.kind == LinkError.CLOSED


async def test_a_connection_from_an_address_no_holder_named_is_refused_and_the_session_stays(
        monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter) -> None:
    """Another host dials the listener: it is closed before it is told apart, and the collector's session goes on as
    it was, with no new announce and no new link session."""
    async with _collector(monkeypatch, modbus) as fake, _line(LOOPBACK) as line:
        port = _codec(line)
        assert await _read(port, 201, 2) == modbus.words(201, 2)
        reader, writer = await asyncio.open_connection(LOOPBACK, line.port, local_addr=(STRANGER, 0))
        assert await asyncio.wait_for(reader.read(), 2.0) == b""
        writer.close()
        assert port.connected and await _read(port, 201, 2) == modbus.words(201, 2)
        assert (fake.announces, fake.dials) == (1, 1)


async def test_a_redial_is_one_new_link_session_for_every_holder(monkeypatch: pytest.MonkeyPatch,
                                                                 modbus: ModbusInverter) -> None:
    """A holder that joins a session already used finds it connected, so a probe next to an entry starts no link
    session; a redial leaves every holder unconnected until the first request on the new session, which counts for
    all of them."""
    async with _collector(monkeypatch, modbus) as fake, _line(LOOPBACK) as line:
        entry = _codec(line)
        assert not entry.connected                          # nothing went out yet: its first request opens a session
        await _read(entry, 201, 1)
        probe = _codec(line)
        assert entry.connected and probe.connected
        fake._spawn(fake._dial(LOOPBACK, line.port))      # the collector redials, as after a re-point
        await _until(lambda: not entry.connected)
        assert not probe.connected
        assert await _read(probe, 201, 1) == modbus.words(201, 1)
        assert entry.connected and probe.connected and (fake.announces, fake.dials) == (1, 2)


async def test_a_holder_for_another_address_never_reads_through_the_live_session(
        monkeypatch: pytest.MonkeyPatch, modbus: ModbusInverter) -> None:
    """The live session is the collector at the loopback; a holder for another address announces to that one and
    gives up waiting for it, instead of reading the inverter behind a collector it did not name."""
    monkeypatch.setattr(collector, "CONNECT_WAIT_S", 0.3)
    async with _collector(monkeypatch, modbus) as fake, _line(LOOPBACK) as line:
        await _read(_codec(line), 201, 1)
        line.join("probe", STRANGER)
        try:
            with pytest.raises(PortError) as raised:
                await _read(_codec(line, STRANGER), 201, 1)
        finally:
            await line.async_leave("probe")
        assert raised.value.kind == LinkError.CLOSED and (fake.heard, fake.dials) == (1, 1)


async def test_a_search_lists_each_collector_once_and_adopts_none(monkeypatch: pytest.MonkeyPatch,
                                                                 modbus: ModbusInverter) -> None:
    """A search broadcasts the command once in each line end and lists the collector that dialled after each, once;
    no holder named it, so it is refused, and the runtime's line-end state stays where it was."""
    monkeypatch.setattr(collector, "BROADCAST", LOOPBACK)          # what the fake on the loopback hears
    async with _collector(monkeypatch, modbus) as fake, _line(None) as line:
        assert await line.search(0.6) == (LOOPBACK,)
        assert (fake.heard, fake.dials) == (3, 3) and not line.connected_to(LOOPBACK)
        assert (line._variant, line._announced) == (0, 0)        # a search is no runtime announce


@pytest.mark.parametrize("host", ["collector.local", "fe80::1", "", "255.255.255.255", "224.0.0.1", "127.0.0.1",
                                  "0.0.0.0", "192.168.001.010"])
def test_a_collector_link_takes_only_an_ipv4_address_of_one_device(host: str) -> None:
    """The command and the listener's check need one device's IPv4 address: anything else is no link, from the form
    or from the stored entry."""
    assert CollectorLink.parse(collector_link().data()) == collector_link()
    with pytest.raises(EntryError):
        CollectorLink(tcp_port=8899, host=host, device_id=1)
    with pytest.raises(EntryError):
        CollectorLink.parse({**collector_link().data(), "host": host})


async def test_a_listener_port_in_use_is_port_busy() -> None:
    port_number = _free_port()
    server = await asyncio.start_server(lambda reader, writer: None, port=port_number)   # something else holds it
    try:
        carrier = collector.CollectorCarrier(collector.CollectorListener(port_number, _here), 1, LOOPBACK,
                                             LinkTiming(T, 0.0))
        assert MODBUS_BLOCKS.frames is not None
        with pytest.raises(PortError) as raised:
            await CodecPort(carrier, MODBUS_BLOCKS.frames, 1).transact(ReadRegisters(201, 1))
    finally:
        server.close()
        await server.wait_closed()
    assert raised.value.kind == LinkError.PORT_BUSY


# ---------------------------------------------------------------- a text inverter (PI30, PI18) behind the collector

def _text(fixture: str, dialect: str = "pi30", **kind: Any) -> TextInverter:
    """A text inverter of `dialect` that answers from the text fixture `fixture`."""
    return TextInverter(fixture_replies(fixture), dialect, **kind)


@pytest.mark.parametrize("engine, fixture, query, code, route, tried", [
    (PI30, "pi30_base", "QPI", 258, (258, wire.UART), 3),
    (PI30, "pi30_base", "QPI", 2428, (258, wire.UART), 5),
    (PI18, "pi18_base", "PI", 258, (2452, 1), 6),
], ids=["pi30-reported", "pi30-cloud-code", "pi18-last"])
async def test_a_framed_collector_carries_a_text_inverter_through_the_tunnel_that_answers(
        monkeypatch: pytest.MonkeyPatch, engine: Engine, fixture: str, query: str, code: int, route: wire.Route,
        tried: int) -> None:
    """The likely tunnels are tried in turn: behind a collector that reports 258, a PI30 unit answers at the third,
    (258, 255); behind one that reports a cloud device code (2428), at the fifth, after that code's two and the
    Modbus tunnel's two; a PI18 unit that answers only at (2452, 1), at the last. The tunnel is kept for the unit."""
    inverter = _text(fixture, engine.kind)
    expected = tuple(inverter.replies[query])
    async with _collector(monkeypatch, inverter.reply, framed=True, code=code, route=route) as fake, \
            _line(LOOPBACK) as line:
        port = _codec(line, timeout_s=0.1, engine=engine)
        assert await port.transact(Query(query)) == expected
        assert fake.forwards == tried and line.route(code, 1) == route
        assert await port.transact(Query(query)) == expected and fake.forwards == tried + 1


async def test_a_framed_text_reply_that_ends_with_cr_lf_decodes_and_its_tunnel_is_kept(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The tunnel hands over the whole reply, the LF after its CR included: the frame ends at the CR, the reply
    proves the tunnel, and a new session of the same collector goes through it at once."""
    inverter = _text("pi30_base", trailing=b"\n")
    async with _collector(monkeypatch, inverter.reply, framed=True, code=258, route=(258, wire.UART)) as fake, \
            _port(0.1, engine=PI30) as port:
        assert await port.transact(Query("QPIGS")) == tuple(inverter.replies["QPIGS"])
        await port.recycle()
        assert await port.transact(Query("QMOD")) == tuple(inverter.replies["QMOD"])
        assert (fake.forwards, fake.dials) == (4, 2)


async def test_the_first_bare_request_drops_the_inverter_s_answer_to_the_heartbeat(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """On a bare collector the heartbeat that tells the protocols apart goes on to a text inverter, which refuses
    it; the refusal waits in the line, and the first request drops it before it goes out, so it reads its own
    reply and the session stays."""
    inverter = _text("pi30_base")
    refusal = inverter.reply(wire.heartbeat(0xFF00, 60, (2026, 11, 29, 17, 5, 9)))
    assert refusal is not None and refusal.startswith(b"(NAK")
    async with _collector(monkeypatch, inverter.reply) as fake, _port(engine=PI30) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        assert await port.transact(Query("QMOD")) == tuple(inverter.replies["QMOD"])
        assert fake.dials == 1 and port.connected


def _hung_up(line: collector.CollectorListener) -> bool:
    """Whether the listener's session has met the end of its stream: its collector closed its side, and nothing is
    left to read."""
    session = line._session
    return session is not None and session._reader.at_eof()


async def test_a_bare_collector_that_closed_its_side_before_the_first_request_ends_the_session(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The collector redials and closes its side once it is told apart. The socket still looks open, so the first
    request on it goes ahead, and its discard meets the end of the stream before the request goes out: CONNECTION
    and a dropped session, not a loop; the next request announces again, and the collector answers."""
    async with _collector(monkeypatch, _text("pi30_base").reply) as fake, _line(LOOPBACK) as line:
        port = _codec(line, engine=PI30)
        assert await port.transact(Query("QPI")) == ("PI30",)
        fake.hangs_up = True
        fake._spawn(fake._dial(LOOPBACK, line.port))      # no request waits: the session is told apart, then ends
        await _until(lambda: _hung_up(line))
        fake.hangs_up = False
        with pytest.raises(PortError) as raised:
            await port.transact(Query("QPI"))
        assert raised.value.kind == LinkError.CONNECTION and not port.connected
        await _until(lambda: fake.unanswered is not None)
        assert b"QPI" not in (fake.unanswered or b"")      # the heartbeat only: the request never went out
        assert await port.transact(Query("QPI")) == ("PI30",)
        assert (fake.announces, fake.dials) == (2, 3)
