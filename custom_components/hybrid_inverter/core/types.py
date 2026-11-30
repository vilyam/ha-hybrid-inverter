"""Enums and small values shared by every core module (vendor-free, stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

type Value = int | float | str | bool | None


def is_int(value: object) -> bool:
    """Whether a value is an int and no bool."""
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True, slots=True)
class Instant:
    """One reading of the clock: `mono` for durations, `wall` (epoch seconds, UTC) for stamps."""

    mono: float
    wall: float


@dataclass(frozen=True, slots=True)
class LocalDay:
    """A day in Home Assistant's time zone, by its ISO key."""

    key: str


class SupportLevel(StrEnum):
    """What a resolved profile allows."""

    FULL = "full"
    MONITOR = "monitor"
    EXPERIMENTAL = "experimental"
    UNSUPPORTED = "unsupported"


class SupportReason(StrEnum):
    """Why identity resolution gave its support level."""

    EXACT = "exact"
    UNVERIFIED_VARIANT = "unverified_variant"
    UNVERIFIED_FAMILY = "unverified_family"
    OTHER_REGISTER_MAP = "other_register_map"
    DIFFERENT_ENUMS = "different_enums"
    UNKNOWN_LAYOUT = "unknown_layout"


class ControlLevel(StrEnum):
    """The owner's control level; new entries start at MONITOR."""

    MONITOR = "monitor"
    OWNER = "owner"
    EXPERT = "expert"


class Tier(StrEnum):
    """The tier of a writable setting."""

    CONTROL = "control"
    ADVANCED = "advanced"


class Actor(StrEnum):
    """Who asked for a write; SYSTEM means a context without a user."""

    ADMIN = "admin"
    USER = "user"
    SYSTEM = "system"


class Risk(StrEnum):
    """What a wrong value of a setting can do."""

    NONE = "none"
    BATTERY_CHARGING = "battery_charging"
    OUTPUT = "output"
    PROTECTION = "protection"
    SHUTDOWN = "shutdown"


class Cap(StrEnum):
    """The installation cap that bounds a setting."""

    CHARGE_VOLTAGE = "charge_voltage"
    CHARGE_CURRENT = "charge_current"


class Note(StrEnum):
    """A fact about a writable setting that the consent page states next to it."""

    RESTART_REQUIRED = "restart_required"
    BMS_LINK_ONLY = "bms_link_only"


class Kind(StrEnum):
    """The value kind of a setting."""

    NUMBER = "number"
    ENUM = "enum"
    BOOL = "bool"


class Cadence(StrEnum):
    """How often a block is read; DIAGNOSTIC blocks are read by the raw dump only."""

    LIVE = "live"
    STATUS = "status"
    SETTINGS = "settings"
    IDENTITY = "identity"
    DIAGNOSTIC = "diagnostic"


class Numbering(StrEnum):
    """How a status word numbers its bits."""

    ZERO_BASED = "zero_based"
    ONE_BASED = "one_based"


class Category(StrEnum):
    """The entity category of a spec."""

    PRIMARY = "primary"
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


class Platform(StrEnum):
    """The Home Assistant platform of a spec."""

    SENSOR = "sensor"
    BINARY_SENSOR = "binary_sensor"
    NUMBER = "number"
    SELECT = "select"
    SWITCH = "switch"
    EVENT = "event"


class LinkError(StrEnum):
    """Why a request failed."""

    TIMEOUT = "timeout"
    CONNECTION = "connection"
    PORT_MISSING = "port_missing"
    PORT_BUSY = "port_busy"
    PORT_ACCESS = "port_access"
    PROTOCOL = "protocol"
    IMPLAUSIBLE = "implausible"
    REJECTED = "rejected"
    CONFLICT = "conflict"
    CLOSED = "closed"
    UNKNOWN = "unknown"


# a sequence stops at its first failure of these: every error except the device's refusal
ABORTS: frozenset[LinkError] = frozenset(LinkError) - {LinkError.REJECTED}
# a late reply may still be in flight: the endpoint stays quiet for one link timeout
QUIETS: frozenset[LinkError] = frozenset(
    {LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE, LinkError.UNKNOWN, LinkError.CONNECTION}
)
# LINK takes `fail` only for a cycle that got no reply at all; an implausible reply is a reply
LINK_FAILS: frozenset[LinkError] = ABORTS - {LinkError.IMPLAUSIBLE}
@dataclass(frozen=True, slots=True)
class LinkTiming:
    """An endpoint's link timing (§7.3): what one request may take, and the gap the link keeps before the next."""

    timeout_s: float
    spacing_s: float


# no frame came back: the bytes, if any, were no reply of any probed family (a transport's silent diagnosis)
SILENT: frozenset[LinkError] = frozenset({LinkError.TIMEOUT, LinkError.PROTOCOL, LinkError.IMPLAUSIBLE})


class RejectMeaning(StrEnum):
    """What the device's refusal of a write means (the family's `exceptions`); UNCERTAIN: it may have applied."""

    READ_ONLY = "read_only"
    BAD_ADDRESS = "bad_address"
    VALUE = "value"
    MODE = "mode"
    UNCERTAIN = "uncertain"


class Verdict(StrEnum):
    """The one verdict every write request ends with."""

    CONFIRMED = "confirmed"
    SKIPPED = "skipped"
    REFUSED = "refused"
    REJECTED = "rejected"
    MISMATCH = "mismatch"
    UNCONFIRMED = "unconfirmed"
    CANCELLED = "cancelled"


class LockReason(StrEnum):
    """Why a setting is locked."""

    MISMATCH = "mismatch"
    UNCONFIRMED = "unconfirmed"
    REJECTED = "rejected"


class BatterySource(StrEnum):
    """How battery power is measured."""

    BATTERY_POWER = "battery_power"
    VOLTAGE_X_CURRENT = "voltage_x_current"


class GridWindow(StrEnum):
    """Where the grid voltage window comes from."""

    AUTO = "auto"
    CUSTOM = "custom"


class RefusalReason(StrEnum):
    """Why a write was refused; the exception key is `refused_<value>` (RULE and MODE name their rule)."""

    SHUTTING_DOWN = "shutting_down"
    NOT_WRITABLE = "not_writable"
    SUPPORT_LEVEL = "support_level"
    CONTROL_LEVEL = "control_level"
    ACTOR = "actor"
    AUTOMATIONS_OFF = "automations_off"
    IDENTITY = "identity"
    LOCKED = "locked"
    BUSY = "busy"
    INVALID_VALUE = "invalid_value"
    OUT_OF_RANGE = "out_of_range"
    LINK_DOWN = "link_down"
    LIVE_STALE = "live_stale"
    RATE_SETTING = "rate_setting"
    RATE_DAILY = "rate_daily"
    MODE = "mode"
    RULE = "rule"
    UNKNOWN_CURRENT = "unknown_current"
    PRE_READ_FAILED = "pre_read_failed"
    INTERNAL = "internal"


class FlowError(StrEnum):
    """A flow error key every transport shares (`config.error.<value>` or `options.error.<value>`); a transport
    names its own (Transport.errors)."""

    LINK_SETTINGS_CONFLICT = "link_settings_conflict"
    DEVICE_EXCEPTION = "device_exception"
    IDENTITY_EMPTY = "identity_empty"
    INVALID_ADDRESS = "invalid_address"
    UNKNOWN = "unknown"
    CONSENT_REQUIRED = "consent_required"
    NO_COUNTERS = "no_counters"
    INVALID_WINDOW = "invalid_window"        # options.validate_page: a custom grid window needs min < max


class IssueKind(StrEnum):
    """A repair issue the owner can act on."""

    LINK_DOWN = "link_down"
    IDENTITY_CHANGED = "identity_changed"
    UNSUPPORTED_MODEL = "unsupported_model"
    EXPERIMENTAL_MODEL = "experimental_model"
    SETTING_LOCKED = "setting_locked"
    WRITE_BUDGET_EXHAUSTED = "write_budget_exhausted"


class LinkDownCause(StrEnum):
    """The variant of the `link_down` issue."""

    NO_ANSWER = "no_answer"
    CANNOT_CONNECT = "cannot_connect"
    PORT_BUSY = "port_busy"
    PORT_MISSING = "port_missing"
    IDENTITY_UNREADABLE = "identity_unreadable"


class ActionKind(StrEnum):
    """An action of the options menu."""

    REFRESH_SETTINGS = "refresh_settings"
    REPROBE_IDENTITY = "reprobe_identity"
    EXPORT_SETTINGS = "export_settings"
    UNLOCK_SETTING = "unlock_setting"
    RESET_ENERGY = "reset_energy"


class Outcome(StrEnum):
    """How an action ended: the suffix of its `options.abort` key (each action has a few, core/i18n.py)."""

    OK = "ok"
    FAILED = "failed"
    NOT_LOADED = "not_loaded"
    SAME = "same"
    SUSPECT = "suspect"
    NEWER_PROFILE = "newer_profile"
