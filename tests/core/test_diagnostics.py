"""Diagnostics (DEVELOPING §13): every section, the not-loaded file, and the redaction canaries of both families."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

from tests.support.transports import PRIVATE
from tests.support.transports import TRANSPORTS
from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import diagnostics
from custom_components.hybrid_inverter.core.canon import SERIAL
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_text
from custom_components.hybrid_inverter.core.entry import entry_data, parse_entry
from custom_components.hybrid_inverter.core.issues import IssueSpec
from custom_components.hybrid_inverter.core.options import defaults
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, Budget, Identity, IdentityKind,
                                                          InstallFacts, LinkKind, LinkState, RequestRecord)
from custom_components.hybrid_inverter.core.types import IssueKind, LinkError, SupportLevel
from custom_components.hybrid_inverter.shell import catalogue_files
from tests.support.builders import START, fixture_regs, make_ctx, make_snapshot, make_state
from tests.support.fixtures import fixtures_of, shipped_ids, shipped_profile
from tests.support.links import rtu_over_tcp_link, serial_link
from custom_components.hybrid_inverter.core.blocks import decode
from custom_components.hybrid_inverter.core.effects import TxFailed, TxOk, TxResult
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
SECTIONS = {"entry", "profile", "identity", "link", "blocks", "values", "grid", "energy", "writes", "issues", "raw"}
BY_ID = "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"


@pytest.fixture(scope="module")
def shipped() -> dict[str, Profile]:
    """Every shipped model and family view, by id."""
    catalogue = catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PROFILES), EXTENSIONS)
    return {**catalogue.families, **catalogue.models}


def every_block(profile: Profile):
    """The identity blocks, blocks and probe blocks: what the raw dump reads."""
    return (*profile.identity.blocks, *profile.blocks, *profile.probe_blocks)


def words(profile: Profile, regs: dict[int, int]) -> dict[str, list[int]]:
    """Each block's registers in a register image."""
    return {b.key: [regs.get(a, 0) for a in range(b.start, b.start + b.count)] for b in every_block(profile)}


def raw_dump(profile: Profile, regs: dict[int, int]) -> dict[str, TxResult]:
    """The shell's raw dump of a register image: each block's result."""
    return {key: TxOk(key, ReadRegisters(0, len(found)), tuple(found), START, 0.0)
            for key, found in words(profile, regs).items()}


def entry_of(profile: Profile, regs: dict[int, int], *, support: SupportLevel | None = None,
             link: Link | None = None, profile_id: str | None = ""):
    """(snapshot, view, data, options, raw, ctx) of a loaded entry on a fixture image."""
    ctx = make_ctx(profile, support=support)
    responses = {b.key: tuple(regs.get(a, 0) for a in range(b.start, b.start + b.count))
                 for b in (*profile.identity.blocks, *profile.blocks)}
    decoded = decode(profile, responses)
    identity = Identity.of(decoded.identity)
    link = link or serial_link(1, port=BY_ID)
    data = entry_data(link, identity, profile.family_id,
                      profile.id if profile_id == "" else profile_id,
                      InstallFacts(has_pv=True))
    view = parse_entry(data, identity.serial, TRANSPORTS)
    ctx = replace(ctx, serial=identity.serial)
    state = make_state(profile, link=LinkState(LinkKind.UP), values=decoded.values, settings=decoded.settings,
                       status=decoded.status, identity_values=decoded.identity,
                       blocks={b.key: BlockState(BlockKind.WAITING, ok_mono=START.mono - 2) for b in profile.blocks},
                       requests=(RequestRecord(START.mono, ReadRegisters(201, 34), "ok", None, 120),),
                       budget=Budget((START.wall - 60,)))
    state = replace(state, identity=replace(state.identity, kind=IdentityKind.CONFIRMED, expected=identity))
    return (make_snapshot(state), view, data, defaults(profile, InstallFacts(has_pv=True)),
            raw_dump(profile, regs), ctx)


ISSUE = IssueSpec("link_down_E1", IssueKind.LINK_DOWN, "link_down_no_answer", False, "warning",
                  MappingProxyType({}), MappingProxyType({}))
ENDPOINT = {"quiet_until_mono": 0.0, "epoch": 2, "last_reply_mono": START.mono, "timing": [1.5, 0.15], "holders": 1}


def test_every_section_of_a_loaded_entry(shipped: dict[str, Profile]) -> None:
    """entry, profile, identity, link, blocks, values, grid, energy, writes, issues and raw, all JSON."""
    profile = shipped["anl_4200t_24l_w"]
    snap, view, data, options, raw, ctx = entry_of(profile, fixture_regs("smg_m1"))
    found = diagnostics.build_diagnostics(snap, view, data, options, raw, ctx, (ISSUE,), ENDPOINT)
    assert set(found) == SECTIONS and json.loads(json.dumps(found)) == found
    assert found["entry"] == {"data": data, "options": options}
    assert found["profile"]["id"] == profile.id and found["profile"]["digest"] == profile.digest
    assert (found["profile"]["support"], found["profile"]["reason"]) == ("full", "exact")
    assert found["profile"]["timing"] == {"link_timeout_s": 1.5, "spacing_s": 0.15, "quiet_s": 1.5,
                                          "poll_budget_s": 4.0, "write_budget_s": 9.5, "max_gap_s": 20.0}
    assert [s["id"] for s in found["profile"]["sources"]] == [s.id for s in profile.sources]
    assert found["identity"]["kind"] == "confirmed" and found["identity"]["expected"]["serial"] == view.identity.serial
    assert found["link"]["kind"] == "up" and found["link"]["endpoint"] == ENDPOINT
    assert found["link"]["requests"] == [{"at_mono": START.mono,
                                          "request": {"type": "ReadRegisters", "address": 201, "count": 34},
                                          "result": "ok", "code": None, "latency_ms": 120}]
    assert found["blocks"]["live"] == {"state": "waiting", "fresh": True, "failures": 0, "last_error": None,
                                       "age_s": 2.0}
    assert found["values"]["values"]["grid_voltage"] == 221.5 and found["values"]["settings"]["ac_input_range"] == 1
    assert found["values"]["status"] == {"fault": 0, "warning": 0x40} and found["values"]["range_setting_age_s"] == 2.0
    assert found["grid"]["kind"] == "unknown" and found["energy"]["grid_import_energy"]["total_kwh"] == 0.0
    assert found["writes"]["writes_24h"] == 1 and found["writes"]["log"] == []
    assert found["issues"] == [{"issue_id": "link_down_E1", "kind": "link_down", "translation_key":
                                "link_down_no_answer", "fixable": False, "severity": "warning", "placeholders": {},
                                "data": {}}]
    assert set(found["raw"]) == {b.key for b in every_block(profile)}


def test_a_not_loaded_entry_gives_its_entry_and_stored_identity(shipped: dict[str, Profile]) -> None:
    """No runtime: the entry and the stored identity only, with no raw dump; the same without a parsed view."""
    profile = shipped["anj_4000w_24v_p1"]
    _, view, data, options, _, _ = entry_of(profile, fixture_regs("smg_m2"))
    found = diagnostics.build_diagnostics(None, view, data, options, None, None, (), None)
    assert found == {"entry": {"data": data, "options": options}, "identity": {"stored": data["identity"]}}
    assert data["identity"]["serial"] == view.identity.serial
    assert diagnostics.build_diagnostics(None, None, data, options, None, None, (), None) == found


@pytest.mark.parametrize(("profile_id", "support", "pin", "variant", "reason"), [
    ("smg_classic_v1", SupportLevel.MONITOR, "smg_classic_v1", 1, "unverified_variant"),
    ("smg_classic_v1", SupportLevel.UNSUPPORTED, None, 2, "different_enums"),
    ("smg_classic_v1", SupportLevel.UNSUPPORTED, None, 5, "other_register_map"),
    ("cvte_3ku_v1", SupportLevel.EXPERIMENTAL, "cvte_3ku_v1", None, "unverified_family")])
def test_the_support_reason_of_a_family_view(shipped: dict[str, Profile], profile_id: str, support: SupportLevel,
                                             pin: str | None, variant: int | None, reason: str) -> None:
    """A family view's reason is its fallback for the stored identity, as setup resolved it (DEVELOPING §4.6)."""
    profile = shipped[profile_id]
    regs = dict(fixture_regs("smg_m1" if profile_id.startswith("smg") else "cvte_6k5"))
    if variant is not None:
        regs[184] = variant
    snap, view, data, options, raw, ctx = entry_of(profile, regs, support=support, profile_id=pin)
    found = diagnostics.build_diagnostics(snap, view, data, options, raw, ctx, (), None)
    assert (found["profile"]["support"], found["profile"]["reason"]) == (str(support), reason)


@pytest.mark.parametrize("gateway", [False, True], ids=["by_id_port", "gateway"])
@pytest.mark.parametrize(("profile_id", "fixture"), [(profile_id, fixture) for profile_id in shipped_ids()
                                                     for fixture in fixtures_of(shipped_profile(profile_id))])
def test_redaction_canaries(shipped: dict[str, Profile], profile_id: str, fixture: str, gateway: bool) -> None:
    """Every profile on each of its fixtures: the serial shows its last 4 everywhere (title and identity too), the
    serial's block of the raw dump is blanked whole, the host is hidden, a by-id port keeps its ends, and user ids
    are dropped."""
    profile = shipped[profile_id]
    link = rtu_over_tcp_link(1, host="gateway.home.example", tcp_port=8899) if gateway else None
    snap, view, data, options, raw, ctx = entry_of(profile, fixture_regs(fixture), link=link)
    serial = view.identity.serial
    found = diagnostics.build_diagnostics(snap, view, data, options, raw, ctx, (ISSUE,), ENDPOINT)
    found["title"] = f"Inverter {serial}"                          # the glue may add the entry's title and ids
    found["entry"]["unique_id"] = serial
    found["writes"]["user_id"] = "abc123"
    text = json.dumps(diagnostics.redact(found, PRIVATE), ensure_ascii=False)
    assert serial not in text and f"…{serial[-4:]}" in text and "abc123" not in text and "user_id" not in text
    redacted = diagnostics.redact(found, PRIVATE)
    assert redacted["title"] == f"Inverter …{serial[-4:]}"
    held = profile.identity.fields[SERIAL].block
    assert redacted["raw"][held] == "**REDACTED**" and ascii_text(words(profile, fixture_regs(fixture))[held]) == serial
    other = next(b for b in profile.blocks if b.key != held)
    assert redacted["raw"][other.key] == words(profile, fixture_regs(fixture))[other.key]
    if link is None:
        assert redacted["entry"]["data"]["port"] == "/dev/serial/…-port0"
    else:
        assert redacted["entry"]["data"]["host"] == "**REDACTED**" and "gateway.home.example" not in text


@pytest.mark.parametrize(("port", "shown"), [
    ("/dev/ttyUSB0", "/dev/ttyUSB0"), ("/dev/ttyAMA10", "/dev/ttyAMA10"), (BY_ID, "/dev/serial/…-port0"),
    ("/dev/serial/by-path/pci-0000:00:14.0-usb-0:2:1.0-port0", "/dev/serial/…-port0"),
    ("socket://192.168.1.20:8899", "socket://**REDACTED**"), ("esphome://proxy.local:6053/serial", "esphome://**REDACTED**"),
    ("COM3", "**REDACTED**"), ("/dev/ttyACM", "**REDACTED**")])
def test_the_port_policy(port: str, shown: str) -> None:
    """A tty keeps its name, a /dev/serial link its first 12 and last 6 characters, a URL its scheme only."""
    assert diagnostics.redact({"port": port}, PRIVATE) == {"port": shown}


def test_redaction_is_idempotent_and_leaves_other_values() -> None:
    """Redacting twice changes nothing; numbers, slugs and other keys stay; lists of serial records are walked."""
    obj = {"identity": {"serial": "AB12345678", "model_code": 7}, "unique_id": "AB12345678", "host": "h.local",
           "port": BY_ID, "events": [{"user_id": "u1", "by": "admin", "setting": "soc_cutoff"}],
           "note": "file settings-AB12345678.json", "tcp_port": 8899, "values": (1, 2.5, None, True)}
    once = diagnostics.redact(obj, PRIVATE)
    assert once == {"identity": {"serial": "…5678", "model_code": 7}, "unique_id": "…5678", "host": "**REDACTED**",
                    "port": "/dev/serial/…-port0", "events": [{"by": "admin", "setting": "soc_cutoff"}],
                    "note": "file settings-…5678.json", "tcp_port": 8899, "values": [1, 2.5, None, True]}
    assert diagnostics.redact(once, PRIVATE) == once
    assert obj["identity"]["serial"] == "AB12345678"               # the input is not changed


def test_mask_serial() -> None:
    """`…` and the last 4 characters."""
    assert diagnostics.mask_serial("99000000001234") == "…1234" and diagnostics.mask_serial("AB") == "…AB"


def test_the_raw_dump_shows_replies_refusals_and_the_serial_s_block_blanked(shipped: dict[str, Profile]) -> None:
    """A reply as it came, a refusal as `exception[_NN]`, the serial's block `**REDACTED**` whatever it replied."""
    profile = shipped["anl_4200t_24l_w"]
    held = profile.identity.fields[SERIAL].block
    reply = TxOk("live", ReadRegisters(201, 2), (1, 2), START, 0.0)
    refused = [TxFailed(key, ReadRegisters(0, 1), LinkError.REJECTED, code, START, 0.0) for key, code in
               (("config", 2), ("live", None))]
    assert diagnostics.dump_entry(profile, reply) == (1, 2)
    assert [diagnostics.dump_entry(profile, r) for r in refused] == ["exception_02", "exception"]
    assert diagnostics.dump_entry(profile, replace(reply, key=held)) == "**REDACTED**"
    assert diagnostics.dump_entry(profile, replace(refused[0], key=held)) == "exception_02"
