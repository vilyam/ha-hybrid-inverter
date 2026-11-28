"""The profile schema: a family, or a model merged onto its family, as frozen values."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from .canon import daily_key
from .expr import Pred
from .types import (BatterySource, Cadence, Cap, Codec, Kind, Note, Numbering, RejectMeaning, Risk, SupportLevel,
                    SupportReason, Tier, TransportKind)

_NO_SPECIALS: Mapping[int, str] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class Reg:
    """A location: u32 has `address` = high word and `low` = low-word address (its `words` stays 1); ascii has
    `words` registers."""

    address: int
    codec: Codec = Codec.U16
    words: int = 1
    low: int | None = None

    @property
    def addresses(self) -> tuple[int, ...]:
        """Every register the location reads: a u32's high and low word, an ascii text's words, else its one."""
        if self.codec == Codec.U32 and self.low is not None:
            return self.address, self.low
        return tuple(range(self.address, self.address + (self.words if self.codec == Codec.ASCII else 1)))


@dataclass(frozen=True, slots=True)
class Source:
    """A cited source of profile facts."""

    id: str
    title: str
    url: str | None = None
    licence: str | None = None


@dataclass(frozen=True, slots=True)
class Block:
    """A block read as one FC03 request."""

    key: str
    start: int
    count: int
    cadence: Cadence
    optional: bool = False
    canary: Pred | None = None


@dataclass(frozen=True, slots=True)
class EnumMap:
    """An enum: raw -> slug, and slug -> the code the inverter display shows."""

    key: str
    values: tuple[tuple[int, str], ...]
    lcd: Mapping[str, str]

    @property
    def slugs(self) -> tuple[str, ...]:
        """Its slugs in table order."""
        return tuple(slug for _, slug in self.values)

    def slug(self, raw: int) -> str | None:
        """The slug of a raw; None for a raw the table does not name."""
        return next((slug for value, slug in self.values if value == raw), None)

    def raw(self, slug: object) -> int | None:
        """The raw of a slug; None for anything that is no slug of the table."""
        return next((value for value, name in self.values if name == slug), None)


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    """A live value: engineering value = raw x scale."""

    key: str
    at: Reg
    block: str
    scale: float = 1.0
    enum: str | None = None
    extension: bool = False


@dataclass(frozen=True, slots=True)
class Range:
    """A static range in raw units."""

    min: int
    max: int
    step: int = 1


@dataclass(frozen=True, slots=True)
class WritePolicy:
    """How a setting may be written; `verified` names the source that checked a write on the display."""

    tier: Tier
    range: Range | None = None
    values: tuple[str, ...] | None = None
    risk: Risk = Risk.NONE
    cap: Cap | None = None
    lcd_program: str | None = None
    verified: str | None = None
    notes: frozenset[Note] = frozenset()


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """A setting register; `special` maps raws outside the range to slugs."""

    key: str
    at: Reg
    block: str
    kind: Kind
    scale: float = 1.0
    enum: str | None = None
    special: Mapping[int, str] = _NO_SPECIALS
    write: WritePolicy | None = None
    extension: bool = False


@dataclass(frozen=True, slots=True)
class StatusWord:
    """A fault or warning word; `bits` are in importance order."""

    key: Literal["fault", "warning"]
    at: Reg
    block: str
    numbering: Numbering
    bits: tuple[tuple[int, str], ...]

    def active_bits(self, raw: int) -> list[int]:
        """The numbers of the bits set in a raw, in bit order, counted as the word counts them (from 0 or 1)."""
        offset = 1 if self.numbering == Numbering.ONE_BASED else 0
        return [position + offset for position in range(raw.bit_length()) if raw >> position & 1]


@dataclass(frozen=True, slots=True)
class FlagSpec:
    """A binary flag: on while the enum channel equals `slug`."""

    key: str
    channel: str
    slug: str


@dataclass(frozen=True, slots=True)
class Rule:
    """A cross-setting rule: a write is refused when `expr` is false on the fresh values with the new raw."""

    id: str
    expr: Pred
    basis: str = ""


@dataclass(frozen=True, slots=True)
class ModeRule:
    """A mode rule: writes to `settings` (None: every setting) need `require`; a refusal names its id."""

    id: str
    settings: frozenset[str] | None
    require: Pred


@dataclass(frozen=True, slots=True)
class GridPolicy:
    """How grid presence is read from the values."""

    voltage: str
    frequency: str
    range_setting: str | None
    windows_v: Mapping[str, tuple[float, float]]
    unknown_window: str
    nominal_setting: str | None
    nominal_by_raw: Mapping[int, float]
    nominal_default_hz: float
    tolerance_hz: float
    loss_samples: int
    restore_after_s: float


@dataclass(frozen=True, slots=True)
class Counter:
    """An energy counter; source: `positive:<channel>`, `negative:<channel>`, battery_charge or battery_discharge."""

    key: str
    source: str

    @property
    def daily_key(self) -> str:
        """The key of its daily counterpart (canon gives both their class and default)."""
        return daily_key(self.key)


@dataclass(frozen=True, slots=True)
class BatterySourceSpec:
    """One way to measure battery power."""

    kind: BatterySource
    power: str | None
    voltage: str | None
    current: str | None
    positive_is_charge: bool
    deadband_w: float

    @property
    def channels(self) -> tuple[str | None, ...]:
        """The channels it reads: the power, or the voltage and the current (V14: each one names a channel)."""
        return (self.power,) if self.kind == BatterySource.BATTERY_POWER else (self.voltage, self.current)


@dataclass(frozen=True, slots=True)
class EnergyPolicy:
    """The energy counters and their sources."""

    counters: tuple[Counter, ...]
    battery: tuple[BatterySourceSpec, ...]
    default_battery: BatterySource
    plausible_factor: float
    max_power_w: int

    @property
    def default_source(self) -> BatterySourceSpec:
        """The battery source a new entry starts with (V14: one of `battery`)."""
        return next(spec for spec in self.battery if spec.kind == self.default_battery)


@dataclass(frozen=True, slots=True)
class Timing:
    """The family's timing; the first three are link-level and come from families only."""

    message_spacing_s: float
    response_timeout_s: float
    transport_allowance_s: Mapping[TransportKind, float]
    quiet_after_failure_s: float | None          # None: the link timeout
    settle_s: float
    readback_attempts: int
    readback_gap_s: float
    verify_deadline_s: float
    write_spacing_s: float
    status_s: float
    identity_s: float
    stop_grace_s: float
    max_slow_per_cycle: int
    healthy_cycle_s: float

    def link_timeout(self, transport: TransportKind) -> float:
        """The response timeout plus the transport's allowance: what one request may take (§7.3)."""
        return self.response_timeout_s + self.transport_allowance_s[transport]

    def quiet(self, link_timeout_s: float) -> float:
        """How long an endpoint stays quiet after a failure: the family's own gap (0 too), else the link timeout."""
        return link_timeout_s if self.quiet_after_failure_s is None else self.quiet_after_failure_s


@dataclass(frozen=True, slots=True)
class IdField:
    """An identity field and its location."""

    name: str
    at: Reg


@dataclass(frozen=True, slots=True)
class Fallback:
    """A support fallback for an identity no model matches; `when` None: always (the last row)."""

    when: Pred | None
    support: SupportLevel
    reason: SupportReason


@dataclass(frozen=True, slots=True)
class IdentityPlan:
    """How a family reads, accepts and resolves an identity; `fields` use the identity vocabulary (canon)."""

    blocks: tuple[Block, ...]
    fields: Mapping[str, IdField]
    serial_pattern: str
    empty_fields: tuple[str, ...]
    match_fields: tuple[str, ...]
    accept: Pred | None
    fallbacks: tuple[Fallback, ...]


@dataclass(frozen=True, slots=True)
class LinkDefaults:
    """The family's line settings and gateway ports."""

    baudrate: int
    bytesize: int
    parity: str
    stopbits: int
    device_id: int
    tcp_ports: Mapping[TransportKind, int]


@dataclass(frozen=True, slots=True)
class Naming:
    """Device naming; the strings may hold `{field}` identity placeholders."""

    manufacturer: str
    model: str
    model_id: str | None = None

    def filled(self, fields: Mapping[str, int | str]) -> Naming:
        """The naming with an identity's fields in its placeholders (V9 allows identity fields only)."""
        return Naming(self.manufacturer.format_map(fields), self.model.format_map(fields),
                      None if self.model_id is None else self.model_id.format_map(fields))


@dataclass(frozen=True, slots=True)
class PortNote:
    """A communication port of the hardware and its pins."""

    key: str
    level: str
    pins: Mapping[str, str]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Hardware:
    """The model's hardware facts."""

    rated_power_w: int
    battery_nominal_v: int
    ac_outputs: int
    ports: tuple[PortNote, ...]


@dataclass(frozen=True, slots=True)
class Profile:
    """A model merged onto its family, or a family alone (its read view, `support` None)."""

    id: str
    version: int
    digest: str
    family_id: str
    model_id: str | None
    support: SupportLevel | None
    engine: str
    probe_order: int
    transports: frozenset[TransportKind]
    sources: tuple[Source, ...]
    naming: Naming
    hardware: Hardware | None
    link: LinkDefaults
    timing: Timing
    identity: IdentityPlan
    match: Mapping[str, frozenset[int]]
    blocks: tuple[Block, ...]
    probe_blocks: tuple[Block, ...]
    enums: Mapping[str, EnumMap]
    channels: Mapping[str, ChannelSpec]
    settings: Mapping[str, SettingSpec]
    status: tuple[StatusWord, ...]
    flags: tuple[FlagSpec, ...]
    rules: tuple[Rule, ...]
    mode_rules: tuple[ModeRule, ...]
    grid: GridPolicy
    energy: EnergyPolicy
    exceptions: Mapping[int, RejectMeaning]
    never_write: tuple[tuple[int, int], ...]
    warnings_without_pv: frozenset[str]

    @property
    def every_block(self) -> tuple[Block, ...]:
        """Every block it can read: the identity group, the blocks, then the probe blocks (the raw dump's order)."""
        return (*self.identity.blocks, *self.blocks, *self.probe_blocks)

    @property
    def warning_bits(self) -> tuple[str, ...]:
        """The keys of the warning word's bits in importance order; none without a warning word."""
        return tuple(key for word in self.status if word.key == "warning" for _, key in word.bits)


@dataclass(frozen=True, slots=True)
class Catalogue:
    """Every shipped family view and model profile, by id."""

    families: Mapping[str, Profile]
    models: Mapping[str, Profile]


class CatalogueError(Exception):
    """The profile documents are invalid; `problems` lists every problem at once."""

    def __init__(self, problems: tuple[str, ...]) -> None:
        """Keep every problem."""
        super().__init__("; ".join(problems))
        self.problems = problems
