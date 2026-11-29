"""The device state, the snapshot, the runtime context, the write types and the machine events."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import tzinfo
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal

from .canon import SERIAL
from .keys import DATA_BAUDRATE, DATA_BYTESIZE, DATA_STOPBITS, DATA_TCP_PORT
from .effects import Engine, Pending, WriteInput
from .profile import Profile
from .types import (ActionKind, Actor, BatterySource, ControlLevel, Instant, LinkError, LocalDay, LockReason, Outcome,
                    RefusalReason, RejectMeaning, SupportLevel, TransportKind, Value, Verdict)

_EMPTY: Mapping[Any, Any] = MappingProxyType({})
WRITE_LOG_CAP = 50          # DeviceState.write_log keeps the last 50 admitted requests, and so does the Store
REQUEST_LOG_CAP = 100       # DeviceState.requests, the diagnostics ring, keeps the last 100 requests


class LinkKind(StrEnum):
    """The LINK machine's states."""

    IDLE = "idle"
    UP = "up"
    DEGRADED = "degraded"
    DOWN = "down"


@dataclass(frozen=True, slots=True)
class LinkState:
    """LINK: the link to the inverter; `session` counts link sessions."""

    kind: LinkKind
    failures: int = 0
    timeouts: int = 0
    last_error: LinkError | None = None
    since: Instant | None = None
    last_recycle_mono: float | None = None
    session: int = 0


class BlockKind(StrEnum):
    """The BLOCK machine's states."""

    DUE = "due"
    WAITING = "waiting"
    BACKOFF = "backoff"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class BlockState:
    """BLOCK: the schedule of one block; `ok_mono` is its last good read."""

    kind: BlockKind
    next_due_mono: float = 0.0
    failures: int = 0
    ok_mono: float | None = None
    last_error: LinkError | None = None


@dataclass(frozen=True, slots=True)
class Identity:
    """An inverter identity: its serial, and the family's other identity fields (`fields` never repeats the serial)."""

    serial: str
    fields: Mapping[str, int | str]

    def flat(self) -> Mapping[str, int | str]:
        """Every field in one mapping, the serial under its vocabulary name."""
        return MappingProxyType({**self.fields, SERIAL: self.serial})

    @staticmethod
    def of(flat: Mapping[str, int | str]) -> Identity:
        """The identity of a flat mapping that holds the serial (its text) and the other fields."""
        return Identity(str(flat[SERIAL]), MappingProxyType({k: v for k, v in flat.items() if k != SERIAL}))


class ReadingKind(StrEnum):
    """How an identity reading classifies."""

    VALID = "valid"
    EMPTY = "empty"
    IMPLAUSIBLE = "implausible"


@dataclass(frozen=True, slots=True)
class IdentityReading:
    """One identity reading; `identity` is set for a VALID one."""

    kind: ReadingKind
    identity: Identity | None


class IdentityKind(StrEnum):
    """The IDENTITY machine's states."""

    UNVERIFIED = "unverified"
    CONFIRMED = "confirmed"
    SUSPECT = "suspect"
    MISMATCH = "mismatch"


@dataclass(frozen=True, slots=True)
class IdentityState:
    """IDENTITY: whether the inverter on the link is the expected one."""

    kind: IdentityKind
    expected: Identity
    observed: Identity | None = None
    strikes: int = 0
    matches: int = 0
    next_read_mono: float = 0.0


class GridPhase(StrEnum):
    """The GRID machine's states."""

    UNKNOWN = "unknown"
    PRESENT = "present"
    LOSING = "losing"
    ABSENT = "absent"
    RETURNING = "returning"


@dataclass(frozen=True, slots=True)
class GridState:
    """GRID: grid presence; `stored_*` come from the Store for `grid_since` only, never as an event baseline."""

    kind: GridPhase
    misses: int = 0
    first_miss: Instant | None = None
    after_gap: bool = False
    stable_since: Instant | None = None
    last_sample_mono: float | None = None
    lost_at: Instant | None = None
    lost_uncertain: bool = False
    gap_during_outage: bool = False
    since_wall: float | None = None
    stored_phase: Literal["present", "absent"] | None = None
    stored_since: float | None = None


class CounterKind(StrEnum):
    """The ENERGY machine's states."""

    EMPTY = "empty"
    PRIMED = "primed"


@dataclass(frozen=True, slots=True)
class CounterState:
    """ENERGY: one energy counter; `last_*` is the previous sample, never persisted."""

    kind: CounterKind
    total_kwh: float = 0.0
    today_kwh: float = 0.0
    day_key: str = ""
    last_mono: float | None = None
    last_power_w: float | None = None
    skipped_gaps: int = 0
    rejected_samples: int = 0


@dataclass(frozen=True, slots=True)
class Held:
    """A temperature as its entity shows it: a new reading replaces it once it has held for a minute, or at once
    when it is 2 °C away (DEVELOPING §5.6)."""

    shown: float
    candidate: float | None = None
    since_mono: float | None = None


class LockKind(StrEnum):
    """The LOCK machine's states."""

    UNLOCKED = "unlocked"
    LOCKED = "locked"


@dataclass(frozen=True, slots=True)
class LockState:
    """LOCK: a setting locked after a failed or unconfirmed write."""

    kind: LockKind
    reason: LockReason | None = None
    since_wall: float | None = None
    requested: int | None = None
    observed: int | None = None


@dataclass(frozen=True, slots=True)
class Budget:
    """The write budget: wall stamps of the FC16 sends of the last 24 h, per setting, and the write spacing."""

    stamps: tuple[float, ...] = ()
    last_by_key: Mapping[str, float] = _EMPTY
    last_send_mono: float | None = None


@dataclass(frozen=True, slots=True)
class WriteRecord:
    """One admitted write request in the write log."""

    request_id: str
    key: str
    verdict: Verdict
    reason: str | None
    exception_code: int | None
    old: int | None
    requested: int
    final: int | None
    actor: Actor
    started_wall: float
    finished_wall: float


@dataclass(frozen=True, slots=True)
class RequestRecord:
    """One request of the diagnostics ring."""

    at_mono: float
    fc: int
    address: int
    count: int
    result: str
    code: int | None
    latency_ms: int


@dataclass(frozen=True, slots=True)
class EffectiveOptions:
    """The entry options parsed and clamped; fixed for one runtime."""

    control: ControlLevel
    allow_automations: bool
    live_interval_s: int
    settings_interval_s: int
    write_min_interval_s: int
    write_daily_limit: int
    battery_source: BatterySource
    battery_inverted: bool
    deadband_w: float
    charge_voltage_max_v: float | None
    charge_current_max_a: float | None
    grid_window_v: tuple[float, float] | None
    loss_samples: int
    restore_after_s: float
    ignored_warnings: frozenset[str]


@dataclass(frozen=True, slots=True)
class DeviceState:
    """Everything the reducers know about one inverter."""

    seq: int
    link: LinkState
    identity: IdentityState
    blocks: Mapping[str, BlockState]
    values: Mapping[str, Value]
    settings: Mapping[str, int]
    status: Mapping[str, int]
    status_baseline: bool                    # False until the first ingested status read
    identity_values: Mapping[str, int | str]
    grid: GridState
    energy: Mapping[str, CounterState]
    locks: Mapping[str, LockState]           # one LOCK per setting with a write policy, unlocked or locked
    budget: Budget
    write_log: tuple[WriteRecord, ...]       # admitted requests only, capped
    writing: frozenset[str]                  # keys with an admitted, unfinished request
    requests: tuple[RequestRecord, ...]      # diagnostics ring
    epoch_seen: int                          # the endpoint epoch at the end of the last ingested cycle
    saved_mono: float | None                 # when the last Persist was emitted
    shown_energy: Mapping[str, CounterState]  # the counters as of the last Persist: what the entities show
    held: Mapping[str, Held]                 # the temperatures as their entities show them


@dataclass(frozen=True, slots=True)
class DomainEvent:
    """An event for an event entity; it fires when its snapshot is published."""

    entity_key: str
    event_type: str
    attributes: Mapping[str, Value]
    context_user_id: str | None = None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One immutable view of the device; entities are pure functions of it."""

    state: DeviceState
    events: tuple[DomainEvent, ...]
    at: Instant
    day: LocalDay


@dataclass(frozen=True, slots=True)
class InstallFacts:
    """Facts about the installation, asked in the confirm step."""

    has_pv: bool


@dataclass(frozen=True, slots=True)
class Ctx:
    """The fixed context of one runtime (an options change reloads the entry); `tz` is HA's time zone."""

    profile: Profile
    engine: Engine
    support: SupportLevel
    serial: str
    options: EffectiveOptions
    tz: tzinfo
    link_timeout_s: float
    quiet_s: float
    poll_budget_s: float
    write_budget_s: float
    max_gap_s: float


# the limits of a link's fields: the entry data, the transport forms and the families' `link` (V1) obey them
PARITIES: Mapping[str, str] = MappingProxyType({"N": "none", "E": "even", "O": "odd"})   # stored -> form option
LINK_RANGES: Mapping[str, tuple[int, int]] = MappingProxyType({
    DATA_BAUDRATE: (1, 10_000_000), DATA_BYTESIZE: (5, 8), DATA_STOPBITS: (1, 2), DATA_TCP_PORT: (1, 65_535)})


def unit_ids(transport: TransportKind) -> tuple[int, int]:
    """The unit ids a link may address: 1-247 on an RTU line, 1-255 on Modbus TCP; 0 broadcasts and is refused."""
    return (1, 255) if transport == TransportKind.MODBUS_TCP else (1, 247)


@dataclass(frozen=True, slots=True)
class LinkSpec:
    """The link of an entry: a serial port with its line settings, or a TCP host and port (the line fields' defaults
    only fill the fields a TCP link does not use; the transport form takes the families' `link_defaults`)."""

    transport: TransportKind
    device_id: int
    port: str | None = None
    baudrate: int = 9600
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1
    host: str | None = None
    tcp_port: int | None = None


@dataclass(frozen=True, slots=True)
class EntryView:
    """The parsed `entry.data` of a config entry."""

    unique_id: str
    link: LinkSpec
    family_id: str
    profile_id: str | None
    identity: Identity
    facts: InstallFacts


def _netloc(host: str, port: int) -> str:
    bracketed = host if ":" not in host or host.startswith("[") else f"[{host}]"
    return f"{bracketed}:{port}"


def socket_url(host: str, port: int) -> str:
    """Return `socket://host:port`, with an IPv6 literal in brackets."""
    return f"socket://{_netloc(host, port)}"


def endpoint_key(link: LinkSpec) -> str:
    """Return the key of the link's endpoint: the serial path, its socket URL, `tcp://host:port`, or a collector
    listener's `collector://:port` (one collector per listener port, DEVELOPING §7.8)."""
    if link.transport == TransportKind.COLLECTOR:
        if link.tcp_port is None:
            raise ValueError("a collector link needs a listener port")
        return f"collector://:{link.tcp_port}"
    if link.transport == TransportKind.SERIAL:
        if not link.port:
            raise ValueError("a serial link needs a port")
        return link.port
    if not link.host or link.tcp_port is None:
        raise ValueError("a TCP link needs a host and a port")
    host = link.host.lower()  # one record per gateway, however its name is typed
    if link.transport == TransportKind.RTU_OVER_TCP:
        return socket_url(host, link.tcp_port)
    return f"tcp://{_netloc(host, link.tcp_port)}"


@dataclass(frozen=True, slots=True)
class EndpointView:
    """What a cycle reads from its endpoint record: the session epoch and the last reply."""

    epoch: int
    last_reply_mono: float | None


# ---------------------------------------------------------------- write path

class WritePhase(StrEnum):
    """The non-terminal states of WRITE; its terminals are the verdicts."""

    ADMITTING = "admitting"
    WAITING = "waiting"
    SPACING = "spacing"
    QUEUED = "queued"
    PRE_READING = "pre_reading"
    SENDING = "sending"
    VERIFYING = "verifying"


@dataclass(frozen=True, slots=True)
class WriteRequest:
    """A request to write one setting, with who asked."""

    request_id: str
    key: str
    value: float | int | str | bool
    actor: Actor
    user_id: str | None
    at: Instant


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a write was refused; `rule_id` names the rule (RULE) or the mode rule (MODE)."""

    reason: RefusalReason
    rule_id: str | None = None
    placeholders: Mapping[str, str] = _EMPTY


@dataclass(frozen=True, slots=True)
class WriteCtx:
    """The context of one WRITE step, built by the shell for every step: the committed state, the runtime's context,
    the time, whether quiesce has latched, and the endpoint's session epoch."""

    state: DeviceState
    runtime: Ctx
    now: Instant
    closing: bool
    epoch: int


@dataclass(frozen=True, slots=True)
class WriteState:
    """WRITE: one request; `raw` None when the value does not encode, `pending` the single action awaited."""

    kind: WritePhase | Verdict
    request: WriteRequest
    raw: int | None
    pending: Pending | None
    fresh: Mapping[str, int]
    old: int | None
    reject_code: int | None
    reject_meaning: RejectMeaning | None
    attempts: int
    last_read: int | None
    sent_at: Instant | None
    refusal: Refusal | None
    committed: bool
    lock_reason: LockReason | None
    session: int | None                # the link session of the commit: the FC16 and every read-back go out in it


@dataclass(frozen=True, slots=True)
class WriteResult:
    """The caller's result of a write request."""

    request_id: str
    key: str
    verdict: Verdict
    refusal: Refusal | None
    reject_meaning: RejectMeaning | None
    exception_code: int | None
    old: int | None
    requested: int | None              # None: a request refused on arrival whose value does not encode
    final: int | None
    started: Instant
    finished: Instant


@dataclass(frozen=True, slots=True)
class ActionResult:
    """The outcome of an action; `outcome` is the suffix of its translation key."""

    action: ActionKind
    outcome: Outcome
    placeholders: Mapping[str, str]

    @classmethod
    def not_loaded(cls, action: ActionKind) -> ActionResult:
        """An action asked of an entry whose runtime is not loaded, or is closing."""
        return cls(action, Outcome.NOT_LOADED, MappingProxyType({}))


# ---------------------------------------------------------------- machine events: `kind` is the event name in the table

@dataclass(frozen=True, slots=True)
class LinkEvent:
    """A LINK event; `endpoint_silent`: no request of ours on the endpoint got a reply for 300 s."""

    kind: Literal["ok", "fail"]
    error: LinkError | None = None
    endpoint_silent: bool = False


@dataclass(frozen=True, slots=True)
class BlockEvent:
    """A BLOCK event."""

    kind: Literal["tick", "read_ok", "read_failed", "skipped", "force"]
    error: LinkError | None = None
    code: int | None = None
    cycle_had_reply: bool = False


@dataclass(frozen=True, slots=True)
class IdentityEvent:
    """An IDENTITY event."""

    kind: Literal["read_same", "read_different", "read_glitch", "read_failed", "session_started"]
    reading: IdentityReading | None = None


@dataclass(frozen=True, slots=True)
class GridEvent:
    """A GRID event, stamped with its sample's time."""

    kind: Literal["sample_present", "sample_absent", "stale"]
    at: Instant


@dataclass(frozen=True, slots=True)
class EnergyEvent:
    """An ENERGY event, stamped with its sample's time."""

    kind: Literal["sample_valid", "sample_none", "sample_implausible", "gap", "reset"]
    at: Instant
    power_w: float | None = None


@dataclass(frozen=True, slots=True)
class LockEvent:
    """A LOCK event: a write verdict, or the owner's unlock."""

    kind: Literal["verdict", "unlock"]
    lockable: bool = False
    reason: LockReason | None = None
    requested: int | None = None
    observed: int | None = None


@dataclass(frozen=True, slots=True)
class IssueEvent:
    """An ISSUE evaluation: the condition and its hold time."""

    kind: Literal["eval"]
    cond: bool
    hold_s: float


class IssuePhase(StrEnum):
    """ISSUE's states (core/tables.py)."""

    CLEAR = "clear"
    HOLDING = "holding"
    OPEN = "open"


@dataclass(frozen=True, slots=True)
class IssueState:
    """ISSUE: the debounce of one repair issue."""

    kind: IssuePhase
    since_mono: float | None = None


@dataclass(frozen=True, slots=True)
class WriteEvent:
    """A WRITE event, produced only by `write.event_of` from a shell result."""

    kind: Literal["check", "write_locked", "slot_ready", "device_locked", "read_ok", "read_failed", "acked", "no_ack",
                  "rejected", "not_sent", "caller_cancelled", "shutdown"]
    input: WriteInput
