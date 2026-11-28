"""An in-order Modbus RTU slave on a TCP loopback socket, and the virtual clock it runs on (K05).

It answers one request at a time, in arrival order, like a real single-threaded inverter: a request that arrives
while an earlier one is still being answered waits for it, on any connection. Every reply is traceable:
- an FC03 reply's first word is the address it answers, its second the request's sequence number;
- an FC16 reply echoes its address and quantity (tmodbus checks the echo);
so a late reply that lands on another request shows in the words that request gets. `latency(fc, address,
count)` gives each reply's delay, and `log` records every request with its arrival and reply times on the
monotonic clock. Other unit ids get no reply. Only FC03 and FC16 are understood.

`run_virtual(main)` runs a measurement on an event loop whose monotonic clock moves only when nothing is ready: it
then jumps to the next timer. So every timeout, late reply and quiet gap falls in the order its numbers say,
however busy the machine is. The frames still cross a real loopback socket, and work handed to a thread is waited
for in real time.

The clock assumes that a loopback write is readable at once. That holds on Linux 6.5 and later, where the kernel
delivers it within the writer's system call. Nothing guarantees it elsewhere (macOS, the BSDs, older Linux), and
there a reply still in flight could lose its place to a timer. So before every jump the loop waits up to GRACE_S of
real time for anything to become ready, and jumps only if nothing did: a write readable within GRACE_S still lands
first. Where a write is readable at once, nothing becomes ready in that wait: it changes no outcome and costs GRACE_S
per jump.
"""
from __future__ import annotations

import asyncio
import selectors
import struct
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

FC03, FC16 = 3, 16
GRACE_S = 0.001      # the real wait before a jump; each jump waits all of it, about 2,000 times per run of K05


class _Selector(selectors.DefaultSelector):
    """The real selector; a wait for a timer with nothing ready moves the loop's clock to that timer instead."""

    def __init__(self, loop: VirtualTimeLoop) -> None:
        super().__init__()
        self._loop = loop

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        if self._loop.threads or not timeout:        # a thread at work, no wait (0) or no timer (None): real time
            return super().select(timeout)
        ready = super().select(GRACE_S)              # a write still in flight lands first
        if not ready:
            self._loop.now += timeout                # nothing did: the next timer is due
        return ready


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """An event loop on a virtual monotonic clock that starts at the real one."""

    def __init__(self) -> None:
        self.now = time.monotonic()
        self.threads = 0                             # executor jobs in flight (serialx resolves its URL in one)
        super().__init__(_Selector(self))

    def time(self) -> float:
        """The virtual clock."""
        return self.now

    def run_in_executor(self, executor: Any, func: Callable[..., Any], *args: Any) -> asyncio.Future[Any]:
        """Count the job until its result is back on the loop."""
        future = super().run_in_executor(executor, func, *args)
        self.threads += 1
        future.add_done_callback(self._thread_done)
        return future

    def _thread_done(self, _: object) -> None:
        self.threads -= 1

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        """Join the executor's threads in real time."""
        self.threads += 1
        try:
            await super().shutdown_default_executor(timeout)
        finally:
            self.threads -= 1


def run_virtual[R](main: Coroutine[Any, Any, R]) -> R:
    """Run `main` on a VirtualTimeLoop. Meanwhile time.monotonic() reads that clock too, so the library's frame
    gap, the runtime's SystemClock and this slave's log all agree with the loop's timers."""
    loop = VirtualTimeLoop()
    with mock.patch("time.monotonic", loop.time):
        return asyncio.run(main, loop_factory=lambda: loop)


def crc16(data: bytes) -> bytes:
    """The Modbus RTU CRC of `data`, low byte first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return bytes((crc & 0xFF, crc >> 8))


@dataclass
class Exchange:
    """One request the slave read, and when it answered it (None: not yet, or the link was gone)."""

    seq: int
    fc: int
    address: int
    count: int
    arrived: float
    replied: float | None = None


@dataclass
class K05Slave:
    """The slave; `async with K05Slave(latency) as slave:` serves it on `slave.url` (socket://127.0.0.1:N)."""

    latency: Callable[[int, int, int], float] = lambda fc, address, count: 0.0
    unit_id: int = 1
    log: list[Exchange] = field(default_factory=list)
    _busy: asyncio.Lock = field(default_factory=asyncio.Lock)
    _server: asyncio.Server | None = None

    @property
    def url(self) -> str:
        """The serial device name of the slave for modbus-connection."""
        assert self._server is not None
        return f"socket://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def __aenter__(self) -> K05Slave:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    def exchange(self, seq: int) -> Exchange:
        """The request with sequence number `seq` (1 is the first)."""
        return self.log[seq - 1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while frame := await _read_frame(reader):
                await self._answer(frame, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def _answer(self, frame: bytes, writer: asyncio.StreamWriter) -> None:
        unit, fc, address, count = frame[0], frame[1], *struct.unpack(">HH", frame[2:6])
        exchange = Exchange(len(self.log) + 1, fc, address, count, time.monotonic())
        self.log.append(exchange)
        async with self._busy:                          # one request at a time, in order
            await asyncio.sleep(self.latency(fc, address, count))
            if unit != self.unit_id or fc not in (FC03, FC16) or writer.is_closing():
                return
            if fc == FC03:
                words = ([address, exchange.seq & 0xFFFF] + [0] * count)[:count]
                body = bytes((unit, fc, 2 * count)) + struct.pack(f">{count}H", *words)
            else:
                body = bytes((unit, fc)) + frame[2:6]
            writer.write(body + crc16(body))
            exchange.replied = time.monotonic()


async def _read_frame(reader: asyncio.StreamReader) -> bytes | None:
    """The next FC03 or FC16 request frame, or None at the end of the stream."""
    try:
        head = await reader.readexactly(6)              # unit, function, address, quantity
    except asyncio.IncompleteReadError:
        return None
    if head[1] == FC16:
        size = (await reader.readexactly(1))[0]
        return head + bytes((size,)) + await reader.readexactly(size + 2)
    return head + await reader.readexactly(2)
