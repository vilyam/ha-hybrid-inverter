"""The real UnitPort over a real tmodbus connection on a TCP loopback, against the oracle simulator (INV3, INV14).

Each test opens `modbus_connection.tmodbus.ModbusConnection(link_params(…))` for RTU over TCP, which is
`ModbusSerialParams("socket://127.0.0.1:N", baudrate=115200)`, and sends through `run_sequence` on the
runtime's SystemClock, so the frames, the exception replies and the timeouts are the library's own.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import timezone
from functools import partial
from pathlib import Path

import pytest
from modbus_connection.tmodbus import ModbusConnection

from custom_components.hybrid_inverter.core.catalogue import build_catalogue, profile_of
from custom_components.hybrid_inverter.core.effects import (PlannedRequest, ReadRegisters, Request, Response, TxFailed,
                                                             TxOk, WriteRegisters)
from custom_components.hybrid_inverter.core.engine import MODBUS_BLOCKS
from custom_components.hybrid_inverter.core.state import LinkSpec
from custom_components.hybrid_inverter.core.types import LinkError, TransportKind
from custom_components.hybrid_inverter.shell.catalogue_files import read_profile_documents
from custom_components.hybrid_inverter.shell.clock import SystemClock
from custom_components.hybrid_inverter.shell.port import EndpointRecord, UnitPort, link_params, run_sequence
from tests.support.simulator import Simulator, load

pytestmark = pytest.mark.wire

T = 0.25                       # the link timeout on the loopback, seconds
CLOCK = SystemClock(timezone.utc)
FIXTURES = ("smg_m1", "smg_m2", "cvte_6k5")
PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"


def _always(planned: PlannedRequest, response: Response) -> bool:
    return True


def _planned(request: Request, key: str = "block") -> PlannedRequest:
    return PlannedRequest(key, request)


@contextlib.asynccontextmanager
async def _link(sim: Simulator, *, timeout_s: float = T, spacing_s: float = 0.0,
                unit_id: int = 1) -> AsyncIterator[tuple[ModbusConnection, UnitPort]]:
    """A shared connection to the simulator and our unit on it, as Home Assistant's modbus would hand it out."""
    port = int(sim.url.rsplit(":", 1)[1])
    conn = ModbusConnection(link_params(LinkSpec(TransportKind.RTU_OVER_TCP, unit_id, host="127.0.0.1",
                                                 tcp_port=port)))
    try:
        yield conn, UnitPort(conn.for_unit(unit_id), timeout_s=timeout_s, spacing_s=spacing_s)
    finally:
        await conn.close()


async def _send(port: UnitPort, *requests: Request, endpoint: EndpointRecord | None = None, quiet_s: float = T,
                plausible=_always) -> tuple[TxOk | TxFailed, ...]:
    plan = tuple(_planned(request, f"r{i}") for i, request in enumerate(requests))
    return await run_sequence(port, plan, CLOCK, quiet_s=quiet_s, endpoint=endpoint or EndpointRecord(),
                              plausible=plausible)


def _expected(name: str, address: int, count: int) -> tuple[int, ...]:
    """What the fixture says a read shows: its registers, a display-only range's value, 0 where it has none."""
    registers, oracle = load(name)
    shown = oracle.get("display_value")

    def word(a: int) -> int:
        if shown is not None and any(first <= a <= last for first, last in shown["ranges"]):
            return shown["value"]
        return registers.get(a, 0)

    return tuple(word(a) for a in range(address, address + count))


def _reads(name: str) -> list[ReadRegisters]:
    """The device's data blocks (SMG), or its documented ranges cut into reads of at most 100 words (CVTE)."""
    _, oracle = load(name)
    if oracle.get("blocks"):
        return [ReadRegisters(start, count) for start, count in oracle["blocks"]]
    return [ReadRegisters(a, min(100, last + 1 - a)) for first, last in oracle["known"] for a in range(first, last + 1, 100)]


@pytest.mark.parametrize("name", FIXTURES)
async def test_fc03_reads_every_block_as_the_fixture_has_it(name: str) -> None:
    async with Simulator(name) as sim, _link(sim) as (conn, port):
        endpoint = EndpointRecord()
        results = await _send(port, *_reads(name), endpoint=endpoint)
    assert all(isinstance(r, TxOk) for r in results), [r for r in results if isinstance(r, TxFailed)][:1]
    for result in results:
        assert result.response == _expected(name, result.request.address, result.request.count)
    assert endpoint.epoch == 1 and endpoint.last_reply_mono == results[-1].at.mono


@pytest.mark.parametrize("name, address, value, block, shows", [
    ("smg_m1", 301, 2, ReadRegisters(300, 44), 2), ("smg_m2", 342, 70, ReadRegisters(300, 44), 70),
    ("cvte_6k5", 4096, 1234, ReadRegisters(4096, 4), 1234),
    ("cvte_6k5", 16641, 1, ReadRegisters(16640, 5), 65535),   # the user-settings area always reads 65535
])
async def test_fc16_round_trip(name: str, address: int, value: int, block: ReadRegisters, shows: int) -> None:
    """The FC16 is acked and applied; the read-back of the containing block shows what the device shows."""
    async with Simulator(name) as sim, _link(sim) as (conn, port):
        written, back = await _send(port, WriteRegisters(address, (value,)), block)
    assert isinstance(written, TxOk) and written.response is None
    assert isinstance(back, TxOk) and back.response[address - block.address] == shows
    assert sim.writes == [(address, (value,))] and sim.registers[address] == value


async def test_a_register_read_alone_inside_an_smg_block_answers_zeros() -> None:
    """Why read-backs read the containing block: one register of an SMG block alone is a misaligned read."""
    registers, _ = load("smg_m1")
    address = next(a for a in range(301, 344) if registers.get(a))
    async with Simulator("smg_m1") as sim, _link(sim) as (conn, port):
        (alone,) = await _send(port, ReadRegisters(address, 1))
    assert isinstance(alone, TxOk) and alone.response == (0,)


def _smg_rule_breaker(name: str) -> WriteRegisters:
    registers, _ = load(name)
    return WriteRegisters(333, (registers[332] + 10,))        # max AC charge current above the max charge current


@pytest.mark.parametrize("name, request_, code", [
    ("smg_m1", WriteRegisters(500, (1,)), 2),                  # an unknown address
    ("smg_m1", WriteRegisters(201, (1,)), 1),                  # the live block is read-only
    ("smg_m1", WriteRegisters(320, (2300,)), 7),               # Standby only, and the unit is not in Standby
    ("smg_m1", WriteRegisters(301, (9,)), 3),                  # outside the setting's values
    ("smg_m2", WriteRegisters(324, (400,)), 3),                # outside the manual's range
    ("smg_m2", "rule", 3),                                     # a dependency between two settings
    ("cvte_6k5", ReadRegisters(84, 4), 2),                     # 0x0054-0x0057: an unlisted row
    ("cvte_6k5", ReadRegisters(160, 1), 2),                    # 0x00A0: the unlisted area
    ("cvte_6k5", WriteRegisters(84, (1,)), 2),
    ("cvte_6k5", WriteRegisters(64, (1,)), 1),                 # a live value
    ("cvte_6k5", WriteRegisters(16645, (1,)), 3),              # below the setting's minimum
], ids=lambda value: value if isinstance(value, str) else None)
async def test_exception_replies_are_rejected_with_their_code(name: str, request_: Request | str, code: int) -> None:
    """01, 02, 03 and 07 come back as REJECTED with the code: a reply, so no gap and the sequence goes on."""
    request = _smg_rule_breaker(name) if request_ == "rule" else request_
    endpoint = EndpointRecord()
    async with Simulator(name) as sim, _link(sim) as (conn, port):
        rejected, after = await _send(port, request, ReadRegisters(100 if name.startswith("smg") else 64, 1),
                                      endpoint=endpoint)
    assert isinstance(rejected, TxFailed) and (rejected.error, rejected.code) == (LinkError.REJECTED, code)
    assert isinstance(after, TxOk)
    assert endpoint.quiet_until_mono == 0.0 and sim.writes == []


@pytest.mark.parametrize("name", ["smg_m1", "smg_m2"])
async def test_an_smg_unit_answers_zeros_for_an_unknown_read(name: str) -> None:
    """SMG answers zeros, not 02, for a read it does not know (its 02 is for writes only)."""
    async with Simulator(name) as sim, _link(sim) as (conn, port):
        (result,) = await _send(port, ReadRegisters(500, 4))
    assert isinstance(result, TxOk) and result.response == (0, 0, 0, 0)


def _smg_family_canary() -> tuple[object, object]:
    profile = profile_of(build_catalogue(read_profile_documents(PROFILES)), "smg_classic_v1")
    return profile, partial(MODBUS_BLOCKS.plausible, profile)


async def test_a_misaligned_smg_read_answers_zeros_and_fails_the_canary() -> None:
    """A read that does not start on the device's block boundary gets zeros, which the live canary rejects."""
    profile, plausible = _smg_family_canary()
    live = next(block for block in profile.blocks if block.key == "live")
    aligned = PlannedRequest("live", ReadRegisters(live.start, live.count))
    misaligned = PlannedRequest("live", ReadRegisters(live.start + 1, live.count - 1))
    endpoint = EndpointRecord()
    async with Simulator("smg_m1") as sim, _link(sim) as (conn, port):
        good = await run_sequence(port, (aligned,), CLOCK, quiet_s=T, endpoint=endpoint, plausible=plausible)
        bad = await run_sequence(port, (misaligned,), CLOCK, quiet_s=T, endpoint=endpoint, plausible=plausible)
    assert isinstance(good[0], TxOk)
    (failed,) = bad
    assert (failed.error, failed.code) == (LinkError.IMPLAUSIBLE, None)
    assert endpoint.last_reply_mono == failed.at.mono                     # the device did answer
    assert endpoint.quiet_until_mono == pytest.approx(failed.at.mono + T)


async def test_a_misaligned_cvte_read_answers_data() -> None:
    """The CVTE map has no alignment rule: any read inside its rows answers the registers."""
    async with Simulator("cvte_6k5") as sim, _link(sim) as (conn, port):
        (result,) = await _send(port, ReadRegisters(65, 3))
    assert isinstance(result, TxOk) and result.response == _expected("cvte_6k5", 65, 3)


@pytest.mark.parametrize("quiet_s, answered", [(T, True), (0.0, False)], ids=["with the gap", "without it"])
async def test_post_write_silence_is_a_missing_ack_and_the_gap_outlasts_it(quiet_s: float, answered: bool) -> None:
    """A device silent after an accepted FC16: the FC16 times out after the link timeout although it was applied;
    the first read-back after the quiet gap is answered and shows it, one sent at once falls into the silence."""
    endpoint = EndpointRecord()
    async with Simulator("smg_m1", silence_after_write_s=1.5 * T) as sim, _link(sim) as (conn, port):
        (written,) = await _send(port, WriteRegisters(301, (3,)), endpoint=endpoint, quiet_s=quiet_s)
        (back,) = await _send(port, ReadRegisters(300, 44), endpoint=endpoint, quiet_s=quiet_s)
    assert isinstance(written, TxFailed) and written.error == LinkError.TIMEOUT
    assert written.took_s >= T and sim.registers[301] == 3
    assert endpoint.quiet_until_mono >= written.at.mono + quiet_s
    start = back.at.mono - back.took_s
    assert start >= written.at.mono + quiet_s - 0.01
    if answered:
        assert isinstance(back, TxOk) and back.response[1] == 3
    else:
        assert isinstance(back, TxFailed) and back.error == LinkError.TIMEOUT


async def test_another_unit_id_gets_no_reply() -> None:
    """The simulator answers its own unit id only: anything else is a timeout of the link timeout."""
    async with Simulator("smg_m1", unit_id=2) as sim, _link(sim) as (conn, port):
        (result,) = await _send(port, ReadRegisters(100, 10))
    assert isinstance(result, TxFailed) and result.error == LinkError.TIMEOUT and result.took_s >= T


async def test_nothing_listening_is_a_connection_failure() -> None:
    """A gateway that is not there: CONNECTION, with no gap (no frame can come back)."""
    async with Simulator("smg_m1") as sim:
        url = sim.url
    conn = ModbusConnection(link_params(LinkSpec(TransportKind.RTU_OVER_TCP, 1, host="127.0.0.1",
                                                 tcp_port=int(url.rsplit(":", 1)[1]))))
    try:
        endpoint = EndpointRecord()
        (result,) = await _send(UnitPort(conn.for_unit(1), timeout_s=T, spacing_s=0.0), ReadRegisters(100, 10),
                                endpoint=endpoint)
    finally:
        await conn.close()
    assert isinstance(result, TxFailed) and result.error == LinkError.CONNECTION
    assert endpoint.epoch == 1 and endpoint.last_reply_mono is None


def _timing(conn: ModbusConnection) -> tuple[float, dict[int, float]]:
    # modbus-connection 4.12.7 keeps the link timeout and the per-unit spacing here (MC:_client.py L373-387,
    # MC:_pacing.py L93-100); there is no public reader
    return conn._timeout, dict(conn._pacer._unit_spacing)


async def test_a_second_handle_with_the_holders_timing_changes_nothing() -> None:
    """A probe's unit on a held endpoint uses the holder's timing: the overwrite is a no-op and the link stays up;
    a handle with other values changes the timing, and a raised timeout recycles the link (4.12.7, S8)."""
    async with Simulator("smg_m1") as sim, _link(sim, timeout_s=T, spacing_s=0.05) as (conn, port):
        await _send(port, ReadRegisters(100, 10))
        assert _timing(conn) == (T, {1: 0.05}) and conn.connected
        UnitPort(conn.for_unit(1), timeout_s=T, spacing_s=0.05)
        await asyncio.sleep(0.05)
        assert _timing(conn) == (T, {1: 0.05}) and conn.connected
        UnitPort(conn.for_unit(1), timeout_s=2 * T, spacing_s=0.1)
        await asyncio.sleep(0.05)
        assert _timing(conn) == (2 * T, {1: 0.1}) and not conn.connected
        UnitPort(conn.for_unit(1), timeout_s=T / 2, spacing_s=0.0)
        assert _timing(conn) == (T / 2, {})
        endpoint = EndpointRecord()
        (result,) = await _send(port, ReadRegisters(100, 10), endpoint=endpoint)
    assert isinstance(result, TxOk) and endpoint.epoch == 1          # the next request reconnected
