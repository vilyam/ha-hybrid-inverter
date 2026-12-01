"""The text cable (DEVELOPING §7.9) over an in-memory line: serialx's open is patched by a reader and a writer to a
text inverter, so each open, request and close of the port shows."""
from __future__ import annotations

import asyncio
import errno
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
import serialx

from custom_components.hybrid_inverter.core.effects import Port, PortError
from custom_components.hybrid_inverter.core.engine import Engine
from custom_components.hybrid_inverter.core.types import LinkError, LinkTiming
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from custom_components.hybrid_inverter.engines.voltronic.locations import NAK, Query
from custom_components.hybrid_inverter.shell.connect import LinkRefused
from custom_components.hybrid_inverter.transports.ha_modbus import SerialLink
from custom_components.hybrid_inverter.transports.serial_stream import SerialStream, StreamLink
from tests.support.builders import make_host
from tests.support.links import serial_link, serial_stream_link
from tests.support.text_inverter import Serialx, TextInverter

TRANSPORT = SerialStream()
TIMING = LinkTiming(0.2, 0.0)                # the link timeout and the spacing on the in-memory line
REPLIES = {"QPI": ["PI30"], "QMOD": ["L"]}


@pytest.fixture
def serial(monkeypatch: pytest.MonkeyPatch) -> Serialx:
    fake = Serialx(TextInverter({command: list(fields) for command, fields in REPLIES.items()}))
    monkeypatch.setattr(serialx, "open_serial_connection", fake.open_serial_connection)
    return fake


@asynccontextmanager
async def _port(link: StreamLink | None = None, *, holder: str = "entry", shared: dict[str, Any] | None = None,
                timing: LinkTiming = TIMING) -> AsyncIterator[Port]:
    """The port `holder` (an entry, or a probe) opens through the transport, on one process's `shared` objects."""
    async with TRANSPORT.open(link or serial_stream_link(), PI30, make_host(holder, shared), timing) as port:
        yield port


async def _refused(port: Port, command: str) -> PortError:
    with pytest.raises(PortError) as raised:
        await port.transact(Query(command))
    return raised.value


# ---------------------------------------------------------------- the shared port

async def test_the_port_opens_at_the_first_request_with_the_link_s_line_settings(serial: Serialx) -> None:
    """Holding the port opens nothing; the first request opens it with the link's settings and goes out in the
    engine's frame, which names no unit."""
    async with _port(serial_stream_link(baudrate=9600, bytesize=7, parity="E", stopbits=2)) as port:
        assert serial.calls == [] and not port.connected
        assert await port.transact(Query("QPI")) == ("PI30",)
        assert serial.calls == [(("/dev/ttyUSB0",), {"baudrate": 9600, "byte_size": 7, "parity": "E", "stopbits": 2})]
        assert port.connected and serial.lines[0].sent[0][1] == b"QPI\xbe\xac\r"


async def test_holders_share_one_open_port_and_the_last_to_leave_closes_it(serial: Serialx) -> None:
    """An entry and its Reconfigure probe on one port: one open, which the probe's leave keeps for the entry."""
    shared: dict[str, Any] = {}
    async with _port(shared=shared) as entry:
        async with _port(holder="probe-1", shared=shared) as probe:
            assert await probe.transact(Query("QPI")) == ("PI30",)
            assert await entry.transact(Query("QMOD")) == ("L",)
        assert len(serial.lines) == 1 and not serial.lines[0].closed and entry.connected
    assert serial.lines[0].closed and not entry.connected


async def test_a_holder_with_other_line_settings_is_refused_while_the_port_is_held(serial: Serialx) -> None:
    """One port has one set of line settings: another speed is a CONFLICT and leaves the holder's port alone; once
    nobody holds the port, the other speed opens it."""
    shared: dict[str, Any] = {}
    async with _port(shared=shared) as entry:
        assert await entry.transact(Query("QPI")) == ("PI30",)
        with pytest.raises(PortError) as raised:
            async with _port(serial_stream_link(baudrate=9600), holder="probe-1", shared=shared):
                pass
        assert raised.value.kind == LinkError.CONFLICT
        assert await entry.transact(Query("QMOD")) == ("L",) and len(serial.lines) == 1
    async with _port(serial_stream_link(baudrate=9600), holder="probe-2", shared=shared) as probe:
        assert await probe.transact(Query("QPI")) == ("PI30",)
    assert [settings["baudrate"] for _, settings in serial.calls] == [2400, 9600]


# ---------------------------------------------------------------- what keeps the port and what closes it

async def test_a_timeout_a_refusal_and_garbage_keep_the_port(serial: Serialx) -> None:
    """A silent unit leaves its reply to the quiet gap and the next discard; a NAK is the unit's answer; the echo of
    a cable that wires TX to RX is garbage ahead of the reply, which the next discard drops."""
    async with _port() as port:
        serial.inverter.silent = True
        assert (await _refused(port, "QPIGS")).kind == LinkError.TIMEOUT and port.connected
        serial.inverter.silent = False
        refused = await _refused(port, "QPIGS")
        assert (refused.kind, refused.code) == (LinkError.REJECTED, NAK) and port.connected
        serial.inverter.echo = True
        assert (await _refused(port, "QPI")).kind == LinkError.PROTOCOL and port.connected
        serial.inverter.echo = False
        assert await port.transact(Query("QMOD")) == ("L",)
    assert len(serial.lines) == 1


async def test_a_failure_in_flight_closes_the_port_and_the_next_request_opens_it_again(serial: Serialx) -> None:
    """The port breaks under a request (an unplugged adapter): CONNECTION, the port closed although closing it
    reports the same failure, and a new open for the next request."""
    async with _port() as port:
        await port.transact(Query("QPI"))
        serial.lines[0].failure = OSError(errno.EIO, "the adapter is gone")
        assert (await _refused(port, "QPI")).kind == LinkError.CONNECTION
        assert serial.lines[0].closed and not port.connected
        assert await port.transact(Query("QMOD")) == ("L",)
        assert len(serial.lines) == 2 and port.connected


async def test_a_reply_its_far_end_cuts_off_is_a_connection_failure(serial: Serialx) -> None:
    async with _port() as port:
        await port.transact(Query("QPI"))
        serial.lines[0].cut = True
        assert (await _refused(port, "QMOD")).kind == LinkError.CONNECTION and serial.lines[0].closed


async def test_a_line_its_far_end_closed_is_opened_again_by_the_next_request(serial: Serialx) -> None:
    """The far end closes the idle line (a converter that drops an idle client): the port shows down, and the next
    request closes the dead line and goes out on a new one, without a failure and without sending on the old line."""
    async with _port() as port:
        await port.transact(Query("QPI"))
        serial.lines[0].hang_up()
        assert not port.connected
        assert await asyncio.wait_for(port.transact(Query("QPI")), 1.0) == ("PI30",)
        assert serial.lines[0].closed and len(serial.lines[0].sent) == 1
        assert len(serial.lines) == 2 and port.connected


async def test_a_line_its_far_end_closed_unnoticed_costs_one_connection_failure_without_a_spin(
        serial: Serialx) -> None:
    """A line whose end the port has not seen yet (its writer still open) fails the next request at the discard,
    before anything goes out, and the one after opens a new line."""
    async with _port() as port:
        await port.transact(Query("QPI"))
        serial.lines[0].reader.feed_eof()
        assert (await asyncio.wait_for(_refused(port, "QPI"), 1.0)).kind == LinkError.CONNECTION
        assert serial.lines[0].closed and len(serial.lines[0].sent) == 1
        assert await port.transact(Query("QPI")) == ("PI30",) and len(serial.lines) == 2


async def test_recycle_closes_the_port_and_the_next_request_opens_it_again(serial: Serialx) -> None:
    async with _port() as port:
        await port.transact(Query("QPI"))
        await port.recycle()
        assert serial.lines[0].closed and not port.connected
        assert await port.transact(Query("QPI")) == ("PI30",) and len(serial.lines) == 2


class ConfigEntryNotReady(Exception):
    """What Home Assistant's stand-in handler of `esphome-hass://` raises until ESPHome has loaded."""


@pytest.mark.parametrize("refusal, kind, key", [
    (OSError(errno.EBUSY, "locked"), LinkError.PORT_BUSY, "port_busy"),
    (OSError(errno.ENOENT, "gone"), LinkError.PORT_MISSING, "port_missing"),
    (OSError(errno.EACCES, "denied"), LinkError.PORT_ACCESS, "port_access"),
    (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), LinkError.CONNECTION, "cannot_connect_serial_stream"),
    (TimeoutError(), LinkError.CONNECTION, "cannot_connect_serial_stream"),
    (serialx.SerialException("no handler"), LinkError.CONNECTION, "cannot_connect_serial_stream"),
    (ValueError("no port in the URL"), LinkError.CONNECTION, "cannot_connect_serial_stream"),
    (ConfigEntryNotReady("ESPHome has not loaded yet"), LinkError.CONNECTION, "cannot_connect_serial_stream"),
], ids=["busy", "missing", "access", "refused", "connect-timeout", "unknown-scheme", "bad-url", "proxy-not-ready"])
async def test_a_port_that_cannot_be_opened_says_why_and_the_next_request_tries_again(
        serial: Serialx, refusal: BaseException, kind: LinkError, key: str) -> None:
    """Any failure of the open is the port's: an errno says which, and anything else, Home Assistant's serial proxy
    that is not ready yet among them, is a connection that could not be made."""
    serial.refusal = refusal
    async with _port() as port:
        assert (await _refused(port, "QPI")).kind == kind and not port.connected
        assert TRANSPORT.diagnose(kind, frame_seen=False) == key
        serial.refusal = None
        assert await port.transact(Query("QPI")) == ("PI30",)


# ---------------------------------------------------------------- what goes out, and when

async def test_the_spacing_holds_between_the_requests_of_any_holder(serial: Serialx) -> None:
    shared: dict[str, Any] = {}
    timing = LinkTiming(0.2, 0.05)
    async with _port(shared=shared, timing=timing) as entry, \
            _port(holder="probe-1", shared=shared, timing=timing) as probe:
        await entry.transact(Query("QPI"))
        await probe.transact(Query("QMOD"))
    (first, _), (second, _) = serial.lines[0].sent
    assert second - first >= 0.05


async def test_what_the_line_holds_before_a_request_is_dropped(serial: Serialx) -> None:
    """A late reply to an earlier request, and the LF a unit sends after its CR, answer no later request."""
    async with _port() as port:
        await port.transact(Query("QPI"))
        serial.lines[0].reader.feed_data(b"(PI30\x9a\x0b\r\n")
        assert await port.transact(Query("QMOD")) == ("L",)


# ---------------------------------------------------------------- the transport's pure side

def test_the_link_is_a_port_and_the_line_settings_the_modbus_cable_names_alike() -> None:
    """No unit on the wire, so no `device_id`; each field is the serial link's own (one name, one kind), and the
    endpoint is the port: one endpoint record for the port, whatever speaks on it."""
    link, modbus = serial_stream_link(), dict(SerialLink.fields())
    assert [name for name, _ in StreamLink.fields()] == ["port", "baudrate", "bytesize", "parity", "stopbits"]
    assert all(modbus[name] == facts for name, facts in StreamLink.fields())
    assert StreamLink.parse(link.data()) == link and link.data()["transport"] == "serial_stream"
    assert link.endpoint == serial_link().endpoint == "/dev/ttyUSB0"
    with pytest.raises(ValueError):
        assert serial_stream_link(port="").endpoint


def test_it_carries_every_engine_with_frames() -> None:
    assert TRANSPORT.carries(PI30) and TRANSPORT.carries(PI18)
    assert not TRANSPORT.carries(cast(Engine, SimpleNamespace(frames=None)))


async def test_prepare_lets_a_url_pass_and_keeps_a_present_device_by_its_alias() -> None:
    url = serial_stream_link(port="socket://converter.local:8899")
    assert await TRANSPORT.prepare(url, make_host(present=False)) == url
    alias = serial_stream_link(port="/dev/serial/by-id/usb-adapter-ttyUSB0")
    assert await TRANSPORT.prepare(serial_stream_link(), make_host()) == alias
    with pytest.raises(LinkRefused) as refused:
        await TRANSPORT.prepare(serial_stream_link(), make_host(present=False))
    assert (refused.value.field, refused.value.error) == ("port", "port_missing")


def test_prefill_takes_the_line_settings_of_another_text_cable_on_the_port() -> None:
    """Only a text cable on the same port fixes them: a Modbus cable there speaks at its own speed."""
    other = serial_stream_link(baudrate=9600, parity="E")
    elsewhere = serial_stream_link(port="/dev/ttyUSB1")
    assert TRANSPORT.prefill(serial_stream_link(), [serial_link(), elsewhere, other]) == other
    assert TRANSPORT.prefill(serial_stream_link(), [serial_link(), elsewhere]) is None
