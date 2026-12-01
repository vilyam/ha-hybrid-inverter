"""The engines the integration registers, and the Modbus block engine read through the core's functions: whole-block
plans, codecs, scales and enums, canaries, the register location and block, and one-word FC16 writes."""
from __future__ import annotations

import dataclasses
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core.blocks import decode, plan, plausible as is_plausible, scaled
from custom_components.hybrid_inverter.core.effects import PlannedRequest
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.types import Cadence
from custom_components.hybrid_inverter.engines.modbus_blocks import MODBUS_BLOCKS
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import (Codec, ReadRegisters, Reg, RegisterBlock,
                                                                               WriteRegisters, ascii_text, ascii_words,
                                                                               never_write)
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from tests.support.transports import ENGINES
from tests.support.builders import fixture_regs
from tests.support.mini_profile import MINI_PROFILE, MINI_REGISTERS
from tests.support.fixtures import shipped_profile
from tests.support.schedule_sim import image_device

def every_block(profile: Profile) -> tuple[str, ...]:
    return tuple(b.key for b in (*profile.identity.blocks, *profile.blocks, *profile.probe_blocks))


def read(profile: Profile, registers: dict[int, int], keys: tuple[str, ...] | None = None) -> dict[str, object]:
    """The replies of a register image to whole-block reads of `keys` (every block by default)."""
    device = image_device(registers)
    return {planned.key: device(planned) for planned in plan(profile, keys or every_block(profile))}


def test_the_registry_holds_the_three_engines() -> None:
    assert dict(ENGINES) == {"modbus_blocks": MODBUS_BLOCKS, "pi30": PI30, "pi18": PI18}
    assert MODBUS_BLOCKS.kind == "modbus_blocks"


def test_the_engine_names_its_requests_and_its_block_type() -> None:
    assert MODBUS_BLOCKS.requests == frozenset({ReadRegisters, WriteRegisters})
    assert MODBUS_BLOCKS.block_type is RegisterBlock and MODBUS_BLOCKS.frames is not None


def test_a_register_location_says_what_it_holds() -> None:
    serial, word, wide = Reg(186, Codec.ASCII, 12), Reg(201), Reg(100, Codec.U32, low=101)
    assert (serial.text, word.text, wide.text) == (True, False, False)
    assert (word.width, wide.width) == (16, 32)
    assert (serial.addresses, wide.addresses) == (tuple(range(186, 198)), (100, 101))
    assert (str(serial), str(word), str(wide)) == ("186 (12 registers of text)", "201", "100")
    assert wide.touches([(101, 101)]) and not word.touches([(202, 300), (0, 200)])


def test_a_register_block_reads_its_registers_whole() -> None:
    block = RegisterBlock("config", Cadence.SETTINGS, start=200, count=8)
    assert block.request() == ReadRegisters(200, 8) and block.absent == frozenset({2})
    assert block.fits(tuple(range(8))) and not block.fits(tuple(range(7))) and not block.fits(None)
    assert block.holds(Reg(207)) and not block.holds(Reg(208)) and not block.holds(Reg(207, Codec.U32, low=208))
    assert block.raw(tuple(range(8)), Reg(204), 0.1) == 4
    assert block.raw(tuple(range(8)), Reg(204, Codec.U32, low=205), 1.0) == 4 << 16 | 5


def test_the_never_write_ranges_come_sorted_from_the_document() -> None:
    document = {"never_write": [{"key": "b", "ranges": [[600, 709]], "reason": "r"},
                                {"key": "a", "ranges": [[300, 301], [5, 6]], "reason": "r"}]}
    assert never_write(document) == ((5, 6), (300, 301), (600, 709)) and never_write({}) == ()


def test_plans_read_whole_declared_blocks_in_order() -> None:
    keys = ("config", "id_serial", "live", "firmware")
    planned = plan(MINI_PROFILE, keys)
    blocks = {b.key: b for b in (*MINI_PROFILE.blocks, *MINI_PROFILE.identity.blocks, *MINI_PROFILE.probe_blocks)}
    assert [p.key for p in planned] == list(keys)
    assert planned == tuple(PlannedRequest(k, ReadRegisters(blocks[k].start, blocks[k].count)) for k in keys)
    with pytest.raises(KeyError):
        plan(MINI_PROFILE, ("no_such_block",))


def test_decode_mini_image() -> None:
    decoded = decode(MINI_PROFILE, read(MINI_PROFILE, dict(MINI_REGISTERS)))
    assert dict(decoded.values) == {
        "mode": "line", "grid_voltage": 230.1, "grid_frequency": 50.0, "grid_power": 42, "output_voltage": 230.0,
        "output_power": 380, "battery_voltage": 26.5, "battery_current": 3.8, "battery_power": 100,
        "battery_soc": 87, "inverter_temperature": 35, "pv_voltage": 312.5, "pv_current": 1.5, "pv_power": 468}
    assert dict(decoded.settings) == {
        "ac_input_range": 0, "output_source_priority": 1, "max_charge_current": 400, "max_ac_charge_current": 200,
        "bulk_charge_voltage": 284, "float_charge_voltage": 270, "rated_output_frequency": 5000,
        "overload_restart": 1}
    assert dict(decoded.status) == {"warning": 0}
    assert dict(decoded.identity) == {"serial": "MINI000001", "model_code": 42, "rated_power_w": 3000}


def test_decode_takes_only_the_blocks_it_is_given() -> None:
    decoded = decode(MINI_PROFILE, read(MINI_PROFILE, dict(MINI_REGISTERS), ("live",)))
    assert set(decoded.values) == {k for k, c in MINI_PROFILE.channels.items() if c.block == "live"}
    assert (dict(decoded.settings), dict(decoded.status), dict(decoded.identity)) == ({}, {}, {})
    nothing = decode(MINI_PROFILE, {"elsewhere": (1, 2)})                # a key no block has
    assert (dict(nothing.values), dict(nothing.settings), dict(nothing.status), dict(nothing.identity)) == (
        {}, {}, {}, {})


def test_scaled_values_carry_the_decimals_of_the_scale() -> None:
    values = decode(MINI_PROFILE, read(MINI_PROFILE, {101: 2215, 102: 4997, 109: 97}, ("live",))).values
    assert (values["grid_voltage"], values["grid_frequency"], values["battery_soc"]) == (221.5, 49.97, 97)
    assert isinstance(values["battery_soc"], int) and isinstance(values["grid_voltage"], float)
    # the one scaling of a raw, shared with the setting decoder (guard.decode_setting)
    assert (scaled(288, 0.1), scaled(4997, 0.01), scaled(97, 1.0), scaled(-14, 0.1)) == (28.8, 49.97, 97, -1.4)
    assert isinstance(scaled(97, 1.0), int)


def test_s16_is_signed() -> None:
    image = {**MINI_REGISTERS, 103: 0xFFD3, 107: 0xFFF2, 108: 0x8000, 110: 0x7FFF}
    values = decode(MINI_PROFILE, read(MINI_PROFILE, image, ("live",))).values
    assert (values["grid_power"], values["battery_current"], values["battery_power"]) == (-45, -1.4, -32768)
    assert values["inverter_temperature"] == 32767


@pytest.mark.parametrize("hi, lo", [(122, 123), (123, 122)], ids=["high word first", "low word first"])
def test_u32_joins_the_high_word_first_in_either_address_order(hi: int, lo: int) -> None:
    channel = dataclasses.replace(MINI_PROFILE.channels["pv_power"], at=Reg(hi, Codec.U32, low=lo))
    channels = MappingProxyType({**MINI_PROFILE.channels, "pv_power": channel})
    profile = dataclasses.replace(MINI_PROFILE, channels=channels)
    values = decode(profile, read(profile, {hi: 0x0001, lo: 0x0002}, ("pv",))).values
    assert values["pv_power"] == 0x0001_0002


def test_the_mini_status_word_has_its_low_word_first_in_address_order() -> None:
    status = decode(MINI_PROFILE, read(MINI_PROFILE, {130: 0x0010, 131: 0x0002}, ("status",))).status
    assert status["warning"] == 0x0002_0010


def _words(text: bytes, words: int) -> list[int]:
    return [text[i] << 8 | text[i + 1] for i in range(0, 2 * words, 2)]


@pytest.mark.parametrize("pad", [b"\0", b" "], ids=["NUL", "space"])
@pytest.mark.parametrize("lead", [0, 2], ids=["trailing", "both ends"])
def test_ascii_serials_drop_their_padding(pad: bytes, lead: int) -> None:
    image = dict(enumerate(_words((pad * lead + b"AB12").ljust(10, pad), 5), 0))
    assert decode(MINI_PROFILE, read(MINI_PROFILE, image, ("id_serial",))).identity["serial"] == "AB12"
    assert ascii_text(_words((pad * lead + b"AB12").ljust(10, pad), 5)) == "AB12"


@pytest.mark.parametrize("words", [5, 10, 12])
def test_the_ascii_codec_round_trips_two_characters_per_register(words: int) -> None:
    """High byte first, NUL padding; a text longer than the registers does not encode."""
    assert ascii_words("AB", 2) == (0x4142, 0x0000)
    for text in ("Z", "10000000000001"[:2 * words], "A" * (2 * words)):
        regs = ascii_words(text, words)
        assert len(regs) == words and all(0 <= reg <= 0xFFFF for reg in regs) and ascii_text(regs) == text
    with pytest.raises(ValueError):
        ascii_words("A" * (2 * words + 1), words)


def test_an_unmapped_enum_raw_decodes_to_none() -> None:
    values = decode(MINI_PROFILE, read(MINI_PROFILE, {**MINI_REGISTERS, 100: 9}, ("live",))).values
    assert "mode" in values and values["mode"] is None


def plausible(profile: Profile, key: str, registers: dict[int, int]) -> bool:
    (planned,) = plan(profile, (key,))
    return is_plausible(profile, planned, image_device(registers)(planned))


def test_canaries() -> None:
    assert all(plausible(MINI_PROFILE, key, dict(MINI_REGISTERS)) for key in every_block(MINI_PROFILE))
    assert not plausible(MINI_PROFILE, "config", {})                     # a zero-filled settings block
    assert not plausible(MINI_PROFILE, "live", {})                       # no voltage anywhere
    assert plausible(MINI_PROFILE, "live", {106: 1})                     # either voltage will do
    assert plausible(MINI_PROFILE, "pv", {})                             # no canary: any reply of the right length


def test_a_reply_of_the_wrong_length_is_implausible() -> None:
    (planned,) = plan(MINI_PROFILE, ("pv",))
    assert not is_plausible(MINI_PROFILE, planned, (0, 0, 0))
    assert not is_plausible(MINI_PROFILE, planned, None)
    write = PlannedRequest("write:bulk_charge_voltage", WriteRegisters(204, (280,)))
    assert is_plausible(MINI_PROFILE, write, None)                       # an FC16 ack has no words


def test_a_setting_is_read_by_its_own_block() -> None:
    spec = MINI_PROFILE.settings["bulk_charge_voltage"]
    assert plan(MINI_PROFILE, (spec.block,)) == (PlannedRequest("config", ReadRegisters(200, 8)),)


def test_a_register_writes_itself_as_one_word_fc16() -> None:
    """The raw is in register units already: the scale and the pre-read reply change nothing for Modbus."""
    assert MINI_PROFILE.settings["bulk_charge_voltage"].at.write(280, 0.1, None) == WriteRegisters(204, (280,))
    assert MINI_PROFILE.settings["output_source_priority"].at.write(0, 1.0, (1, 2)) == WriteRegisters(201, (0,))
    assert Reg(210, Codec.S16).write(-2, 1.0, None) == WriteRegisters(210, (0xFFFE,))
    for at, raw in ((Reg(204), 0x10000), (Reg(204), -1), (Reg(210, Codec.S16), 0x8000),
                    (Reg(210, Codec.U32, low=211), 1), (Reg(0, Codec.ASCII, 2), 1)):
        with pytest.raises(ValueError):
            at.write(raw, 1.0, None)


# --------------------------------------------------------------------- the shipped profiles and their fixtures

# Model 1's capture, decoded by hand from the research map (scale, sign, enum) — not from a profile
SMG_M1_VALUES = {
    "mode": "mains", "grid_voltage": 221.5, "grid_frequency": 49.97, "grid_power": 279, "inverter_voltage": 223.3,
    "inverter_power": -45, "charger_power": 54, "output_voltage": 223.3, "output_current": 1.7,
    "output_frequency": 49.97, "output_power": 258, "output_apparent_power": 379, "battery_voltage": 27.2,
    "battery_current": -1.4, "battery_power": 0, "pv_voltage": 20.6, "pv_current": 0.0, "pv_power": 0,
    "pv_charging_power": 0, "output_load": 9, "dcdc_temperature": 15, "inverter_temperature": 19,
    "battery_soc": 97, "charger_current": 2.5, "pv_charging_current": 0.0}
SMG_M1_SETTINGS = {
    "output_source_priority": 0, "ac_input_range": 1, "rated_output_voltage": 2300, "rated_output_frequency": 5000,
    "battery_type": 4, "bulk_charge_voltage": 272, "float_charge_voltage": 271, "back_to_battery_voltage": 0,
    "back_to_grid_voltage": 230, "low_dc_cutoff_voltage": 210, "charger_source_priority": 2,
    "max_charge_current": 700, "max_ac_charge_current": 550, "soc_back_to_grid": 20, "soc_back_to_battery": 30,
    "soc_cutoff": 15, "max_discharge_current": 0, "turn_on_mode": 0, "remote_switch": 1}


def test_decode_smg_m1_equals_the_research_table() -> None:
    profile = shipped_profile("anl_4200t_24l_w")
    decoded = decode(profile, read(profile, fixture_regs("smg_m1")))
    assert {k: decoded.values.get(k, "missing") for k in SMG_M1_VALUES} == SMG_M1_VALUES
    assert {k: decoded.settings.get(k, "missing") for k in SMG_M1_SETTINGS} == SMG_M1_SETTINGS
    assert dict(decoded.status) == {"fault": 0, "warning": 0x40}         # u32 [100, 101] and [108, 109], high first
    assert {k: decoded.identity[k] for k in ("model_code", "variant", "rated_power_w")} == {
        "model_code": 30723, "variant": 11, "rated_power_w": 4200}


CVTE_6K5_VALUES = {
    "grid_voltage": 230.1, "grid_current": 2.15, "grid_frequency": 50.0, "grid_power": 452, "output_voltage": 230.0,
    "output_current": 1.9, "output_frequency": 50.0, "output_power": 395, "output_apparent_power": 437,
    "output_load": 6.7, "battery_voltage": 52.4, "battery_current": 5.7, "battery_soc": 87.5, "battery_power": 300,
    "battery_temperature": 24, "bms_soc": 88, "pv_voltage": 312.5, "pv_current": 0.96, "pv1_power": 300,
    "pv2_voltage": 0.0, "pv2_current": 0.0, "pv2_power": 0, "pv_power": 300, "mode": "mains",
    "charge_stage": "bulk_absorption", "pv_temperature": 31, "inverter_temperature": 38, "charger_temperature": 35,
    "ambient_temperature": 22}
CVTE_6K5_SETTINGS = {"ac_input_range": 0, "parallel_mode": 0, "output_source_priority": 1,
                     "charger_source_priority": 1, "battery_type": 3, "bulk_charge_voltage": 564,
                     "float_charge_voltage": 540}


def test_cvte_6k5_decodes_every_channel_and_setting() -> None:
    profile = shipped_profile("cvte_3ku_6k5")
    decoded = decode(profile, read(profile, fixture_regs("cvte_6k5")))
    assert set(decoded.values) == set(profile.channels) and set(decoded.settings) == set(profile.settings)
    assert {k: decoded.values[k] for k in CVTE_6K5_VALUES} == CVTE_6K5_VALUES
    assert {k: decoded.settings[k] for k in CVTE_6K5_SETTINGS} == CVTE_6K5_SETTINGS
    # u32 [71, 70] and [73, 72]: the high word sits at the higher address; two fault and two alarm bits
    assert dict(decoded.status) == {"fault": 2 << 16 | 16, "warning": 1024 << 16 | 4096}
    assert decoded.identity == {"serial": "Z0000Z00000003", "model_code": 0, "variant": 0}
    assert all(plausible(profile, key, fixture_regs("cvte_6k5")) for key in every_block(profile))


def test_canaries_reject_a_zero_smg_config_block_and_an_out_of_range_cvte_work_mode() -> None:
    smg = shipped_profile("anl_4200t_24l_w")
    image = fixture_regs("smg_m1")
    assert plausible(smg, "config", image)
    assert not plausible(smg, "config", {**image, **{a: 0 for a in range(300, 344)}})
    cvte = shipped_profile("cvte_3ku_6k5")
    image = fixture_regs("cvte_6k5")
    assert plausible(cvte, "work_mode", image)
    for address, raw in ((320, 3), (322, 4), (323, 3), (324, 11)):       # range, output, charger priority, mode
        assert not plausible(cvte, "work_mode", {**image, address: raw})
