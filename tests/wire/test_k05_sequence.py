"""K05: modbus-connection's tmodbus against an in-order RTU slave: the hazards, and R-SEQ's answer (DEVELOPING §7.2).

The scenarios are the ones measured for the architecture, here on a TCP loopback and a virtual clock
(`tests/support/k05_slave.run_virtual`), so each outcome is the same on an idle and on a loaded machine (INV12):
- S1: an FC03 times out, then two of the same shape: each gets the reply of the one before;
- S5: a late reply of another shape fails the pending request with a protocol error, and the next request of
  the late one's shape gets the reply that follows;
- S6: a one-register read times out, and the next one-register read gets its reply;
- S7: the FC16 times out, its read-back times out, and the late ack lands on the next read-back: a desync, after
  which the library drops the link.
R-SEQ (stop at the first failure, then keep the endpoint quiet for one link timeout) is then run across 200
seeded failure sequences: no reply reaches another request. A reply later than twice the link timeout is outside
that guarantee; its outcome is measured and recorded: replies are misattributed there, and every misattribution
found is traced to such a reply.

`python -m tests.wire.test_k05_sequence --k05-report` reruns the measurements and writes RESULTS.md next to this
file (counts, seeds and virtual timings only); without the flag it prints the report. The outcomes do not depend on
the machine's load (on the loopback assumption `k05_slave` states), so a failure here, or another number in the
report, comes from the code or the library versions.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import platform
import random
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path

import pytest

if __name__ == "__main__":         # the report helper runs outside pytest: register the package without its HA glue
    from tools._core import bootstrap
    bootstrap()

from modbus_connection import ModbusSerialParams  # noqa: E402
from modbus_connection.exceptions import (ModbusDesyncError, ModbusError, ModbusProtocolError,  # noqa: E402
                                          ModbusTimeoutError)
from modbus_connection.tmodbus import ModbusConnection  # noqa: E402

from custom_components.hybrid_inverter.core.effects import PlannedRequest, Request, Response, TxFailed, TxOk, TxResult  # noqa: E402
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters  # noqa: E402
from custom_components.hybrid_inverter.core.types import LinkError  # noqa: E402
from custom_components.hybrid_inverter.shell.clock import SystemClock  # noqa: E402
from custom_components.hybrid_inverter.shell.port import EndpointRecord, run_sequence  # noqa: E402
from custom_components.hybrid_inverter.transports.ha_modbus import UnitPort  # noqa: E402
from tests.support.k05_slave import FC03, FC16, K05Slave, run_virtual  # noqa: E402
from custom_components.hybrid_inverter.core.types import LinkTiming

pytestmark = pytest.mark.wire

T = 0.1                    # the link timeout of the scenarios, seconds
T_SEEDS = 0.05             # the link timeout of the seeded sequences
PROMPT_S = 0.005           # a prompt reply
CLOCK = SystemClock(timezone.utc)
RESULTS = Path(__file__).with_name("RESULTS.md")


def _always(planned: PlannedRequest, response: Response) -> bool:
    return True


class _Line:
    """One in-order slave with a connection to it, our unit on that connection and its endpoint record."""

    def __init__(self, slave: K05Slave, timeout_s: float) -> None:
        self.slave = slave
        self.conn = ModbusConnection(ModbusSerialParams(device=slave.url, baudrate=115200))
        self.unit = self.conn.for_unit(1)
        self.port = UnitPort(self.unit, LinkTiming(timeout_s, 0.0))
        self.endpoint = EndpointRecord()
        self.timeout_s = timeout_s

    async def sequence(self, *requests: Request, quiet_s: float) -> tuple[TxResult, ...]:
        """One R-SEQ sequence of `requests` on this line."""
        plan = tuple(PlannedRequest(f"r{r.address}", r) for r in requests)
        return await run_sequence(self.port, plan, CLOCK, quiet_s=quiet_s, endpoint=self.endpoint,
                                  plausible=_always)

    async def raw(self, request: Request) -> object:
        """One request straight on the unit, as a client without R-SEQ sends it: its words or its exception."""
        try:
            if isinstance(request, ReadRegisters):
                return await self.unit.read_holding_registers(request.address, request.count)
            return await self.unit.write_registers(request.address, list(request.values))
        except ModbusError as err:
            return err


def _late(delays: dict[tuple[int, int, int], float]) -> Callable[[int, int, int], float]:
    """The slave's latency: each scripted delay once, for the next request of its shape; prompt otherwise."""
    return lambda fc, address, count: delays.pop((fc, address, count), PROMPT_S)


async def _scenario[R](delays: dict[tuple[int, int, int], float], steps: Callable[[_Line], Awaitable[R]]) -> R:
    """Run `steps` against a fresh in-order slave whose replies are late as `delays` says."""
    async with K05Slave(_late(delays)) as slave:
        line = _Line(slave, T)
        try:
            return await steps(line)
        finally:
            await line.conn.close()


READ_4, ONE_406, ONE_420 = ReadRegisters(300, 4), ReadRegisters(406, 1), ReadRegisters(420, 1)
WRITE_301 = WriteRegisters(301, (2,))


async def s1_without_r_seq() -> list[object]:
    """S1 on the raw unit: three 300x4, the first one late."""
    async def steps(line: _Line) -> list[object]:
        return [await line.raw(READ_4) for _ in range(3)]
    return await _scenario({(FC03, 300, 4): 1.6 * T}, steps)


async def s5_without_r_seq() -> list[object]:
    """S5 on the raw unit: 300x4 late, then 406x1 and 420x1."""
    async def steps(line: _Line) -> list[object]:
        return [await line.raw(r) for r in (READ_4, ONE_406, ONE_420)]
    return await _scenario({(FC03, 300, 4): 1.15 * T}, steps)


async def s6_without_r_seq() -> list[object]:
    """S6 on the raw unit: 406x1 late, then 420x1."""
    async def steps(line: _Line) -> list[object]:
        return [await line.raw(r) for r in (ONE_406, ONE_420)]
    return await _scenario({(FC03, 406, 1): 1.15 * T}, steps)


async def with_r_seq(late: Request, latency: float, *after: Request) -> list[TxResult]:
    """The same hazards under R-SEQ: the late request, then each later one in a sequence of its own."""
    async def steps(line: _Line) -> list[TxResult]:
        results = list(await line.sequence(late, *after, quiet_s=T))
        for request in after:
            results += await line.sequence(request, quiet_s=T)
        return results
    fc = FC03 if isinstance(late, ReadRegisters) else FC16
    count = late.count if isinstance(late, ReadRegisters) else len(late.values)
    return await _scenario({(fc, late.address, count): latency * T}, steps)


@dataclass
class S7:
    """The write path's requests, each a sequence of its own, with or without the quiet gap."""

    results: list[TxResult]
    connected_after: bool
    epoch: int


async def s7(quiet_s: float) -> S7:
    """FC16 with its ack 2.5 x T late, then read-backs of the block as the write path sends them."""
    async def steps(line: _Line) -> S7:
        results = list(await line.sequence(WRITE_301, quiet_s=quiet_s))
        for _ in range(2):
            results += await line.sequence(READ_4, quiet_s=quiet_s)
            if isinstance(results[-1], TxOk):
                break
        await asyncio.sleep(0.01)
        return S7(results, line.conn.connected, line.endpoint.epoch)
    return await _scenario({(FC16, 301, 1): 2.5 * T}, steps)


# ------------------------------------------------------------ seeded failure sequences

@dataclass
class Batch:
    """The outcome of a batch of seeded failure sequences under R-SEQ with quiet_s = the link timeout."""

    late: tuple[float, float]          # the late reply's latency, in link timeouts
    seeds: range
    requests: int = 0
    timeouts: int = 0
    within: int = 0                    # timeouts whose reply came within 2 x the link timeout of the request
    misattributed: int = 0             # FC03 replies that answered another request
    protocol: int = 0                  # requests failed by another request's reply
    unexplained: list[str] = field(default_factory=list)   # those not traced to a reply later than 2 x T
    seconds: float = 0.0


def _plan(seed: int, late: tuple[float, float]) -> tuple[tuple[Request, ...], dict[tuple[int, int, int], float]]:
    """2-5 requests of mixed shapes, each at an address of its own, one of them late."""
    rng = random.Random(seed)
    count = rng.randint(2, 5)
    late_at, requests, delays = rng.randrange(count), [], {}
    for i in range(count):
        address = 1_000 + 8 * seed + i
        shape = rng.choice((2, 4, 0))
        request: Request = ReadRegisters(address, shape) if shape else WriteRegisters(address, (rng.randrange(1, 9),))
        fc, words = (FC03, shape) if shape else (FC16, 1)
        delays[(fc, address, words)] = rng.uniform(*late) * T_SEEDS if i == late_at else rng.uniform(0.0, 0.1) * T_SEEDS
        requests.append(request)
    return tuple(requests), delays


async def _line_batch(seeds: Iterable[int], late: tuple[float, float]) -> tuple[list[TxResult], K05Slave]:
    delays: dict[tuple[int, int, int], float] = {}
    async with K05Slave(_late(delays)) as slave:
        line = _Line(slave, T_SEEDS)
        results: list[TxResult] = []
        for seed in seeds:
            requests, scripted = _plan(seed, late)
            delays.update(scripted)
            results += await line.sequence(*requests, quiet_s=T_SEEDS)
        await asyncio.sleep(4 * T_SEEDS * late[1])       # let the last late replies land
        await line.conn.close()
    return results, slave


def _analyse(batch: Batch, results: list[TxResult], slave: K05Slave) -> None:
    """Count the outcomes and trace every misattribution and protocol error to the reply that caused it.

    A cause is explained when it came later than 2 x T after its own request, or when it was itself the reply of
    a request that had been answered by another (the cascade a late same-shape reply starts).
    """
    exchanges = {e.address: e for e in slave.log}
    by_address = {r.request.address: r for r in results}
    two_t = 2 * T_SEEDS

    def start(r: TxResult) -> float:
        return r.at.mono - r.took_s

    def late_by(address: int) -> float | None:
        exchange, r = exchanges.get(address), by_address.get(address)
        return None if exchange is None or exchange.replied is None or r is None else exchange.replied - start(r)

    def cause(r: TxResult) -> int | None:
        """The address whose reply reached `r`, for a misattributed reply or a protocol error; None otherwise."""
        if isinstance(r, TxOk) and isinstance(r.request, ReadRegisters) and r.response[0] != r.request.address:
            return r.response[0]
        if isinstance(r, TxFailed) and r.error == LinkError.PROTOCOL:
            return next((e.address for e in slave.log if e.address != r.request.address
                         and e.replied is not None and start(r) <= e.replied <= r.at.mono), -1)
        return None

    def explained(address: int) -> bool:
        delay, earlier = late_by(address), by_address.get(address)
        if delay is not None and delay > two_t:
            return True
        return earlier is not None and cause(earlier) not in (None, -1) and explained(cause(earlier))

    for r in results:
        batch.requests += 1
        if isinstance(r, TxFailed) and r.error == LinkError.TIMEOUT:
            batch.timeouts += 1
            own = late_by(r.request.address)
            batch.within += own is not None and own <= two_t
        culprit = cause(r)
        if culprit is None:
            continue
        if isinstance(r, TxOk):
            batch.misattributed += 1
        else:
            batch.protocol += 1
        if not explained(culprit):
            batch.unexplained.append(f"{r.key}: the reply of {culprit} (late by {late_by(culprit)})")


async def seeded(seeds: range, late: tuple[float, float], *, lines: int = 4) -> Batch:
    """Run `seeds`, spread over `lines` independent in-order slaves at once, and analyse every reply."""
    batch, started = Batch(late, seeds), time.monotonic()
    outcomes = await asyncio.gather(*(_line_batch(seeds[i::lines], late) for i in range(lines)))
    for results, slave in outcomes:
        _analyse(batch, results, slave)
    batch.seconds = time.monotonic() - started
    return batch


# ------------------------------------------------------------ the tests

def _seq(words: object) -> int:
    assert isinstance(words, list), words
    return words[1]


def test_s1_without_r_seq_shifts_every_later_reply_of_the_same_shape() -> None:
    first, second, third = run_virtual(s1_without_r_seq())
    assert isinstance(first, ModbusTimeoutError)
    assert (_seq(second), _seq(third)) == (1, 2)          # read 2 got read 1's reply, read 3 read 2's


def test_s5_without_r_seq_a_late_reply_of_another_shape_shifts_the_next_request() -> None:
    late, other, next_one = run_virtual(s5_without_r_seq())
    assert isinstance(late, ModbusTimeoutError)
    assert isinstance(other, ModbusProtocolError)         # 406x1 got the late 300x4 reply
    assert next_one == [406]                              # 420x1 got 406's reply


def test_s6_without_r_seq_one_register_blocks_take_each_others_reply() -> None:
    late, next_one = run_virtual(s6_without_r_seq())
    assert isinstance(late, ModbusTimeoutError) and next_one == [406]


@pytest.mark.parametrize("late, latency, after", [
    (READ_4, 1.6, (READ_4, READ_4)), (READ_4, 1.15, (ONE_406, ONE_420)), (ONE_406, 1.15, (ONE_420,)),
], ids=["S1", "S5", "S6"])
def test_s1_s5_s6_do_not_happen_with_r_seq(late: ReadRegisters, latency: float,
                                           after: tuple[ReadRegisters, ...]) -> None:
    """The sequence stops at the timeout, the gap outlasts the late reply, and every request gets its own."""
    results = run_virtual(with_r_seq(late, latency, *after))
    assert isinstance(results[0], TxFailed) and results[0].error == LinkError.TIMEOUT
    assert len(results) == 1 + len(after)
    for result in results[1:]:
        assert isinstance(result, TxOk) and result.response[0] == result.request.address
    assert results[1].at.mono - results[1].took_s >= results[0].at.mono + T


def test_s7_without_the_quiet_gap_desynchronises_the_link() -> None:
    outcome = run_virtual(s7(quiet_s=0.0))
    written, first_back, second_back = outcome.results
    assert written.error == first_back.error == LinkError.TIMEOUT
    assert second_back.error == LinkError.PROTOCOL           # the late ack landed on it: ModbusDesyncError
    assert not outcome.connected_after                       # and the library dropped the link


def test_s7_does_not_happen_with_the_quiet_gap() -> None:
    """The first read-back after a missing ack starts after the gap; the late ack is drained before it (W11)."""
    outcome = run_virtual(s7(quiet_s=T))
    written, back = outcome.results
    assert isinstance(written, TxFailed) and written.error == LinkError.TIMEOUT
    assert isinstance(back, TxOk) and back.response[0] == 300
    assert back.at.mono - back.took_s >= written.at.mono + T
    assert outcome.connected_after and outcome.epoch == 1


def test_r_seq_misattributes_no_reply_across_200_seeded_failure_sequences() -> None:
    """With quiet_s = the link timeout and late replies within it, no reply reaches another request."""
    batch = run_virtual(seeded(range(200), (1.2, 1.6)))
    assert (batch.timeouts, batch.within) == (200, 200), batch
    assert batch.misattributed == batch.protocol == 0 and batch.unexplained == [], batch


def test_replies_later_than_twice_the_link_timeout_are_measured() -> None:
    """Outside the guarantee replies are misattributed, and each one found is traced to such a late reply."""
    batch = run_virtual(seeded(range(200), (2.2, 3.0)))
    assert batch.requests > 200 and batch.misattributed + batch.protocol > 0 and batch.unexplained == [], batch


def test_the_desync_error_is_a_protocol_error() -> None:
    """S7's ModbusDesyncError is classified PROTOCOL, so the write path counts it as no_ack (W11)."""
    assert issubclass(ModbusDesyncError, ModbusProtocolError)


# ------------------------------------------------------------ the report (--k05-report)

def _outcome(value: object) -> str:
    if isinstance(value, Exception):
        return type(value).__name__
    if isinstance(value, TxFailed):
        return str(value.error)
    if isinstance(value, TxOk):
        return f"ok {list(value.response or ())}"
    return f"ok {value}"


def _row(batch: Batch) -> str:
    low, high = batch.late
    return (f"| {low:.1f}-{high:.1f} x T | {len(batch.seeds)} (seeds {batch.seeds.start}-{batch.seeds.stop - 1}) | "
            f"{batch.requests} | {batch.timeouts} | {batch.within} | {batch.misattributed} | {batch.protocol} | "
            f"{len(batch.unexplained)} | {batch.seconds:.1f} |")


async def report() -> str:
    """Rerun every measurement and render the report."""
    s1, s5, s6 = await s1_without_r_seq(), await s5_without_r_seq(), await s6_without_r_seq()
    r1, r5, r6 = (await with_r_seq(READ_4, 1.6, READ_4, READ_4), await with_r_seq(READ_4, 1.15, ONE_406, ONE_420),
                  await with_r_seq(ONE_406, 1.15, ONE_420))
    without, with_gap = await s7(0.0), await s7(T)
    inside, outside = await seeded(range(200), (1.2, 1.6)), await seeded(range(200), (2.2, 3.0))
    versions = ", ".join(f"{name} {importlib.metadata.version(name)}" for name in ("modbus-connection", "tmodbus"))
    lines = [
        "# K05 sequencing results",
        "",
        f"The local run of `python -m tests.wire.test_k05_sequence --k05-report`: {versions}, Python "
        f"{platform.python_version()}, a TCP loopback to the in-order K05 slave (one request at a time, in order; "
        f"every FC03 reply carries the address it answers and its sequence number), on a virtual clock that jumps "
        f"to the next timer whenever nothing is ready. Prompt replies take {PROMPT_S * 1000:.0f} ms.",
        "",
        "On that clock every number below, the seconds included, is the same on every run with these versions, "
        "however busy the machine is. Another version of the libraries may give other numbers: that is a change "
        "in the library, to record here, not a flake.",
        "",
        f"## Scenarios (link timeout T = {T:.2f} s)",
        "",
        "| Scenario | Without R-SEQ (S7: without the quiet gap) | With R-SEQ, quiet gap = T |",
        "|---|---|---|",
        f"| S1: 300x4 late (1.6 T), then 300x4 twice | {', '.join(_outcome(x) for x in s1)} | "
        f"{', '.join(_outcome(x) for x in r1)} |",
        f"| S5: 300x4 late (1.15 T), then 406x1, 420x1 | {', '.join(_outcome(x) for x in s5)} | "
        f"{', '.join(_outcome(x) for x in r5)} |",
        f"| S6: 406x1 late (1.15 T), then 420x1 | {', '.join(_outcome(x) for x in s6)} | "
        f"{', '.join(_outcome(x) for x in r6)} |",
        f"| S7: FC16 ack late (2.5 T), then 300x4 read-backs | "
        f"{', '.join(_outcome(x) for x in without.results)}; link up after: {without.connected_after} | "
        f"{', '.join(_outcome(x) for x in with_gap.results)}; link up after: {with_gap.connected_after} |",
        "",
        "Without R-SEQ, S1, S5 and S6 go straight to the unit and fail with the library's exceptions; everything "
        "else goes through run_sequence and fails with our LinkError, and S7 sends the write path's one-request "
        "sequences, with a quiet gap of 0 on the left. Each FC03 word list starts with the address that "
        "reply answers and then the sequence number of the request it answers, so a reply that belongs to an "
        "earlier request shows there.",
        "",
        f"## Seeded failure sequences (link timeout T = {T_SEEDS:.2f} s, quiet gap = T, four lines at once)",
        "",
        "Each seed draws 2-5 requests (FC03 of 2 or 4 words, or an FC16), each at an address of its own, and makes "
        "one of them late; each sequence runs under R-SEQ after the previous one. A misattributed reply or a "
        "protocol error is traced to the reply that caused it. \"Unexplained\" counts those not traced to a reply "
        "later than 2 x T after its own request, directly or through the request that reply reached first: R-SEQ "
        "rules them out. Beyond 2 x T, misattributions and protocol errors are the documented residual.",
        "",
        "| Late reply | Sequences | Requests | Timeouts | Replied within 2 x T | Misattributed | Protocol errors "
        "| Unexplained | Seconds |",
        "|---|---|---|---|---|---|---|---|---|",
        _row(inside),
        _row(outside),
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Print the K05 report, or write it to RESULTS.md with --k05-report."""
    parser = argparse.ArgumentParser(description="Rerun the K05 measurements.")
    parser.add_argument("--k05-report", action="store_true", help="write the report next to this file")
    args = parser.parse_args(argv)
    text = run_virtual(report())
    if args.k05_report:
        RESULTS.write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
