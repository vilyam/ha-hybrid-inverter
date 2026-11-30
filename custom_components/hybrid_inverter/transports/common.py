"""What the shipped transports share: the facts of their common link fields, the example host of their forms, and
what an errno behind a failure says about the port."""
from __future__ import annotations

import errno

from ..core.transport import facts
from ..core.types import LinkError

RTU_UNITS = (1, 247)                             # an RTU line addresses 1-247; 0 broadcasts and is refused
TCP_PORTS = (1, 65_535)
EXAMPLE_HOST = "converter.local"                 # the `{example_url}` of `invalid_address` on a host field

TCP_PORT = facts("number", low=TCP_PORTS[0], high=TCP_PORTS[1], family="port")
RTU_UNIT = facts("number", section=True, low=RTU_UNITS[0], high=RTU_UNITS[1], family="value")

# the port's problem by the errno behind a failure; the first match wins, so EBUSY beats the others
ERRNO_KINDS: tuple[tuple[int, LinkError], ...] = (
    (errno.EBUSY, LinkError.PORT_BUSY), (errno.EADDRINUSE, LinkError.PORT_BUSY),
    (errno.ENOENT, LinkError.PORT_MISSING), (errno.EACCES, LinkError.PORT_ACCESS))
