"""The entry data and the runtime context (DEVELOPING §7.3, §10.4): parse, store, timing and the shared-bus prefill."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.extensions import TRANSPORTS
from custom_components.hybrid_inverter.core.transport import Link
from custom_components.hybrid_inverter.transports.ha_modbus import ModbusTcpLink, RtuOverTcpLink, SerialLink
from tests.support.transports import MODBUS_TCP as MODBUS_TCP_TRANSPORT, RTU_OVER_TCP, SERIAL
from custom_components.hybrid_inverter.extensions import ENGINES
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import entry
from custom_components.hybrid_inverter.core.options import effective
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import EntryView, Identity, InstallFacts
from custom_components.hybrid_inverter.core.types import SupportLevel
from custom_components.hybrid_inverter.shell import catalogue_files

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
SERIAL_LINK = SerialLink(1, port="/dev/serial/by-id/usb-adapter-if00", baudrate=9600,
                       parity="E", stopbits=1)
GATEWAY = RtuOverTcpLink(3, host="gateway.local", tcp_port=8899)
MODBUS_TCP = ModbusTcpLink(255, host="10.0.0.9", tcp_port=502)
IDENTITY = Identity("SN00000001", MappingProxyType({"model_code": 13569, "variant": 1, "rated_power_w": 4200}))
KYIV = timezone(timedelta(hours=2))


@pytest.fixture(scope="module")
def shipped() -> dict[str, Profile]:
    """Every shipped model and family view, by id."""
    catalogue = catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PROFILES), EXTENSIONS)
    return {**catalogue.families, **catalogue.models}


def data_of(link: Link = SERIAL_LINK, **over: Any) -> dict[str, Any]:
    """Entry data of a Model 2 entry on `link`, with some keys replaced (None deletes)."""
    found = entry.entry_data(link, TRANSPORTS[link.transport], IDENTITY, "smg_classic_v1", "anj_4000w_24v_p1",
                             InstallFacts(has_pv=True))
    found.update(over)
    return {key: value for key, value in found.items() if value is not None or key == "profile_id"}


@pytest.mark.parametrize("link", [SERIAL_LINK, GATEWAY, MODBUS_TCP], ids=lambda link: str(link.transport))
def test_entry_data_round_trips(link: Link) -> None:
    """entry_data and parse_entry are inverse for every transport."""
    view = entry.parse_entry(data_of(link), IDENTITY.serial, TRANSPORTS)
    assert view == EntryView(IDENTITY.serial, link, "smg_classic_v1", "anj_4000w_24v_p1", IDENTITY,
                             InstallFacts(has_pv=True))


def test_entry_data_holds_each_transport_s_keys_only() -> None:
    """A serial entry stores its line settings and no host; a TCP entry its host and port and no line settings."""
    serial_keys = {"port", "baudrate", "bytesize", "parity", "stopbits"}
    tcp_keys = {"host", "tcp_port"}
    common = {"transport", "device_id", "family_id", "profile_id", "identity", "has_pv"}
    assert set(data_of(SERIAL_LINK)) == common | serial_keys
    assert set(data_of(GATEWAY)) == set(data_of(MODBUS_TCP)) == common | tcp_keys
    assert data_of(SERIAL_LINK)["parity"] == "E" and data_of(GATEWAY)["transport"] == "rtu_over_tcp"


def test_the_identity_is_stored_whole_and_split_back() -> None:
    """data["identity"] holds every field with the family's names, the serial included; fields never repeat it."""
    stored = data_of()["identity"]
    assert stored == {"serial": "SN00000001", "model_code": 13569, "variant": 1, "rated_power_w": 4200}
    view = entry.parse_entry(data_of(), "SN00000001", TRANSPORTS)
    assert view.identity.serial == "SN00000001" and "serial" not in view.identity.fields
    assert dict(view.identity.fields) == {"model_code": 13569, "variant": 1, "rated_power_w": 4200}
    cvte = entry.entry_data(GATEWAY, RTU_OVER_TCP, Identity("Z0000Z0001", MappingProxyType({"model_code": 0,
                                                                                         "variant": 0})),
                            "cvte_3ku_v1", "cvte_3ku_6k5", InstallFacts(has_pv=False))
    assert cvte["identity"] == {"serial": "Z0000Z0001", "model_code": 0, "variant": 0}


def test_unknown_keys_are_ignored_and_a_diagnostics_entry_has_no_profile() -> None:
    """Extra keys change nothing; a null profile_id is an entry added for diagnostics."""
    assert entry.parse_entry(data_of(extra="x", another=1), "SN00000001", TRANSPORTS) == entry.parse_entry(data_of(),
                                                                                                "SN00000001", TRANSPORTS)
    assert entry.parse_entry(data_of(profile_id=None), "SN00000001", TRANSPORTS).profile_id is None


@pytest.mark.parametrize("missing", ["transport", "device_id", "family_id", "profile_id", "identity", "has_pv",
                                     "port", "baudrate", "bytesize", "parity", "stopbits"])
def test_a_missing_required_key_raises(missing: str) -> None:
    """Every key the transport needs is required."""
    data = data_of()
    del data[missing]
    with pytest.raises(entry.EntryError):
        entry.parse_entry(data, "SN00000001", TRANSPORTS)


@pytest.mark.parametrize("missing", ["host", "tcp_port"])
def test_a_tcp_entry_needs_its_host_and_port(missing: str) -> None:
    """A gateway entry without its host or port is bad data."""
    data = data_of(GATEWAY)
    del data[missing]
    with pytest.raises(entry.EntryError):
        entry.parse_entry(data, "SN00000001", TRANSPORTS)


@pytest.mark.parametrize("bad", [
    {"device_id": 0}, {"device_id": 248}, {"device_id": True}, {"device_id": "1"}, {"transport": "usb"},
    {"parity": "X"}, {"port": ""}, {"family_id": 7}, {"profile_id": ""}, {"has_pv": 1}, {"identity": "SN1"},
    {"identity": {"model_code": 1}}, {"identity": {"serial": "SN1", "variant": [1]}}, {"stopbits": 3},
    {"baudrate": -9600},
])
def test_bad_values_raise(bad: dict[str, Any]) -> None:
    """Wrong types and ranges are refused: unit id 0 (broadcast), an RTU unit above 247, a bool as an int."""
    with pytest.raises(entry.EntryError):
        entry.parse_entry(data_of(**bad), "SN00000001", TRANSPORTS)


def test_link_defaults_are_the_fields_the_families_agree_on(shipped: dict[str, Profile]) -> None:
    """The transport forms prefill what every family offering the transport declares; a field they differ on is
    left for the owner to type."""
    families = [shipped["smg_classic_v1"], shipped["cvte_3ku_v1"]]
    assert SERIAL.defaults(families) == {"baudrate": 9600, "bytesize": 8, "parity": "none", "stopbits": 1,
                                         "device_id": 1}
    assert RTU_OVER_TCP.defaults(families) == {"tcp_port": 8899, "device_id": 1}
    assert MODBUS_TCP_TRANSPORT.defaults(families) == {"tcp_port": 502, "device_id": 1}
    faster = replace(families[1], link=replace(families[1].link, values={**families[1].link.values, "baudrate": 19_200}))
    assert SERIAL.defaults([families[0], faster]) == {"bytesize": 8, "parity": "none", "stopbits": 1, "device_id": 1}
    serial_only = replace(families[1], transports=frozenset({SERIAL.kind}), link=replace(families[1].link, ports={}))
    assert MODBUS_TCP_TRANSPORT.defaults([serial_only]) == {}


def test_unit_ids_per_transport() -> None:
    """Modbus TCP takes unit ids up to 255, RTU links up to 247; 0 never."""
    assert entry.parse_entry(data_of(MODBUS_TCP), "SN00000001", TRANSPORTS).link.device_id == 255
    with pytest.raises(entry.EntryError):
        entry.parse_entry(data_of(GATEWAY, device_id=255), "SN00000001", TRANSPORTS)
    with pytest.raises(entry.EntryError):
        entry.parse_entry(data_of(MODBUS_TCP, device_id=0), "SN00000001", TRANSPORTS)


# ---------------------------------------------------------------- timing (DEVELOPING §7.3, §9.3)

# family -> transport -> (link timeout, poll budget, write budget, max gap at a 5 s live interval), by the formulas
# of DEVELOPING §7.3 (the CVTE RTU-over-TCP gap is 5 + 6 + 12 + 1.5 = 24.5 s). An SMG write pre-reads two blocks (the
# live block its fault-mode rule judges, then its own), so its write budget holds three link timeouts. On Modbus TCP
# both budgets also hold the 10 s the connection may take to open the socket.
TIMING = {
    "anj_4000w_24v_p1": {SERIAL.kind: (1.5, 4.0, 9.5, 20.0), RTU_OVER_TCP.kind: (2.5, 5.0, 12.5, 24.0),
                         MODBUS_TCP_TRANSPORT.kind: (2.5, 15.0, 22.5, 44.0)},
    "cvte_3ku_6k5": {SERIAL.kind: (2.0, 5.0, 10.0, 21.5), RTU_OVER_TCP.kind: (3.0, 6.0, 12.0, 24.5),
                     MODBUS_TCP_TRANSPORT.kind: (3.0, 16.0, 22.0, 44.5)},
}
GAPS = {"anj_4000w_24v_p1": {30: 45.0, 60: 75.0}, "cvte_3ku_6k5": {30: 46.5, 60: 76.5}}   # serial, DEVELOPING §9.3


def _ctx(profile: Profile, link: Link, *, live_s: int = 5, timing: tuple[float, float] | None = None):
    view = EntryView("SN00000001", link, profile.family_id, profile.id, IDENTITY, InstallFacts(has_pv=True))
    stored = {"live_interval_s": live_s}
    return entry.make_ctx(profile, ENGINES[profile.engine], SupportLevel.FULL, view,
                          effective(stored, profile), timing or entry.link_timing(profile, link.transport), KYIV,
                          TRANSPORTS[link.transport])


@pytest.mark.parametrize("profile_id", sorted(TIMING))
def test_make_ctx_gives_the_timing_table(shipped: dict[str, Profile], profile_id: str) -> None:
    """The link timeout, quiet gap, poll and write budgets and the integration gap of DEVELOPING §7.3 and §9.3."""
    profile = shipped[profile_id]
    links = {SERIAL.kind: SERIAL_LINK, RTU_OVER_TCP.kind: GATEWAY, MODBUS_TCP_TRANSPORT.kind: MODBUS_TCP}
    for transport, (timeout, poll, write, gap) in TIMING[profile_id].items():
        ctx = _ctx(profile, links[transport])
        assert (ctx.link_timeout_s, ctx.quiet_s, ctx.poll_budget_s, ctx.write_budget_s, ctx.max_gap_s) == \
            pytest.approx((timeout, timeout, poll, write, gap)), transport
        assert profile.timing.verify_deadline_s >= ctx.quiet_s + ctx.link_timeout_s            # V12
    for live_s, gap in GAPS[profile_id].items():
        assert _ctx(profile, SERIAL_LINK, live_s=live_s).max_gap_s == pytest.approx(gap)


def test_make_ctx_carries_the_entry_the_tz_and_the_endpoint_timing(shipped: dict[str, Profile]) -> None:
    """The serial is the entry's unique id; the tz is the one given; a shared endpoint's timing wins (V11)."""
    profile = shipped["anj_4000w_24v_p1"]
    ctx = _ctx(profile, GATEWAY)
    assert (ctx.serial, ctx.tz, ctx.support) == ("SN00000001", KYIV, SupportLevel.FULL)
    assert ctx.engine is ENGINES["modbus_blocks"]
    shared = _ctx(profile, SERIAL_LINK, timing=(2.0, 0.25))           # another family holds the endpoint
    assert (shared.link_timeout_s, shared.quiet_s, shared.poll_budget_s, shared.write_budget_s) == pytest.approx(
        (2.0, 2.0, 4.5, 11.0))


def test_link_timing_is_the_family_s(shipped: dict[str, Profile]) -> None:
    """(response timeout + the transport's allowance, the message spacing)."""
    smg, cvte = shipped["anl_4200t_24l_w"], shipped["cvte_3ku_v1"]
    assert entry.link_timing(smg, SERIAL.kind) == (1.5, 0.15)
    assert entry.link_timing(smg, MODBUS_TCP_TRANSPORT.kind) == (2.5, 0.15)
    assert entry.link_timing(cvte, RTU_OVER_TCP.kind) == (3.0, 0.25)


def test_prefill_gives_the_line_settings_of_a_shared_bus() -> None:
    """A serial link on a port another entry uses takes that entry's line settings, its own port and unit id kept;
    nothing for another port or a gateway."""
    others = (GATEWAY, SERIAL_LINK)
    assert SERIAL.prefill(replace(SERIAL_LINK, baudrate=19_200, device_id=4), others) == replace(SERIAL_LINK,
                                                                                                device_id=4)
    assert SERIAL.prefill(replace(SERIAL_LINK, port="/dev/ttyUSB1"), others) is None
    assert RTU_OVER_TCP.prefill(GATEWAY, others) is None
