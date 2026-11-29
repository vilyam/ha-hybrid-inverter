"""What the shipped transports share: the facts of their common link fields, the example host of their forms, and
how a host and a port make an address."""
from __future__ import annotations

from ..core.transport import facts

RTU_UNITS = (1, 247)                             # an RTU line addresses 1-247; 0 broadcasts and is refused
TCP_PORTS = (1, 65_535)
EXAMPLE_HOST = "converter.local"                 # the `{example_url}` of `invalid_address` on a host field

HOST = facts("host")
TCP_PORT = facts("number", low=TCP_PORTS[0], high=TCP_PORTS[1], family="port")
RTU_UNIT = facts("number", section=True, low=RTU_UNITS[0], high=RTU_UNITS[1], family="value")


def netloc(host_name: str, port: int) -> str:
    """`host:port`, an IPv6 literal in brackets."""
    bracketed = host_name if ":" not in host_name or host_name.startswith("[") else f"[{host_name}]"
    return f"{bracketed}:{port}"


def socket_url(host_name: str, port: int) -> str:
    """`socket://host:port`, an IPv6 literal in brackets."""
    return f"socket://{netloc(host_name, port)}"
