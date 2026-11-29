"""Read every register block of a profile from an inverter, read-only, into a register document for tools/scrub.py.

Usage: python tools/dump_registers.py --profile <id> --port <serial device>
                                      [--baudrate N] [--bytesize N] [--parity N|E|O] [--stopbits N]
       python tools/dump_registers.py --profile <id> --host <name> [--modbus-tcp] [--tcp-port N]
       common options: [--device-id N] [--out <file.json>]

It sends FC03 reads only: every identity block, block and probe block of the profile (a family or a model), in that
order, through the integration's own port and sequence rule. A block answered with a Modbus exception is recorded
and the dump goes on; a failure after which the line cannot be trusted (no reply, a garbled one, a lost link) ends
it, and what was read is kept. --host is a transparent network converter (RTU over TCP) unless --modbus-tcp names a
Modbus TCP gateway. Nothing is ever written to the inverter. The output, {"about": {...}, "holding": {...}}, holds
the inverter's real serial number: run tools/scrub.py on it before it goes anywhere public. Exit 1 when the dump
stopped early.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    from _core import bootstrap
    bootstrap()

from modbus_connection.tmodbus import ModbusConnection  # noqa: E402

from custom_components.hybrid_inverter.core.transport import Link  # noqa: E402
from custom_components.hybrid_inverter.extensions import EXTENSIONS  # noqa: E402
from custom_components.hybrid_inverter.transports.ha_modbus import (ModbusTcpLink, RtuOverTcpLink,  # noqa: E402
                                                                    SerialLink)
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, profile_of  # noqa: E402
from custom_components.hybrid_inverter.core.effects import PlannedRequest, TxOk  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters  # noqa: E402
from custom_components.hybrid_inverter.core.entry import link_timing  # noqa: E402
from custom_components.hybrid_inverter.core.profile import CatalogueError, Profile  # noqa: E402
from custom_components.hybrid_inverter.core.types import LinkError  # noqa: E402
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents  # noqa: E402
from custom_components.hybrid_inverter.shell.clock import SystemClock  # noqa: E402
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence  # noqa: E402
from custom_components.hybrid_inverter.transports.ha_modbus import UnitPort  # noqa: E402

PROFILES = Path(__file__).resolve().parents[1] / "custom_components" / "hybrid_inverter" / "profiles"
_NOT_READ = "not read"


def plan(profile: Profile) -> tuple[PlannedRequest, ...]:
    """One FC03 per identity block, block and probe block of the profile, in that order."""
    return tuple(PlannedRequest(b.key, ReadRegisters(b.start, b.count)) for b in profile.every_block)


def link(args: argparse.Namespace, profile: Profile) -> Link:
    """The link the arguments describe, with the family's line settings and address as defaults."""
    defaults = profile.link.values
    device_id = defaults["device_id"] if args.device_id is None else args.device_id
    if args.port is not None:
        return SerialLink(device_id, port=args.port, baudrate=args.baudrate or defaults["baudrate"],
                          bytesize=args.bytesize or defaults["bytesize"], parity=args.parity or defaults["parity"],
                          stopbits=args.stopbits or defaults["stopbits"])
    kind = ModbusTcpLink if args.modbus_tcp else RtuOverTcpLink
    return kind(device_id, host=args.host, tcp_port=args.tcp_port or profile.link.ports[kind.transport])


async def dump(profile: Profile, spec: Link) -> tuple[dict[str, str], dict[int, int]]:
    """Read the plan over the link: the outcome of every block, and the registers that were read."""
    timeout_s, spacing_s = link_timing(profile, spec.transport)
    connection = ModbusConnection(EXTENSIONS.transports[spec.transport].params(spec))
    try:
        port = UnitPort(connection.for_unit(spec.device_id), timeout_s=timeout_s, spacing_s=spacing_s)
        results = await run_sequence(port, plan(profile), SystemClock(UTC), quiet_s=profile.timing.quiet(timeout_s),
                                     endpoint=EndpointRecord(), plausible=lambda _planned, _response: True)
    finally:
        await connection.close()
    outcome = {planned.key: _NOT_READ for planned in plan(profile)}
    holding: dict[int, int] = {}
    for result in results:
        if isinstance(result, TxOk):
            outcome[result.key] = "ok"
            holding.update(zip(range(result.request.address, result.request.address + len(result.response or ())),
                               result.response or (), strict=True))
        elif result.error == LinkError.REJECTED:
            outcome[result.key] = f"exception_{result.code or 0:02d}"
        else:
            outcome[result.key] = str(result.error)
    return outcome, holding


def main(argv: list[str] | None = None) -> int:
    """Dump the registers; return 1 when a block was not read."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", required=True, help="the family or model id whose blocks to read")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--port", help="a serial device, e.g. /dev/serial/by-id/usb-...")
    where.add_argument("--host", help="a network converter or gateway, by name or address")
    parser.add_argument("--modbus-tcp", action="store_true", help="the host is a Modbus TCP gateway")
    parser.add_argument("--tcp-port", type=int)
    parser.add_argument("--device-id", type=int, help="the Modbus address (default: the family's)")
    parser.add_argument("--baudrate", type=int)
    parser.add_argument("--bytesize", type=int, choices=(7, 8))
    parser.add_argument("--parity", choices=("N", "E", "O"))
    parser.add_argument("--stopbits", type=int, choices=(1, 2))
    parser.add_argument("--out", type=Path, help="the JSON file to write (default: print it)")
    args = parser.parse_args(argv)
    try:
        profile = profile_of(build_catalogue(read_profile_documents(PROFILES), EXTENSIONS), args.profile)
    except CatalogueError as err:
        print(err, file=sys.stderr)
        return 1
    if profile is None:
        parser.error(f"no shipped profile is called {args.profile!r}")
    spec = link(args, profile)
    outcome, holding = asyncio.run(dump(profile, spec))
    document: dict[str, Any] = {
        "about": {"tool": "dump_registers", "profile": profile.id, "transport": str(spec.transport),
                  "device_id": spec.device_id, "blocks": outcome},
        "holding": {str(address): holding[address] for address in sorted(holding)}}
    text = json.dumps(document, indent=2) + "\n"
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8")
        print(f"written: {args.out}")
    return 0 if all(value == "ok" or value.startswith("exception_") for value in outcome.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
