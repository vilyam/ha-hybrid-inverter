"""Entity specs and the one freshness predicate that entity availability and the write guard share."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from .profile import Block
from .state import Ctx, DeviceState, IdentityKind, LinkKind
from .types import Cadence, Category, Instant, Platform


class Availability(StrEnum):
    """When an entity is available."""

    ALWAYS = "always"     # link, events, energy (the totals come from the Store)
    FRESH = "fresh"       # block_fresh on the spec's block, and the reading known (a setting's raw, else its value)
    GRID = "grid"         # ingesting, link not down, grid phase known


@dataclass(frozen=True, slots=True)
class FromChannel:
    """The value of a channel."""

    key: str


@dataclass(frozen=True, slots=True)
class FromSetting:
    """The value of a setting, through the one setting decoder."""

    key: str


@dataclass(frozen=True, slots=True)
class FromStatus:
    """A status word: its summary enum, or the binary 'any active'."""

    word: Literal["fault", "warning"]
    summary: bool


@dataclass(frozen=True, slots=True)
class FromEnergy:
    """An energy counter's total, or its daily value."""

    counter: str
    today: bool


@dataclass(frozen=True, slots=True)
class FromFlag:
    """A profile flag."""

    key: str


@dataclass(frozen=True, slots=True)
class FromBuiltin:
    """A derived value: link_on, grid_on, grid_since, fault_on and the four directional powers."""

    name: str


type ValueRef = FromChannel | FromSetting | FromStatus | FromEnergy | FromFlag | FromBuiltin


@dataclass(frozen=True, slots=True)
class EntitySpec:
    """One entity: its key is the unique_id suffix and the translation key; `block` is what FRESH measures."""

    key: str
    platform: Platform
    category: Category
    enabled_default: bool
    value: ValueRef | None
    availability: Availability
    block: str | None
    device_class: str | None = None
    state_class: str | None = None
    unit: str | None = None
    precision: int | None = None
    options: tuple[str, ...] | None = None
    event_types: tuple[str, ...] | None = None
    attributes: tuple[str, ...] = ()
    write: str | None = None              # control entities: the setting key they write


def block_period(block: Block, ctx: Ctx) -> float:
    """A block's period: 0 for live blocks (due every cycle), the status cadence, or the settings interval."""
    if block.cadence == Cadence.STATUS:
        return ctx.profile.timing.status_s
    if block.cadence == Cadence.SETTINGS:
        return ctx.options.settings_interval_s
    return 0.0


def block_fresh(state: DeviceState, block: str, at: Instant, ctx: Ctx) -> bool:
    """True while identity is confirmed, LINK is not down and the block was read within its freshness window."""
    if state.identity.kind != IdentityKind.CONFIRMED or state.link.kind == LinkKind.DOWN:
        return False
    read = state.blocks.get(block)
    spec = next((b for b in ctx.profile.blocks if b.key == block), None)
    if read is None or read.ok_mono is None or spec is None:
        return False
    if spec.cadence == Cadence.LIVE:
        window = ctx.max_gap_s
    elif spec.cadence in (Cadence.STATUS, Cadence.SETTINGS):   # three periods, or three cycles when one is longer
        window = 3 * max(block_period(spec, ctx), ctx.options.live_interval_s + ctx.poll_budget_s)
    else:
        return False                      # identity and diagnostic blocks are not measured by FRESH
    return at.mono - read.ok_mono <= window
