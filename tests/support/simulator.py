"""A Modbus RTU device on a TCP loopback socket, built from a fixture and its oracle, never from a profile.

`Simulator("smg_m1")` serves the holding registers of `tests/fixtures/smg_m1.json` on 127.0.0.1 with pymodbus
3.13.1's `ModbusTcpServer(framer=FramerType.RTU)`, and answers as `tests/fixtures/smg_m1.sim.json` says, by the
rules its `semantics` spell out:
- FC03: a read touching an unknown address answers zeros or exception 02 (`reads.unknown`); a read that does not
  start and end on the device's block boundaries answers zeros or its data (`reads.misaligned`); the ranges of
  `display_value` always read its value;
- FC16, checked in this order, nothing applied on a failure: an unknown address 02; a known address that is not
  writable 01; a Standby-only address outside Standby 07; a value outside its constraint 03; a violated rule 03;
- `latency_s` before every reply; after an accepted FC16 the reply is dropped and nothing is answered for
  `silence_after_write_s`; other unit ids than `unit_id` get no reply; other function codes get 01.
A test may override `latency_s`, `silence_after_write_s` and `unit_id`. `url` is the `socket://` device for
modbus-connection; `registers` is the device's live register image; `writes` the FC16s it applied.
"""
from __future__ import annotations

import asyncio
import json
import operator
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pymodbus.constants import ExcCodes
from pymodbus.datastore import ModbusServerContext
from pymodbus.exceptions import NoSuchIdException
from pymodbus.framer import FramerType
from pymodbus.server import ModbusTcpServer

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_OPS = {"<": operator.lt, "<=": operator.le, "==": operator.eq, "!=": operator.ne, ">=": operator.ge,
        ">": operator.gt}


def _within(ranges: Sequence[Sequence[int]], address: int) -> bool:
    return any(first <= address <= last for first, last in ranges)


class _Device(ModbusServerContext):
    """The oracle as a pymodbus datastore: one unit, answering exactly as its `semantics` say."""

    def __init__(self, registers: dict[int, int], oracle: Mapping[str, Any]) -> None:   # no deprecated base init
        self.simdevices: list[Any] = []          # pymodbus then serves this context as it is (server/base.py)
        self.registers = registers
        self.oracle = oracle
        self.writes: list[tuple[int, tuple[int, ...]]] = []
        self._silent_until = 0.0

    def device_ids(self) -> list[int]:
        return [self.oracle["unit_id"]]

    async def async_getValues(self, device_id: int, func_code: int, address: int,
                              count: int = 1) -> list[int] | ExcCodes:
        await self._reply_to(device_id)
        if func_code != 3:
            return ExcCodes.ILLEGAL_FUNCTION
        span = range(address, address + count)
        if not all(_within(self.oracle["known"], a) for a in span):
            return ExcCodes.ILLEGAL_ADDRESS if self.oracle["reads"]["unknown"] == "exception_02" else [0] * count
        if not self._aligned(address, count) and self.oracle["reads"]["misaligned"] == "zeros":
            return [0] * count
        return [self._shown(a) for a in span]

    async def async_setValues(self, device_id: int, func_code: int, address: int,
                              values: list[int]) -> ExcCodes | None:
        await self._reply_to(device_id)
        if func_code != 16:
            return ExcCodes.ILLEGAL_FUNCTION
        error = self._refusal(address, values)
        if error is not None:
            return error
        self.registers.update(zip(range(address, address + len(values)), values))
        self.writes.append((address, tuple(values)))
        if self.oracle["silence_after_write_s"]:
            self._silent_until = time.monotonic() + self.oracle["silence_after_write_s"]
            raise NoSuchIdException("the reply is dropped: silent after a write")
        return None

    async def _reply_to(self, device_id: int) -> None:
        """No reply (pymodbus drops the request) for another unit or while silent; else wait the latency."""
        if device_id != self.oracle["unit_id"] or time.monotonic() < self._silent_until:
            raise NoSuchIdException(f"no reply to unit {device_id}")
        await asyncio.sleep(self.oracle["latency_s"])

    def _aligned(self, address: int, count: int) -> bool:
        blocks = self.oracle.get("blocks")
        if blocks is None:
            return True
        starts, ends = {s for s, _ in blocks}, {s + n for s, n in blocks}
        covered = all(any(s <= a < s + n for s, n in blocks) for a in range(address, address + count))
        return covered and address in starts and address + count in ends

    def _shown(self, address: int) -> int:
        shown = self.oracle.get("display_value")
        if shown is not None and _within(shown["ranges"], address):
            return shown["value"]
        return self.registers.get(address, 0)

    def _entry(self, address: int) -> Mapping[str, Any] | None:
        return next((e for e in self.oracle["writable"] if e["at"][0] <= address <= e["at"][1]), None)

    def _refusal(self, address: int, values: Sequence[int]) -> ExcCodes | None:
        """The exception an FC16 gets, in the oracle's order, or None when it is applied."""
        span = range(address, address + len(values))
        if not all(_within(self.oracle["known"], a) for a in span):
            return ExcCodes.ILLEGAL_ADDRESS
        if any(self._entry(a) is None for a in span):
            return ExcCodes.ILLEGAL_FUNCTION
        standby = self.oracle.get("standby_only")
        if standby and any(a in standby["addresses"] for a in span) \
                and self.registers.get(standby["mode_address"]) != standby["standby"]:
            return ExcCodes.NEGATIVE_ACKNOWLEDGE
        if not all(_allowed(self._entry(a), v) for a, v in zip(span, values)):
            return ExcCodes.ILLEGAL_VALUE
        after = {**self.registers, **dict(zip(span, values))}
        if not all(_rule_holds(rule, after) for rule in self.oracle["rules"]):
            return ExcCodes.ILLEGAL_VALUE
        return None


def _allowed(entry: Mapping[str, Any], value: int) -> bool:
    """Whether `value` meets a writable entry's constraint (none: any u16)."""
    if "values" in entry:
        return value in entry["values"]
    if "min" in entry:
        step_ok = (value - entry["min"]) % entry.get("step", 1) == 0
        return value in entry.get("also", ()) or entry["min"] <= value <= entry["max"] and step_ok
    return 0 <= value <= 0xFFFF


def _term(term: int | str, registers: Mapping[int, int]) -> int:
    return registers.get(int(term[1:]), 0) if isinstance(term, str) else term


def _rule_holds(rule: Mapping[str, Any], registers: Mapping[int, int]) -> bool:
    """A rule holds when one `unless` comparison holds or every `all` comparison does."""
    def holds(cmp: Sequence[Any]) -> bool:
        left, op, right, *offset = cmp
        return _OPS[op](_term(left, registers), _term(right, registers) + sum(offset))
    return any(holds(c) for c in rule["unless"]) or all(holds(c) for c in rule["all"])


def load(name: str) -> tuple[dict[int, int], dict[str, Any]]:
    """A fixture's holding registers and its oracle."""
    fixture = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    oracle = json.loads((FIXTURES / f"{name}.sim.json").read_text(encoding="utf-8"))
    return {int(a): int(v) for a, v in fixture["holding"].items()}, oracle


class Simulator:
    """`async with Simulator(name, **overrides) as sim:` serves the device on `sim.url` until the block ends."""

    def __init__(self, name: str, **overrides: Any) -> None:
        registers, oracle = load(name)
        unknown = set(overrides) - {"latency_s", "silence_after_write_s", "unit_id"}
        if unknown:
            raise TypeError(f"no such oracle override: {sorted(unknown)}")
        self.oracle = {**oracle, **overrides}
        self._device = _Device(registers, self.oracle)
        self._server: ModbusTcpServer | None = None

    @property
    def registers(self) -> dict[int, int]:
        """The device's register image, as written."""
        return self._device.registers

    @property
    def writes(self) -> list[tuple[int, tuple[int, ...]]]:
        """The FC16s the device applied: (address, values)."""
        return self._device.writes

    @property
    def url(self) -> str:
        """The serial device name for modbus-connection: socket://127.0.0.1:<port>."""
        assert self._server is not None and self._server.transport is not None
        return f"socket://127.0.0.1:{self._server.transport.sockets[0].getsockname()[1]}"

    async def __aenter__(self) -> Simulator:
        self._server = ModbusTcpServer(self._device, framer=FramerType.RTU, address=("127.0.0.1", 0),
                                       ignore_missing_devices=True)
        await self._server.serve_forever(background=True)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        await self._server.shutdown()
