"""What the shipped transports share: the keys of their fields in the entry data and in the forms, the readers of
their entry data, a typed host's check, and the diagnosis rule (a transport may add fields and errors of its own)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..core.entry import EntryError
from ..core.transport import SECTION
from ..core.types import FlowError, LinkError

LINK_SECTION = SECTION                           # the collapsed «Link settings» section of every form
DEVICE_ID, PORT, BAUDRATE, BYTESIZE = "device_id", "port", "baudrate", "bytesize"
PARITY, STOPBITS, HOST, TCP_PORT = "parity", "stopbits", "host", "tcp_port"
TCP_PORTS = (1, 65_535)
RTU_UNITS = (1, 247)                             # an RTU line addresses 1-247; 0 broadcasts and is refused
EXAMPLE_HOST = "converter.local"                 # the `{example_url}` of `invalid_address` on a host field

# no frame came back: the bytes, if any, were no reply of any probed family
SILENT = frozenset({LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE})
_EVERYWHERE = {LinkError.CONFLICT: FlowError.LINK_SETTINGS_CONFLICT, LinkError.REJECTED: FlowError.DEVICE_EXCEPTION,
               LinkError.UNKNOWN: FlowError.UNKNOWN}


def diagnosis(own: Mapping[LinkError, str], silent: str, error: LinkError, *, frame_seen: bool) -> str:
    """A transport's flow error for a failed probe: `silent` when no frame came back and the error says nothing
    more, its own text for an error of its own, else the error every transport shares."""
    if not frame_seen and error in SILENT:
        return silent
    return own.get(error) or str(_EVERYWHERE[error])


def get(data: Mapping[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    """`data[key]` when it has the type `kind` (a bool is no int); EntryError otherwise."""
    if key not in data:
        raise EntryError(f"{key} is missing")
    found = data[key]
    if isinstance(found, bool) and kind is not bool or not isinstance(found, kind):
        raise EntryError(f"{key} has the wrong type: {found!r}")
    return found


def number(data: Mapping[str, Any], key: str, low: int, high: int) -> int:
    """`data[key]`, an int from `low` to `high`; EntryError otherwise."""
    found = get(data, key, int)
    if not low <= found <= high:
        raise EntryError(f"{key} is outside {low}-{high}: {found}")
    return found


def text(data: Mapping[str, Any], key: str) -> str:
    """`data[key]`, a text that is not empty; EntryError otherwise."""
    found = get(data, key, str)
    if not found:
        raise EntryError(f"{key} is empty")
    return found


def host(typed: str) -> str:
    """A typed host name or address; ValueError for none, a space, a URL or path, or a `host:port` in one field."""
    found = typed.strip()
    if not found or any(char.isspace() for char in found) or "/" in found or found.count(":") == 1:
        raise ValueError(f"not a host name or address: {typed!r}")   # two colons or more: an IPv6 literal
    return found


def netloc(host_name: str, port: int) -> str:
    """`host:port`, an IPv6 literal in brackets."""
    bracketed = host_name if ":" not in host_name or host_name.startswith("[") else f"[{host_name}]"
    return f"{bracketed}:{port}"


def socket_url(host_name: str, port: int) -> str:
    """`socket://host:port`, an IPv6 literal in brackets."""
    return f"socket://{netloc(host_name, port)}"
