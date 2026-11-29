"""UnitPort over modbus-connection's MockModbusUnit, link_params, the endpoint record (DEVELOPING §3.8; INV3, INV14)."""
from __future__ import annotations

import errno
import warnings

import pytest
from modbus_connection import (ClientClosedError, IllegalDataAddressError, IllegalDataValueError, ModbusConnectionError,
                               ModbusDesyncError, ModbusExceptionError, ModbusSerialParams, ModbusTcpParams,
                               ModbusTimeoutError)
from modbus_connection.mock import MockModbusConnection, MockModbusUnit, WriteEvent

from custom_components.hybrid_inverter.extensions import TRANSPORTS
from custom_components.hybrid_inverter.transports.ha_modbus import ModbusTcpLink, RtuOverTcpLink, SerialLink
from custom_components.hybrid_inverter.core.effects import PortError
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters, WriteRegisters
from custom_components.hybrid_inverter.core.state import EndpointView
from custom_components.hybrid_inverter.core.types import LinkError
from custom_components.hybrid_inverter.shell.port import EndpointRecord
from custom_components.hybrid_inverter.transports.ha_modbus import UnitPort
from tests.support.builders import fixture_regs


class SpyUnit(MockModbusUnit):
    """A MockModbusUnit that logs its timing calls and its requests, in order."""

    def __init__(self) -> None:
        super().__init__(MockModbusConnection(), 1)
        self.log: list[str] = []

    def require_timeout(self, seconds: float | None) -> None:
        self.log.append(f"require_timeout {seconds}")
        super().require_timeout(seconds)

    def set_message_spacing(self, seconds: float) -> None:
        self.log.append(f"set_message_spacing {seconds}")
        super().set_message_spacing(seconds)

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        self.log.append(f"read {address} {count}")
        return await super().read_holding_registers(address, count)

    async def write_registers(self, address: int, values: list[int]) -> None:
        self.log.append(f"write {address} {values}")
        await super().write_registers(address, values)


async def test_the_link_timing_is_set_once_in_init_before_any_request() -> None:
    """require_timeout and set_message_spacing are called exactly once, by __init__, before the first request."""
    unit = SpyUnit()
    port = UnitPort(unit, timeout_s=1.5, spacing_s=0.15)
    assert unit.log == ["require_timeout 1.5", "set_message_spacing 0.15"]
    await port.transact(ReadRegisters(201, 2))
    await port.transact(WriteRegisters(301, (2,)))
    await port.recycle()
    await port.transact(ReadRegisters(201, 2))
    assert unit.log[2:] == ["read 201 2", "write 301 [2]", "read 201 2"]
    assert (unit.required_timeout, unit.message_spacing) == (1.5, 0.15)


async def test_every_write_is_fc16() -> None:
    """A write goes out as function code 0x10, one value or several (INV3)."""
    unit = MockModbusConnection().for_unit(1)
    seen: list[WriteEvent] = []
    unit.on_write(seen.append)
    port = UnitPort(unit, timeout_s=1.5, spacing_s=0.0)
    assert await port.transact(WriteRegisters(301, (2,))) is None
    await port.transact(WriteRegisters(320, (2300, 5000)))
    assert [(e.function_code, e.address, e.values) for e in seen] == [(0x10, 301, [2]), (0x10, 320, [2300, 5000])]


async def test_a_read_returns_the_words_of_the_whole_block() -> None:
    """FC03 returns the register words as a tuple, read as one block."""
    unit = MockModbusConnection().for_unit(1)
    unit.load_raw({"holding": fixture_regs("smg_m1")})
    regs = fixture_regs("smg_m1")
    words = await UnitPort(unit, timeout_s=1.5, spacing_s=0.0).transact(ReadRegisters(201, 34))
    assert words == tuple(regs.get(201 + i, 0) for i in range(34))
    assert [(e.register_type, e.address, e.count) for e in unit.read_events] == [("holding", 201, 34)]


async def test_a_request_that_is_not_modbus_raises_unknown() -> None:
    """Anything but ReadRegisters and WriteRegisters is refused before it reaches the unit."""
    unit = SpyUnit()
    port = UnitPort(unit, timeout_s=1.5, spacing_s=0.0)
    with pytest.raises(PortError) as caught:
        await port.transact(("read", 201, 2))  # type: ignore[arg-type]
    assert (caught.value.kind, caught.value.code) == (LinkError.UNKNOWN, None)
    assert unit.log == ["require_timeout 1.5", "set_message_spacing 0.0"]


def _missing_port() -> ModbusConnectionError:
    try:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")
    except FileNotFoundError as err:
        try:
            raise ModbusConnectionError("could not open serial port") from err
        except ModbusConnectionError as wrapped:
            return wrapped


@pytest.mark.parametrize("where", ["read", "write", "every request"])
@pytest.mark.parametrize("error, kind, code", [
    (IllegalDataAddressError(), LinkError.REJECTED, 2),
    (IllegalDataValueError(), LinkError.REJECTED, 3),
    (ModbusExceptionError(7), LinkError.REJECTED, 7),
    (ModbusTimeoutError("no reply"), LinkError.TIMEOUT, None),
    (ModbusDesyncError("another exchange"), LinkError.PROTOCOL, None),
    (ClientClosedError("closed"), LinkError.CLOSED, None),
    (ModbusConnectionError("link down"), LinkError.CONNECTION, None),
    (_missing_port(), LinkError.PORT_MISSING, None),
    (RuntimeError("a bug in a backend"), LinkError.UNKNOWN, None),
], ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value))
async def test_failures_map_to_their_link_error(where: str, error: Exception, kind: LinkError,
                                                code: int | None) -> None:
    """A failed request raises PortError with its LinkError and code, chained to the library's exception."""
    unit = MockModbusConnection().for_unit(1)
    port = UnitPort(unit, timeout_s=1.5, spacing_s=0.0)
    if where == "read":
        unit.fail_read(201, error)
    elif where == "write":
        unit.fail_write(301, error)
    else:
        unit.fail_requests(error)
    request = WriteRegisters(301, (1,)) if where == "write" else ReadRegisters(201, 2)
    with pytest.raises(PortError) as caught:
        await port.transact(request)
    assert (caught.value.kind, caught.value.code) == (kind, code)
    assert caught.value.__cause__ is error


async def test_connected_follows_the_link_and_recycle_drops_it() -> None:
    """`connected` is the shared connection's; recycle disconnects it and the next request reconnects."""
    unit = MockModbusConnection().for_unit(1)
    port = UnitPort(unit, timeout_s=1.5, spacing_s=0.0)
    assert not port.connected
    await port.transact(ReadRegisters(201, 2))
    assert port.connected
    await port.recycle()
    assert not port.connected
    await port.transact(ReadRegisters(201, 2))
    assert port.connected


def test_link_params_of_a_serial_port() -> None:
    """A serial link is an RTU serial connection with the entry's line settings."""
    link = SerialLink(1, port="/dev/ttyUSB0", baudrate=9600, bytesize=8, parity="E", stopbits=2)
    assert TRANSPORTS[link.transport].params(link) == ModbusSerialParams(device="/dev/ttyUSB0", baudrate=9600, bytesize=8, parity="E",
                                                   stopbits=2, framer="rtu")


@pytest.mark.parametrize("host, device", [
    ("192.0.2.10", "socket://192.0.2.10:8899"),
    ("Inverter-GW.example", "socket://inverter-gw.example:8899"),
    ("2001:DB8::10", "socket://[2001:db8::10]:8899"),
])
def test_link_params_of_rtu_over_tcp(host: str, device: str) -> None:
    """RTU over TCP is ModbusSerialParams("socket://…", 115200): the connection HA's modbus builds for that link."""
    params = TRANSPORTS["rtu_over_tcp"].params(RtuOverTcpLink(1, host=host, tcp_port=8899))
    assert params == ModbusSerialParams(device=device, baudrate=115200, framer="rtu")
    # HA:components/modbus/connection.py L40-58 turns the deprecated TCP spelling into exactly this connection
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        assert params.endpoint == ModbusTcpParams(host=host.lower(), port=8899, framer="rtu").endpoint


def test_link_params_of_modbus_tcp_pass_no_framer() -> None:
    """Modbus TCP is ModbusTcpParams(host, port) without the deprecated framer argument."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        params = TRANSPORTS["modbus_tcp"].params(ModbusTcpLink(3, host="192.0.2.10", tcp_port=502))
    assert params == ModbusTcpParams(host="192.0.2.10", port=502)
    assert params.framer == "socket"


def test_an_endpoint_record_starts_quiet_and_views_its_session() -> None:
    """A new record has no gap, epoch 0, no reply, no holders and no timing; view() gives epoch and last reply."""
    record = EndpointRecord()
    assert (record.quiet_until_mono, record.epoch, record.last_reply_mono, record.holders, record.timing) == (
        0.0, 0, None, set(), None)
    assert not record.lock.locked()
    record.epoch, record.last_reply_mono = 3, 12.5
    assert record.view() == EndpointView(3, 12.5)
    assert EndpointRecord().holders is not EndpointRecord().holders
