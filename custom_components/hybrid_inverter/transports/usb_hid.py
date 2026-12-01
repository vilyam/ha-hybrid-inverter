"""The inverter's own USB port (beta; DEVELOPING §7.10): a Voltronic unit's USB socket is a HID device, USB ID
0665:5161, whose 8-byte reports carry its text protocol; it is no serial port. Linux shows it as a hidraw node,
`/dev/hidrawN`, which this transport opens as a byte stream: the text cable's `SharedStream` and `StreamCarrier`
(`serial_stream.py`) serve it unchanged, behind `open_hid`, its opener.

The kernel numbers the nodes in the order their devices appear, so a reboot may renumber them: the opener takes the
stored node while it is the inverter's, else the only inverter node there is, and never a node that now names another
device. A write to a node is a USB transfer the kernel waits on, whatever the file's mode, so `HidWriter` sends in a
worker thread; the event loop reads each report when the node has one. Linux opens a node for every program that
asks and gives each one every report, so another program that sends on the node mixes its replies with ours. Only
`pathlib` and `asyncio` touch the node, as the transport ring allows.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, ClassVar

from ..core.effects import Port, PortError
from ..core.engine import Engine
from ..core.transport import Link, facts
from ..core.types import LinkError, LinkTiming
from ..shell.connect import Connector, Host, LinkRefused
from .serial_stream import ByteWriter, stream_port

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


def _open_inverter(port: str, sys_hidraw: Path, node: NodeOpener) -> BinaryIO:
    """The stored node while it is the inverter's, else the only inverter node (a reboot renumbered it), opened;
    PortError PORT_MISSING otherwise, so a node that now names another device is never opened."""
    found = _inverter_nodes(sys_hidraw)
    name = Path(port).name
    if name not in found:
        if len(found) != 1:
            raise PortError(LinkError.PORT_MISSING)
        name = found[0]
    return node(str(DEV / name))


async def open_hid(link: HidLink, *, sys_hidraw: Path = SYS_HIDRAW,
                   node: NodeOpener = _open_node) -> tuple[asyncio.StreamReader, ByteWriter]:
    """The inverter's node as a stream (`serial_stream.Opener`): found and opened in one worker thread, then each
    report read into the reader as it comes, and the frames sent by a `HidWriter`. PortError PORT_MISSING when neither
    the stored node nor a single other one is the inverter's; an OSError of the open as it is, which the stream maps
    by its errno (EPERM and EACCES: no access)."""
    file = await asyncio.to_thread(_open_inverter, link.port, sys_hidraw, node)
    reader = asyncio.StreamReader()
    asyncio.get_running_loop().add_reader(file.fileno(), _read, file, reader)
    return reader, HidWriter(file, reader)


def _read(file: BinaryIO, reader: asyncio.StreamReader) -> None:
    """One report into the reader. A node that fails (EIO after an unplug, while poll keeps reporting it) or ends is
    first taken off the loop, which would otherwise spin on it, and then ends the reader: the stream's read fails."""
    try:
        report = file.read(_READ)
    except OSError:
        report = b""
    if report:
        reader.feed_data(report)
        return
    asyncio.get_running_loop().remove_reader(file.fileno())
    reader.feed_eof()


def _send(file: BinaryIO, frame: bytes) -> None:
    """`frame` as reports: REPORT bytes each, the last padded with 0x00, behind the report number 0 that hidraw takes
    for a device without numbered reports and strips."""
    for start in range(0, len(frame), REPORT):
        file.write(b"\x00" + frame[start:start + REPORT].ljust(REPORT, b"\x00"))


class HidWriter:
    """The writer of an open node (`serial_stream.ByteWriter`). `write` keeps the frame; `drain` sends it in a worker
    thread, since the kernel waits on each USB transfer, so the stream's timeout bounds the wait and not the send. A
    send that timeout cut runs on in its thread, and the inverter may still answer the request it carries, so the node
    takes one send at a time: a drain that finds one running waits for it and fails as a timeout, whose quiet gap and
    next discard drop the late reply. `close` marks the node closing; `wait_closed` lets a running send end, then
    stops reading the node and closes it."""

    def __init__(self, file: BinaryIO, reader: asyncio.StreamReader) -> None:
        self._file, self._reader = file, reader
        self._frame = b""
        self._sending: asyncio.Task[None] | None = None
        self._closing = False

    def write(self, data: bytes) -> None:
        self._frame += data

    async def drain(self) -> None:
        frame, self._frame = self._frame, b""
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

    def is_closing(self) -> bool:
        """Closing, or the node failed or ended on the reader's side."""
        return self._closing or self._reader.at_eof()

    async def _sent(self) -> None:
        """Until the last send has ended in its thread; how it ended was its own drain's to raise."""
        if self._sending is not None:
            await asyncio.wait([self._sending])


@dataclass(frozen=True, slots=True, kw_only=True)
class HidLink(Link):
    """The inverter's own USB port: a hidraw node of this host. It has no line settings, since the device's own HID
    bridge drives the inverter's serial line, and neither text protocol addresses a unit."""

    transport: ClassVar[str] = "usb_hid"
    port: str = field(metadata=facts("serial_port"))

    @property
    def endpoint(self) -> str:
        """The node as it is stored: one endpoint record per node."""
        if not self.port:
            raise ValueError("a USB HID link needs a port")
        return self.port


class UsbHid(Connector[HidLink]):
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

    def carries(self, engine: Engine) -> bool:
        return engine.frames is not None

    async def prepare(self, link: HidLink, host: Host) -> Link:
        """The node must be present on this host."""
        if not await host.serial_present(link.port):
            raise LinkRefused(self.address_field, self.diagnoses[LinkError.PORT_MISSING])
        return link

    def open(self, link: HidLink, engine: Engine, host: Host, timing: LinkTiming) -> AbstractAsyncContextManager[Port]:
        """The node's stream, held for the context and shared with every other holder of it; it opens at the first
        exchange."""
        return stream_port(self.kind, partial(open_hid, sys_hidraw=self._sys_hidraw, node=self._node), link, engine,
                           host, timing)

    async def discover(self, host: Host, defaults: Mapping[str, Any]) -> tuple[str, ...]:
        """The inverter nodes of this host, listed in a worker thread; none when there are none."""
        return tuple(str(DEV / name) for name in await asyncio.to_thread(_inverter_nodes, self._sys_hidraw))
