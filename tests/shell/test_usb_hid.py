"""The inverter's own USB port (DEVELOPING §7.10) over a socket pair whose messages are reports: an injected opener
hands the transport a node that stands in for /dev/hidrawN, with the text inverter behind its HID bridge, and an
injected /sys/class/hidraw tree names each node's device, so every report, open and close shows."""
from __future__ import annotations

import asyncio
import errno
import shutil
import socket
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from custom_components.hybrid_inverter.core.effects import Port, PortError
from custom_components.hybrid_inverter.core.engine import Engine
from custom_components.hybrid_inverter.core.types import LinkError, LinkTiming
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from custom_components.hybrid_inverter.engines.voltronic.locations import Query
from custom_components.hybrid_inverter.shell.connect import LinkRefused
from custom_components.hybrid_inverter.transports.usb_hid import REPORT, HidLink, UsbHid
from tests.support.builders import fixture_replies, make_host
from tests.support.links import usb_hid_link
from tests.support.text_inverter import TextInverter

TIMING = LinkTiming(0.2, 0.0)                    # the link timeout and the spacing on the socket pair
INVERTER, KEYBOARD = "0003:00000665:00005161", "0003:0000046D:0000C31C"      # HID_ID: bus, vendor, product
QPIGS = tuple(fixture_replies("pi30_base")["QPIGS"])
QPI_REPORT = bytes.fromhex("00 51 50 49 BE AC 0D 00 00")         # QPI, its CRC and CR, padded: one report
QMOD_REPORT = bytes.fromhex("00 51 4D 4F 44 49 C1 0D 00")


def _pairs_keep_messages() -> bool:
    """Whether a socket pair here keeps each message whole, as the stand-in node needs (AF_UNIX SOCK_SEQPACKET, which
    Linux has)."""
    try:
        pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    except (AttributeError, OSError):
        return False
    for end in pair:
        end.close()
    return True


pytestmark = pytest.mark.skipif(not _pairs_keep_messages(),
                                reason="needs socket pairs that keep message bounds (AF_UNIX SOCK_SEQPACKET)")


class Node:
    """A hidraw node over a socket pair whose messages are reports, with the inverter behind the device's end. The
    integration holds this object as the node's file; the device takes each report written to it and, once a
    request's CR is in, sends the reply in 8-byte reports padded with 0x00, as the inverter's HID bridge does."""

    def __init__(self, path: str, inverter: TextInverter) -> None:
        self.path, self.inverter = path, inverter
        self._end, self._device = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.received: list[bytes] = []                  # each report the device took, its report number included
        self.writers: set[int] = set()                   # the threads that wrote to the node
        self.reads = 0
        self.failure: OSError | None = None              # every read fails with it: the device was unplugged
        self.hold: threading.Event | None = None         # a write waits for it: a transfer the device holds up
        self._request = b""

    @property
    def closed(self) -> bool:
        return self._end.fileno() < 0

    def fileno(self) -> int:
        return self._end.fileno()

    def read(self, size: int) -> bytes:
        self.reads += 1
        if self.failure is not None:
            raise self.failure
        return self._end.recv(size)

    def write(self, report: bytes) -> int:
        if self.closed:                                  # as a closed file answers
            raise ValueError("I/O operation on closed file")
        self.writers.add(threading.get_ident())
        if self.hold is not None:
            self.hold.wait(5)
        sent = self._end.send(report)
        self._take(self._device.recv(64))
        return sent

    def close(self) -> None:
        self._end.close()
        self._device.close()

    def send(self, data: bytes) -> None:
        """The device sends `data` in 8-byte reports, the last one padded with 0x00."""
        for start in range(0, len(data), REPORT):
            self._device.send(data[start:start + REPORT].ljust(REPORT, b"\x00"))

    def _take(self, report: bytes) -> None:
        """A request's reports collected up to its CR, their report numbers and padding dropped; then the reply."""
        self.received.append(report)
        self._request += report[1:]
        if b"\r" in self._request:
            frame, self._request = self._request[:self._request.index(b"\r") + 1], b""
            reply = self.inverter.reply(frame)
            if reply is not None:
                self.send(reply)


class Hid:
    """This host's hidraw class for one test: `tree` stands in for /sys/class/hidraw, and each open of a node (in the
    transport's worker thread) makes a new `Node`, or fails with `refusal`."""

    def __init__(self, tree: Path, inverter: TextInverter) -> None:
        self.tree, self.inverter = tree, inverter
        self.nodes: list[Node] = []
        self.refusal: OSError | None = None

    def plug(self, name: str, hid_id: str = INVERTER) -> None:
        """A node whose device has the ID `hid_id`."""
        device = self.tree / name / "device"
        device.mkdir(parents=True, exist_ok=True)
        (device / "uevent").write_text(f"DRIVER=hid-generic\nHID_ID={hid_id}\nHID_NAME=USB HID device\n",
                                       encoding="ascii")

    def unplug(self, name: str) -> None:
        shutil.rmtree(self.tree / name)

    def open(self, path: str) -> Node:
        if self.refusal is not None:
            raise self.refusal
        self.nodes.append(node := Node(path, self.inverter))
        return node

    @property
    def transport(self) -> UsbHid:
        return UsbHid(self.tree, self.open)      # type: ignore[arg-type]    # a Node is the file it stands in for


def _hid(tree: Path, nodes: dict[str, str]) -> Hid:
    """A PI30 unit's host whose hidraw class holds `nodes`: name -> the ID of its device."""
    hid = Hid(tree, TextInverter(fixture_replies("pi30_base")))
    for name, hid_id in nodes.items():
        hid.plug(name, hid_id)
    return hid


@pytest.fixture
def hid(tmp_path: Path) -> Iterator[Hid]:
    """One inverter, a PI30 unit, on /dev/hidraw0."""
    host = _hid(tmp_path / "hidraw", {"hidraw0": INVERTER})
    yield host
    for node in host.nodes:
        node.close()


@asynccontextmanager
async def _port(hid: Hid, engine: Engine = PI30, *, holder: str = "entry", shared: dict[str, Any] | None = None,
                timing: LinkTiming = TIMING) -> AsyncIterator[Port]:
    """The port `holder` (an entry, or a probe) opens on /dev/hidraw0, on one process's `shared` objects."""
    async with hid.transport.open(usb_hid_link(), engine, make_host(holder, shared), timing) as port:
        yield port


async def _refused(port: Port, command: str) -> PortError:
    with pytest.raises(PortError) as raised:
        await port.transact(Query(command))
    return raised.value


# ---------------------------------------------------------------- the reports

async def test_a_request_of_eight_bytes_is_one_report(hid: Hid) -> None:
    """QPIGS with its CRC and CR is eight bytes: one report behind the report number 0, and no second one. Its reply
    comes in reports of its own and reads as one frame."""
    async with _port(hid) as port:
        assert await port.transact(Query("QPIGS")) == QPIGS
    assert hid.nodes[0].received == [bytes.fromhex("00 51 50 49 47 53 B7 A9 0D")]


async def test_a_longer_request_is_cut_into_reports_and_the_last_one_padded(hid: Hid) -> None:
    """^P005GS with its CRC 58 14 and CR is ten bytes: two reports, the second its last two bytes and 0x00."""
    hid.inverter = TextInverter(fixture_replies("pi18_base"), dialect="pi18")
    async with _port(hid, PI18) as port:
        assert len(await port.transact(Query("GS"))) == 28
    assert hid.nodes[0].received == [bytes.fromhex("00 5E 50 30 30 35 47 53 58"),
                                     bytes.fromhex("00 14 0D 00 00 00 00 00 00")]


async def test_the_padding_after_a_reply_s_cr_never_leads_the_next_reply(hid: Hid) -> None:
    """The device pads a reply's last report with 0x00 after the CR: the frame ends at the CR, and the next request's
    discard drops the rest, which would otherwise garble the next reply."""
    async with _port(hid) as port:
        assert await port.transact(Query("QMOD")) == ("L",)          # «(L», CRC, CR: one report and 0x00 three times
        assert await port.transact(Query("QPI")) == ("PI30",)
        assert await port.transact(Query("QPIGS")) == QPIGS
        assert await port.transact(Query("QMOD")) == ("L",)


async def test_the_reports_are_written_in_a_worker_thread(hid: Hid) -> None:
    """A write to a node is a USB transfer the kernel waits on, so it never runs on the event loop."""
    async with _port(hid) as port:
        await port.transact(Query("QPI"))
    assert hid.nodes[0].writers and threading.get_ident() not in hid.nodes[0].writers


# ---------------------------------------------------------------- a node that fails, a send that runs late

async def test_a_node_that_fails_is_read_no_more_and_its_request_fails_to_connect(hid: Hid) -> None:
    """After an unplug every read fails with EIO while poll keeps reporting the node: the first failure stops the
    loop reading it, so nothing spins, and ends the reader, so the request fails CONNECTION and the node is closed;
    the next request opens it again."""
    async with _port(hid) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        node = hid.nodes[0]
        fd, reads = node.fileno(), node.reads
        node.failure = OSError(errno.EIO, "the device is gone")
        assert (await _refused(port, "QMOD")).kind == LinkError.CONNECTION
        await asyncio.sleep(0.05)                    # the loop would have read the node again, were it still read
        assert node.reads == reads + 1 and node.closed and not port.connected
        assert not asyncio.get_running_loop().remove_reader(fd)
        assert await port.transact(Query("QMOD")) == ("L",) and len(hid.nodes) == 2


@pytest.mark.parametrize("command, report, reply", [("QPI", QPI_REPORT, ("PI30",)), ("QMOD", QMOD_REPORT, ("L",))],
                         ids=["a-whole-report", "padding-unread"])
async def test_a_node_that_fails_between_requests_shows_the_port_down(
        hid: Hid, command: str, report: bytes, reply: tuple[str, ...]) -> None:
    """A node that fails while no request runs shows the port down at once, also while the padding of the last
    reply («(L», its CRC and CR: five bytes of a report) still waits for the next discard; the next request opens the
    node again, and nothing goes out on the failed one."""
    async with _port(hid) as port:
        assert await port.transact(Query(command)) == reply
        node = hid.nodes[0]
        node.failure = OSError(errno.EIO, "the device is gone")
        node.send(b"(")                              # poll reports the node: its read fails
        await asyncio.sleep(0.05)
        assert not port.connected
        assert await port.transact(Query("QMOD")) == ("L",) and len(hid.nodes) == 2
        assert node.received == [report] and node.closed


async def test_a_send_its_timeout_cut_goes_out_alone_and_its_late_reply_answers_nothing(hid: Hid) -> None:
    """The device holds a transfer up past the link timeout: TIMEOUT, the node kept. A request while that send still
    runs waits for it and fails as a timeout without going out; the late reply then goes with the next discard, and
    the next request gets its own."""
    async with _port(hid) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        node = hid.nodes[0]
        node.hold = threading.Event()
        assert (await _refused(port, "QMOD")).kind == LinkError.TIMEOUT and port.connected
        asyncio.get_running_loop().call_later(0.05, node.hold.set)
        assert (await _refused(port, "QPI")).kind == LinkError.TIMEOUT
        await asyncio.sleep(0.05)                    # the late reply to QMOD is in
        assert await port.transact(Query("QPI")) == ("PI30",)
    assert node.received == [QPI_REPORT, QMOD_REPORT, QPI_REPORT]


async def test_closing_lets_a_running_send_end_then_closes_the_node(hid: Hid) -> None:
    async with _port(hid) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        node = hid.nodes[0]
        node.hold = threading.Event()
        assert (await _refused(port, "QMOD")).kind == LinkError.TIMEOUT
        closing = asyncio.create_task(port.recycle())
        await asyncio.sleep(0.05)
        assert not closing.done() and not node.closed
        node.hold.set()
        await closing
        assert node.closed and node.received == [QPI_REPORT, QMOD_REPORT] and not port.connected


async def test_a_recycle_under_another_holder_s_request_fails_it_as_a_lost_connection(hid: Hid) -> None:
    """An entry recycles the shared node (it holds its device lock, not the endpoint's) under its probe's request: a
    request still in its spacing finds the node closed and fails CONNECTION without a write to the closed file, and
    one already waiting for its reply fails at once instead of waiting out its timeout."""
    shared: dict[str, Any] = {}
    timing, loop = LinkTiming(1.0, 0.1), asyncio.get_running_loop()
    async with _port(hid, shared=shared, timing=timing) as entry, \
            _port(hid, holder="probe-1", shared=shared, timing=timing) as probe:
        assert await entry.transact(Query("QPI")) == ("PI30",)
        spacing = asyncio.create_task(_refused(probe, "QMOD"))
        await asyncio.sleep(0.02)
        await entry.recycle()
        assert (await spacing).kind == LinkError.CONNECTION and hid.nodes[0].received == [QPI_REPORT]
        hid.inverter.silent = True
        reading = asyncio.create_task(_refused(probe, "QX"))         # a query the unit leaves unanswered
        await asyncio.sleep(0.2)                     # past the spacing: the request is out, its reply never comes
        started = loop.time()
        await entry.recycle()
        assert (await reading).kind == LinkError.CONNECTION and loop.time() - started < 0.5
        assert len(hid.nodes[1].received) == 1 and hid.nodes[1].closed


async def test_an_entry_and_its_probe_share_one_open_node_which_the_last_holder_closes(hid: Hid) -> None:
    shared: dict[str, Any] = {}
    async with _port(hid, shared=shared) as entry:
        async with _port(hid, holder="probe-1", shared=shared) as probe:
            assert await probe.transact(Query("QPI")) == ("PI30",)
            assert await entry.transact(Query("QMOD")) == ("L",)
        assert len(hid.nodes) == 1 and not hid.nodes[0].closed and entry.connected
        fd = hid.nodes[0].fileno()
    assert hid.nodes[0].closed and not asyncio.get_running_loop().remove_reader(fd)


@pytest.mark.parametrize("refusal, kind, key", [
    (PermissionError(errno.EPERM, "not allowed"), LinkError.PORT_ACCESS, "port_access"),
    (PermissionError(errno.EACCES, "denied"), LinkError.PORT_ACCESS, "port_access"),
    (FileNotFoundError(errno.ENOENT, "gone"), LinkError.PORT_MISSING, "port_missing"),
    (OSError(errno.EIO, "failed"), LinkError.CONNECTION, "cannot_connect_usb_hid"),
], ids=["eperm", "eacces", "enoent", "eio"])
async def test_a_node_that_cannot_be_opened_says_why_and_the_next_request_tries_again(
        hid: Hid, refusal: OSError, kind: LinkError, key: str) -> None:
    """EPERM is how a container refuses a device node it may not open (one that appeared after Home Assistant
    started)."""
    hid.refusal = refusal
    async with _port(hid) as port:
        assert (await _refused(port, "QPI")).kind == kind and not port.connected
        assert hid.transport.diagnose(kind, frame_seen=False) == key
        hid.refusal = None
        assert await port.transact(Query("QPI")) == ("PI30",)


# ---------------------------------------------------------------- the search and the renumbering rule

async def test_the_search_lists_the_inverter_nodes_of_this_host(hid: Hid) -> None:
    """Only the nodes whose device is 0665:5161, in order; a node whose device went away meanwhile is none, and a
    host without hidraw has none."""
    hid.plug("hidraw3")
    hid.plug("hidraw1", KEYBOARD)
    hid.plug("hidraw2")
    (hid.tree / "hidraw9").mkdir()
    assert await hid.transport.discover(make_host(), {}) == ("/dev/hidraw0", "/dev/hidraw2", "/dev/hidraw3")
    assert await UsbHid(hid.tree / "absent").discover(make_host(), {}) == ()


@pytest.mark.parametrize("nodes, opened", [
    ({"hidraw0": INVERTER, "hidraw1": INVERTER}, True),
    ({"hidraw0": INVERTER}, True),
    ({"hidraw1": INVERTER}, False),
    ({"hidraw0": KEYBOARD, "hidraw1": INVERTER}, False),
    ({"hidraw0": KEYBOARD}, False),
    ({}, False),
], ids=["stored-of-two", "stored", "renumbered", "number-taken", "another-device", "unplugged"])
async def test_the_node_opened_is_the_stored_one_while_it_is_the_inverter_s(
        tmp_path: Path, nodes: dict[str, str], opened: bool) -> None:
    """The link stores /dev/hidraw0, which opens while it is an inverter node; otherwise the port is missing (a reboot
    renumbered the nodes), and neither another inverter's node nor one that now names another device is opened: one
    node, one endpoint."""
    hid = _hid(tmp_path / "hidraw", nodes)
    async with _port(hid) as port:
        if opened:
            assert await port.transact(Query("QPI")) == ("PI30",)
            assert [node.path for node in hid.nodes] == ["/dev/hidraw0"]
        else:
            assert (await _refused(port, "QPI")).kind == LinkError.PORT_MISSING and not hid.nodes


async def test_a_node_renumbered_under_a_running_entry_leaves_its_port_missing(hid: Hid) -> None:
    """A replug renumbers the node under a running entry: its request fails, and the next one finds the port gone
    instead of opening the new node, which a Reconfigure stores."""
    async with _port(hid) as port:
        assert await port.transact(Query("QPI")) == ("PI30",)
        hid.nodes[0].failure = OSError(errno.EIO, "unplugged")
        hid.unplug("hidraw0")
        hid.plug("hidraw4")
        assert (await _refused(port, "QMOD")).kind == LinkError.CONNECTION
        assert (await _refused(port, "QMOD")).kind == LinkError.PORT_MISSING and len(hid.nodes) == 1


@pytest.mark.parametrize("nodes, typed, stored", [
    ({"hidraw0": INVERTER, "hidraw1": INVERTER}, "/dev/hidraw1", "/dev/hidraw1"),
    ({"hidraw1": INVERTER}, "/dev/hidraw0", "/dev/hidraw1"),
    ({"hidraw0": KEYBOARD, "hidraw1": INVERTER}, "/dev/hidraw0", "/dev/hidraw1"),
    ({"hidraw1": INVERTER}, "/dev/ttyUSB0", "/dev/hidraw1"),
    ({"hidraw0": KEYBOARD, "hidraw1": INVERTER, "hidraw2": INVERTER}, "/dev/hidraw0", None),
    ({"hidraw0": INVERTER, "hidraw1": INVERTER}, "/dev/hidraw5", None),
    ({"hidraw0": KEYBOARD}, "/dev/hidraw0", None),
    ({}, "/dev/hidraw0", None),
], ids=["an-inverter-node", "renumbered", "number-taken", "no-node", "another-device-of-two", "absent-of-two",
        "another-device", "none"])
async def test_prepare_stores_the_inverter_node_the_typed_path_names(
        tmp_path: Path, nodes: dict[str, str], typed: str, stored: str | None) -> None:
    """The typed path while it is an inverter node, else the only inverter node there is; with several and none
    named, or none at all, the port is missing. The link then holds the node itself: one node, one endpoint."""
    hid = _hid(tmp_path / "hidraw", nodes)
    if stored is None:
        with pytest.raises(LinkRefused) as refused:
            await hid.transport.prepare(usb_hid_link(port=typed), make_host())
        assert (refused.value.field, refused.value.error) == ("port", "port_missing")
    else:
        assert await hid.transport.prepare(usb_hid_link(port=typed), make_host()) == usb_hid_link(port=stored)


async def test_prepare_resolves_an_alias_of_an_inverter_node(tmp_path: Path) -> None:
    """A udev name of the node (a link to it) names that node, among several inverter nodes too; the link stores the
    node, which the opener then opens."""
    hid = _hid(tmp_path / "hidraw", {"hidraw0": INVERTER, "hidraw1": INVERTER})
    (tmp_path / "inverter_b").symlink_to(tmp_path / "dev" / "hidraw1")
    link = await hid.transport.prepare(usb_hid_link(port=str(tmp_path / "inverter_b")), make_host())
    assert link == usb_hid_link(port="/dev/hidraw1")
    async with hid.transport.open(link, PI30, make_host(), TIMING) as port:
        assert await port.transact(Query("QPI")) == ("PI30",) and [node.path for node in hid.nodes] == [link.port]
    for node in hid.nodes:
        node.close()


# ---------------------------------------------------------------- the transport's pure side

def test_the_link_is_the_node_alone_and_the_transport_searches() -> None:
    """No line settings and no unit: the device's HID bridge drives the inverter's line, and neither text protocol
    addresses a unit. Home Assistant's port lists show no hidraw node, so the transport searches for them."""
    link, transport = usb_hid_link(), UsbHid()
    assert [name for name, _ in HidLink.fields()] == ["port"] and HidLink.parse(link.data()) == link
    assert link.data() == {"transport": "usb_hid", "port": "/dev/hidraw0"} and link.endpoint == "/dev/hidraw0"
    with pytest.raises(ValueError):
        assert usb_hid_link(port="").endpoint
    assert transport.searches and transport.opening_s == 0.0 and transport.address_field == "port"
    assert transport.carries(PI30) and transport.carries(PI18)
    assert not transport.carries(cast(Engine, SimpleNamespace(frames=None)))


async def test_prepare_wants_the_node_present_on_this_host(hid: Hid) -> None:
    """An inverter node the host's hidraw class lists but its /dev lacks (a container it was not passed to) is
    missing."""
    link = usb_hid_link()
    assert await hid.transport.prepare(link, make_host()) == link
    with pytest.raises(LinkRefused) as refused:
        await hid.transport.prepare(link, make_host(present=False))
    assert (refused.value.field, refused.value.error) == ("port", "port_missing")
