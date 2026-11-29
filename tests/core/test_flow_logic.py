"""The flow decisions (DEVELOPING §4.6, §10.1): the diagnosis catalogue, `no_reply` and the probe outcome."""
from __future__ import annotations

from itertools import product
from pathlib import Path
from types import MappingProxyType

import pytest

from tests.support.transports import MODBUS_TCP, RTU_OVER_TCP, SERIAL
from custom_components.hybrid_inverter.extensions import TRANSPORTS
from custom_components.hybrid_inverter.extensions import EXTENSIONS
from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import flow
from custom_components.hybrid_inverter.core.effects import TxFailed, TxOk
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.core.profile import Catalogue
from custom_components.hybrid_inverter.core.state import Identity, IdentityReading, ReadingKind
from custom_components.hybrid_inverter.core.types import FlowError, LinkError, SupportLevel, SupportReason
from custom_components.hybrid_inverter.shell import catalogue_files
from tests.support.builders import START

PROFILES = Path(__file__).resolve().parents[2] / "custom_components" / "hybrid_inverter" / "profiles"
SMG, CVTE = "smg_classic_v1", "cvte_3ku_v1"
READ = ReadRegisters(186, 12)
MODEL_2 = Identity("SN00000002", MappingProxyType({"model_code": 13569, "variant": 1, "rated_power_w": 4200}))
VARIANT_2 = Identity("SN00000003", MappingProxyType({"model_code": 1, "variant": 2, "rated_power_w": 4200}))
CVTE_6K5 = Identity("Z0000Z00000004", MappingProxyType({"model_code": 0, "variant": 0}))


@pytest.fixture(scope="module")
def catalogue() -> Catalogue:
    """The shipped catalogue."""
    return catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PROFILES), EXTENSIONS)


def ok(key: str = "id_serial") -> TxOk:
    """A read that got its reply."""
    return TxOk(key, READ, (0,) * 12, START, 0.1)


def failed(error: LinkError, code: int | None = None, key: str = "id_serial") -> TxFailed:
    """A read that failed."""
    return TxFailed(key, READ, error, code, START, 1.5)


def valid(identity: Identity) -> IdentityReading:
    """A VALID reading of an identity."""
    return IdentityReading(ReadingKind.VALID, identity)


EMPTY = IdentityReading(ReadingKind.EMPTY, None)
IMPLAUSIBLE = IdentityReading(ReadingKind.IMPLAUSIBLE, None)


# ---------------------------------------------------------------- the diagnosis catalogue (DEVELOPING §10.1)

def test_each_transport_s_diagnosis_is_total() -> None:
    """Every LinkError on every transport, with or without a frame seen, has a flow error the transport knows."""
    shared = {str(error) for error in FlowError}
    for error, transport, seen in product(LinkError, TRANSPORTS.values(), (False, True)):
        assert transport.diagnose(error, frame_seen=seen) in transport.errors | shared


@pytest.mark.parametrize(("error", "seen", "serial", "tcp"), [
    (LinkError.TIMEOUT, False, "no_modbus_serial", "no_modbus_tcp"),
    (LinkError.PROTOCOL, False, "no_modbus_serial", "no_modbus_tcp"),
    (LinkError.IMPLAUSIBLE, False, "no_modbus_serial", "no_modbus_tcp"),
    (LinkError.TIMEOUT, True, "no_answer_serial", "no_answer_tcp"),
    (LinkError.PROTOCOL, True, "garbled_serial", "garbled_tcp"),
    (LinkError.IMPLAUSIBLE, True, "garbled_serial", "garbled_tcp"),
    (LinkError.CONNECTION, False, "cannot_connect_serial", "cannot_connect_tcp"),
    (LinkError.CLOSED, True, "cannot_connect_serial", "cannot_connect_tcp"),
    (LinkError.PORT_MISSING, False, "port_missing", "cannot_connect_tcp"),
    (LinkError.PORT_ACCESS, False, "port_access", "cannot_connect_tcp"),
    (LinkError.PORT_BUSY, False, "port_busy", "port_busy"),
    (LinkError.CONFLICT, True, "link_settings_conflict", "link_settings_conflict"),
    (LinkError.REJECTED, True, "device_exception", "device_exception"),
    (LinkError.UNKNOWN, False, "unknown", "unknown")])
def test_the_diagnosis_catalogue(error: LinkError, seen: bool, serial: str, tcp: str) -> None:
    """The serial and TCP texts of each condition; no frame from any family makes a silent failure no_modbus_*."""
    assert SERIAL.diagnose(error, frame_seen=seen) == serial
    for transport in (RTU_OVER_TCP.kind, MODBUS_TCP.kind):
        assert TRANSPORTS[transport].diagnose(error, frame_seen=seen) == tcp


def test_no_reply() -> None:
    """True only without a reply or an exception reply, every failure a timeout, garbage or implausible."""
    assert flow.no_reply((failed(LinkError.TIMEOUT), failed(LinkError.PROTOCOL),
                                  failed(LinkError.IMPLAUSIBLE)))
    assert flow.no_reply(())
    assert not flow.no_reply((failed(LinkError.TIMEOUT), ok()))
    assert not flow.no_reply((failed(LinkError.TIMEOUT), failed(LinkError.REJECTED, 2)))
    for other in set(LinkError) - {LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE}:
        assert not flow.no_reply((failed(LinkError.TIMEOUT), failed(other))), other


# ---------------------------------------------------------------- probe_outcome

def test_the_first_valid_family_wins(catalogue: Catalogue) -> None:
    """A VALID reading resolves in its family; a later family is not looked at, an earlier unusable one is passed."""
    smg = (SMG, (ok(), ok()), valid(MODEL_2))
    cvte = (CVTE, (ok(),), valid(CVTE_6K5))
    found = flow.probe_outcome([smg, cvte], catalogue, SERIAL.kind, frozenset())
    assert (found.kind, found.family_id, found.identity, found.error, found.code) == ("ok", SMG, MODEL_2, None, None)
    assert (found.resolution.support, found.resolution.reason, found.resolution.profile_id) == (
        SupportLevel.FULL, SupportReason.EXACT, "anj_4000w_24v_p1")
    later = flow.probe_outcome([(SMG, (ok(),), EMPTY), cvte], catalogue, SERIAL.kind, frozenset())
    assert (later.kind, later.family_id, later.resolution.support, later.resolution.profile_id) == (
        "ok", CVTE, SupportLevel.EXPERIMENTAL, "cvte_3ku_6k5")


def test_configured_comes_before_unsupported(catalogue: Catalogue) -> None:
    """A serial another entry holds is `configured`, even when unsupported; else unsupported, with its resolution."""
    probe = [(SMG, (ok(),), valid(VARIANT_2))]
    configured = flow.probe_outcome(probe, catalogue, SERIAL.kind, frozenset({VARIANT_2.serial}))
    assert (configured.kind, configured.identity) == ("configured", VARIANT_2)
    unsupported = flow.probe_outcome(probe, catalogue, SERIAL.kind, frozenset({"OTHER"}))
    assert (unsupported.kind, unsupported.resolution.support, unsupported.resolution.reason) == (
        "unsupported", SupportLevel.UNSUPPORTED, SupportReason.DIFFERENT_ENUMS)
    assert flow.probe_outcome([(SMG, (ok(),), valid(MODEL_2))], catalogue, SERIAL.kind,
                              frozenset({MODEL_2.serial})).kind == "configured"


def test_reconfigure_is_never_configured(catalogue: Catalogue) -> None:
    """With no configured serials (Reconfigure compares the serial itself) the outcome is never `configured`."""
    for identity in (MODEL_2, VARIANT_2, CVTE_6K5):
        family = CVTE if identity is CVTE_6K5 else SMG
        assert flow.probe_outcome([(family, (ok(),), valid(identity))], catalogue, MODBUS_TCP.kind,
                                  frozenset()).kind != "configured"


def test_identity_empty_over_device_exception_over_transport_errors(catalogue: Catalogue) -> None:
    """Without a VALID reading the most specific error wins."""
    def outcome(*families):
        return flow.probe_outcome(list(families), catalogue, SERIAL.kind, frozenset({"SN1"}))

    empty = outcome((SMG, (failed(LinkError.TIMEOUT),), None), (CVTE, (ok(), ok()), IMPLAUSIBLE))
    assert (empty.kind, empty.error, empty.family_id, empty.identity) == (
        "identity_unusable", FlowError.IDENTITY_EMPTY, CVTE, None)
    rejected = outcome((SMG, (failed(LinkError.TIMEOUT),), None), (CVTE, (failed(LinkError.REJECTED, 2),), None))
    assert (rejected.kind, rejected.error, rejected.code) == ("failed", FlowError.DEVICE_EXCEPTION, 2)
    busy = outcome((SMG, (ok(), failed(LinkError.REJECTED, 6)), None), (CVTE, (failed(LinkError.TIMEOUT),), None))
    assert (busy.error, busy.code) == (FlowError.DEVICE_EXCEPTION, 6)
    both = outcome((SMG, (ok(), ok()), EMPTY), (CVTE, (failed(LinkError.REJECTED, 1),), None))
    assert both.error == FlowError.IDENTITY_EMPTY


@pytest.mark.parametrize(("transport", "wanted"), [(SERIAL.kind, "no_modbus_serial"),
                                                   (RTU_OVER_TCP.kind, "no_modbus_tcp")])
def test_no_frame_from_any_family_is_no_modbus(catalogue: Catalogue, transport: str, wanted: str) -> None:
    """Silence or garbage from every family: no Modbus frame at all (DEVELOPING §10.1 names a text protocol)."""
    probe = [(SMG, (failed(LinkError.TIMEOUT),), None), (CVTE, (failed(LinkError.PROTOCOL),), None)]
    found = flow.probe_outcome(probe, catalogue, TRANSPORTS[transport], frozenset())
    assert (found.kind, found.error, found.identity, found.resolution) == ("failed", wanted, None, None)


def test_transport_errors_after_a_frame(catalogue: Catalogue) -> None:
    """A reply earlier in the probe makes a later timeout `no_answer`; a port that does not open says so."""
    def error(transport: str, *families) -> str | None:
        return flow.probe_outcome(list(families), catalogue, TRANSPORTS[transport], frozenset()).error

    partial = (SMG, (ok("id_model"), failed(LinkError.TIMEOUT)), None)
    assert error(SERIAL.kind, partial, (CVTE, (failed(LinkError.TIMEOUT),), None)) == \
        "no_answer_serial"
    assert error(MODBUS_TCP.kind, partial) == "no_answer_tcp"
    assert error(SERIAL.kind, (SMG, (failed(LinkError.CONNECTION),), None)) == "cannot_connect_serial"
    assert error(SERIAL.kind, (SMG, (failed(LinkError.PORT_BUSY),), None),
                 (CVTE, (failed(LinkError.PORT_BUSY),), None)) == "port_busy"
    assert error(RTU_OVER_TCP.kind, (SMG, (failed(LinkError.CONNECTION),), None)) == \
        "cannot_connect_tcp"
    assert error(SERIAL.kind, (SMG, (failed(LinkError.TIMEOUT),), None),
                 (CVTE, (failed(LinkError.CONNECTION),), None)) == "no_answer_serial"


def test_nothing_probed_is_unknown(catalogue: Catalogue) -> None:
    """No family supports the transport: an unknown failure, never a guess."""
    found = flow.probe_outcome([], catalogue, SERIAL.kind, frozenset())
    assert (found.kind, found.error) == ("failed", FlowError.UNKNOWN)
