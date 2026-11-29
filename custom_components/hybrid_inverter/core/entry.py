"""The config entry's data (DEVELOPING §10.4) and the runtime context built from it (DEVELOPING §7.3).

`entry.data` stores the link flat, the way its transport writes it (`Transport.data`), the pins and the identity as
the family read it, the serial included. `parse_entry` reads it back with the transport the data names and rejects
bad data; it never migrates (no compatibility code). The context fixes the timing of one runtime: an options change
reloads the entry.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import tzinfo
from typing import TYPE_CHECKING, Any

from .canon import SERIAL
from .engine import Engine
from .guard import admission_blocks
from .keys import DATA_FAMILY_ID, DATA_HAS_PV, DATA_IDENTITY, DATA_PROFILE_ID, DATA_TRANSPORT
from .profile import Profile
from .state import Ctx, EffectiveOptions, EntryView, Identity, InstallFacts
from .types import SupportLevel

if TYPE_CHECKING:
    from .transport import Link, Transport

_GAP_MARGIN_S = 1.5                    # DEVELOPING §9.3: what the gap allows beyond the poll and the write budgets


class EntryError(ValueError):
    """The entry data cannot be used: a key is missing or a value has the wrong type or range."""


def _get(data: Mapping[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    if key not in data:
        raise EntryError(f"{key} is missing")
    found = data[key]
    if isinstance(found, bool) and kind is not bool or not isinstance(found, kind):
        raise EntryError(f"{key} has the wrong type: {found!r}")
    return found


def _text(data: Mapping[str, Any], key: str) -> str:
    found = _get(data, key, str)
    if not found:
        raise EntryError(f"{key} is empty")
    return found


def transport_of(data: Mapping[str, Any], transports: Mapping[str, Transport]) -> Transport:
    """The transport the entry data names; EntryError when it names none of the registered ones."""
    kind = _get(data, DATA_TRANSPORT, str)
    if kind not in transports:
        raise EntryError(f"{DATA_TRANSPORT} names no transport")
    return transports[kind]


def _identity(data: Mapping[str, Any]) -> Identity:
    """The stored identity split into the serial and the other fields (`fields` never repeats the serial)."""
    stored = _get(data, DATA_IDENTITY, Mapping)
    _text(stored, SERIAL)
    if not all(isinstance(field, int | str) and not isinstance(field, bool) for field in stored.values()):
        raise EntryError(f"{DATA_IDENTITY} holds a value that is no number or text")
    return Identity.of(stored)


def parse_entry(data: Mapping[str, Any], unique_id: str, transports: Mapping[str, Transport]) -> EntryView:
    """Read `entry.data`: the link (by its transport), the pins, the identity and the facts; unknown keys are
    ignored."""
    # profile_id is null for an entry added for diagnostics, else a profile id
    profile_id = None if _get(data, DATA_PROFILE_ID, (str, type(None))) is None else _text(data, DATA_PROFILE_ID)
    link = transport_of(data, transports).parse(data)
    return EntryView(unique_id, link, _text(data, DATA_FAMILY_ID), profile_id, _identity(data),
                     InstallFacts(_get(data, DATA_HAS_PV, bool)))


def entry_data(link: Link, transport: Transport, identity: Identity, family_id: str, profile_id: str | None,
               facts: InstallFacts) -> dict[str, Any]:
    """`entry.data` of a new or reconfigured entry; the identity holds every field, the serial included."""
    return {**transport.data(link), DATA_FAMILY_ID: family_id, DATA_PROFILE_ID: profile_id,
            DATA_IDENTITY: dict(identity.flat()), DATA_HAS_PV: facts.has_pv}


def link_timing(profile: Profile, transport: str) -> tuple[float, float]:
    """The family's link timing on a transport: (response timeout plus the transport's allowance, spacing)."""
    return profile.timing.link_timeout(transport), profile.timing.message_spacing_s


def pre_reads(profile: Profile) -> int:
    """The most requests a write's pre-read sends: the blocks its mode rules and rules judge, and its own (§8.3)."""
    return max((len(admission_blocks(profile, key)) for key, spec in profile.settings.items() if spec.write),
               default=1)


def make_ctx(profile: Profile, engine: Engine, support: SupportLevel, view: EntryView, options: EffectiveOptions,
             timing: tuple[float, float], tz: tzinfo, transport: Transport) -> Ctx:
    """The context of one runtime on the endpoint's timing: quiet gap, poll and write budgets, the gap (§7.3).

    The write budget is the device lock's hold: every request of the pre-read and the write within the link timeout
    each, then the verification. Both budgets include the time the transport may take to open the link (a poll and a
    write open it only with their first request: later ones never reconnect, DEVELOPING §7.2)."""
    link_timeout = timing[0]
    own = profile.timing
    opening = transport.opening_s
    poll_budget = opening + link_timeout + own.healthy_cycle_s
    write_budget = opening + (pre_reads(profile) + 1) * link_timeout + own.verify_deadline_s
    return Ctx(profile=profile, engine=engine, support=support, serial=view.unique_id, options=options, tz=tz,
               link_timeout_s=link_timeout, quiet_s=own.quiet(link_timeout), poll_budget_s=poll_budget,
               write_budget_s=write_budget,
               max_gap_s=options.live_interval_s + poll_budget + write_budget + _GAP_MARGIN_S)
