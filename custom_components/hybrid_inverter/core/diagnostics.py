"""Diagnostics (DEVELOPING §13): every section of the downloaded file, and the one redaction policy.

`build_diagnostics` turns the runtime's values into plain JSON; an entry without a runtime gives its entry data and
stored identity only, with no I/O. `redact` is the one policy for diagnostics and for the repository fixtures
(tools/scrub.py): a serial shows its last 4 characters wherever it appears, a host is hidden, a serial port keeps
only what names no person or device, and user ids are dropped. It is idempotent, so redacting twice changes nothing.
"""
from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from enum import Enum
from typing import TYPE_CHECKING, Any

from .budget import writes_today
from .canon import SERIAL
from .effects import TxFailed
from .identity import resolve
from .keys import DATA_IDENTITY
from .profile import Catalogue, Profile
from .specs import block_fresh
from .state import Ctx, EntryView, RequestRecord, Snapshot
from .types import SupportReason

if TYPE_CHECKING:
    from .effects import TxResult
    from .issues import IssueSpec
    from .transport import Transport

_REDACTED = "**REDACTED**"
_MASK = "…"
_SERIAL_KEYS = frozenset({"serial", "unique_id"})
_DROPPED = frozenset({"user_id"})
_TTY = re.compile(r"^/dev/tty[A-Za-z]+[0-9]+$")
_BY_ID = "/dev/serial/"               # by-id and by-path links: the head and the tail stay, the device name goes
_HEAD, _TAIL = 12, 6


def mask_serial(serial: str) -> str:
    """The serial as diagnostics, issues and flows show it: `…` and its last 4 characters."""
    return _MASK + serial[-4:]


def _port(port: str) -> str:
    """A tty keeps its name; a /dev/serial/ link its first 12 and last 6 characters; a URL keeps its scheme."""
    if _TTY.match(port):
        return port
    if port.startswith(_BY_ID):
        return port if len(port) <= _HEAD + len(_MASK) + _TAIL else port[:_HEAD] + _MASK + port[-_TAIL:]
    scheme, found, _ = port.partition("://")
    return f"{scheme}://{_REDACTED}" if found else _REDACTED


def _serials(obj: Any, found: set[str]) -> set[str]:
    """Every serial the object holds under a serial key, to mask wherever else it appears."""
    if isinstance(obj, Mapping):
        for key, item in obj.items():
            if key in _SERIAL_KEYS and isinstance(item, str) and item and not item.startswith(_MASK):
                found.add(item)
            _serials(item, found)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _serials(item, found)
    return found


def _redacted(obj: Any, serials: list[str], private: Mapping[str, str]) -> Any:
    if isinstance(obj, Mapping):
        return {key: _field(key, item, serials, private) for key, item in obj.items() if key not in _DROPPED}
    if isinstance(obj, list | tuple):
        return [_redacted(item, serials, private) for item in obj]
    if isinstance(obj, str):
        for serial in serials:
            obj = obj.replace(serial, mask_serial(serial))
        return obj
    return obj


def _field(key: str, item: Any, serials: list[str], private: Mapping[str, str]) -> Any:
    if not isinstance(item, str):
        return _redacted(item, serials, private)
    if key in _SERIAL_KEYS:
        return item if item.startswith(_MASK) else mask_serial(item)
    if private.get(key) == "host":
        return _REDACTED
    if private.get(key) == "serial_port":
        return _port(item)
    return _redacted(item, serials, private)


def private_fields(transports: Iterable[Transport[Any]]) -> Mapping[str, str]:
    """The link fields diagnostics hide, by key: a host is redacted, a serial port keeps its device name."""
    return MappingProxyType({name: field.kind for transport in transports for name, field in transport.link.fields()
                             if field.address})


def redact(obj: Any, private: Mapping[str, str]) -> Any:
    """The object with every serial masked to its last 4 characters, the `private` link fields (`private_fields`)
    redacted, user ids dropped."""
    serials = sorted(_serials(obj, set()), key=len, reverse=True)       # a longer serial first, never a part of it
    return _redacted(obj, serials, private)


def plain(obj: Any) -> Any:
    """JSON values of dataclasses (the core's and the engines'), enums, mappings, sets and tuples."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {field.name: plain(getattr(obj, field.name)) for field in dataclasses.fields(obj)}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Mapping):
        return {str(key): plain(item) for key, item in obj.items()}
    if isinstance(obj, frozenset | set):
        return sorted(plain(item) for item in obj)
    if isinstance(obj, list | tuple):
        return [plain(item) for item in obj]
    return obj


def _reason(profile: Profile, view: EntryView | None) -> str | None:
    """Why the profile resolved as it did: `exact` for a model, else the family's fallback for the identity."""
    if profile.model_id is not None:
        return str(SupportReason.EXACT)
    if view is None:
        return None
    family_only = Catalogue({profile.id: profile}, {})
    return str(resolve(view.identity, family_only, profile.id).reason)


def _profile(ctx: Ctx, view: EntryView | None) -> dict[str, Any]:
    p = ctx.profile
    return {"id": p.id, "version": p.version, "digest": p.digest, "family_id": p.family_id, "support": str(ctx.support),
            "reason": _reason(p, view), "sources": plain(p.sources),
            "timing": {"link_timeout_s": ctx.link_timeout_s, "spacing_s": p.timing.message_spacing_s,
                       "quiet_s": ctx.quiet_s, "poll_budget_s": ctx.poll_budget_s,
                       "write_budget_s": ctx.write_budget_s, "max_gap_s": ctx.max_gap_s}}


def _age(snap: Snapshot, block: str | None) -> float | None:
    read = None if block is None else snap.state.blocks.get(block)
    return None if read is None or read.ok_mono is None else round(snap.at.mono - read.ok_mono, 1)


def _range_block(profile: Profile) -> str | None:
    """The block of the range setting that picks the grid window."""
    spec = profile.settings.get(profile.grid.range_setting or "")
    return None if spec is None else spec.block


def _blocks(snap: Snapshot, ctx: Ctx) -> dict[str, Any]:
    return {key: {"state": str(b.kind), "fresh": block_fresh(snap.state, key, snap.at, ctx), "failures": b.failures,
                  "last_error": plain(b.last_error), "age_s": _age(snap, key)}
            for key, b in snap.state.blocks.items()}


def _request(record: RequestRecord) -> dict[str, Any]:
    """One request of the ring: the request's class and its fields, then how it went."""
    return {"at_mono": record.at_mono, "request": {"type": type(record.request).__name__, **plain(record.request)},
            "result": record.result, "code": record.code, "latency_ms": record.latency_ms}


def refusal_label(code: int | None) -> str:
    """How a raw dump records a block the device refused: `exception`, or `exception_NN` with its code."""
    return "exception" if code is None else f"exception_{code:02d}"


def dump_entry(profile: Profile, result: TxResult) -> Any:
    """One block of the raw dump: its reply as it came, the serial's holder block blanked whole whatever its reply,
    or the label of the device's refusal."""
    if isinstance(result, TxFailed):
        return refusal_label(result.code)
    return _REDACTED if result.key == profile.identity.fields[SERIAL].block else result.response


def build_diagnostics(snap: Snapshot | None, view: EntryView | None, data: Mapping[str, Any],
                      options: Mapping[str, Any], raw: Mapping[str, TxResult] | None, ctx: Ctx | None,
                      issues: tuple[IssueSpec, ...], endpoint: Mapping[str, Any] | None) -> dict[str, Any]:
    """Each section of DEVELOPING §13 (pass the result to `redact`); without a runtime, the entry and its identity."""
    stored = plain(data.get(DATA_IDENTITY))
    found: dict[str, Any] = {"entry": {"data": plain(data), "options": plain(options)}, "identity": {"stored": stored}}
    if snap is None or ctx is None:
        return found
    state, profile = snap.state, ctx.profile
    found["profile"] = _profile(ctx, view)
    found["identity"] = {"stored": stored, **plain(state.identity), "read": plain(state.identity_values)}
    found["link"] = {**plain(state.link), "endpoint": plain(endpoint),
                     "requests": [_request(record) for record in state.requests]}
    found["blocks"] = _blocks(snap, ctx)
    found["values"] = {"values": plain(state.values), "settings": plain(state.settings),
                       "status": plain(state.status), "range_setting_age_s": _age(snap, _range_block(profile))}
    found["grid"] = plain(state.grid)
    found["energy"] = plain(state.energy)
    found["writes"] = {"log": plain(state.write_log), "locks": plain(state.locks), "budget": plain(state.budget),
                       "writes_24h": writes_today(state.budget, snap.at), "writing": plain(state.writing)}
    found["issues"] = plain(issues)
    found["raw"] = None if raw is None else plain({key: dump_entry(profile, r) for key, r in raw.items()})
    return found
