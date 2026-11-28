"""The flow decisions (DEVELOPING §4.6, §10.1): the diagnosis catalogue, `no_modbus_answer` and the probe outcome."""
from __future__ import annotations

from itertools import product
from pathlib import Path
from types import MappingProxyType

import pytest

from custom_components.hybrid_inverter.core import catalogue as catalogue_module
from custom_components.hybrid_inverter.core import flow
from custom_components.hybrid_inverter.core.effects import ReadRegisters, TxFailed, TxOk
from custom_components.hybrid_inverter.core.profile import Catalogue
from custom_components.hybrid_inverter.core.state import Identity, IdentityReading, ReadingKind
from custom_components.hybrid_inverter.core.types import (FlowError, LinkError, SupportLevel,
                                                          SupportReason, TransportKind)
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
    return catalogue_module.build_catalogue(catalogue_files.read_profile_documents(PROFILES))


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

def test_diagnosis_key_is_total() -> None:
    """Every LinkError on every transport, with or without a frame seen, has a flow error."""
    for error, transport, seen in product(LinkError, TransportKind, (False, True)):
        assert isinstance(flow.diagnosis_key(error, transport, frame_seen=seen), FlowError)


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
    assert flow.diagnosis_key(error, TransportKind.SERIAL, frame_seen=seen) == serial
    for transport in (TransportKind.RTU_OVER_TCP, TransportKind.MODBUS_TCP):
        assert flow.diagnosis_key(error, transport, frame_seen=seen) == tcp


def test_no_modbus_answer() -> None:
    """True only without a reply or an exception reply, every failure a timeout, garbage or implausible."""
    assert flow.no_modbus_answer((failed(LinkError.TIMEOUT), failed(LinkError.PROTOCOL),
                                  failed(LinkError.IMPLAUSIBLE)))
    assert flow.no_modbus_answer(())
    assert not flow.no_modbus_answer((failed(LinkError.TIMEOUT), ok()))
    assert not flow.no_modbus_answer((failed(LinkError.TIMEOUT), failed(LinkError.REJECTED, 2)))
    for other in set(LinkError) - {LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE}:
        assert not flow.no_modbus_answer((failed(LinkError.TIMEOUT), failed(other))), other


# ---------------------------------------------------------------- probe_outcome

def test_the_first_valid_family_wins(catalogue: Catalogue) -> None:
    """A VALID reading resolves in its family; a later family is not looked at, an earlier unusable one is passed."""
    smg = (SMG, (ok(), ok()), valid(MODEL_2))
    cvte = (CVTE, (ok(),), valid(CVTE_6K5))
    found = flow.probe_outcome([smg, cvte], catalogue, TransportKind.SERIAL, frozenset())
    assert (found.kind, found.family_id, found.identity, found.error, found.code) == ("ok", SMG, MODEL_2, None, None)
    assert (found.resolution.support, found.resolution.reason, found.resolution.profile_id) == (
        SupportLevel.FULL, SupportReason.EXACT, "anj_4000w_24v_p1")
    later = flow.probe_outcome([(SMG, (ok(),), EMPTY), cvte], catalogue, TransportKind.SERIAL, frozenset())
    assert (later.kind, later.family_id, later.resolution.support, later.resolution.profile_id) == (
        "ok", CVTE, SupportLevel.EXPERIMENTAL, "cvte_3ku_6k5")


def test_configured_comes_before_unsupported(catalogue: Catalogue) -> None:
    """A serial another entry holds is `configured`, even when unsupported; else unsupported, with its resolution."""
    probe = [(SMG, (ok(),), valid(VARIANT_2))]
    configured = flow.probe_outcome(probe, catalogue, TransportKind.SERIAL, frozenset({VARIANT_2.serial}))
    assert (configured.kind, configured.identity) == ("configured", VARIANT_2)
    unsupported = flow.probe_outcome(probe, catalogue, TransportKind.SERIAL, frozenset({"OTHER"}))
    assert (unsupported.kind, unsupported.resolution.support, unsupported.resolution.reason) == (
        "unsupported", SupportLevel.UNSUPPORTED, SupportReason.DIFFERENT_ENUMS)
    assert flow.probe_outcome([(SMG, (ok(),), valid(MODEL_2))], catalogue, TransportKind.SERIAL,
                              frozenset({MODEL_2.serial})).kind == "configured"


def test_reconfigure_is_never_configured(catalogue: Catalogue) -> None:
    """With no configured serials (Reconfigure compares the serial itself) the outcome is never `configured`."""
    for identity in (MODEL_2, VARIANT_2, CVTE_6K5):
        family = CVTE if identity is CVTE_6K5 else SMG
        assert flow.probe_outcome([(family, (ok(),), valid(identity))], catalogue, TransportKind.MODBUS_TCP,
                                  frozenset()).kind != "configured"


def test_identity_empty_over_device_exception_over_transport_errors(catalogue: Catalogue) -> None:
    """Without a VALID reading the most specific error wins."""
    def outcome(*families):
        return flow.probe_outcome(list(families), catalogue, TransportKind.SERIAL, frozenset({"SN1"}))

    empty = outcome((SMG, (failed(LinkError.TIMEOUT),), None), (CVTE, (ok(), ok()), IMPLAUSIBLE))
    assert (empty.kind, empty.error, empty.family_id, empty.identity) == (
        "identity_unusable", FlowError.IDENTITY_EMPTY, CVTE, None)
    rejected = outcome((SMG, (failed(LinkError.TIMEOUT),), None), (CVTE, (failed(LinkError.REJECTED, 2),), None))
    assert (rejected.kind, rejected.error, rejected.code) == ("failed", FlowError.DEVICE_EXCEPTION, 2)
    busy = outcome((SMG, (ok(), failed(LinkError.REJECTED, 6)), None), (CVTE, (failed(LinkError.TIMEOUT),), None))
    assert (busy.error, busy.code) == (FlowError.DEVICE_EXCEPTION, 6)
    both = outcome((SMG, (ok(), ok()), EMPTY), (CVTE, (failed(LinkError.REJECTED, 1),), None))
    assert both.error == FlowError.IDENTITY_EMPTY


@pytest.mark.parametrize(("transport", "wanted"), [(TransportKind.SERIAL, FlowError.NO_MODBUS_SERIAL),
                                                   (TransportKind.RTU_OVER_TCP, FlowError.NO_MODBUS_TCP)])
def test_no_frame_from_any_family_is_no_modbus(catalogue: Catalogue, transport: TransportKind,
                                               wanted: FlowError) -> None:
    """Silence or garbage from every family: no Modbus frame at all (DEVELOPING §10.1 names a text protocol)."""
    probe = [(SMG, (failed(LinkError.TIMEOUT),), None), (CVTE, (failed(LinkError.PROTOCOL),), None)]
    found = flow.probe_outcome(probe, catalogue, transport, frozenset())
    assert (found.kind, found.error, found.identity, found.resolution) == ("failed", wanted, None, None)


def test_transport_errors_after_a_frame(catalogue: Catalogue) -> None:
    """A reply earlier in the probe makes a later timeout `no_answer`; a port that does not open says so."""
    def error(transport: TransportKind, *families) -> FlowError | None:
        return flow.probe_outcome(list(families), catalogue, transport, frozenset()).error

    partial = (SMG, (ok("id_model"), failed(LinkError.TIMEOUT)), None)
    assert error(TransportKind.SERIAL, partial, (CVTE, (failed(LinkError.TIMEOUT),), None)) == \
        FlowError.NO_ANSWER_SERIAL
    assert error(TransportKind.MODBUS_TCP, partial) == FlowError.NO_ANSWER_TCP
    assert error(TransportKind.SERIAL, (SMG, (failed(LinkError.CONNECTION),), None)) == FlowError.CANNOT_CONNECT_SERIAL
    assert error(TransportKind.SERIAL, (SMG, (failed(LinkError.PORT_BUSY),), None),
                 (CVTE, (failed(LinkError.PORT_BUSY),), None)) == FlowError.PORT_BUSY
    assert error(TransportKind.RTU_OVER_TCP, (SMG, (failed(LinkError.CONNECTION),), None)) == \
        FlowError.CANNOT_CONNECT_TCP
    assert error(TransportKind.SERIAL, (SMG, (failed(LinkError.TIMEOUT),), None),
                 (CVTE, (failed(LinkError.CONNECTION),), None)) == FlowError.NO_ANSWER_SERIAL


def test_nothing_probed_is_unknown(catalogue: Catalogue) -> None:
    """No family supports the transport: an unknown failure, never a guess."""
    found = flow.probe_outcome([], catalogue, TransportKind.SERIAL, frozenset())
    assert (found.kind, found.error) == ("failed", FlowError.UNKNOWN)
