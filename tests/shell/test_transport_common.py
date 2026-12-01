"""The pieces the transports share (`transports/common.py`): stream helpers, errno kinds and the stable port."""
from __future__ import annotations

import asyncio
import errno
from types import SimpleNamespace
from typing import Any, cast

import pytest

from custom_components.hybrid_inverter.core.types import LinkError
from custom_components.hybrid_inverter.shell.connect import Host, LinkRefused
from custom_components.hybrid_inverter.transports.common import discard_input, port_error, read_frame, stable_port


def _size(frame: bytes) -> int | None:
    """A toy frame: one length byte, which counts the whole frame."""
    return frame[0] if frame else None


def _reader(data: bytes = b"", eof: bool = False) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


async def test_read_frame_reads_until_the_length_is_known_and_then_the_rest() -> None:
    assert await read_frame(_reader(b"\x04abcXYZ"), _size) == b"\x04abc"


async def test_read_frame_continues_from_the_head_it_is_given() -> None:
    assert await read_frame(_reader(b"cd"), _size, head=b"\x04ab") == b"\x04abc"


async def test_discard_input_drops_what_is_buffered_and_does_not_wait() -> None:
    reader = _reader(b"late reply")
    await discard_input(reader)
    assert reader.at_eof() is False and not reader._buffer          # type: ignore[attr-defined]


async def test_discard_input_on_an_empty_reader_returns() -> None:
    await asyncio.wait_for(discard_input(_reader()), 1)


async def test_discard_input_raises_at_the_end_of_the_stream_instead_of_looping() -> None:
    with pytest.raises(ConnectionResetError):
        await asyncio.wait_for(discard_input(_reader(b"x", eof=True)), 1)


@pytest.mark.parametrize(("code", "kind"), [
    (errno.EBUSY, LinkError.PORT_BUSY), (errno.EADDRINUSE, LinkError.PORT_BUSY), (errno.ENOENT, LinkError.PORT_MISSING),
    (errno.EACCES, LinkError.PORT_ACCESS), (errno.EPERM, LinkError.PORT_ACCESS), (errno.EIO, LinkError.CONNECTION),
    (None, LinkError.CONNECTION)])
def test_port_error_names_the_port_problem_behind_an_errno(code: int | None, kind: LinkError) -> None:
    err = OSError(code, "x") if code is not None else OSError("x")
    assert port_error(err).kind is kind


async def test_stable_port_lets_a_url_pass_and_aliases_a_present_device() -> None:
    host = cast(Host, SimpleNamespace(serial_present=_async(True), serial_by_id=_async("/dev/serial/by-id/x")))
    assert await stable_port("socket://h:1", host, "port", "gone") == "socket://h:1"
    assert await stable_port("/dev/ttyUSB0", host, "port", "gone") == "/dev/serial/by-id/x"


async def test_stable_port_refuses_a_missing_device_on_the_given_field() -> None:
    host = cast(Host, SimpleNamespace(serial_present=_async(False), serial_by_id=_async("")))
    with pytest.raises(LinkRefused) as caught:
        await stable_port("/dev/ttyUSB0", host, "port", "gone")
    assert (caught.value.field, caught.value.error) == ("port", "gone")


def _async(value: Any) -> Any:
    async def answer(*_: object) -> Any:
        return value
    return answer
