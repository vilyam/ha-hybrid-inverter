"""The config entry's data (DEVELOPING §10.4) and the runtime context built from it (DEVELOPING §7.3).

`entry.data` stores the link flat, the way it writes itself (`Link.data`), the pins and the identity as the family
read it, the serial included. `parse_entry` reads it back as the link of the transport the data names and rejects bad
data; it never migrates (no compatibility code). The context fixes the timing of one runtime: an options change
reloads the entry.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import tzinfo
from typing import TYPE_CHECKING, Any

from .canon import SERIAL
from .guard import admission_blocks
from .keys import DATA_FAMILY_ID, DATA_HAS_PV, DATA_IDENTITY, DATA_PROFILE_ID, DATA_TRANSPORT
from .profile import Profile
from .state import Ctx, EffectiveOptions, EntryView, Identity, InstallFacts
from .transport import EntryError, get, text
from .types import LinkTiming, SupportLevel

if TYPE_CHECKING:
    from .transport import Link, Transport

_GAP_MARGIN_S = 1.5                    # DEVELOPING §9.3: what the gap allows beyond the poll and the write budgets


def _transport(data: Mapping[str, Any], transports: Mapping[str, Transport[Any]]) -> Transport[Any]:
    """The transport the entry data names; EntryError when it names none of the registered ones."""
    kind = get(data, DATA_TRANSPORT, str)
    if kind not in transports:
        raise EntryError(f"{DATA_TRANSPORT} names no transport")
    return transports[kind]


def _identity(data: Mapping[str, Any]) -> Identity:
    """The stored identity split into the serial and the other fields (`fields` never repeats the serial)."""
    stored = get(data, DATA_IDENTITY, Mapping)
    text(stored, SERIAL)
    if not all(isinstance(field, int | str) and not isinstance(field, bool) for field in stored.values()):
        raise EntryError(f"{DATA_IDENTITY} holds a value that is no number or text")
    return Identity.of(stored)


def parse_entry(data: Mapping[str, Any], unique_id: str, transports: Mapping[str, Transport[Any]]) -> EntryView:
    """Read `entry.data`: the link (of the transport it names), the pins, the identity and the facts; unknown keys
    are ignored."""
    # profile_id is null for an entry added for diagnostics, else a profile id
    profile_id = None if get(data, DATA_PROFILE_ID, (str, type(None))) is None else text(data, DATA_PROFILE_ID)
    link = _transport(data, transports).link.parse(data)
    return EntryView(unique_id, link, text(data, DATA_FAMILY_ID), profile_id, _identity(data),
                     InstallFacts(get(data, DATA_HAS_PV, bool)))


def entry_data(link: Link, identity: Identity, family_id: str, profile_id: str | None,
               facts: InstallFacts) -> dict[str, Any]:
    """`entry.data` of a new or reconfigured entry; the identity holds every field, the serial included."""
    return {**link.data(), DATA_FAMILY_ID: family_id, DATA_PROFILE_ID: profile_id,
            DATA_IDENTITY: dict(identity.flat()), DATA_HAS_PV: facts.has_pv}


def link_timing(profile: Profile, transport: str) -> LinkTiming:
    """The family's link timing on a transport: the response timeout plus the transport's allowance, and its spacing."""
    return LinkTiming(profile.timing.link_timeout(transport), profile.timing.message_spacing_s)


def pre_reads(profile: Profile) -> int:
    """The most requests a write's pre-read sends: the blocks its mode rules and rules judge, and its own (§8.3)."""
    return max((len(admission_blocks(profile, key)) for key, spec in profile.settings.items() if spec.write),
               default=1)


def make_ctx(profile: Profile, support: SupportLevel, view: EntryView, options: EffectiveOptions,
             timing: LinkTiming, tz: tzinfo, opening_s: float) -> Ctx:
    """The context of one runtime on the endpoint's timing: quiet gap, poll and write budgets, the gap (§7.3).

    The write budget is the device lock's hold: every request of the pre-read and the write within the link timeout
    each, then the verification. Both budgets include `opening_s`, what the transport may take to open the link (a
    poll and a write open it only with their first request: later ones never reconnect, DEVELOPING §7.2)."""
    link_timeout = timing.timeout_s
    own = profile.timing
    poll_budget = opening_s + link_timeout + own.healthy_cycle_s
    write_budget = opening_s + (pre_reads(profile) + 1) * link_timeout + own.verify_deadline_s
    return Ctx(profile=profile, support=support, serial=view.unique_id, options=options, tz=tz,
               link_timeout_s=link_timeout, quiet_s=own.quiet(link_timeout), poll_budget_s=poll_budget,
               write_budget_s=write_budget,
               max_gap_s=options.live_interval_s + poll_budget + write_budget + _GAP_MARGIN_S)
