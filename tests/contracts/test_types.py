"""Contract types: frozen values, enum slugs, the error relations, endpoint keys, option pages and freshness."""
from __future__ import annotations

import dataclasses
import enum
import inspect
import re
import typing
from datetime import timezone
from pathlib import Path
from types import MappingProxyType, ModuleType

import pytest

from custom_components.hybrid_inverter.core.transport import Link
from tests.support.transports import SERIAL
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import RegisterBlock
from custom_components.hybrid_inverter.core import effects, expr, fsm, keys, persist, profile, specs, state, types
from custom_components.hybrid_inverter.core.profile import Fallback, GridPolicy, IdentityPlan, Profile, Timing
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, Budget, Ctx, DeviceState,
                                                          EffectiveOptions, GridPhase, GridState, Identity,
                                                          IdentityKind, IdentityState, LinkKind, LinkState)
from custom_components.hybrid_inverter.transports.common import socket_url
from custom_components.hybrid_inverter.core.types import (ABORTS, LINK_FAILS, QUIETS, BatterySource, Cadence,
                                                          ControlLevel, Instant, LinkError, SupportLevel,
                                                          SupportReason)
from custom_components.hybrid_inverter.extensions import TRANSPORTS
from tests.support.links import modbus_tcp_link, rtu_over_tcp_link, serial_link

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = (types, fsm, effects, expr, profile, state, specs)
VENDOR_TOKENS = ("anenji", "smg", "eybond", "voltronic", "pi30", "cvte", "jsdsolar", "maxhub", "easun")


def classes(module) -> list[type]:
    """The classes the module defines."""
    return [c for name, c in inspect.getmembers(module, inspect.isclass)
            if c.__module__ == module.__name__ and not name.startswith("_")]


@pytest.mark.parametrize("module", CONTRACTS, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_contract_classes_are_frozen_and_slotted(module) -> None:
    values = [c for c in classes(module)
              if not issubclass(c, (enum.Enum, Exception)) and not typing.is_protocol(c)]
    assert values
    for cls in values:
        assert dataclasses.is_dataclass(cls), cls.__name__
        assert cls.__dataclass_params__.frozen, cls.__name__  # type: ignore[attr-defined]
        assert "__slots__" in vars(cls), cls.__name__


def test_store_records_are_typed_dicts() -> None:
    records = classes(persist)
    assert records and all(typing.is_typeddict(c) for c in records)
    assert persist.Persisted.__required_keys__ == {persist.STORE_SAVED_AT, persist.STORE_ENERGY, persist.STORE_GRID,
                                                   persist.STORE_LOCKS, persist.STORE_BUDGET, persist.STORE_WRITE_LOG}


@pytest.mark.parametrize("module", (types, state, specs), ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_enums_are_str_enums_with_slug_values(module) -> None:
    enums = [c for c in classes(module) if issubclass(c, enum.Enum)]
    assert enums
    for cls in enums:
        assert issubclass(cls, enum.StrEnum), cls.__name__
        for member in cls:
            assert re.fullmatch(r"[a-z0-9_]+", member.value), f"{cls.__name__}.{member.name}"


def test_link_error_relations() -> None:
    assert ABORTS == frozenset(LinkError) - {LinkError.REJECTED}
    assert QUIETS == {LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE, LinkError.UNKNOWN,
                      LinkError.CONNECTION}
    assert QUIETS <= ABORTS
    assert LINK_FAILS == ABORTS - {LinkError.IMPLAUSIBLE}
    assert LinkError.REJECTED not in ABORTS | QUIETS | LINK_FAILS
    assert all(isinstance(s, frozenset) for s in (ABORTS, QUIETS, LINK_FAILS))


@pytest.mark.parametrize("cls", [state.LinkEvent, state.BlockEvent, state.IdentityEvent, state.GridEvent,
                                 state.EnergyEvent, state.LockEvent, state.IssueEvent, state.WriteEvent,
                                 state.LinkState, state.BlockState, state.IdentityState, state.GridState,
                                 state.CounterState, state.LockState, state.IssueState, state.WriteState],
                         ids=lambda c: c.__name__)
def test_machine_events_and_states_have_kind_first(cls) -> None:
    assert dataclasses.fields(cls)[0].name == "kind"


def test_port_error_keeps_kind_and_code() -> None:
    err = effects.PortError(LinkError.REJECTED, 2)
    assert (err.kind, err.code) == (LinkError.REJECTED, 2)
    assert effects.PortError(LinkError.TIMEOUT).code is None


@pytest.mark.parametrize("host, expected", [
    ("192.168.1.5", "socket://192.168.1.5:8899"),
    ("gateway.local", "socket://gateway.local:8899"),
    ("fe80::1", "socket://[fe80::1]:8899"),
    ("[fe80::1]", "socket://[fe80::1]:8899"),
])
def test_socket_url_brackets_ipv6(host: str, expected: str) -> None:
    assert socket_url(host, 8899) == expected


@pytest.mark.parametrize("link, expected", [
    (serial_link(1, port="/dev/serial/by-id/usb-adapter"), "/dev/serial/by-id/usb-adapter"),
    (rtu_over_tcp_link(1, host="Gateway.Local", tcp_port=8899), "socket://gateway.local:8899"),
    (rtu_over_tcp_link(1, host="::1", tcp_port=8899), "socket://[::1]:8899"),
    (modbus_tcp_link(1, host="10.0.0.9", tcp_port=502), "tcp://10.0.0.9:502"),
    (modbus_tcp_link(1, host="::1", tcp_port=502), "tcp://[::1]:502"),
])
def test_endpoint_key_per_transport(link: Link, expected: str) -> None:
    assert link.endpoint == expected


def test_units_on_one_bus_share_their_endpoint() -> None:
    first = serial_link(1, port="/dev/ttyUSB0")
    assert first.endpoint == dataclasses.replace(first, device_id=2).endpoint
    tcp = rtu_over_tcp_link(1, host="gw", tcp_port=8899)
    assert tcp.endpoint == dataclasses.replace(tcp, device_id=7).endpoint
    assert tcp.endpoint != modbus_tcp_link(1, host="gw", tcp_port=8899).endpoint


def test_a_link_is_built_whole_and_a_serial_one_needs_its_port() -> None:
    """A link has no defaults (production builds it from its entry data or its form); a typed empty port keys no
    endpoint."""
    for kind in TRANSPORTS.values():
        with pytest.raises(TypeError):
            kind.link()
    with pytest.raises(ValueError):
        serial_link(1, port="").endpoint


# ---------------------------------------------------------------- keys

OPTION_KEYS = {"control_level", "allow_automations", "battery_power_source", "battery_power_inverted",
               "battery_deadband_w", "charge_voltage_max_v", "charge_current_max_a", "grid_window", "grid_window_min_v",
               "grid_window_max_v", "grid_loss_samples", "grid_restore_after_s", "live_interval_s",
               "settings_interval_s", "write_min_interval_s", "write_daily_limit", "ignored_warnings"}
DATA_KEYS = {"transport", "family_id", "profile_id", "identity", "has_pv"}      # the link's own are its transport's


def constants(prefix: str, module: ModuleType = keys) -> dict[str, str]:
    """The constants of `module` (core/keys.py) whose names start with `prefix`."""
    return {name: value for name, value in vars(module).items() if name.startswith(prefix)}


def test_entry_and_option_keys() -> None:
    assert set(constants("DATA_").values()) == DATA_KEYS
    assert set(constants("OPT_").values()) == OPTION_KEYS
    for prefix, module in (("DATA_", keys), ("OPT_", keys), ("PAGE_", keys), ("STORE_", persist)):
        for name, value in constants(prefix, module).items():
            if isinstance(value, str):
                assert name == f"{prefix}{value.upper()}", name


def test_pages_partition_the_options() -> None:
    assert keys.PAGES == ("control", "battery", "grid", "polling", "write_limits", "warnings")
    assert tuple(keys.PAGE_KEYS) == keys.PAGES
    placed = [key for page in keys.PAGES for key in keys.PAGE_KEYS[page]]
    assert len(placed) == len(set(placed))
    assert set(placed) == set(constants("OPT_").values())
    assert keys.PAGE_KEYS["write_limits"][-2:] == ("charge_voltage_max_v", "charge_current_max_a")


def test_no_vendor_token_in_keys() -> None:
    source = (ROOT / "custom_components" / "hybrid_inverter" / "core" / "keys.py").read_text(encoding="utf-8").lower()
    values = " ".join(str(v) for v in vars(keys).values() if isinstance(v, (str, tuple, frozenset))).lower()
    for token in VENDOR_TOKENS:
        assert token not in source and token not in values, token


# ---------------------------------------------------------------- specs.block_fresh

def _never(*args):
    raise AssertionError("not called")


def _timing(status_s: float) -> Timing:
    return Timing(message_spacing_s=0.15, response_timeout_s=1.5,
                  transport_allowance_s=MappingProxyType({SERIAL.kind: 0.0}), quiet_after_failure_s=None,
                  settle_s=0.3, readback_attempts=3, readback_gap_s=0.5, verify_deadline_s=5.0, write_spacing_s=5.0,
                  status_s=status_s, identity_s=3600.0, stop_grace_s=8.0, max_slow_per_cycle=3, healthy_cycle_s=2.5)


def _profile(status_s: float = 15.0) -> Profile:
    blocks = (RegisterBlock("live", Cadence.LIVE, start=200, count=10),
              RegisterBlock("status", Cadence.STATUS, start=100, count=2),
              RegisterBlock("config", Cadence.SETTINGS, start=300, count=4))
    identity = IdentityPlan(blocks=(RegisterBlock("id", Cadence.IDENTITY, start=180, count=2),),
                            fields=MappingProxyType({}),
                            serial_pattern="^.+$", empty_fields=(), match_fields=(), accept=None,
                            fallbacks=(Fallback(None, SupportLevel.MONITOR, SupportReason.UNVERIFIED_FAMILY),))
    grid = GridPolicy(voltage="grid_voltage", frequency="grid_frequency", range_setting=None,
                      windows_v=MappingProxyType({"any": (90.0, 280.0)}), unknown_window="any", nominal_setting=None,
                      nominal_by_raw=MappingProxyType({}), nominal_default_hz=50.0, tolerance_hz=5.0, loss_samples=2,
                      restore_after_s=30.0)
    energy = profile.EnergyPolicy(counters=(), battery=(), default_battery=BatterySource.BATTERY_POWER,
                                  plausible_factor=2.0, max_power_w=6000)
    return Profile(id="test_family", version=1, digest="0" * 64, family_id="test_family", model_id=None, support=None,
                   engine="modbus_blocks", probe_order=10, transports=frozenset({SERIAL.kind}), sources=(),
                   naming=profile.Naming("Test", "Test map"), hardware=None,
                   link=profile.LinkDefaults(MappingProxyType({"baudrate": 9600, "bytesize": 8, "parity": "N",
                                                               "stopbits": 1, "device_id": 1}), MappingProxyType({})),
                   timing=_timing(status_s),
                   identity=identity, match=MappingProxyType({}), blocks=blocks, probe_blocks=(),
                   enums=MappingProxyType({}), channels=MappingProxyType({}), settings=MappingProxyType({}), status=(),
                   flags=(), rules=(), mode_rules=(), grid=grid, energy=energy, exceptions=MappingProxyType({}),
                   warnings_without_pv=frozenset())


def _ctx(live_interval_s: int = 5, status_s: float = 15.0) -> Ctx:
    options = EffectiveOptions(control=ControlLevel.MONITOR, allow_automations=False, live_interval_s=live_interval_s,
                               settings_interval_s=60, write_min_interval_s=60, write_daily_limit=20,
                               battery_source=BatterySource.BATTERY_POWER, battery_inverted=False, deadband_w=20.0,
                               charge_voltage_max_v=None, charge_current_max_a=None, grid_window_v=None,
                               loss_samples=2, restore_after_s=30.0, ignored_warnings=frozenset())
    return Ctx(profile=_profile(status_s), support=SupportLevel.MONITOR, serial="TEST000001",
               options=options, tz=timezone.utc, link_timeout_s=1.5, quiet_s=1.5, poll_budget_s=4.0,
               write_budget_s=8.0, max_gap_s=live_interval_s + 4.0 + 8.0 + 1.5)


def _state(ok: dict[str, float], identity: IdentityKind = IdentityKind.CONFIRMED,
           link: LinkKind = LinkKind.UP) -> DeviceState:
    return DeviceState(
        seq=1, link=LinkState(link),
        identity=IdentityState(identity, expected=Identity("TEST000001", MappingProxyType({}))),
        blocks=MappingProxyType({key: BlockState(BlockKind.WAITING, ok_mono=at) for key, at in ok.items()}),
        values=MappingProxyType({}), settings=MappingProxyType({}), status=MappingProxyType({}), status_baseline=False,
        identity_values=MappingProxyType({}), grid=GridState(GridPhase.UNKNOWN), energy=MappingProxyType({}),
        locks=MappingProxyType({}), budget=Budget(), write_log=(), writing=frozenset(), requests=(), epoch_seen=0,
        saved_mono=None, shown_energy=MappingProxyType({}), held=MappingProxyType({}))


READ = {"live": 1000.0, "status": 1000.0, "config": 1000.0}


@pytest.mark.parametrize("live_interval_s, status_s, block, window", [
    (5, 15.0, "live", 18.5),                    # max_gap_s
    (5, 15.0, "status", 45.0),                  # 3 x max(15, 5 + 4)
    (5, 15.0, "config", 180.0),                 # 3 x max(60, 5 + 4)
    (30, 15.0, "status", 102.0),                # 3 x max(15, 30 + 4)
    (60, 15.0, "config", 192.0),                # 3 x max(60, 60 + 4)
    (60, 15.0, "live", 73.5),
])
def test_block_fresh_window_per_cadence(live_interval_s: int, status_s: float, block: str, window: float) -> None:
    ctx, now = _ctx(live_interval_s, status_s), _state(READ)
    assert specs.block_fresh(now, block, Instant(1000.0 + window, 0.0), ctx)
    assert not specs.block_fresh(now, block, Instant(1000.0 + window + 0.01, 0.0), ctx)


@pytest.mark.parametrize("identity", [IdentityKind.UNVERIFIED, IdentityKind.SUSPECT, IdentityKind.MISMATCH])
def test_block_fresh_needs_a_confirmed_identity(identity: IdentityKind) -> None:
    assert not specs.block_fresh(_state(READ, identity=identity), "live", Instant(1001.0, 0.0), _ctx())


def test_block_fresh_needs_the_link() -> None:
    assert not specs.block_fresh(_state(READ, link=LinkKind.DOWN), "live", Instant(1001.0, 0.0), _ctx())
    assert specs.block_fresh(_state(READ, link=LinkKind.DEGRADED), "live", Instant(1001.0, 0.0), _ctx())


@pytest.mark.parametrize("block, ok", [("live", {}), ("live", {"live": None}), ("id", {"id": 1000.0}),
                                       ("nowhere", {"nowhere": 1000.0})])
def test_block_fresh_needs_a_read_of_a_scheduled_block(block: str, ok: dict) -> None:
    assert not specs.block_fresh(_state(ok), block, Instant(1001.0, 0.0), _ctx())
