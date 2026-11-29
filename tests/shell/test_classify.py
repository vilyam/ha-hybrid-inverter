"""classify_exception: every failure below the port as exactly one LinkError (DEVELOPING §3.8)."""
from __future__ import annotations

import errno
import inspect

import pytest
from modbus_connection import exceptions as mc_exceptions
from modbus_connection.exceptions import ClientClosedError, ExceptionCode, ModbusConnectionError, ModbusExceptionError

from custom_components.hybrid_inverter.core.effects import PortError
from custom_components.hybrid_inverter.core.types import LinkError
from custom_components.hybrid_inverter.transports.ha_modbus import classify_exception

# every exception class modbus-connection 4.12.7 defines (MC:exceptions.py), with the LinkError it means
_EXPECTED = {
    "ModbusError": LinkError.UNKNOWN,
    "ModbusConnectionError": LinkError.CONNECTION,
    "ClientClosedError": LinkError.CLOSED,
    "ModbusTimeoutError": LinkError.TIMEOUT,
    "ModbusProtocolError": LinkError.PROTOCOL,
    "ModbusDesyncError": LinkError.PROTOCOL,
    "ModbusExceptionError": LinkError.REJECTED,
    "_CodedError": LinkError.REJECTED,
    "IllegalFunctionError": LinkError.REJECTED,
    "IllegalDataAddressError": LinkError.REJECTED,
    "IllegalDataValueError": LinkError.REJECTED,
    "ServerDeviceFailureError": LinkError.REJECTED,
    "AcknowledgeError": LinkError.REJECTED,
    "ServerDeviceBusyError": LinkError.REJECTED,
    "MemoryParityError": LinkError.REJECTED,
    "GatewayPathUnavailableError": LinkError.REJECTED,
    "GatewayTargetError": LinkError.REJECTED,
}
_CLASSES = sorted({cls for _, cls in inspect.getmembers(mc_exceptions, inspect.isclass)
                   if issubclass(cls, BaseException) and cls.__module__ == mc_exceptions.__name__},
                  key=lambda cls: cls.__name__)


def _chained(*links: BaseException) -> BaseException:
    """`links[0]` raised from `links[1]` raised from …, as real `raise … from …` chains are built."""
    for outer, inner in zip(links, links[1:]):
        outer.__cause__ = inner
        outer.__context__ = inner
    return links[0]


def test_the_table_names_every_class_of_the_library() -> None:
    """A class the library adds fails here until it is classified on purpose."""
    assert {cls.__name__ for cls in _CLASSES} == set(_EXPECTED)


def _instance(cls: type[BaseException]) -> BaseException:
    if getattr(cls, "code", None) is not None:
        return cls()                    # a coded exception reply: its standard code
    return cls(4) if issubclass(cls, ModbusExceptionError) else cls("failed")


@pytest.mark.parametrize("cls", _CLASSES, ids=lambda cls: cls.__name__)
def test_every_library_exception_maps_to_exactly_one_link_error(cls: type[BaseException]) -> None:
    """Each class gives its LinkError; an exception reply also gives its code."""
    error = _instance(cls)
    port_error = classify_exception(error)
    assert isinstance(port_error, PortError)
    assert port_error.kind == _EXPECTED[cls.__name__]
    if port_error.kind == LinkError.REJECTED:
        assert port_error.code == error.exception_code
        assert type(port_error.code) is int
    else:
        assert port_error.code is None


def test_an_exception_reply_with_a_code_that_is_not_a_number_keeps_no_code() -> None:
    """classify_exception is total: whatever a backend puts in exception_code, it gives REJECTED."""
    error = ModbusExceptionError(None)
    error.exception_code = "garbled"  # type: ignore[assignment]
    assert (classify_exception(error).kind, classify_exception(error).code) == (LinkError.REJECTED, None)


@pytest.mark.parametrize("code", list(ExceptionCode) + [7, 0x0C])
def test_an_exception_reply_keeps_its_code_as_an_int(code: int) -> None:
    """REJECTED carries the exception code, also one the library has no class for (07: SMG's working mode)."""
    port_error = classify_exception(ModbusExceptionError.from_code(int(code)))
    assert (port_error.kind, port_error.code) == (LinkError.REJECTED, int(code))
    assert type(port_error.code) is int


def test_an_exception_reply_without_a_code_is_rejected_without_one() -> None:
    """A malformed exception reply is still REJECTED."""
    assert (classify_exception(ModbusExceptionError(None)).kind, classify_exception(ModbusExceptionError(None)).code) \
        == (LinkError.REJECTED, None)


def test_ebusy_in_the_cause_wins_over_the_connection_error() -> None:
    """The chain a locked serial port gives (serialx's flock, tmodbus, modbus-connection) is PORT_BUSY."""
    error = _chained(ModbusConnectionError("could not open serial port"), ModbusConnectionError("tmodbus"),
                     OSError(errno.EBUSY, "Serial port is already locked by another process"),
                     BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"))
    assert classify_exception(error).kind == LinkError.PORT_BUSY


@pytest.mark.parametrize("first, second", [(errno.ENOENT, errno.EBUSY), (errno.EACCES, errno.EBUSY),
                                           (errno.EBUSY, errno.ENOENT)])
def test_ebusy_wins_wherever_it_is_in_the_chain(first: int, second: int) -> None:
    """EBUSY beats ENOENT and EACCES, outer or inner."""
    error = _chained(ModbusConnectionError("open"), OSError(first, "first"), OSError(second, "second"))
    assert classify_exception(error).kind == LinkError.PORT_BUSY


@pytest.mark.parametrize("error, kind", [
    (FileNotFoundError(errno.ENOENT, "No such file or directory"), LinkError.PORT_MISSING),
    (PermissionError(errno.EACCES, "Permission denied"), LinkError.PORT_ACCESS),
    (OSError(errno.EBUSY, "Device or resource busy"), LinkError.PORT_BUSY),
    (OSError(errno.ECONNREFUSED, "Connection refused"), LinkError.UNKNOWN),
], ids=["enoent", "eacces", "ebusy", "other-errno"])
def test_an_errno_names_the_port_problem(error: OSError, kind: LinkError) -> None:
    """ENOENT, EACCES and EBUSY name the port's problem; another errno falls to the class rules."""
    assert classify_exception(error).kind == kind
    assert classify_exception(_chained(ModbusConnectionError("open"), error)).kind == (
        LinkError.CONNECTION if kind == LinkError.UNKNOWN else kind)


def test_an_errno_found_only_in_the_context_counts() -> None:
    """An exception raised while handling another one (implicit chaining) is walked too."""
    try:
        try:
            raise PermissionError(errno.EACCES, "Permission denied")
        except PermissionError:
            raise ModbusConnectionError("could not open serial port")  # no `from`: the implicit chain is the point
    except ModbusConnectionError as err:
        assert err.__cause__ is None
        assert classify_exception(err).kind == LinkError.PORT_ACCESS


class _HomeAssistantError(Exception):
    """Duck-typed like homeassistant.exceptions.HomeAssistantError: only its translation key matters."""

    def __init__(self, translation_key: str) -> None:
        super().__init__(translation_key)
        self.translation_key = translation_key


def test_device_in_use_is_a_conflict() -> None:
    """HA's modbus refuses an endpoint open with other line settings: CONFLICT, also behind a wrapper."""
    assert classify_exception(_HomeAssistantError("device_in_use")).kind == LinkError.CONFLICT
    assert classify_exception(_chained(RuntimeError("setup"), _HomeAssistantError("device_in_use"))).kind == \
        LinkError.CONFLICT
    assert classify_exception(_HomeAssistantError("other_key")).kind == LinkError.UNKNOWN


def test_an_errno_wins_over_device_in_use() -> None:
    """The port's own problem is named first."""
    error = _chained(_HomeAssistantError("device_in_use"), OSError(errno.EBUSY, "busy"))
    assert classify_exception(error).kind == LinkError.PORT_BUSY


def test_a_class_named_config_entry_not_ready_is_a_connection_error() -> None:
    """An ESPHome serial proxy that is not ready raises a class of that name; it is matched by name only."""
    not_ready = type("ConfigEntryNotReady", (Exception,), {})
    assert classify_exception(not_ready("proxy not ready")).kind == LinkError.CONNECTION
    assert classify_exception(_chained(ValueError("wrapped"), not_ready("inner"))).kind == LinkError.CONNECTION


def test_the_outermost_known_class_decides() -> None:
    """A closed client reached through a connection error is CLOSED; a timeout wrapped in a bug is TIMEOUT."""
    assert classify_exception(_chained(ClientClosedError("closed"), ModbusConnectionError("x"))).kind == \
        LinkError.CLOSED
    assert classify_exception(_chained(RuntimeError("bug"), mc_exceptions.ModbusTimeoutError("t"))).kind == \
        LinkError.TIMEOUT


@pytest.mark.parametrize("error", [RuntimeError("bug"), ValueError("bad"), KeyError("k"), TimeoutError("plain"),
                                   ConnectionResetError(errno.ECONNRESET, "reset")])
def test_anything_else_is_unknown(error: BaseException) -> None:
    """Only the library's classes, the errnos, the conflict and the proxy are classified; the rest is UNKNOWN."""
    assert classify_exception(error).kind == LinkError.UNKNOWN


def test_a_cyclic_chain_ends() -> None:
    """A chain that loops back on itself is walked once."""
    outer, inner = RuntimeError("outer"), ValueError("inner")
    outer.__cause__, inner.__context__ = inner, outer
    assert classify_exception(outer).kind == LinkError.UNKNOWN
