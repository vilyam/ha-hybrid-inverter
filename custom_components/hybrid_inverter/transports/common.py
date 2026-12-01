"""What the shipped transports share: the facts of their common link fields (the line settings of a serial port among
them), the example host of their forms, what an errno behind a failure says about the port, the stable name of a
port, and the two stream helpers that read a frame and drop stale input."""
from __future__ import annotations

import asyncio
import errno
from collections.abc import Callable, Mapping
from types import MappingProxyType

from ..core.effects import PortError
from ..core.transport import facts
from ..core.types import LinkError
from ..shell.connect import Host, LinkRefused

RTU_UNITS = (1, 247)                             # an RTU line addresses 1-247; 0 broadcasts and is refused
TCP_PORTS = (1, 65_535)
EXAMPLE_HOST = "converter.local"                 # the `{example_url}` of `invalid_address` on a host field

TCP_PORT = facts("number", low=TCP_PORTS[0], high=TCP_PORTS[1], family="port")
RTU_UNIT = facts("number", section=True, low=RTU_UNITS[0], high=RTU_UNITS[1], family="value")

PARITIES: Mapping[str, str] = MappingProxyType({"N": "none", "E": "even", "O": "odd"})   # stored -> form option
BAUDRATE = facts("number", section=True, low=1, high=10_000_000, family="value")
BYTESIZE = facts("number", section=True, low=7, high=8, family="value")
PARITY = facts("choice", section=True, options=PARITIES, family="value")
STOPBITS = facts("number", section=True, low=1, high=2, family="value")

# the port's problem by the errno behind a failure; the first match wins, so EBUSY beats the others. EPERM is the
# refusal of a device the container may not open (a hidraw node that appeared after Home Assistant started)
ERRNO_KINDS: tuple[tuple[int, LinkError], ...] = (
    (errno.EBUSY, LinkError.PORT_BUSY), (errno.EADDRINUSE, LinkError.PORT_BUSY),
    (errno.ENOENT, LinkError.PORT_MISSING), (errno.EACCES, LinkError.PORT_ACCESS),
    (errno.EPERM, LinkError.PORT_ACCESS))


def port_error(err: OSError) -> PortError:
    """The PortError an OSError means: the port's problem by its errno, else a failed connection."""
    return PortError(next((kind for code, kind in ERRNO_KINDS if code == err.errno), LinkError.CONNECTION))


async def stable_port(port: str, host: Host, field: str, error: str) -> str:
    """A port a probe may read: a URL passes; a device path of this host must be present (else LinkRefused on `field`
    with `error`) and a USB adapter is stored as its by-id alias, which survives a replug."""
    if "://" in port:
        return port
    if not await host.serial_present(port):
        raise LinkRefused(field, error)
    return await host.serial_by_id(port)


async def discard_input(reader: asyncio.StreamReader) -> None:
    """Drop what the reader already holds: a late reply to an earlier request must not answer the next one. A read
    returns buffered bytes without suspending and the first suspension ends it (`timeout(0)`); `b""` is the end of the
    stream, which never suspends, so it raises ConnectionResetError instead of looping."""
    try:
        async with asyncio.timeout(0):
            while True:
                if not await reader.read(4096):
                    raise ConnectionResetError("the far end closed the stream")
    except TimeoutError:
        return


async def read_frame(reader: asyncio.StreamReader, size: Callable[[bytes], int | None], head: bytes = b"") -> bytes:
    """One frame: byte by byte, from `head` on, until `size` knows its length, then the rest."""
    while (total := size(head)) is None:
        head += await reader.readexactly(1)
    return head + await reader.readexactly(max(0, total - len(head)))
