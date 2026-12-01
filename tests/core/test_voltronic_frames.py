"""The Voltronic frames (DEVELOPING §7.8): the CRC and its escape, the exact bytes of the requests and the setters both
dialects send, where a reply ends in the bytes received so far, and what a whole reply decodes to.

The CRC vectors are the ones the vendor documents and the open implementations print, or computed with
`binascii.crc_hqx`; the setters come from locations the tests build as a family document gives them, and from the
settings of each dialect's shipped model.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from custom_components.hybrid_inverter.core.blocks import scaled
from custom_components.hybrid_inverter.core.effects import Request
from custom_components.hybrid_inverter.core.engine import Frames, Garbled, Refused
from custom_components.hybrid_inverter.core.guard import encode
from custom_components.hybrid_inverter.engines.voltronic import PI18, PI30
from custom_components.hybrid_inverter.engines.voltronic.crc import checksum, valid
from custom_components.hybrid_inverter.engines.voltronic.engine import Voltronic
from custom_components.hybrid_inverter.engines.voltronic.locations import NAK, Query, Setter
from tests.support.fixtures import shipped_profile

QUERY, SETTER = Query("QPIGS"), Setter("POP02")
SHIPPED_MODELS = {PI30.kind: "pi30_generic", PI18.kind: "pi18_generic"}       # each dialect's model, by its engine
CRC_VECTORS = [                                                     # the body, its raw CRC, the CRC sent
    (b"QPIGS", b"\xb7\xa9", b"\xb7\xa9"), (b"QGMN", b"\x49\x28", b"\x49\x29"), (b"POP02", b"\xe2\x0a", b"\xe2\x0b"),
    (b"QBOOT", b"\x0a\x88", b"\x0b\x88"), (b"(NAK", b"\x73\x73", b"\x73\x73"), (b"(ACK", b"\x39\x20", b"\x39\x20"),
    (b"(PI30", b"\x9a\x0b", b"\x9a\x0b"), (b"^P005PI", b"\x71\x8b", b"\x71\x8b"),
    (b"^D00518", b"\x3b\x03", b"\x3b\x03"), (b"^1", b"\x0b\xc2", b"\x0b\xc2"), (b"^0", b"\x1b\xe3", b"\x1b\xe3"),
    (b"^P005ID", b"\x19\xcd", b"\x19\xcd"), (b"^D01100006591", b"\xba\x10", b"\xba\x10")]


def _frame(body: bytes) -> bytes:
    return body + checksum(body) + b"\r"


def _frames(engine: Voltronic) -> Frames:
    assert engine.frames is not None
    return engine.frames


def _ids(value: Any) -> str | None:
    return value.kind if isinstance(value, Voltronic) else None


# ---------------------------------------------------------------- the CRC

@pytest.mark.parametrize("body, raw, sent", CRC_VECTORS, ids=[body.decode() for body, _, _ in CRC_VECTORS])
def test_the_crc_is_xmodem_with_each_byte_like_a_frame_s_start_or_end_sent_plus_one(body: bytes, raw: bytes,
                                                                                   sent: bytes) -> None:
    assert checksum(body) == sent
    assert valid(body, sent) and valid(body, raw)


def test_a_reply_s_crc_counts_escaped_raw_or_with_a_zero_byte_bumped() -> None:
    """QBU's CRC is 08 00: one implementation sends 08 01, the others 08 00; anything else is no CRC of it."""
    assert checksum(b"QBU") == b"\x08\x00"
    assert valid(b"QBU", b"\x08\x00") and valid(b"QBU", b"\x08\x01")
    assert not valid(b"QBU", b"\x08\x02") and not valid(b"QPIGS", b"\xb7\xaa") and not valid(b"QPIGS", b"\xb7")


# ---------------------------------------------------------------- the bytes we send

@pytest.mark.parametrize("engine, command, sent", [
    (PI30, "QPI", b"QPI\xbe\xac\r"), (PI30, "QPIRI", b"QPIRI\xf8\x54\r"), (PI30, "QPIGS", b"QPIGS\xb7\xa9\r"),
    (PI30, "QMOD", b"QMOD\x49\xc1\r"), (PI30, "QPIWS", b"QPIWS\xb4\xda\r"), (PI30, "QID", b"QID\xd6\xea\r"),
    (PI30, "QFLAG", b"QFLAG\x98\x74\r"), (PI18, "PI", b"^P005PI\x71\x8b\r"), (PI18, "ID", b"^P005ID\x19\xcd\r"),
    (PI18, "GS", b"^P005GS\x58\x14\r"), (PI18, "PIRI", b"^P007PIRI\xee\x38\r"), (PI18, "MOD", b"^P006MOD\xdd\xbe\r"),
    (PI18, "FWS", b"^P006FWS\xc5\x43\r"), (PI18, "FLAG", b"^P007FLAG\x8e\x18\r"),
], ids=_ids)
def test_a_query_goes_out_as_its_dialect_frames_it(engine: Voltronic, command: str, sent: bytes) -> None:
    """Neither dialect addresses a unit on the wire: the unit a port gives changes nothing."""
    assert _frames(engine).encode(Query(command), 0) == _frames(engine).encode(Query(command), 7) == sent


@pytest.mark.parametrize("engine, key, at, raw, sent", [
    (PI30, "output_source_priority", {"num": ["QPIRI", 16], "set": "POP{:02d}"}, 0, b"POP00\xc2\x48\r"),
    (PI30, "output_source_priority", {"num": ["QPIRI", 16], "set": "POP{:02d}"}, 2, b"POP02\xe2\x0b\r"),
    (PI30, "ac_input_range", {"num": ["QPIRI", 15], "set": "PGR{:02d}"}, 1, b"PGR01\x39\xca\r"),
    (PI30, "max_charge_current", {"num": ["QPIRI", 14], "set": "MCHGC0{:02d}"}, 40, b"MCHGC040\x7b\xd3\r"),
    (PI30, "max_charge_current", {"num": ["QPIRI", 14], "set": "MCHGC0{:02d}"}, 90, b"MCHGC090\x0e\x8f\r"),
    (PI30, "buzzer_mode", {"flag": ["QFLAG", "a"], "set": ["PDa", "PEa"]}, 1, b"PEa\xd0\x70\r"),
    (PI30, "over_temperature_restart", {"flag": ["QFLAG", "v"], "set": ["PDv", "PEv"]}, 0, b"PDv\x81\x97\r"),
    (PI18, "output_source_priority", {"num": ["PIRI", 17], "set": "POP{}"}, 1, b"^S007POP1\x0e\x10\r"),
    (PI18, "charger_source_priority", {"num": ["PIRI", 18], "set": "PCP0,{}"}, 2, b"^S009PCP0,2\xbf\x64\r"),
    (PI18, "ac_input_range", {"num": ["PIRI", 16], "set": "PGR{}"}, 1, b"^S007PGR1\xc2\xd3\r"),
    (PI18, "max_charge_current", {"num": ["PIRI", 15], "set": "MCHGC0,{:03d}"}, 60, b"^S013MCHGC0,060\x3b\x1b\r"),
    (PI18, "max_ac_charge_current", {"num": ["PIRI", 14], "set": "MUCHGC0,{:03d}"}, 60,
     b"^S014MUCHGC0,060\x11\x29\r"),
    (PI18, "lcd_auto_return", {"num": ["FLAG", 2], "set": ["PDC", "PEC"]}, 1, b"^S006PEC\x9b\x22\r"),
    (PI18, "lcd_backlight", {"num": ["FLAG", 5], "set": ["PDF", "PEF"]}, 0, b"^S006PDF\xf8\xb6\r"),
], ids=_ids)
def test_a_setting_s_location_writes_the_setter_its_dialect_frames(engine: Voltronic, key: str, at: dict[str, Any],
                                                                   raw: int, sent: bytes) -> None:
    """The exact bytes, CRC escapes included (POP02, MCHGC090, POP1 and MUCHGC 60 A), of a setter made by a location
    as a family document gives it, and by the setting's own location in the dialect's shipped model."""
    location, model = engine.location(at), shipped_profile(SHIPPED_MODELS[engine.kind])
    assert location is not None and model.settings[key].write is not None
    for found in (location, model.settings[key].at):
        request = found.write(raw, 1.0, None)
        assert type(request) in engine.requests and _frames(engine).encode(request, 0) == sent


# both ends of every write the shipped models offer, by the value the owner picks, and the setter the protocol
# documents for it: POPnn, PGRnn, MCHGC<unit><nn> and the flag letters of QFLAG on PI30; POPn, PCP<unit>,<n>, PGRn,
# MCHGC/MUCHGC<unit>,<nnn> and FLAG's letters C-F on PI18
SETTERS: dict[str, dict[tuple[str, str | int], str]] = {
    "pi30_generic": {
        ("output_source_priority", "uti"): "POP00", ("output_source_priority", "sbu"): "POP02",
        ("max_charge_current", 10): "MCHGC010", ("max_charge_current", 90): "MCHGC090",
        ("ac_input_range", "apl"): "PGR00", ("ac_input_range", "ups"): "PGR01",
        ("buzzer_mode", "off"): "PDa", ("buzzer_mode", "on"): "PEa",
        ("lcd_auto_return", "off"): "PDk", ("lcd_auto_return", "on"): "PEk",
        ("lcd_backlight", "off"): "PDx", ("lcd_backlight", "on"): "PEx",
        ("overload_restart", "off"): "PDu", ("overload_restart", "on"): "PEu",
        ("over_temperature_restart", "off"): "PDv", ("over_temperature_restart", "on"): "PEv"},
    "pi18_generic": {
        ("output_source_priority", "sub"): "POP0", ("output_source_priority", "sbu"): "POP1",
        ("charger_source_priority", "cso"): "PCP0,0", ("charger_source_priority", "oso"): "PCP0,2",
        ("max_charge_current", 10): "MCHGC0,010", ("max_charge_current", 120): "MCHGC0,120",
        ("max_ac_charge_current", 10): "MUCHGC0,010", ("max_ac_charge_current", 120): "MUCHGC0,120",
        ("ac_input_range", "apl"): "PGR0", ("ac_input_range", "ups"): "PGR1",
        ("lcd_auto_return", "off"): "PDC", ("lcd_auto_return", "on"): "PEC",
        ("overload_restart", "off"): "PDD", ("overload_restart", "on"): "PED",
        ("over_temperature_restart", "off"): "PDE", ("over_temperature_restart", "on"): "PEE",
        ("lcd_backlight", "off"): "PDF", ("lcd_backlight", "on"): "PEF"}}


@pytest.mark.parametrize("model_id", sorted(SETTERS))
def test_each_offered_write_sends_the_setter_the_protocol_documents_for_its_value(model_id: str) -> None:
    """By the value the owner picks, not by the raw: «sbu» is POP02 on PI30 and POP1 on PI18, and each flag goes out
    with its own letter. Every write the model offers is here, at both ends of its values or its range."""
    model, sent = shipped_profile(model_id), {}
    for key, spec in model.settings.items():
        write = spec.write
        if write is None:
            continue
        ends = (write.values[0], write.values[-1]) if write.values else (
            scaled(write.range.min, spec.scale), scaled(write.range.max, spec.scale)) if write.range else ()
        for value in ends:
            request = spec.at.write(encode(spec, value, model.enums), spec.scale, None)
            assert isinstance(request, Setter)
            sent[(key, value)] = request.text
    assert sent == SETTERS[model_id]


@dataclass(frozen=True, slots=True)
class _Foreign(Request):
    """A request of another engine."""


@pytest.mark.parametrize("engine", [PI30, PI18], ids=_ids)
def test_a_request_of_another_engine_is_a_type_error(engine: Voltronic) -> None:
    with pytest.raises(TypeError):
        _frames(engine).encode(_Foreign(), 0)
    with pytest.raises(TypeError):
        _frames(engine).decode(_Foreign(), 0, _frame(b"(ACK" if engine is PI30 else b"^1"))


# ---------------------------------------------------------------- where a reply ends

def _sizes(engine: Voltronic, data: bytes) -> list[int | None]:
    """What `size` says of every prefix of `data`, as a reader that takes one byte at a time asks it."""
    return [_frames(engine).size(data[:n]) for n in range(len(data) + 1)]


@pytest.mark.parametrize("lead", [b"", b"\n", b"\r\n\r"], ids=["bare", "LF", "CR LF CR"])
def test_a_pi30_reply_ends_at_its_first_cr_after_the_line_ends_ahead_of_it(lead: bytes) -> None:
    data = lead + _frame(b"(230.0 50.0")
    assert _sizes(PI30, data) == [None] * len(data) + [len(data)]


@pytest.mark.parametrize("lead", [b"", b"\n", b"\r\n"], ids=["bare", "LF", "CR LF"])
def test_a_pi18_data_reply_ends_where_its_length_says_once_its_head_is_in(lead: bytes) -> None:
    data = lead + _frame(b"^D00518")
    assert len(data) == len(lead) + 10
    assert _sizes(PI18, data) == [None] * (len(lead) + 5) + [len(data)] * 6


@pytest.mark.parametrize("answer", [b"^1", b"^0"])
def test_a_pi18_acknowledgement_is_five_bytes_without_a_length(answer: bytes) -> None:
    assert _sizes(PI18, b"\n" + _frame(answer)) == [None, None, None] + [6] * 4


@pytest.mark.parametrize("reply", [b"(NAKss\r", b"^X12\r", b"^Dx1\r", b"^D0x5\r", b"18\r"])
def test_a_pi18_reply_of_another_start_ends_at_its_first_cr(reply: bytes) -> None:
    """Bytes that start no PI18 frame end at their CR, for decode to refuse; a head is undecided only while one more
    byte can still make it one."""
    sizes = _sizes(PI18, reply)
    assert sizes[-1] == len(reply) and set(sizes[:-1]) == {None}


@pytest.mark.parametrize("engine, frame, found", [
    (PI30, _frame(b"(230.0 50.0"), ("230.0", "50.0")), (PI18, _frame(b"^D01100,0,1,2"), ("00", "0", "1", "2"))],
    ids=_ids)
@pytest.mark.parametrize("ahead, after", [(b"", b"\n"), (b"", b"\r\nXYZ"), (b"\r\n", b""), (b"\n", b"\n")],
                         ids=["LF after", "bytes after", "CR LF ahead", "LF around"])
def test_a_whole_payload_decodes_to_the_frame_it_holds(engine: Voltronic, frame: bytes, found: tuple[str, ...],
                                                       ahead: bytes, after: bytes) -> None:
    """A framed collector hands over its whole tunnel payload: the line ends around the frame are not part of it."""
    assert _frames(engine).decode(QUERY, 0, ahead + frame + after) == _frames(engine).decode(QUERY, 0, frame) == found


# ---------------------------------------------------------------- what a reply decodes to

@pytest.mark.parametrize("reply", [b"(NAKss\r", b"(NAK\r", b"(NAK\x00\x00\r"],
                         ids=["with its CRC", "without", "with a wrong CRC"])
@pytest.mark.parametrize("request_", [QUERY, SETTER], ids=["query", "setter"])
def test_a_pi30_nak_is_the_refusal_with_or_without_its_crc(reply: bytes, request_: Request) -> None:
    with pytest.raises(Refused) as refused:
        _frames(PI30).decode(request_, 0, reply)
    assert refused.value.code == NAK == 1


def test_a_pi30_ack_acknowledges_a_setter_and_is_no_reply_to_a_query() -> None:
    assert _frames(PI30).decode(SETTER, 0, b"(ACK\x39\x20\r") is None
    with pytest.raises(Garbled):
        _frames(PI30).decode(QUERY, 0, b"(ACK\x39\x20\r")


@pytest.mark.parametrize("request_, reply", [
    (QUERY, b"QPIGS\xb7\xa9\r"),                              # our own request: a cable that wires TX to RX
    (QUERY, b"(230.0 50.0\x00\x00\r"),                       # a bad CRC
    (QUERY, _frame(b"(230.0 \xb050.0")),                     # a byte that is no ASCII, under a valid CRC
    (QUERY, b"(230.0 50.0"), (QUERY, b"\r"), (QUERY, b""),  # no end
    (SETTER, _frame(b"(230.0 50.0")), (SETTER, _frame(b"(PI30")),
], ids=["echo", "bad CRC", "no ASCII", "no CR", "a CR alone", "nothing", "data to a setter", "PI30 to a setter"])
def test_a_pi30_reply_that_is_none_is_garbled(request_: Request, reply: bytes) -> None:
    with pytest.raises(Garbled):
        _frames(PI30).decode(request_, 0, reply)


def test_a_pi30_reply_keeps_every_field_even_an_empty_one() -> None:
    assert _frames(PI30).decode(QUERY, 0, _frame(b"(L")) == ("L",)
    assert _frames(PI30).decode(QUERY, 0, _frame(b"(1  2")) == ("1", "", "2")


@pytest.mark.parametrize("request_", [Query("GS"), Setter("POP1")], ids=["query", "setter"])
def test_a_pi18_refusal_is_0_with_a_valid_crc(request_: Request) -> None:
    with pytest.raises(Refused) as refused:
        _frames(PI18).decode(request_, 0, b"^0\x1b\xe3\r")
    assert refused.value.code == NAK
    with pytest.raises(Garbled):
        _frames(PI18).decode(request_, 0, b"^0\x1b\xe4\r")


def test_a_pi18_1_acknowledges_a_setter_and_is_no_reply_to_a_query() -> None:
    assert _frames(PI18).decode(Setter("POP1"), 0, b"^1\x0b\xc2\r") is None
    with pytest.raises(Garbled):
        _frames(PI18).decode(Query("GS"), 0, b"^1\x0b\xc2\r")


@pytest.mark.parametrize("request_, reply", [
    (Query("PI"), _frame(b"^D00618")),                   # its length counts a byte more than it has
    (Query("PI"), _frame(b"^D00618") + b"\n"),          # ... and the byte after it is no CR
    (Query("PI"), _frame(b"^D00418")),                   # a byte less: the frame would end inside its CRC
    (Query("PI"), b"^D00518\x3b\x04\r"),                # a bad CRC
    (Query("PI"), b"^D00518\x3b\x03X"),                 # a valid CRC, and no CR where the length ends it
    (Query("PI"), _frame(b"^D005\xb18")),                # a byte that is no ASCII, under a valid CRC
    (Query("PI"), _frame(b"(PI30")),                     # a PI30 unit's reply
    (Query("PI"), b"^D0\r"),                             # a head without its length
    (Setter("POP1"), _frame(b"^D00518")),                # data to a setter
], ids=["longer", "longer, LF after", "shorter", "bad CRC", "no CR", "no ASCII", "PI30", "short head",
        "data to a setter"])
def test_a_pi18_reply_that_is_none_is_garbled(request_: Request, reply: bytes) -> None:
    with pytest.raises(Garbled):
        _frames(PI18).decode(request_, 0, reply)


def test_a_pi18_data_reply_splits_at_commas() -> None:
    assert _frames(PI18).decode(Query("PI"), 0, b"^D00518\x3b\x03\r") == ("18",)
    assert _frames(PI18).decode(Query("MOD"), 0, b"^D00505\xd9\x9f\r") == ("05",)
    assert _frames(PI18).decode(Query("X"), 0, _frame(b"^D0071,,2")) == ("1", "", "2")
