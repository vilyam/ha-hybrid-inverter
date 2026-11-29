"""The decisions of the config and reconfigure flows (DEVELOPING §4.6, §10.1): what a probe found, and how to say it.

The glue runs the probe's I/O, family by family in probe order, reads only; these functions decide on its results.
The diagnosis is vendor-neutral, because it is made before the inverter is identified, and it is the most specific
one the results allow: an unusable identity over an exception reply over a transport error, which the transport
names (Transport.diagnose).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .effects import TxFailed, TxResult
from .identity import Resolution, resolve
from .profile import Catalogue
from .state import Identity, IdentityReading, ReadingKind
from .types import FlowError, LinkError, SupportLevel

if TYPE_CHECKING:
    from .transport import Transport

# no frame came back: the bytes, if any, were no reply of any probed family
_SILENT = frozenset({LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE})


def no_reply(results: tuple[TxResult, ...]) -> bool:
    """True when no reply and no refusal arrived and every failure was a timeout, garbage or implausible."""
    return all(isinstance(r, TxFailed) and r.error in _SILENT for r in results)


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """What a probe found; `code` is the exception code behind `device_exception`."""

    kind: Literal["failed", "identity_unusable", "unsupported", "configured", "ok"]
    error: str | None                          # a flow error key: a FlowError, or the transport's own
    code: int | None
    identity: Identity | None
    resolution: Resolution | None
    family_id: str | None


def _found(family_id: str, identity: Identity, catalogue: Catalogue,
           configured_serials: frozenset[str]) -> ProbeOutcome:
    """A valid identity: configured before unsupported, else a usable profile."""
    resolution = resolve(identity, catalogue, family_id)
    if identity.serial in configured_serials:
        kind: Literal["unsupported", "configured", "ok"] = "configured"
    else:
        kind = "unsupported" if resolution.support == SupportLevel.UNSUPPORTED else "ok"
    return ProbeOutcome(kind, None, None, identity, resolution, family_id)


def probe_outcome(per_family: Sequence[tuple[str, tuple[TxResult, ...], IdentityReading | None]],
                  catalogue: Catalogue, transport: Transport,
                  configured_serials: frozenset[str]) -> ProbeOutcome:
    """Decide a probe: the first VALID family wins; else identity_empty, device_exception, a transport error."""
    for family_id, _, reading in per_family:
        if reading is not None and reading.kind == ReadingKind.VALID and reading.identity is not None:
            return _found(family_id, reading.identity, catalogue, configured_serials)
    unusable = next((family_id for family_id, _, reading in per_family if reading is not None), None)
    if unusable is not None:                      # every reading was EMPTY or IMPLAUSIBLE
        return ProbeOutcome("identity_unusable", FlowError.IDENTITY_EMPTY, None, None, None, unusable)
    results = tuple(r for _, family, _ in per_family for r in family)
    failures = [r for r in results if isinstance(r, TxFailed)]
    rejected = next((r for r in failures if r.error == LinkError.REJECTED), None)
    if rejected is not None:
        return ProbeOutcome("failed", FlowError.DEVICE_EXCEPTION, rejected.code, None, None, None)
    if not failures:                              # no family was tried
        return ProbeOutcome("failed", FlowError.UNKNOWN, None, None, None, None)
    error = transport.diagnose(failures[0].error, frame_seen=not no_reply(results))
    return ProbeOutcome("failed", error, None, None, None, None)
