"""The text cable over real byte links (DEVELOPING §7.9): `SerialStream`, opened as an entry opens it, to a text
inverter behind a TCP converter on the loopback (`socket://`) and, on Linux, on a pty, through serialx itself; and the
shipped PI30 and PI18 models over it: the probe in probe order, and a write read back."""
from __future__ import annotations

import asyncio
import errno
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timezone
from functools import partial
from typing import Any

import pytest
import serialx

from custom_components.hybrid_inverter.core.blocks import plan, plausible
from custom_components.hybrid_inverter.core.effects import Port, PortError, TxOk
from custom_components.hybrid_inverter.core.engine import Engine
from custom_components.hybrid_inverter.core.flow import ProbeOutcome, probe_outcome
from custom_components.hybrid_inverter.core.identity import classify
from custom_components.hybrid_inverter.core.state import ReadingKind
from custom_components.hybrid_inverter.core.types import LinkError, LinkTiming
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from custom_components.hybrid_inverter.engines.voltronic.locations import Query
from custom_components.hybrid_inverter.shell.clock import SystemClock
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence
from custom_components.hybrid_inverter.transports.serial_stream import SerialStream
from tests.support.builders import fixture_replies, make_host
from tests.support.fixtures import shipped_catalogue, shipped_profile
from tests.support.links import serial_stream_link
from tests.support.text_inverter import Converter, PtyPort, TextInverter
from tests.support.transports import ENGINES

pytestmark = pytest.mark.wire
T = 0.5                                      # the link timeout on the loopback, seconds
TRANSPORT = SerialStream()
PI30_REPLIES = {"QPI": ["PI30"], "QMOD": ["B"],
                "QPIGS": ["000.0", "00.0", "229.9", "49.9", "0436", "0391", "008", "397", "52.30", "000", "092",
                          "0040", "02.1", "317.4", "00.00", "00006", "00010110", "00", "00", "00680", "010"]}
PI18_REPLIES = {"PI": ["18"], "MOD": ["03"],
                "GS": ["0000", "000", "2299", "499", "0436", "0391", "008", "523", "000", "000", "006", "092",
                       "040", "045", "000", "0680", "0000", "3174", "0000", "0", "2", "0", "0", "0", "0", "1", "1",
                       "1"]}


def _inverter(replies: dict[str, list[str]] = PI30_REPLIES, **kind: Any) -> TextInverter:
    return TextInverter({command: list(fields) for command, fields in replies.items()}, **kind)


@asynccontextmanager
async def _port(port: str, engine: Engine = PI30, *, holder: str = "entry",
                shared: dict[str, Any] | None = None) -> AsyncIterator[Port]:
    """The port `holder` opens through the transport, on one process's `shared` objects."""
    link = serial_stream_link(port=port)
    async with TRANSPORT.open(link, engine, make_host(holder, shared), LinkTiming(T, 0.0)) as opened:
        yield opened


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(2.0):
        while not condition():
            await asyncio.sleep(0.02)


# ---------------------------------------------------------------- a TCP converter (socket://)

@pytest.mark.parametrize("engine, replies, command", [(PI30, PI30_REPLIES, "QPIGS"), (PI18, PI18_REPLIES, "GS")],
                         ids=["pi30", "pi18"])
async def test_a_reply_in_two_segments_is_read_whole(engine: Engine, replies: dict[str, list[str]],
                                                     command: str) -> None:
    """A converter hands a reply on in pieces: the frame is read up to where its dialect ends it."""
    async with Converter(_inverter(replies, dialect=engine.kind, split=True)) as line, \
            _port(line.url, engine) as port:
        assert await port.transact(Query(command)) == tuple(replies[command])
        assert port.connected and line.clients == 1


async def test_a_late_reply_after_a_timeout_is_not_taken_for_the_next_request() -> None:
    """The port stays open after a timeout; the late reply lands during the quiet gap, and the discard before the
    next request drops it."""
    async with Converter(_inverter(late_s=1.5 * T)) as line, _port(line.url) as port:
        with pytest.raises(PortError) as raised:
            await port.transact(Query("QPIGS"))
        assert raised.value.kind == LinkError.TIMEOUT and port.connected
        await asyncio.sleep(T)                        # the quiet gap of one link timeout
        assert await port.transact(Query("QMOD")) == ("B",)
        assert line.clients == 1


async def test_a_reply_that_ends_with_cr_lf_leaves_nothing_for_the_next_one() -> None:
    async with Converter(_inverter(trailing=b"\n")) as line, _port(line.url) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        assert await port.transact(Query("QMOD")) == ("B",)
        assert await port.transact(Query("QPI")) == ("PI30",)


async def test_a_converter_that_hangs_up_costs_one_connection_failure_and_the_next_request_reconnects() -> None:
    """A converter drops the idle client: the port shows down, the next request fails CONNECTION, and the one after
    opens a new connection."""
    async with Converter(_inverter()) as line, _port(line.url) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        line.hang_up()
        await _until(lambda: not port.connected)
        with pytest.raises(PortError) as raised:
            await port.transact(Query("QPI"))
        assert raised.value.kind == LinkError.CONNECTION and not port.connected
        assert await port.transact(Query("QPI")) == ("PI30",)
        assert port.connected and line.clients == 2


# ---------------------------------------------------------------- the shipped models over a converter

async def _probe(url: str) -> ProbeOutcome:
    """The config flow's probe on the text cable without Home Assistant: the identity group of each family that lists
    the cable, in probe order, reads only, until one reads VALID, each family's port opened as a probe opens it."""
    catalogue, link, endpoint, clock = shipped_catalogue(), serial_stream_link(port=url), EndpointRecord(), \
        SystemClock(timezone.utc)
    shared: dict[str, Any] = {}
    found = []
    for family in sorted((family for family in catalogue.families.values() if TRANSPORT.kind in family.transports),
                         key=lambda family: family.probe_order):
        planned = plan(family, tuple(block.key for block in family.identity.blocks))
        async with TRANSPORT.open(link, ENGINES[family.engine], make_host(f"probe-{family.probe_order}", shared),
                                  LinkTiming(T, 0.0)) as port:
            results = await run_sequence(port, planned, clock, quiet_s=family.timing.quiet(T), endpoint=endpoint,
                                         plausible=partial(plausible, family))
        replies = {result.key: result.response for result in results if isinstance(result, TxOk)}
        reading = classify(replies, family) if len(replies) == len(planned) else None
        found.append((family.id, results, reading))
        if reading is not None and reading.kind == ReadingKind.VALID:
            break
    return probe_outcome(found, catalogue, TRANSPORT, frozenset())


async def test_a_probe_reads_a_pi30_unit_and_resolves_its_model() -> None:
    async with Converter(_inverter(fixture_replies("pi30_base"))) as line:
        found = await _probe(line.url)
    assert (found.kind, found.family_id) == ("ok", "pi30_v1") and found.identity is not None
    assert found.resolution is not None and found.resolution.profile_id == "pi30_generic"
    assert (found.identity.serial, found.identity.fields["rated_power_w"]) == ("0000000000001", 4000)


async def test_a_pi18_unit_silent_to_the_pi30_query_is_found_by_the_next_family() -> None:
    """PI30 goes first: its query times out, the quiet gap passes, and the PI18 family reads the unit."""
    async with Converter(_inverter(fixture_replies("pi18_base"), dialect="pi18", silent=True)) as line:
        found = await _probe(line.url)
    assert (found.kind, found.family_id) == ("ok", "pi18_v1") and found.resolution is not None
    assert found.resolution.profile_id == "pi18_generic"


async def test_a_write_goes_out_as_the_model_s_setter_and_reads_back() -> None:
    """The setting's own location makes POP02 (its CRC escaped on the wire), the unit acknowledges it, and the
    setting's block reads the new raw back."""
    model = shipped_profile("pi30_generic")
    spec = model.settings["output_source_priority"]
    block, raw = model.block(spec.block), model.enums["output_source_priority"].raw("sbu")
    inverter = _inverter(fixture_replies("pi30_base"), setters={"POP02": ("QPIRI", 16, "2")})
    async with Converter(inverter) as line, _port(line.url) as port:
        before = await port.transact(block.request())
        assert block.raw(before, spec.at, spec.scale) == 0 and raw == 2
        assert await port.transact(spec.at.write(raw, spec.scale, before)) is None
        assert block.raw(await port.transact(block.request()), spec.at, spec.scale) == raw


# ---------------------------------------------------------------- a tty (a pty pair)

def _ptys_lock() -> bool:
    """Whether a pty can be locked here, as serialx locks every port it opens: Linux, outside a security profile
    that refuses a lock on a device."""
    if sys.platform != "linux":
        return False
    import fcntl
    master, slave = os.openpty()
    try:
        fcntl.flock(slave, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(master)
        os.close(slave)


tty = pytest.mark.skipif(not _ptys_lock(), reason="needs a Linux pty that this host lets a process lock")


@tty
async def test_an_entry_and_its_probe_share_the_tty_that_nobody_else_can_open_meanwhile() -> None:
    shared: dict[str, Any] = {}
    async with PtyPort(_inverter()) as pty, _port(pty.path, shared=shared) as entry:
        assert await entry.transact(Query("QPI")) == ("PI30",)
        async with _port(pty.path, holder="probe-1", shared=shared) as probe:
            assert await probe.transact(Query("QMOD")) == ("B",)
            with pytest.raises(OSError) as refused:
                await serialx.open_serial_connection(pty.path, baudrate=2400)
            assert refused.value.errno == errno.EBUSY
        assert entry.connected and await entry.transact(Query("QPI")) == ("PI30",)


@tty
async def test_a_tty_that_another_opener_holds_is_busy_until_it_lets_go() -> None:
    """A Modbus hub, or any other program, holds the tty with serialx's lock: `port_busy`, and the port opens once
    the other one has closed it."""
    async with PtyPort(_inverter()) as pty, _port(pty.path) as port:
        _, writer = await serialx.open_serial_connection(pty.path, baudrate=2400)
        try:
            with pytest.raises(PortError) as raised:
                await port.transact(Query("QPI"))
        finally:
            writer.close()
            await writer.wait_closed()
        assert TRANSPORT.diagnose(raised.value.kind, frame_seen=False) == "port_busy" and not port.connected
        assert await port.transact(Query("QPI")) == ("PI30",)
