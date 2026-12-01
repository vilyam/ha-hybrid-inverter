"""The Voltronic values (DEVELOPING §4.3): the query block, the location kinds and their grammar, the setters, the
engines' own rules, and what real units' replies read through locations the tests build (PI18's PV power through the
shipped family's own as well).

The real replies are test responses of jblance/mpp-solar (https://github.com/jblance/mpp-solar, MIT License), each
with the CRC it carries, or with the CRC computed here where the published copy has none or a damaged one. The mini
profile's documents, rewritten in each dialect's terms, show that the engines plug into the core's catalogue and
decode as they are, before any family of theirs ships.
"""
from __future__ import annotations

import copy
import dataclasses
from functools import cache
from types import MappingProxyType
from typing import Any, cast

import pytest

from custom_components.hybrid_inverter.core.blocks import decode, plan, plausible, scaled
from custom_components.hybrid_inverter.core.catalogue import build_catalogue, problems
from custom_components.hybrid_inverter.core.effects import PlannedRequest, Response
from custom_components.hybrid_inverter.core.engine import Block, Location
from custom_components.hybrid_inverter.core.extensions import Extensions
from custom_components.hybrid_inverter.core.profile import Profile, Range
from custom_components.hybrid_inverter.core.schedule import block_step
from custom_components.hybrid_inverter.core.state import BlockEvent, BlockKind, BlockState
from custom_components.hybrid_inverter.core.types import Cadence, LinkError
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from custom_components.hybrid_inverter.engines.voltronic.crc import checksum
from custom_components.hybrid_inverter.engines.voltronic.engine import Voltronic
from custom_components.hybrid_inverter.engines.voltronic.locations import (NAK, Bits, Char, Code, Count, Diff, Digits,
                                                                           Field, Flag, Flags, Num, Query, QueryBlock,
                                                                           Setter, Sized, Sum, Text)
from custom_components.hybrid_inverter.transports.collector import Collector
from tests.support.builders import START, make_ctx
from tests.support.fixtures import shipped_catalogue
from tests.support.mini_profile import MINI_DOCUMENTS, MINI_PROFILE, MINI_REGISTERS, MINI_SERIAL
from tests.support.schedule_sim import image_device


def _frame(body: bytes) -> bytes:
    return body + checksum(body) + b"\r"


def _ids(value: Any) -> str | None:
    return value.kind if isinstance(value, Voltronic) else None


def _at(engine: Voltronic, value: Any) -> Field:
    found = engine.location(value)
    assert found is not None, value
    return found


# ---------------------------------------------------------------- the block and the locations

def test_a_query_block_reads_one_query_whose_reply_has_its_fields_at_least() -> None:
    block = QueryBlock("live", Cadence.LIVE, command="QPIGS", min_fields=3)
    assert block.request() == Query("QPIGS") and block.absent == frozenset()
    assert block.fits(("1", "2", "3")) and block.fits(("1", "2", "3", "4"))
    assert not any(block.fits(reply) for reply in (("1", "2"), ["1", "2", "3"], ("1", 2, "3"), None, "123"))
    at = _at(PI30, {"num": ["QPIGS", 0]})
    assert block.holds(at) and not block.holds(_at(PI30, {"num": ["QPIRI", 0]}))
    assert block.raw(("230.0", "50.0", "1"), at, 0.1) == 2300
    assert QueryBlock("mode", Cadence.LIVE, command="QMOD").min_fields == 1


@pytest.mark.parametrize("family_id", ["pi30_v1", "pi18_v1"])
def test_a_nak_to_the_optional_flags_query_backs_off_and_retires_nothing(family_id: str) -> None:
    """A NAK also answers a request the line garbled, so it never says that the unit lacks a block: the optional
    flags block that draws one backs off and is read again, as after any other refusal."""
    family = shipped_catalogue().families[family_id]
    block = family.block("flags")
    assert block is not None and block.optional
    state, _ = block_step(BlockState(BlockKind.DUE), BlockEvent("read_failed", LinkError.REJECTED, NAK), START, block,
                          make_ctx(family))
    assert state.kind == BlockKind.BACKOFF


@pytest.mark.parametrize("engine, value, text, width, shown", [
    (PI30, {"num": ["QPIGS", 8]}, False, 32, "QPIGS field 8"),
    (PI30, {"diff": ["QPIGS", 9, 15]}, False, 32, "QPIGS field 9 minus field 15"),
    (PI18, {"sum": ["GS", [16, 17]]}, False, 32, "GS fields 16 + 17"),
    (PI30, {"count": "QPIRI"}, False, 32, "the number of QPIRI fields"),
    (PI30, {"text": ["QID", 0]}, True, 32, "QID field 0 (text)"),
    (PI18, {"sized": ["ID", 0]}, True, 32, "ID field 0 (text after its length)"),
    (PI30, {"digits": ["QPI", 0]}, False, 32, "QPI field 0 (its digits)"),
    (PI30, {"char": ["QMOD", 0]}, False, 32, "QMOD field 0 (its first character)"),
    (PI30, {"bits": ["QPIWS", 0, [1, 24, 3]]}, False, 25, "QPIWS field 0, characters 1, 24, 3"),
    (PI30, {"flag": ["QFLAG", "a"]}, False, 32, "QFLAG flag a"),
    (PI18, {"code": ["FWS", 0]}, False, 100, "FWS field 0 (a fault code)"),
    (PI18, {"flags": ["FWS", [1, 16, 2]]}, False, 17, "FWS fields 1, 16, 2"),
], ids=lambda value: next(iter(value)) if isinstance(value, dict) else None)
def test_a_location_says_what_it_holds_and_shows_where(engine: Voltronic, value: dict[str, Any], text: bool,
                                                       width: int, shown: str) -> None:
    """A status word's width is its highest bit plus one (V4); the documentation shows a location as `str` does."""
    at = _at(engine, value)
    assert (at.text, at.width, str(at)) == (text, width, shown)


@pytest.mark.parametrize("engine, value, fields, scale, raw", [
    (PI30, {"num": ["X", 0]}, ("0014",), 0.1, 140), (PI30, {"num": ["X", 0]}, ("02.7",), 0.1, 27),
    (PI30, {"num": ["X", 0]}, ("230.0",), 0.1, 2300), (PI30, {"num": ["X", 0]}, ("00.10",), 0.01, 10),
    (PI30, {"num": ["X", 0]}, ("-1.4",), 0.1, -14), (PI30, {"num": ["X", 0]}, ("48",), 1.0, 48),
    (PI18, {"num": ["X", 0]}, ("2300",), 0.1, 2300), (PI18, {"num": ["X", 0]}, ("-005",), 1.0, -5),
    (PI30, {"diff": ["X", 0, 1]}, ("012", "00003"), 1.0, 9), (PI18, {"diff": ["X", 1, 0]}, ("012", "003"), 1.0, -9),
    (PI30, {"count": "X"}, ("a", "b", ""), 1.0, 3), (PI30, {"text": ["X", 1]}, ("a", "92932105"), 1.0, "92932105"),
    (PI18, {"sized": ["X", 0]}, ("1496161704100242000000",), 1.0, "96161704100242"),
    (PI18, {"sized": ["X", 0]}, ("00",), 1.0, ""), (PI18, {"sized": ["X", 0]}, ("05abcd",), 1.0, None),
    (PI30, {"digits": ["X", 0]}, ("PI30",), 1.0, 30), (PI30, {"char": ["X", 0]}, ("L",), 1.0, 76),
    (PI30, {"char": ["X", 0]}, ("B",), 1.0, 66),
    (PI30, {"bits": ["X", 0, [1, 24, 3]]}, ("0100000000000000000000001",), 1.0, 1 << 1 | 1 << 24),
    (PI30, {"bits": ["X", 0, [1, 30]]}, ("01",), 1.0, 1 << 1),                         # beyond the string: 0
    (PI30, {"bits": ["X", 0, [2]]}, ("0120",), 1.0, None),
    (PI30, {"flag": ["X", "u"]}, ("EakxyDbjuvz",), 1.0, 0), (PI30, {"flag": ["X", "A"]}, ("EakxyDbjuvz",), 1.0, 1),
    (PI30, {"flag": ["X", "a"]}, ("EAKXYDBJUVZ",), 1.0, 1), (PI30, {"flag": ["X", "u"]}, ("EAKXYDBJUVZ",), 1.0, 0),
    (PI30, {"flag": ["X", "d"]}, ("EakxyDbjuvz",), 1.0, None), (PI30, {"flag": ["X", "a"]}, ("akED",), 1.0, None),
    (PI18, {"code": ["X", 0]}, ("05",), 1.0, 1 << 5), (PI18, {"code": ["X", 0]}, ("00",), 1.0, 0),
    (PI18, {"code": ["X", 0]}, ("99",), 1.0, 1 << 99), (PI18, {"code": ["X", 0]}, ("100",), 1.0, None),
    (PI18, {"flags": ["X", [1, 2, 3]]}, ("00", "1", "0", "1"), 1.0, 1 << 1 | 1 << 3),
    (PI18, {"flags": ["X", [1, 2]]}, ("00", "1", "2"), 1.0, None),
], ids=lambda value: next(iter(value)) if isinstance(value, dict) else None)
def test_each_kind_reads_its_raw(engine: Voltronic, value: dict[str, Any], fields: tuple[str, ...], scale: float,
                                 raw: int | str | None) -> None:
    """A PI30 decimal is in engineering units («0014» and «02.7» both read at 0.1), a PI18 integer in its own fixed
    units; a bit is a character's place; a flag's letter follows E or D in either case; a fault code is one bit."""
    assert _at(engine, value).read(fields, scale) == raw


def test_a_setter_formats_the_raw_or_takes_the_text_at_its_place() -> None:
    assert _at(PI30, {"num": ["QPIRI", 16], "set": "POP{:02d}"}).write(2, 0.1, ("x",)) == Setter("POP02")
    flag = _at(PI30, {"flag": ["QFLAG", "a"], "set": ["PDa", "PEa"]})
    assert (flag.write(0, 1.0, None), flag.write(1, 1.0, None)) == (Setter("PDa"), Setter("PEa"))
    for at, raw in ((flag, 2), (flag, -1), (_at(PI30, {"num": ["QPIRI", 16]}), 0)):
        with pytest.raises(ValueError):
            at.write(raw, 1.0, None)


# ---------------------------------------------------------------- real units' replies

QPI = b"(PI30\x9a\x0b\r"
QPIRI_BASE = (b"(230.0 21.7 230.0 50.0 21.7 5000 4000 48.0 46.0 42.0 56.4 54.0 0 10 010 1 0 0 6 01 0 0 54.0 0 1"
              b"\x6f\x7e\r")
QPIGS_REVO = (b"(221.0 49.9 221.0 49.9 0000 0707 012 401 00.10 012 000 0026 0000 000.0 00.10 00000 00010000 00 00 "
              b"00000 010\xe9\x7d\r")
QFLAG = b"(EakxyDbjuvz\x2f\x29\r"
PI = b"^D00518\x3b\x03\r"
ID = b"^D0251496161704100242000000le\r"
GS = _frame(b"^D1062232,499,2232,499,0971,0710,019,008,000,000,000,000,000,044,000,000,0520,0000,1941,0000,0,2,0,1,"
            b"0,2,1,0")
PIRI = _frame(b"^D0882300,217,2300,500,217,5000,5000,480,500,540,450,552,545,2,10,060,1,1,1,9,1,0,0,0,1,00")
FWS = b"^D03900,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0\xb6\x9e\r"
MOD = b"^D00505\xd9\x9f\r"

# each reply: its engine, query, frame, field count and the block's min_fields; each mapped location: the canonical
# key it serves, its document form, its scale and the raw it reads
REAL: list[tuple[Voltronic, str, bytes, int, int, list[tuple[str, dict[str, Any], float, int | str]]]] = [
    (PI30, "QPI", QPI, 1, 1, [("model_code", {"digits": ["QPI", 0]}, 1.0, 30)]),
    (PI30, "QPIRI", QPIRI_BASE, 25, 25, [
        ("rated_power_w", {"num": ["QPIRI", 6]}, 1.0, 4000), ("variant", {"count": "QPIRI"}, 1.0, 25),
        ("rated_output_voltage", {"num": ["QPIRI", 2]}, 0.1, 2300),
        ("rated_output_frequency", {"num": ["QPIRI", 3]}, 0.1, 500),
        ("back_to_grid_voltage", {"num": ["QPIRI", 8]}, 0.1, 460),
        ("low_dc_cutoff_voltage", {"num": ["QPIRI", 9]}, 0.1, 420),
        ("bulk_charge_voltage", {"num": ["QPIRI", 10]}, 0.1, 564),
        ("float_charge_voltage", {"num": ["QPIRI", 11]}, 0.1, 540),
        ("back_to_battery_voltage", {"num": ["QPIRI", 22]}, 0.1, 540),
        ("battery_type", {"num": ["QPIRI", 12]}, 1.0, 0), ("max_ac_charge_current", {"num": ["QPIRI", 13]}, 1.0, 10),
        ("max_charge_current", {"num": ["QPIRI", 14]}, 1.0, 10), ("ac_input_range", {"num": ["QPIRI", 15]}, 1.0, 1),
        ("output_source_priority", {"num": ["QPIRI", 16]}, 1.0, 0),
        ("charger_source_priority", {"num": ["QPIRI", 17]}, 1.0, 0),
        ("parallel_mode", {"num": ["QPIRI", 21]}, 1.0, 0)]),
    (PI30, "QPIGS", QPIGS_REVO, 21, 17, [
        ("grid_voltage", {"num": ["QPIGS", 0]}, 0.1, 2210), ("grid_frequency", {"num": ["QPIGS", 1]}, 0.1, 499),
        ("output_voltage", {"num": ["QPIGS", 2]}, 0.1, 2210), ("output_frequency", {"num": ["QPIGS", 3]}, 0.1, 499),
        ("output_apparent_power", {"num": ["QPIGS", 4]}, 1.0, 0), ("output_power", {"num": ["QPIGS", 5]}, 1.0, 707),
        ("output_load", {"num": ["QPIGS", 6]}, 1.0, 12), ("battery_voltage", {"num": ["QPIGS", 8]}, 0.01, 10),
        ("battery_current", {"diff": ["QPIGS", 9, 15]}, 1.0, 12), ("battery_soc", {"num": ["QPIGS", 10]}, 1.0, 0),
        ("inverter_temperature", {"num": ["QPIGS", 11]}, 1.0, 26), ("pv_current", {"num": ["QPIGS", 12]}, 0.1, 0),
        ("pv_voltage", {"num": ["QPIGS", 13]}, 0.1, 0), ("pv_charging_power", {"num": ["QPIGS", 19]}, 1.0, 0)]),
    (PI30, "QFLAG", QFLAG, 1, 1, [
        ("buzzer_mode", {"flag": ["QFLAG", "a"]}, 1.0, 1), ("lcd_auto_return", {"flag": ["QFLAG", "k"]}, 1.0, 1),
        ("lcd_backlight", {"flag": ["QFLAG", "x"]}, 1.0, 1), ("overload_restart", {"flag": ["QFLAG", "u"]}, 1.0, 0),
        ("over_temperature_restart", {"flag": ["QFLAG", "v"]}, 1.0, 0)]),
    (PI18, "PI", PI, 1, 1, [("model_code", {"num": ["PI", 0]}, 1.0, 18)]),
    (PI18, "ID", ID, 1, 1, [("serial", {"sized": ["ID", 0]}, 1.0, "96161704100242")]),
    (PI18, "GS", GS, 28, 28, [
        ("grid_voltage", {"num": ["GS", 0]}, 0.1, 2232), ("grid_frequency", {"num": ["GS", 1]}, 0.1, 499),
        ("output_voltage", {"num": ["GS", 2]}, 0.1, 2232), ("output_frequency", {"num": ["GS", 3]}, 0.1, 499),
        ("output_apparent_power", {"num": ["GS", 4]}, 1.0, 971), ("output_power", {"num": ["GS", 5]}, 1.0, 710),
        ("output_load", {"num": ["GS", 6]}, 1.0, 19), ("battery_voltage", {"num": ["GS", 7]}, 0.1, 8),
        ("battery_current", {"diff": ["GS", 11, 10]}, 1.0, 0), ("battery_soc", {"num": ["GS", 12]}, 1.0, 0),
        ("inverter_temperature", {"num": ["GS", 13]}, 1.0, 44), ("charger_temperature", {"num": ["GS", 14]}, 1.0, 0),
        ("pv1_power", {"num": ["GS", 16]}, 1.0, 520), ("pv2_power", {"num": ["GS", 17]}, 1.0, 0),
        ("pv_power", {"sum": ["GS", [16, 17]]}, 1.0, 520), ("pv_voltage", {"num": ["GS", 18]}, 0.1, 1941),
        ("pv2_voltage", {"num": ["GS", 19]}, 0.1, 0)]),
    (PI18, "PIRI", PIRI, 26, 25, [
        ("rated_power_w", {"num": ["PIRI", 6]}, 1.0, 5000), ("variant", {"count": "PIRI"}, 1.0, 26),
        ("rated_output_voltage", {"num": ["PIRI", 2]}, 0.1, 2300),
        ("rated_output_frequency", {"num": ["PIRI", 3]}, 0.1, 500),
        ("back_to_grid_voltage", {"num": ["PIRI", 8]}, 0.1, 500),
        ("back_to_battery_voltage", {"num": ["PIRI", 9]}, 0.1, 540),
        ("low_dc_cutoff_voltage", {"num": ["PIRI", 10]}, 0.1, 450),
        ("bulk_charge_voltage", {"num": ["PIRI", 11]}, 0.1, 552),
        ("float_charge_voltage", {"num": ["PIRI", 12]}, 0.1, 545), ("battery_type", {"num": ["PIRI", 13]}, 1.0, 2),
        ("max_ac_charge_current", {"num": ["PIRI", 14]}, 1.0, 10),
        ("max_charge_current", {"num": ["PIRI", 15]}, 1.0, 60), ("ac_input_range", {"num": ["PIRI", 16]}, 1.0, 1),
        ("output_source_priority", {"num": ["PIRI", 17]}, 1.0, 1),
        ("charger_source_priority", {"num": ["PIRI", 18]}, 1.0, 1),
        ("parallel_mode", {"num": ["PIRI", 22]}, 1.0, 0)]),
    (PI18, "FWS", FWS, 18, 17, [("fault", {"code": ["FWS", 0]}, 1.0, 0),
                                ("warning", {"flags": ["FWS", list(range(1, 17))]}, 1.0, 0)]),
    (PI18, "MOD", MOD, 1, 1, [("mode", {"num": ["MOD", 0]}, 1.0, 5)]),
]


@pytest.mark.parametrize("engine, command, frame, count, min_fields, mapped", REAL,
                         ids=[f"{engine.kind}-{command}" for engine, command, *_ in REAL])
def test_a_real_unit_s_reply_decodes_and_each_mapped_location_reads_its_value(
        engine: Voltronic, command: str, frame: bytes, count: int, min_fields: int,
        mapped: list[tuple[str, dict[str, Any], float, int | str]]) -> None:
    """The documented values of the layouts the families map: extra fields kept (PIRI 26, FWS 18), a 21-field
    QPIGS read by a block that asks for 17."""
    assert engine.frames is not None
    found = engine.frames.decode(Query(command), 0, frame)
    block = QueryBlock(command.lower(), Cadence.LIVE, command=command, min_fields=min_fields)
    assert isinstance(found, tuple) and len(found) == count and block.fits(found)
    assert {key: block.raw(found, _at(engine, value), scale) for key, value, scale, _ in mapped} == {
        key: raw for key, _, _, raw in mapped}


# ---------------------------------------------------------------- the shipped families against the protocol documents

FAMILIES = {PI30: "pi30_v1", PI18: "pi18_v1"}
# what each shipped family maps beyond the real replies above, where the documents put it: PI30's serial, mode letter
# and warning string, PI18's flags (FLAG fields A-I are 0-8)
OTHERS: dict[str, list[tuple[str, dict[str, Any], float]]] = {
    "pi30_v1": [("serial", {"text": ["QID", 0]}, 1.0), ("mode", {"char": ["QMOD", 0]}, 1.0),
                ("fault", {"bits": ["QPIWS", 0, [1, 2, 3, 4, 6, 7, 8, 18, 19, 20, 21, 22, 23, 24]]}, 1.0),
                ("warning", {"bits": ["QPIWS", 0, [0, 5, 9, 10, 11, 12, 14, 16, 17, 25, 26, 27, 28, 29]]}, 1.0)],
    "pi18_v1": [("lcd_auto_return", {"num": ["FLAG", 2]}, 1.0), ("overload_restart", {"num": ["FLAG", 3]}, 1.0),
                ("over_temperature_restart", {"num": ["FLAG", 4]}, 1.0), ("lcd_backlight", {"num": ["FLAG", 5]}, 1.0)]}
_BOOL = {0: "off", 1: "on"}
_PARALLEL = {0: "single", 1: "parallel", 2: "three_phase_p1", 3: "three_phase_p2", 4: "three_phase_p3"}
# each value with an enum, the documented raws: PI30's QMOD letters and QPIRI codes, PI18's MOD and PIRI codes
ENUMS: dict[str, dict[str, dict[int, str]]] = {
    "pi30_v1": {
        "mode": {ord("P"): "power_on", ord("S"): "standby", ord("L"): "mains", ord("B"): "off_grid", ord("F"): "fault",
                 ord("H"): "power_saving", ord("D"): "shutdown"},
        "battery_type": {0: "agm", 1: "fld", 2: "user", 3: "pylontech", 4: "shinheung", 5: "weco", 6: "soltaro",
                         7: "bak", 8: "lib_protocol", 9: "third_party_lithium"},
        "ac_input_range": {0: "apl", 1: "ups"}, "output_source_priority": {0: "uti", 1: "sol", 2: "sbu"},
        "charger_source_priority": {0: "uti", 1: "cso", 2: "snu", 3: "oso"}, "parallel_mode": _PARALLEL,
        **{key: _BOOL for key in ("buzzer_mode", "lcd_auto_return", "lcd_backlight", "overload_restart",
                                  "over_temperature_restart")}},
    "pi18_v1": {
        "mode": {0: "power_on", 1: "standby", 2: "bypass", 3: "off_grid", 4: "fault", 5: "mains"},
        "battery_type": {0: "agm", 1: "fld", 2: "user"}, "ac_input_range": {0: "apl", 1: "ups"},
        "output_source_priority": {0: "sub", 1: "sbu"}, "charger_source_priority": {0: "cso", 1: "snu", 2: "oso"},
        "parallel_mode": _PARALLEL,
        **{key: _BOOL for key in ("lcd_auto_return", "overload_restart", "over_temperature_restart",
                                  "lcd_backlight")}}}
# each status word's bits by the documents: a QPIWS character, a FWS fault code, a FWS warning field
BITS: dict[str, dict[str, dict[int, str]]] = {
    "pi30_v1": {
        "fault": {1: "inverter_fault", 2: "bus_over_voltage", 3: "bus_under_voltage", 4: "bus_soft_start_failed",
                  6: "output_short_circuit", 7: "inverter_under_voltage", 8: "inverter_over_voltage",
                  18: "inverter_over_current", 19: "inverter_soft_start_failed", 20: "inverter_self_test_failed",
                  21: "inverter_dc_offset", 22: "battery_open", 23: "current_sensor_failed",
                  24: "battery_short_circuit"},
        "warning": {0: "pv_loss", 5: "grid_absent", 9: "over_temperature", 10: "fan_blocked",
                    11: "battery_over_voltage", 12: "battery_low_voltage", 14: "battery_under_shutdown", 16: "overload",
                    17: "eeprom_fault", 25: "power_limit", 26: "pv_over_voltage", 27: "mppt_overload_fault",
                    28: "mppt_overload", 29: "battery_too_low_to_charge"}},
    "pi18_v1": {
        "fault": {1: "fan_blocked", 2: "over_temperature", 3: "battery_over_voltage", 4: "battery_under_voltage",
                  5: "output_short_circuit", 6: "inverter_over_voltage", 7: "overload_timeout", 8: "bus_over_voltage",
                  9: "bus_soft_start_failed", 11: "main_relay_failed", 51: "inverter_over_current",
                  53: "inverter_soft_start_failed", 54: "inverter_self_test_failed", 55: "inverter_dc_offset",
                  56: "battery_open", 57: "current_sensor_failed", 58: "inverter_under_voltage",
                  60: "negative_power"},
        "warning": {1: "grid_absent", 2: "output_short_circuit", 3: "over_temperature", 4: "fan_blocked",
                    5: "battery_over_voltage", 6: "battery_low_voltage", 7: "battery_under_shutdown", 8: "overload",
                    9: "eeprom_fault", 10: "power_limit", 11: "pv_over_voltage", 12: "pv2_over_voltage",
                    13: "mppt_overload", 14: "mppt2_overload", 15: "battery_too_low_to_charge",
                    16: "battery_too_low_to_charge_2"}}}


def _family(engine: Voltronic) -> Profile:
    return shipped_catalogue().families[FAMILIES[engine]]


def _shipped(family: Profile) -> dict[str, tuple[Location, float]]:
    """Where the family reads each value it maps, its setter aside, and at which scale (1.0 for an identity field or a
    status word)."""
    found: dict[str, tuple[Location, float]] = {name: (item.at, 1.0) for name, item in family.identity.fields.items()}
    found.update({word.key: (word.at, 1.0) for word in family.status})
    found.update({key: (spec.at, spec.scale) for key, spec in (*family.channels.items(), *family.settings.items())})
    return {key: (dataclasses.replace(cast(Field, at), setter=None), scale) for key, (at, scale) in found.items()}


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_each_shipped_family_reads_every_value_where_the_protocol_documents_put_it(engine: Voltronic) -> None:
    """Every identity field, channel, setting and status word of the family sits at the location, and has the scale,
    under which the real replies above read their documented values (or where the documents put the rest): a field
    moved to its neighbour, another kind or another scale shows here."""
    documented = {key: (_at(engine, value), scale) for unit, *_, mapped in REAL if unit is engine
                  for key, value, scale, _ in mapped}
    documented.update({key: (_at(engine, value), scale) for key, value, scale in OTHERS[FAMILIES[engine]]})
    assert _shipped(_family(engine)) == documented


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_each_shipped_family_names_the_raws_and_bits_as_the_protocol_documents_do(engine: Voltronic) -> None:
    """Each enum value's raws (PI30 «L» and PI18 «05» are mains, «B» and «03» off grid; PI18's output priority 0 is
    sub), each status bit's meaning, and nothing beyond them."""
    family = _family(engine)
    named = {key: dict(family.enums[spec.enum].values)
             for key, spec in (*family.channels.items(), *family.settings.items()) if spec.enum is not None}
    assert named == ENUMS[FAMILIES[engine]]
    assert {word.key: dict(word.bits) for word in family.status} == BITS[FAMILIES[engine]]


@pytest.mark.parametrize("engine, command, frame, key, slug", [
    (PI30, "QMOD", _frame(b"(L"), "mode", "mains"), (PI30, "QMOD", _frame(b"(B"), "mode", "off_grid"),
    (PI18, "MOD", MOD, "mode", "mains"), (PI18, "MOD", _frame(b"^D00503"), "mode", "off_grid")], ids=_ids)
def test_a_mode_reply_reads_as_its_documented_slug(engine: Voltronic, command: str, frame: bytes, key: str,
                                                   slug: str) -> None:
    """The whole path of a reply: QMOD «(L» and MOD «^D00505» are the line (mains), «(B» and «^D00503» the battery
    (off grid, which the `on_battery` flag follows), through the shipped family."""
    assert engine.frames is not None
    family = _family(engine)
    reply = engine.frames.decode(Query(command), 0, frame)
    assert decode(family, {family.channels[key].block: reply}).values[key] == slug


# ---------------------------------------------------------------- totality

_NUMBERS = [(PI30, {"num": ["X", 0]}), (PI18, {"num": ["X", 0]}), (PI30, {"diff": ["X", 0, 1]}),
            (PI18, {"diff": ["X", 1, 0]}), (PI18, {"sum": ["X", [1, 0]]}), (PI18, {"sized": ["X", 0]}),
            (PI30, {"digits": ["X", 0]}), (PI30, {"bits": ["X", 0, [0, 1]]}), (PI30, {"flag": ["X", "a"]}),
            (PI18, {"code": ["X", 0]}), (PI18, {"flags": ["X", [1, 0]]})]


@pytest.mark.parametrize("engine, value", _NUMBERS, ids=[f"{e.kind}-{next(iter(v))}" for e, v in _NUMBERS])
@pytest.mark.parametrize("field", ["-", "", "NaN", "\N{FULLWIDTH DIGIT ONE}\N{FULLWIDTH DIGIT TWO}"],
                         ids=["dash", "empty", "NaN", "full-width digits"])
def test_a_field_that_does_not_parse_reads_none(engine: Voltronic, value: dict[str, Any], field: str) -> None:
    """Never an exception: a «-», an empty field, «NaN» or digits Python reads but the protocol does not; the other
    field each kind needs holds a good «1»."""
    assert _at(engine, value).read((field, "1"), 1.0) is None


@pytest.mark.parametrize("engine, value", _NUMBERS, ids=[f"{e.kind}-{next(iter(v))}" for e, v in _NUMBERS])
def test_a_missing_field_reads_none(engine: Voltronic, value: dict[str, Any]) -> None:
    assert _at(engine, value).read((), 1.0) is None


def test_a_text_reads_what_is_there_and_a_count_counts_any_reply() -> None:
    """A text or a character is read as sent («-» is a character), None only where there is none."""
    text, char, count = _at(PI30, {"text": ["X", 0]}), _at(PI30, {"char": ["X", 0]}), _at(PI30, {"count": "X"})
    assert (text.read((), 1.0), text.read(("-",), 1.0), text.read(("",), 1.0)) == (None, "-", "")
    assert (char.read((), 1.0), char.read(("",), 1.0), char.read(("-",), 1.0)) == (None, None, 45)
    assert (count.read((), 1.0), count.read(("-", ""), 1.0)) == (0, 2)


def test_the_pv_power_of_a_pi18_unit_is_its_two_trackers_in_one_reply() -> None:
    """Fields 15-18 hold four distinct values, so only PV1 + PV2 (16 and 17) gives 830, through a location built here
    and through the shipped family's own, whose PV channels each read their own field; a reply without a readable
    PV2 field gives none."""
    at, fields = _at(PI18, {"sum": ["GS", [16, 17]]}), ["0"] * 28
    fields[15:19] = ["011", "0520", "0310", "1941"]
    assert at.read(tuple(fields), 1.0) == 830
    channels = shipped_catalogue().families["pi18_v1"].channels
    assert {key: channels[key].at.read(tuple(fields), channels[key].scale)
            for key in ("pv_power", "pv1_power", "pv2_power", "pv_voltage")} == {
        "pv_power": 830, "pv1_power": 520, "pv2_power": 310, "pv_voltage": 1941}
    assert at.read(tuple(fields[:17]), 1.0) is None
    fields[17] = "-"
    assert at.read(tuple(fields), 1.0) is None


# ---------------------------------------------------------------- the grammar

@pytest.mark.parametrize("engine, value, expected", [
    (PI30, {"num": ["QPIGS", 8]}, Num("QPIGS", 8, True)), (PI18, {"num": ["GS", 7]}, Num("GS", 7, False)),
    (PI30, {"diff": ["QPIGS", 9, 15]}, Diff("QPIGS", 9, 15, True)),
    (PI18, {"diff": ["GS", 11, 10]}, Diff("GS", 11, 10, False)),
    (PI18, {"sum": ["GS", [16, 17]]}, Sum("GS", (16, 17), False)),
    (PI30, {"count": "QPIRI"}, Count("QPIRI")), (PI18, {"count": "PIRI"}, Count("PIRI")),
    (PI30, {"text": ["QID", 0]}, Text("QID", 0)), (PI18, {"sized": ["ID", 0]}, Sized("ID", 0)),
    (PI30, {"digits": ["QPI", 0]}, Digits("QPI", 0)), (PI30, {"char": ["QMOD", 0]}, Char("QMOD", 0)),
    (PI30, {"bits": ["QPIWS", 0, [1, 2, 3]]}, Bits("QPIWS", 0, (1, 2, 3))),
    (PI30, {"flag": ["QFLAG", "a"]}, Flag("QFLAG", "a")), (PI18, {"code": ["FWS", 0]}, Code("FWS", 0)),
    (PI18, {"flags": ["FWS", [1, 2, 3]]}, Flags("FWS", (1, 2, 3))),
    (PI30, {"num": ["QPIRI", 16], "set": "POP{:02d}"}, Num("QPIRI", 16, True, setter="POP{:02d}")),
    (PI18, {"set": ["PDC", "PEC"], "num": ["FLAG", 2]}, Num("FLAG", 2, False, setter=("PDC", "PEC"))),
    (PI30, {"num": ["QPIRI", 16], "set": None}, Num("QPIRI", 16, True)),                # a null field is absent
], ids=lambda value: next(iter(value)) if isinstance(value, dict) else None)
def test_a_location_of_the_dialect_s_grammar_parses(engine: Voltronic, value: dict[str, Any],
                                                    expected: Location) -> None:
    assert engine.location(value) == expected


_MALFORMED = [
    ["QPIGS", 8], "QPIGS", None, {}, {"set": "POP{}"}, {"num": ["QPIGS", 8], "count": "QPIGS"}, {"u16": 5},
    {"num": ["qpigs", 8]}, {"num": ["Q_PIGS", 8]}, {"num": ["", 8]}, {"num": [5, 8]}, {"count": ["QPIRI"]},
    {"num": ["QPIGS"]}, {"num": ["QPIGS", 8, 9]}, {"num": "QPIGS"}, {"num": None}, {"num": ["QPIGS", -1]},
    {"num": ["QPIGS", 1.0]}, {"num": ["QPIGS", True]}, {"num": ["QPIGS", "8"]}, {"diff": ["QPIGS", 9]},
    {"num": ["QPIGS", 8], "set": ""}, {"num": ["QPIGS", 8], "set": []}, {"num": ["QPIGS", 8], "set": [""]},
    {"num": ["QPIGS", 8], "set": 5}, {"num": ["QPIGS", 8], "set": ["PDa", 5]}]
_PI30_ONLY = [{"text": ["QID", 0]}, {"digits": ["QPI", 0]}, {"char": ["QMOD", 0]}, {"bits": ["QPIWS", 0, [1]]},
              {"flag": ["QFLAG", "a"]}]
_PI18_ONLY = [{"sum": ["GS", [16]]}, {"sized": ["ID", 0]}, {"code": ["FWS", 0]}, {"flags": ["FWS", [1]]}]


@pytest.mark.parametrize("engine, value", [
    *((engine, value) for engine in (PI30, PI18) for value in _MALFORMED),
    *((PI30, value) for value in _PI18_ONLY), *((PI18, value) for value in _PI30_ONLY),
    (PI30, {"bits": ["QPIWS", 0, []]}), (PI30, {"bits": ["QPIWS", 0, [1, 1]]}), (PI30, {"bits": ["QPIWS", 0, [-1]]}),
    (PI30, {"bits": ["QPIWS", 0, 3]}), (PI30, {"bits": ["QPIWS", 0, [[1]]]}), (PI30, {"flag": ["QFLAG", "ab"]}),
    (PI30, {"flag": ["QFLAG", "1"]}), (PI30, {"flag": ["QFLAG", "é"]}), (PI30, {"flag": ["QFLAG", ""]}),
    (PI18, {"sum": ["GS", []]}), (PI18, {"sum": ["GS", 16]}), (PI18, {"flags": ["FWS", [1, 1]]}),
], ids=lambda value: value.kind if isinstance(value, Voltronic) else repr(value)[:40])
def test_a_malformed_location_parses_to_none(engine: Voltronic, value: Any) -> None:
    """One kind of the dialect, a command of capitals and digits, its slots (indices that are no bool, positions
    non-empty and distinct, one ASCII letter), and a set that is a text or a list of texts."""
    assert engine.location(value) is None


def test_the_v1_text_of_a_location_lists_the_dialect_s_kinds_by_their_form() -> None:
    """The block's own fields are its schema's, as the extension contract asks of every engine."""
    assert PI30.schema.location == (
        "must be {num|text|digits|char: [command, index]}, {diff: [command, index, index]}, {count: command}, "
        "{bits: [command, index, [positions]]} or {flag: [command, letter]}, a command of A-Z and 0-9, with an "
        "optional set (a format or a list of texts)")
    assert PI18.schema.location == (
        "must be {num|sized|code: [command, index]}, {diff: [command, index, index]}, {sum|flags: [command, "
        "[indices]]} or {count: command}, a command of A-Z and 0-9, with an optional set (a format or a list of "
        "texts)")
    shared = {item.name for item in dataclasses.fields(Block)}
    own = {item.name: str(item.type) for item in dataclasses.fields(QueryBlock) if item.name not in shared}
    assert own == {"command": "str", "min_fields": "int"}
    assert PI30.schema.block == PI18.schema.block == "command:str min_fields:int?"
    assert (PI30.schema.fields, PI18.schema.fields) == ("", "")


def test_the_commands_never_sent_are_code_and_no_offered_setter_starts_with_one() -> None:
    """The factory reset, the erase commands, the serial, the loads, the output mode, the battery type and its
    voltages, the equalization and the output frequency and voltage; the setters the families offer stay clear."""
    assert PI30.never == ("PF", "RTEY", "RTDL", "ATE", "PSET", "POPM", "BTA", "PSAVE", "PBT", "PSDV", "PCVV", "PBFT",
                          "PBEQV", "PBEQA", "F", "V")
    assert PI18.never == ("PF", "ID", "CLE", "LON", "POPM", "PBT", "PSDV", "MCHGV", "F", "V")
    offered = {PI30: ("POP00", "POP02", "PGR01", "MCHGC010", "MCHGC090", "PDa", "PEa", "PDk", "PEx", "PDu", "PEv"),
               PI18: ("POP0", "PCP0,2", "PGR1", "MCHGC0,010", "MUCHGC0,120", "PDC", "PEF", "PDD", "PEE")}
    assert not [text for engine, texts in offered.items() for text in texts if text.startswith(engine.never)]


# ---------------------------------------------------------------- the mini unit in each dialect, and the rules

EXTENSIONS = Extensions.of(engines=(PI30, PI18), transports=(Collector(),))      # a byte link carries both
SETTERS = {"output_source_priority": "POP{:02d}", "max_ac_charge_current": "MUCHGC0{:03d}",
           "bulk_charge_voltage": "BULK{:03d}"}


def _queries(family: dict[str, Any]) -> list[dict[str, Any]]:
    return [*family["identity"]["blocks"], *family["blocks"], *family.get("probe_blocks", ())]


def _where() -> dict[int, tuple[str, int]]:
    """Each mini register as (block key, field): every register of a block a field of its query's reply."""
    family = next(doc for doc in MINI_DOCUMENTS.values() if doc["kind"] == "family")
    return {item["start"] + i: (item["key"], i) for item in _queries(family) for i in range(item["count"])}


def _command(key: str) -> str:
    return key.replace("_", "").upper()


def _address(at: dict[str, Any]) -> int:
    (_, spec), = at.items()
    return spec[0] if isinstance(spec, list) else spec


def _documents(engine: Voltronic) -> dict[str, dict[str, Any]]:
    """The mini family and model in a dialect's terms: each block a query, each register location a number of its
    reply (the serial a text), the warning word a string of bits on PI30 and a fault code on PI18, a setter for each
    written setting; reached through the collector, a NAK meaning the value was refused."""
    docs, where = copy.deepcopy(MINI_DOCUMENTS), _where()
    family = next(doc for doc in docs.values() if doc["kind"] == "family")
    for item in _queries(family):
        item["command"] = _command(item["key"])
        del item["start"], item["count"]

    def field(at: dict[str, Any]) -> list[Any]:
        key, index = where[_address(at)]
        return [_command(key), index]

    for spec in (*family["channels"], *family["settings"]):
        spec["at"] = {"num": field(spec["at"]), **({"set": SETTERS[spec["key"]]} if spec["key"] in SETTERS else {})}
    serial = "text" if engine is PI30 else "sized"
    family["identity"]["fields"] = {name: {serial if "ascii" in at else "num": field(at)}
                                    for name, at in family["identity"]["fields"].items()}
    for word in family["status_words"]:
        word["at"] = {"bits": [*field(word["at"]), [bit["bit"] for bit in word["bits"]]]} if engine is PI30 \
            else {"code": field(word["at"])}
    del family["never_write"]
    family.update(engine=engine.kind, transports=["collector"], exceptions={str(NAK): "value"},
                  link={"device_id": 1, "tcp_ports": {"collector": 8899}},
                  timing={**family["timing"], "transport_allowance_s": {"collector": 1.0}})
    return docs


def _register_replies() -> dict[str, Response]:
    device, keys = image_device(dict(MINI_REGISTERS)), tuple(block.key for block in MINI_PROFILE.every_block)
    return {planned.key: device(planned) for planned in plan(MINI_PROFILE, keys)}


def _replies(engine: Voltronic) -> dict[str, tuple[str, ...]]:
    """The mini unit's replies by block: each register its field, a channel's or a setting's raw on PI18 and its value
    in engineering units on PI30 (with the decimals of its scale), and the serial as text, after its length on PI18."""
    registers, where = _register_replies(), _where()
    found = {key: [str(word) for word in cast("tuple[int, ...]", words)] for key, words in registers.items()}
    for spec in (*MINI_PROFILE.channels.values(), *MINI_PROFILE.settings.values()):
        block = cast(Block[Any], MINI_PROFILE.block(spec.block))
        raw = cast(int, block.raw(registers[spec.block], spec.at, spec.scale))
        key, index = where[cast(Reg, spec.at).address]
        found[key][index] = str(scaled(raw, spec.scale)) if engine is PI30 else str(raw)
    found["id_serial"][0] = MINI_SERIAL if engine is PI30 else f"{len(MINI_SERIAL):02d}{MINI_SERIAL}"
    return {key: tuple(fields) for key, fields in found.items()}


@cache
def _model(engine: Voltronic) -> Profile:
    return build_catalogue(_documents(engine), EXTENSIONS).models["mini_3000"]


def _located(profile: Profile, group: str, key: str, at: Location) -> Profile:
    """The profile with the location of one channel or setting (`group`) replaced."""
    specs = getattr(profile, group)
    changed = {**specs, key: dataclasses.replace(specs[key], at=at)}
    return dataclasses.replace(profile, **{group: MappingProxyType(changed)})


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_the_mini_unit_reads_alike_through_its_registers_and_through_either_dialect(engine: Voltronic) -> None:
    """The catalogue builds the dialect's documents with no problem, every block a query; the core decodes the same
    unit from the dialect's replies as from its registers, and finds every reply plausible."""
    model, replies = _model(engine), _replies(engine)
    assert all(isinstance(block, QueryBlock) and block.command == _command(block.key) for block in model.every_block)
    assert model.unwritable == frozenset() and list(engine.problems(model, {})) == []
    assert all(plausible(model, PlannedRequest(key, cast(Block[Any], model.block(key)).request()), reply)
               for key, reply in replies.items())
    ours, registers = decode(model, replies), decode(MINI_PROFILE, _register_replies())
    assert (dict(ours.values), dict(ours.settings), dict(ours.status), dict(ours.identity)) == (
        dict(registers.values), dict(registers.settings), dict(registers.status), dict(registers.identity))


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_the_catalogue_reports_a_malformed_location_with_the_dialect_s_v1_text(engine: Voltronic) -> None:
    docs = _documents(engine)
    next(doc for doc in docs.values() if doc["kind"] == "family")["channels"][0]["at"] = {"num": ["live", 0]}
    assert f"mini_v1: V1 document.channels.mode.at: {engine.schema.location}" in problems(docs, EXTENSIONS)


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
@pytest.mark.parametrize("change", [{"command": "qmod"}, {"command": "Q_MOD"}, {"min_fields": 0}],
                         ids=["lower case", "underscore", "no field"])
def test_v1_a_block_sends_a_command_of_capitals_and_digits_and_needs_a_field(engine: Voltronic,
                                                                           change: dict[str, Any]) -> None:
    model = _model(engine)
    blocks = tuple(dataclasses.replace(block, **change) if block.key == "live" else block for block in model.blocks)
    assert list(engine.problems(dataclasses.replace(model, blocks=blocks), {})) == [
        ("V1", "blocks.live", "needs a command of A-Z and 0-9 and min_fields of 1 or more")]


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_v1_a_channel_or_a_setting_reads_a_number_not_text(engine: Voltronic) -> None:
    text = Text("LIVE", 1) if engine is PI30 else Sized("LIVE", 1)
    model = _located(_located(_model(engine), "channels", "grid_voltage", text), "settings", "ac_input_range", text)
    assert list(engine.problems(model, {})) == [("V1", "channels.grid_voltage", "must be a kind that reads a number"),
                                                ("V1", "settings.ac_input_range", "must be a kind that reads a number")]


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_v4_a_status_word_lies_at_a_bits_code_or_flags_location(engine: Voltronic) -> None:
    model = _model(engine)
    word = dataclasses.replace(model.status[0], at=Num("STATUS", 1, engine is PI30))
    assert list(engine.problems(dataclasses.replace(model, status=(word,)), {})) == [
        ("V4", "status_words.warning", "must be a bits, code or flags location")]


NO_TEXT = "the set gives no text for a value the write admits"
WIDTH = "the set's format gives texts of different lengths over the range"
UNSENDABLE = "a setter text is printable ASCII without (, ^, CR or LF"


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
@pytest.mark.parametrize("key, setter, what", [
    ("output_source_priority", None, "a written setting needs a set"),
    ("output_source_priority", ("POP00",), NO_TEXT), ("output_source_priority", "POP{x}", NO_TEXT),
    ("output_source_priority", "POP{", NO_TEXT), ("output_source_priority", "POP{0[0]}", NO_TEXT),
    ("output_source_priority", "POP{0.x}", NO_TEXT), ("output_source_priority", "POP{1}", NO_TEXT),
    ("max_ac_charge_current", "MUCHGC0{}", WIDTH),
    ("output_source_priority", "P(OP{:02d}", UNSENDABLE), ("output_source_priority", "P^OP{:02d}", UNSENDABLE),
    ("output_source_priority", "POP\r{:02d}", UNSENDABLE), ("output_source_priority", ("PDA", "PÉA"), UNSENDABLE),
], ids=["no set", "a list too short", "a named field", "an open brace", "an index", "an attribute", "a second value",
        "a width the range changes", "(", "^", "CR", "no ASCII"])
def test_v6_a_written_setting_s_setter_gives_a_sendable_text_for_every_value_it_admits(
        engine: Voltronic, key: str, setter: Any, what: str) -> None:
    """The texts of every raw the write policy admits: output source priority writes 0 and 1, the grid charge current
    20-600 on a step of 10."""
    model = _model(engine)
    profile = _located(model, "settings", key, dataclasses.replace(cast(Field, model.settings[key].at), setter=setter))
    assert list(engine.problems(profile, {})) == [("V6", f"settings.{key}.at", what)]


@pytest.mark.parametrize("engine, setter", [
    *((engine, f"{prefix}{{:02d}}") for engine in (PI30, PI18) for prefix in engine.never),
    (PI30, ("PDa", "PF")), (PI18, ("V", "PEA"))],
    ids=lambda value: value.kind if isinstance(value, Voltronic) else str(value))
def test_v7_a_setter_that_starts_with_a_command_never_sent_and_unwritable_names_it(engine: Voltronic,
                                                                                setter: Any) -> None:
    model = _model(engine)
    at = dataclasses.replace(cast(Field, model.settings["output_source_priority"].at), setter=setter)
    profile = _located(model, "settings", "output_source_priority", at)
    assert list(engine.problems(profile, {})) == [
        ("V7", "settings.output_source_priority", "its setter starts with a command that is never sent")]
    assert engine.unwritable(profile, {}) == frozenset({"output_source_priority"})


def _ranged(model: Profile, setter: Any, span: Range) -> Profile:
    """The model whose grid charge current writes `span` through `setter`."""
    spec = model.settings["max_ac_charge_current"]
    assert spec.write is not None
    changed = dataclasses.replace(spec, at=dataclasses.replace(cast(Field, spec.at), setter=setter),
                                  write=dataclasses.replace(spec.write, range=span))
    return dataclasses.replace(model, settings=MappingProxyType({**model.settings, "max_ac_charge_current": changed}))


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
@pytest.mark.parametrize("setter, span", [("P{:c}", Range(65, 90)), (("PDa", "PF", "PEa"), Range(0, 2))],
                         ids=["a format", "a list"])
def test_v7_judges_every_raw_a_range_admits_not_only_its_ends(engine: Voltronic, setter: Any, span: Range) -> None:
    """«P{:c}» over 65-90 and a list over 0-2 send «PF», the factory reset, for 70 and for 1, though neither end does:
    V7 and `unwritable` see every raw the write admits, so no setter hides a command between its ends."""
    profile = _ranged(_model(engine), setter, span)
    assert list(engine.problems(profile, {})) == [
        ("V7", "settings.max_ac_charge_current", "its setter starts with a command that is never sent")]
    assert engine.unwritable(profile, {}) == frozenset({"max_ac_charge_current"})


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
@pytest.mark.parametrize("span", [Range(20, 600, 0), Range(600, 20, 10)], ids=["no step", "upside down"])
def test_v6_a_written_range_runs_up_on_a_step_of_1_or_more(engine: Voltronic, span: Range) -> None:
    profile = _ranged(_model(engine), "MUCHGC0{:03d}", span)
    assert list(engine.problems(profile, {})) == [
        ("V6", "settings.max_ac_charge_current.write.range", "needs min <= max and a step of 1 or more")]


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
@pytest.mark.parametrize("scale", [0.0, -0.1], ids=["zero", "negative"])
def test_v1_a_channel_or_a_setting_needs_a_scale_above_0(engine: Voltronic, scale: float) -> None:
    """A PI30 decimal is divided by its scale, so reading stays total only above 0; no number has another scale."""
    model = _model(engine)
    channel = dataclasses.replace(model.channels["grid_voltage"], scale=scale)
    setting = dataclasses.replace(model.settings["bulk_charge_voltage"], scale=scale)
    profile = dataclasses.replace(model, channels=MappingProxyType({**model.channels, "grid_voltage": channel}),
                                  settings=MappingProxyType({**model.settings, "bulk_charge_voltage": setting}))
    assert list(engine.problems(profile, {})) == [("V1", "channels.grid_voltage", "needs a scale above 0"),
                                                ("V1", "settings.bulk_charge_voltage", "needs a scale above 0")]
