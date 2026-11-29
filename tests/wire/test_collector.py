"""The collector link over real sockets (DEVELOPING §7.8): our listener and announce against a fake collector that hears
`set>server=…;` on a UDP port, dials the address and answers bare RTU from a fixture's registers."""
from __future__ import annotations

import asyncio
import contextlib
import errno
import socket
from collections.abc import AsyncIterator

import pytest
from modbus_connection import ClientClosedError, ModbusExceptionError, ModbusProtocolError, ModbusTimeoutError

from custom_components.hybrid_inverter.core import rtu
from custom_components.hybrid_inverter.core.effects import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.core.types import LinkError
from custom_components.hybrid_inverter.shell import collector
from custom_components.hybrid_inverter.shell.port import UnitPort, classify_exception
from tests.support.simulator import load

pytestmark = pytest.mark.wire
T = 0.5                                     # the link timeout on the loopback, seconds
LOOPBACK = "127.0.0.1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


async def _here(target: str | None) -> str:
    return LOOPBACK


class FakeCollector(asyncio.DatagramProtocol):
    """A collector: hears the announce, dials the address it names, answers FC03 and FC16 from `registers`."""

    def __init__(self, registers: dict[int, int]) -> None:
        self.registers, self.announces, self.dials = registers, 0, 0
        self.silent_once = self.garbled_once = False
        self._tasks: set[asyncio.Task[None]] = set()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        text = data.decode("ascii")
        assert text.startswith("set>server=") and text.endswith(";")
        host, port = text[len("set>server="):-1].rsplit(":", 1)
        self.announces += 1
        task = asyncio.get_running_loop().create_task(self._dial(host, int(port)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _dial(self, host: str, port: int) -> None:
        reader, writer = await asyncio.open_connection(host, port)
        self.dials += 1
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = await reader.readexactly(7)
                frame = head + await reader.readexactly(1 if head[1] == rtu.READ else head[6] + 2)
                writer.write(self._answer(frame))
                await writer.drain()
        writer.close()

    def _answer(self, frame: bytes) -> bytes:
        unit, function = frame[0], frame[1]
        address = int.from_bytes(frame[2:4], "big")
        count = int.from_bytes(frame[4:6], "big")
        if self.silent_once:
            self.silent_once = False
            return b""
        if address >= 60000:                                  # an address the inverter refuses
            body = bytes((unit, function | 0x80, 2))
        elif function == rtu.READ:
            words = b"".join(self.registers.get(address + i, 0).to_bytes(2, "big") for i in range(count))
            body = bytes((unit, function, len(words))) + words
        else:
            for i in range(count):
                self.registers[address + i] = int.from_bytes(frame[7 + 2 * i:9 + 2 * i], "big")
            body = frame[:6]
        reply = body + rtu.crc16(body).to_bytes(2, "little")
        if self.garbled_once:
            self.garbled_once = False
            return reply[:-1] + bytes((reply[-1] ^ 0xFF,))
        return reply


@contextlib.asynccontextmanager
async def _collector(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeCollector]:
    fake = FakeCollector(load("smg_m1")[0])
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: fake, local_addr=(LOOPBACK, 0))
    monkeypatch.setattr(collector, "ANNOUNCE_PORT", transport.get_extra_info("sockname")[1])
    try:
        yield fake
    finally:
        transport.close()


@contextlib.asynccontextmanager
async def _unit() -> AsyncIterator[collector.CollectorUnit]:
    line = collector.CollectorListener(_free_port(), _here)
    line.join("test")
    unit = collector.CollectorUnit(line, 1, LOOPBACK)
    unit.require_timeout(T)
    try:
        yield unit
    finally:
        await line.async_leave("test")


async def test_a_collector_dials_in_after_one_announce_and_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads and a write go through; the announce went out once, before the collector was connected."""
    async with _collector(monkeypatch) as fake, _unit() as unit:
        expected = [fake.registers.get(201 + i, 0) for i in range(4)]
        assert await unit.read_holding_registers(201, 4) == expected
        for _ in range(3):
            await unit.read_holding_registers(201, 4)
        await unit.write_registers(320, [2])
        assert fake.registers[320] == 2 and unit.connected
        assert (fake.announces, fake.dials) == (1, 1)


async def test_the_port_reads_and_writes_over_a_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    """UnitPort, as the runtime and the probe use it, over the collector unit."""
    async with _collector(monkeypatch) as fake, _unit() as unit:
        port = UnitPort(unit, timeout_s=T, spacing_s=0.05)
        assert await port.transact(ReadRegisters(201, 2)) == (fake.registers.get(201, 0), fake.registers.get(202, 0))
        assert await port.transact(WriteRegisters(320, (1,))) is None and fake.registers[320] == 1


async def test_an_exception_reply_is_a_refusal_and_keeps_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _collector(monkeypatch), _unit() as unit:
        with pytest.raises(ModbusExceptionError) as raised:
            await unit.read_holding_registers(60000, 1)
        assert classify_exception(raised.value).code == 2 and unit.connected


@pytest.mark.parametrize("fault, error", [("silent_once", ModbusTimeoutError), ("garbled_once", ModbusProtocolError)])
async def test_a_reply_that_cannot_be_ours_ends_the_session_and_the_collector_redials(
        monkeypatch: pytest.MonkeyPatch, fault: str, error: type[Exception]) -> None:
    """A silent request or a garbled reply drops the session; the next request announces again and works."""
    async with _collector(monkeypatch) as fake, _unit() as unit:
        await unit.read_holding_registers(201, 1)
        setattr(fake, fault, True)
        with pytest.raises(error):
            await unit.read_holding_registers(201, 1)
        assert not unit.connected
        assert await unit.read_holding_registers(201, 1) == [fake.registers.get(201, 0)]
        assert (fake.announces, fake.dials) == (2, 2)


async def test_without_a_collector_a_request_gives_up_after_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "CONNECT_WAIT_S", 0.3)
    monkeypatch.setattr(collector, "ANNOUNCE_EVERY_S", 0.1)
    monkeypatch.setattr(collector, "ANNOUNCE_PORT", _free_port())    # nobody hears it
    async with _unit() as unit:
        with pytest.raises(ClientClosedError) as raised:
            await unit.read_holding_registers(201, 1)
    assert classify_exception(raised.value).kind == LinkError.CLOSED


async def test_a_listener_port_in_use_is_port_busy() -> None:
    port = _free_port()
    server = await asyncio.start_server(lambda reader, writer: None, port=port)     # something else holds the port
    try:
        unit = collector.CollectorUnit(collector.CollectorListener(port, _here), 1, LOOPBACK)
        with pytest.raises(OSError) as raised:
            await unit.read_holding_registers(201, 1)
    finally:
        server.close()
        await server.wait_closed()
    assert raised.value.errno == errno.EADDRINUSE and classify_exception(raised.value).kind == LinkError.PORT_BUSY
