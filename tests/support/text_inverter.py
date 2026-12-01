"""A text inverter for the suites: a Voltronic unit that answers PI30 or PI18 queries from a text fixture's replies
(`{command: [field, …]}`) with correct CRCs and takes the setters it is given, and the lines it answers on: a TCP
converter on the loopback, the master side of a pty, and an in-memory line behind serialx's open.

`TextInverter.reply` is the unit: what a whole request gets back, the reply to a query it knows, the acknowledgement
of a setter it takes (which changes the field the setter sets), or its refusal of anything else (silence, by
option); a cable that echoes puts the request ahead of it, and `trailing` follows it. `serve` answers the requests of
one line, one at a time, each up to its CR, which no escaped CRC holds; a late reply and a reply in two writes are
faults of the next reply only.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Self

from custom_components.hybrid_inverter.engines.voltronic.crc import checksum, valid

LOOPBACK = "127.0.0.1"
SPLIT_S = 0.05                     # between the two writes of a split reply: two TCP segments, two reads of a pty
_HEADS = {"pi30": (b"", b""), "pi18": (b"^P", b"^S")}            # what a query's and a setter's text follow
_ANSWERS = {"pi30": (b"(ACK", b"(NAK"), "pi18": (b"^1", b"^0")}   # a setter taken, anything refused


@dataclass(slots=True)
class TextInverter:
    """A unit of the dialect `dialect` ("pi30" or "pi18") whose queries answer `replies` and which takes the
    `setters`: each setter's text and the field it sets, as (command, index, the field's new text)."""

    replies: dict[str, list[str]]
    dialect: str = "pi30"
    setters: dict[str, tuple[str, int, str]] = field(default_factory=dict)
    silent: bool = False               # a request it does not know gets silence, not a refusal
    echo: bool = False                 # the cable wires TX to RX: each request comes back ahead of its reply
    trailing: bytes = b""              # after each reply: b"\n" for a unit that ends its replies with CR LF
    late_s: float = 0.0                # the next reply comes this late
    split: bool = False                # the next reply comes in two writes

    def reply(self, request: bytes) -> bytes | None:
        """The bytes a whole request gets back; None for silence."""
        body = self._answer(request)
        if body is None and self.silent:
            return None
        body = body or _ANSWERS[self.dialect][1]
        return (request if self.echo else b"") + body + checksum(body) + b"\r" + self.trailing

    def _answer(self, request: bytes) -> bytes | None:
        """The body that answers a query it knows or a setter it takes, in its dialect; None for anything else."""
        query, setter = _HEADS[self.dialect]
        body = request[:-3]
        if request[-1:] != b"\r" or not valid(body, request[-3:-1]):
            return None
        if self.dialect == "pi18":                  # «^P» or «^S», the length of the rest in three digits, the text
            if body[2:5] != f"{len(request) - 5:03d}".encode("ascii"):
                return None
            head, body = body[:2], body[5:]
        else:
            head = b""
        text = body.decode("ascii", "replace")
        if head == setter and text in self.setters:
            command, index, value = self.setters[text]
            self.replies[command][index] = value
            return _ANSWERS[self.dialect][0]
        if head == query and text in self.replies:
            return self._data(self.replies[text])
        return None

    def _data(self, fields: list[str]) -> bytes:
        """The body of a reply carrying `fields`, in the unit's dialect."""
        if self.dialect == "pi18":
            data = ",".join(fields).encode("ascii")
            return b"^D" + f"{len(data) + 3:03d}".encode("ascii") + data
        return b"(" + " ".join(fields).encode("ascii")


async def serve(inverter: TextInverter, reader: asyncio.StreamReader,
                send: Callable[[bytes], Awaitable[None]]) -> None:
    """Answer the requests one line brings, one at a time, until the line ends."""
    with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
        while True:
            reply = inverter.reply(await reader.readuntil(b"\r"))
            if reply is None:
                continue
            late_s, split = inverter.late_s, inverter.split
            inverter.late_s, inverter.split = 0.0, False
            cut = len(reply) // 2 if split else 0
            await asyncio.sleep(late_s)
            if cut:
                await send(reply[:cut])
                await asyncio.sleep(SPLIT_S)
            await send(reply[cut:])


class Converter:
    """The inverter behind a transparent TCP converter on the loopback, at `url`: one client after another, counted
    in `clients`; `hang_up` closes the socket of the client connected now."""

    def __init__(self, inverter: TextInverter) -> None:
        self.inverter, self.clients = inverter, 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[Any]] = set()

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._client, LOOPBACK, 0)
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.close()
        self.hang_up()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"socket://{LOOPBACK}:{self._server.sockets[0].getsockname()[1]}"

    def hang_up(self) -> None:
        for writer in self._writers:
            writer.close()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self.clients += 1
        self._tasks.add(task)
        self._writers.add(writer)

        async def send(data: bytes) -> None:
            writer.write(data)
            await writer.drain()

        try:
            await serve(self.inverter, reader, send)
        finally:
            self._writers.discard(writer)
            self._tasks.discard(task)
            writer.close()


class PtyPort:
    """The inverter on the master side of a pty, whose slave `path` a stream opens as a serial port (Linux). The
    slave stays open here as well, so the master reads no hang-up while no stream holds the port."""

    def __init__(self, inverter: TextInverter) -> None:
        self.inverter, self.path = inverter, ""
        self._fds: tuple[int, int] = (-1, -1)
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        master, slave = self._fds = os.openpty()
        os.set_blocking(master, False)
        self.path = os.ttyname(slave)
        reader, loop = asyncio.StreamReader(), asyncio.get_running_loop()
        loop.add_reader(master, self._readable, reader)
        self._task = loop.create_task(serve(self.inverter, reader, self._send))
        return self

    async def __aexit__(self, *_: object) -> None:
        asyncio.get_running_loop().remove_reader(self._fds[0])
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        for fd in self._fds:
            os.close(fd)

    def _readable(self, reader: asyncio.StreamReader) -> None:
        with contextlib.suppress(BlockingIOError):
            reader.feed_data(os.read(self._fds[0], 4096))

    async def _send(self, data: bytes) -> None:
        os.write(self._fds[0], data)


class Line:
    """One open of a port behind serialx's patched open: the inverter answers a request when it is drained, as a
    port's driver hands it on. Without `waits`, a request the inverter leaves unanswered times out at once, for a
    bench that sits out no link timeout."""

    def __init__(self, inverter: TextInverter, *, waits: bool = True) -> None:
        self.reader, self.inverter, self.waits = asyncio.StreamReader(), inverter, waits
        self.sent: list[tuple[float, bytes]] = []       # when each request went out, and its bytes
        self.closed = self.hung_up = False
        self.failure: OSError | None = None              # the next drain fails with it: the port breaks in flight
        self.lost: OSError | None = None                 # what `wait_closed` raises: the port was lost with it
        self.cut = False                                 # the next reply stops halfway, and the far end closes

    def write(self, data: bytes) -> None:
        self.sent.append((asyncio.get_running_loop().time(), bytes(data)))

    async def drain(self) -> None:
        if self.failure is not None:
            self.lost, self.failure = self.failure, None
            raise self.lost
        reply = self.inverter.reply(self.sent[-1][1])
        if reply is None and not self.waits:
            raise TimeoutError("the inverter left the request unanswered")
        if reply is not None:
            self.reader.feed_data(reply[:len(reply) // 2] if self.cut else reply)
        if self.cut:
            self.hang_up()

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        if self.lost is not None:
            raise self.lost

    def is_closing(self) -> bool:
        return self.closed or self.hung_up

    def hang_up(self) -> None:
        """The far end closes the line: what it holds stays readable, then the reader ends."""
        self.hung_up = True
        self.reader.feed_eof()


class Serialx:
    """serialx's open, patched: each open a new line to `inverter`, or the error `refusal`; its arguments kept."""

    def __init__(self, inverter: TextInverter, *, waits: bool = True) -> None:
        self.inverter, self.waits = inverter, waits
        self.lines: list[Line] = []
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.refusal: BaseException | None = None

    async def open_serial_connection(self, *args: Any, **kwargs: Any) -> tuple[asyncio.StreamReader, Line]:
        self.calls.append((args, kwargs))
        if self.refusal is not None:
            raise self.refusal
        self.lines.append(line := Line(self.inverter, waits=self.waits))
        return line.reader, line
