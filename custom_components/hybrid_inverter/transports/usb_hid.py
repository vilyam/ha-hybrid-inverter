"""The inverter's own USB port (beta; DEVELOPING §7.10): a Voltronic unit's USB socket is a HID device, USB ID
0665:5161, whose 8-byte reports carry its text protocol; it is no serial port. Linux shows it as a hidraw node,
`/dev/hidrawN`, which this transport opens as a byte stream: the shared stream of `common` (`SharedStream`,
`StreamCarrier`, `stream_port`) serves it unchanged, behind `open_hid`, its opener.

A link stores the node itself, so one node has one endpoint and one stream however its path was typed: `prepare`
takes the inverter's node that the typed path names (an alias resolved), else the only inverter node there is, and
the opener opens the stored node only while it is still the inverter's, never a node that now names another device.
The kernel numbers the nodes in the order their devices appear, so a reboot may renumber them; the port is then
missing until a Reconfigure stores the new node. A write to a node is a USB transfer the kernel waits on, whatever
the file's mode, so `HidWriter` sends in a worker thread; the event loop reads each report when the node has one.
Linux opens a node for every program that asks and gives each one every report, so another program that sends on the
node mixes its replies with ours. Only `pathlib` and `asyncio` touch the node, as the transport ring allows.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, ClassVar

from ..core.effects import Port, PortError
from ..core.engine import Engine
from ..core.transport import Link
from ..core.types import LinkError, LinkTiming
from ..shell.connect import Host, LinkRefused
from .common import ByteConnector, ByteWriter, PortLink, stream_port

SYS_HIDRAW = Path("/sys/class/hidraw")           # one entry per node, named as the node is under DEV
DEV = Path("/dev")
INVERTER = "HID_ID=0003:00000665:00005161"      # the line of a node's device/uevent: on USB, vendor 0665, product 5161
REPORT = 8                                       # the device's report, each way
_READ = 64                                       # one read takes one whole report, of whatever size

type NodeOpener = Callable[[str], BinaryIO]


def _open_node(path: str) -> BinaryIO:
    """A node opened to read and write without a buffer: one read is one report, one write one report."""
    return Path(path).open("r+b", buffering=0)


def _inverter_nodes(sys_hidraw: Path) -> tuple[str, ...]:
    """The names of the nodes whose device is the inverter's USB port, sorted; none on a host without hidraw."""
    try:
        nodes = list(sys_hidraw.iterdir())
    except OSError:                              # no hidraw class: no HID device, or not Linux
        return ()
    return tuple(sorted(node.name for node in nodes if _is_inverter(node)))


def _is_inverter(node: Path) -> bool:
    try:
        return INVERTER in (node / "device" / "uevent").read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:                              # its device went away meanwhile
        return False


def _inverter_node(port: str, sys_hidraw: Path) -> str | None:
    """The inverter node `port` names, an alias resolved, else the only inverter node there is (a reboot renumbered
    the one typed); None otherwise, so a node that names another device is never taken."""
    found = _inverter_nodes(sys_hidraw)
    name = Path(port).resolve().name
    if name not in found:
        if len(found) != 1:
            return None
        name = found[0]
    return str(DEV / name)


def _open_inverter(port: str, sys_hidraw: Path, node: NodeOpener) -> BinaryIO:
    """The stored node, opened while it is the inverter's; PortError PORT_MISSING once it is gone or names another
    device (a reboot renumbered the nodes), which is never opened."""
    if Path(port).name not in _inverter_nodes(sys_hidraw):
        raise PortError(LinkError.PORT_MISSING)
    return node(port)


async def open_hid(link: HidLink, *, sys_hidraw: Path, node: NodeOpener) -> tuple[asyncio.StreamReader, ByteWriter]:
    """The stored node as a stream (`common.Opener`): checked and opened in one worker thread, then each report read
    into the reader as it comes, and the frames sent by a `HidWriter`. PortError PORT_MISSING when the stored node is
    no longer the inverter's; an OSError of the open as it is, which the stream maps by its errno (EPERM and EACCES:
    no access)."""
    file = await asyncio.to_thread(_open_inverter, link.port, sys_hidraw, node)
    reader = asyncio.StreamReader()
    writer = HidWriter(file, reader)
    asyncio.get_running_loop().add_reader(file.fileno(), writer.received)
    return reader, writer


def _send(file: BinaryIO, frame: bytes) -> None:
    """`frame` as reports: REPORT bytes each, the last padded with 0x00, behind the report number 0 that hidraw takes
    for a device without numbered reports and strips."""
    for start in range(0, len(frame), REPORT):
        file.write(b"\x00" + frame[start:start + REPORT].ljust(REPORT, b"\x00"))


class HidWriter:
    """The writer of an open node (`common.ByteWriter`), which also feeds the node's reports to the stream's reader
    (`received`). `write` keeps the frame; `drain` sends it in a worker thread, since the kernel waits on each USB
    transfer, so the stream's timeout bounds the wait and not the send. A send that timeout cut runs on in its thread,
    and the inverter may still answer the request it carries, so the node takes one send at a time: a drain that finds
    one running waits for it and fails as a timeout, whose quiet gap and next discard drop the late reply. A closing or
    ended node sends nothing: its drain fails as a lost connection. `close` marks the node closing; `wait_closed` lets
    a running send end, then stops reading the node, closes it and ends the reader, so a read under way fails at
    once."""

    def __init__(self, file: BinaryIO, reader: asyncio.StreamReader) -> None:
        self._file, self._reader = file, reader
        self._frame = b""
        self._sending: asyncio.Task[None] | None = None
        self._closing = self._ended = False

    def received(self) -> None:
        """One report into the reader, the loop's callback while the node is readable. A node that fails (EIO after
        an unplug, while poll keeps reporting it) or ends is first taken off the loop, which would otherwise spin on
        it; then the node shows ended, even while a reply's padding is still unread, and the stream's read fails."""
        try:
            report = self._file.read(_READ)
        except OSError:
            report = b""
        if report:
            self._reader.feed_data(report)
            return
        asyncio.get_running_loop().remove_reader(self._file.fileno())
        self._ended = True
        self._reader.feed_eof()

    def write(self, data: bytes) -> None:
        self._frame += data

    async def drain(self) -> None:
        frame, self._frame = self._frame, b""
        if self.is_closing():
            raise ConnectionResetError("the node is closed")
        if self._sending is not None and not self._sending.done():
            await self._sent()
            raise TimeoutError("an earlier send ran on after its timeout")
        self._sending = asyncio.create_task(asyncio.to_thread(_send, self._file, frame))
        await asyncio.shield(self._sending)            # a cut wait leaves the send to its thread

    def close(self) -> None:
        self._closing = True

    async def wait_closed(self) -> None:
        if self._file.closed:
            return
        try:
            await self._sent()
        finally:
            asyncio.get_running_loop().remove_reader(self._file.fileno())    # before the number is free again
            self._file.close()
            self._reader.feed_eof()

    def is_closing(self) -> bool:
        """Closing, or the node failed or ended on the reader's side."""
        return self._closing or self._ended

    async def _sent(self) -> None:
        """Until the last send has ended in its thread; how it ended was its own drain's to raise."""
        if self._sending is not None:
            await asyncio.wait([self._sending])


@dataclass(frozen=True, slots=True, kw_only=True)
class HidLink(PortLink):
    """The inverter's own USB port: a hidraw node of this host, stored as the node itself. It has no line settings,
    since the device's own HID bridge drives the inverter's serial line, and neither text protocol addresses a unit."""

    transport: ClassVar[str] = "usb_hid"


class UsbHid(ByteConnector[HidLink]):
    """A USB cable to a Voltronic inverter's own USB port, a HID device that carries a text protocol (beta)."""

    link = HidLink
    diagnoses = MappingProxyType({
        LinkError.TIMEOUT: "no_answer_usb_hid", LinkError.CONNECTION: "cannot_connect_usb_hid",
        LinkError.CLOSED: "cannot_connect_usb_hid", LinkError.PORT_MISSING: "port_missing",
        LinkError.PORT_ACCESS: "port_access", LinkError.PORT_BUSY: "port_busy",
        LinkError.PROTOCOL: "garbled_usb_hid", LinkError.IMPLAUSIBLE: "garbled_usb_hid"})
    silent = "no_reply_usb_hid"
    searches = True                              # Home Assistant's port lists show no hidraw node
    example = "/dev/hidraw0"

    def __init__(self, sys_hidraw: Path = SYS_HIDRAW, node: NodeOpener = _open_node) -> None:
        """Where this host lists its nodes and how it opens one: a test hands in its own."""
        self._sys_hidraw, self._node = sys_hidraw, node

    async def prepare(self, link: HidLink, host: Host) -> Link:
        """The inverter node the typed path names (an alias resolved), else the only one there is, present on this
        host and stored as the node: one node has one endpoint, however it was typed."""
        node = await asyncio.to_thread(_inverter_node, link.port, self._sys_hidraw)
        if node is None or not await host.serial_present(node):
            raise LinkRefused(self.address_field, self.diagnoses[LinkError.PORT_MISSING])
        return replace(link, port=node)

    def open(self, link: HidLink, engine: Engine, host: Host, timing: LinkTiming) -> AbstractAsyncContextManager[Port]:
        """The node's stream, held for the context and shared with every other holder of it; it opens at the first
        exchange."""
        return stream_port(partial(open_hid, sys_hidraw=self._sys_hidraw, node=self._node), link, engine, host,
                           timing)

    async def discover(self, host: Host, defaults: Mapping[str, Any]) -> tuple[str, ...]:
        """The inverter nodes of this host, listed in a worker thread; none when there are none."""
        return tuple(str(DEV / name) for name in await asyncio.to_thread(_inverter_nodes, self._sys_hidraw))
