"""A text inverter for the suites: a Voltronic unit that answers PI30 or PI18 queries from a text fixture's replies
(`{command: [field, …]}`) with correct CRCs, and the lines it answers on: a TCP converter on the loopback and the
master side of a pty.

`TextInverter.reply` is the unit: what a whole request gets back, the reply to a query it knows or its refusal of
anything else (silence, by option); a cable that echoes puts the request ahead of it, and `trailing` follows it.
`serve` answers the requests of one line, one at a time, each up to its CR, which no escaped CRC holds; a late reply
and a reply in two writes are faults of the next reply only.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Self

from custom_components.hybrid_inverter.engines.voltronic.crc import checksum, valid

LOOPBACK = "127.0.0.1"
SPLIT_S = 0.05                     # between the two writes of a split reply: two TCP segments, two reads of a pty


@dataclass(slots=True)
class TextInverter:
    """A unit of the dialect `dialect` ("pi30" or "pi18") whose queries answer `replies`."""

    replies: dict[str, list[str]]
    dialect: str = "pi30"
    silent: bool = False               # a request it does not know gets silence, not a refusal
    echo: bool = False                 # the cable wires TX to RX: each request comes back ahead of its reply
    trailing: bytes = b""              # after each reply: b"\n" for a unit that ends its replies with CR LF
    late_s: float = 0.0                # the next reply comes this late
    split: bool = False                # the next reply comes in two writes

    def reply(self, request: bytes) -> bytes | None:
        """The bytes a whole request gets back; None for silence."""
        fields = self.replies.get(self._command(request) or "")
        if fields is None and self.silent:
            return None
        return (request if self.echo else b"") + self._frame(fields) + self.trailing

    def _command(self, request: bytes) -> str | None:
        """The text of a query in the unit's dialect whose CRC is valid, else None."""
        body = request[:-3]
        if request[-1:] != b"\r" or not valid(body, request[-3:-1]):
            return None
        if self.dialect == "pi18":                  # «^P», the length of the rest in three digits, the text
            if body[:2] != b"^P" or body[2:5] != f"{len(request) - 5:03d}".encode("ascii"):
                return None
            body = body[5:]
        return body.decode("ascii", "replace")

    def _frame(self, fields: list[str] | None) -> bytes:
        """The reply carrying `fields`, or the refusal for None, in the unit's dialect."""
        if self.dialect == "pi18":
            data = None if fields is None else ",".join(fields).encode("ascii")
            body = b"^0" if data is None else b"^D" + f"{len(data) + 3:03d}".encode("ascii") + data
        else:
            body = b"(NAK" if fields is None else b"(" + " ".join(fields).encode("ascii")
        return body + checksum(body) + b"\r"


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
