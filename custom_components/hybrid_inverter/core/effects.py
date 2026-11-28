"""Requests, results, effects, the pending actions of a write and the protocols the shell implements."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from .types import ActionKind, Actor, Instant, LinkError, LocalDay, Value

if TYPE_CHECKING:
    from .fsm import Step
    from .persist import Persisted
    from .profile import Profile
    from .state import (ActionResult, Ctx, DeviceState, EndpointView, Snapshot, WriteCtx, WriteRequest,
                        WriteResult, WriteState)


@dataclass(frozen=True, slots=True)
class ReadRegisters:
    """FC03 of one whole declared block."""

    address: int
    count: int


@dataclass(frozen=True, slots=True)
class WriteRegisters:
    """FC16; one value per request."""

    address: int
    values: tuple[int, ...]


type Request = ReadRegisters | WriteRegisters
type Response = tuple[int, ...] | None  # register words; None for an FC16 ack


@dataclass(frozen=True, slots=True)
class PlannedRequest:
    """A request with its block key (or `write:<setting>`)."""

    key: str
    request: Request


@dataclass(frozen=True, slots=True)
class TxOk:
    """A request that got its reply; a write's pre-read also carries the replies of its `Transact.lead`."""

    key: str
    request: Request
    response: Response
    at: Instant
    took_s: float
    lead: tuple[TxOk, ...] = ()


@dataclass(frozen=True, slots=True)
class TxFailed:
    """A request that failed; `code` is the Modbus exception code of a REJECTED reply."""

    key: str
    request: Request
    error: LinkError
    code: int | None
    at: Instant
    took_s: float


type TxResult = TxOk | TxFailed


class PortError(Exception):
    """A failed request, classified."""

    def __init__(self, kind: LinkError, code: int | None = None) -> None:
        """Keep the error kind and the Modbus exception code."""
        super().__init__(kind, code)
        self.kind = kind
        self.code = code


# ---------------------------------------------------------------- effects returned by reducers

@dataclass(frozen=True, slots=True)
class Persist:
    """Save the whole state; at most one per batch."""


@dataclass(frozen=True, slots=True)
class RecycleLink:
    """Disconnect a wedged link, under the device lock."""


@dataclass(frozen=True, slots=True)
class Log:
    """A developer-facing log line: a code and its parameters, never user-visible text."""

    level: Literal["debug", "info", "warning", "error"]
    code: str
    params: Mapping[str, str | int | float]


type Effect = Persist | RecycleLink | Log      # the shell publishes every snapshot it commits outside a poll


# ---------------------------------------------------------------- the single pending action of a running write

@dataclass(frozen=True, slots=True)
class AwaitWriteLock:
    """Wait for the write lock."""


@dataclass(frozen=True, slots=True)
class AwaitUntil:
    """Wait out the write spacing, outside the device lock."""

    not_before_mono: float


@dataclass(frozen=True, slots=True)
class AwaitDeviceLock:
    """Wait for the device lock."""


@dataclass(frozen=True, slots=True)
class Transact:
    """Run one request, not before `not_before_mono`, after its `lead` requests in the same R-SEQ sequence.

    `session` pins the link session: with it, R-SEQ sends nothing on another one (a reconnect included), and the
    result is CLOSED. The result is the request's TxOk carrying the lead's replies, or the first failure.
    """

    planned: PlannedRequest
    not_before_mono: float | None = None
    session: int | None = None
    lead: tuple[PlannedRequest, ...] = ()


type Pending = AwaitWriteLock | AwaitUntil | AwaitDeviceLock | Transact


# ---------------------------------------------------------------- shell results fed to WRITE (through write.event_of)

@dataclass(frozen=True, slots=True)
class Check:
    """Admission on arrival."""

    at: Instant


@dataclass(frozen=True, slots=True)
class WriteLocked:
    """The write lock is held."""

    at: Instant


@dataclass(frozen=True, slots=True)
class SlotReady:
    """The write spacing has passed."""

    at: Instant


@dataclass(frozen=True, slots=True)
class DeviceLocked:
    """The device lock is held."""

    at: Instant


@dataclass(frozen=True, slots=True)
class CallerCancelled:
    """The caller went away."""

    at: Instant


@dataclass(frozen=True, slots=True)
class Shutdown:
    """The runtime is quiescing."""

    at: Instant


type WriteInput = Check | WriteLocked | SlotReady | DeviceLocked | TxOk | TxFailed | CallerCancelled | Shutdown


# ---------------------------------------------------------------- protocols

class Port(Protocol):
    """A Modbus link: reads and FC16 writes only; it never sleeps and never times out by itself."""

    @property
    def connected(self) -> bool:
        """True while the underlying connection is open."""

    async def transact(self, request: Request) -> Response:
        """Send one request and return its reply; raise PortError on failure."""

    async def recycle(self) -> None:
        """Disconnect, so that the next request reconnects."""


class Clock(Protocol):
    """The one clock of a runtime."""

    def now(self) -> Instant:
        """Read the monotonic and the wall clock together."""

    def local_day(self, wall: float) -> LocalDay:
        """Return the local day of a wall time."""

    async def sleep_until(self, mono: float) -> None:
        """Sleep until the monotonic clock reaches `mono`."""


# ---------------------------------------------------------------- the engine seam and the core operations

@dataclass(frozen=True, slots=True)
class Decoded:
    """What a cycle's replies decode to."""

    values: Mapping[str, Value]            # channel key -> engineering value (enum channels -> slug or None)
    settings: Mapping[str, int]            # setting key -> raw
    status: Mapping[str, int]              # status word key -> raw u32
    identity: Mapping[str, int | str]      # identity field -> value


@dataclass(frozen=True, slots=True)
class Engine:
    """A protocol engine: a bundle of pure functions over a profile."""

    kind: str
    plan: Callable[[Profile, tuple[str, ...]], tuple[PlannedRequest, ...]]
    plausible: Callable[[Profile, PlannedRequest, Response], bool]
    decode: Callable[[Profile, Mapping[str, Response]], Decoded]
    read_for: Callable[[Profile, str], PlannedRequest]
    encode_write: Callable[[Profile, str, int], Request]


@dataclass(frozen=True, slots=True)
class CoreOps:
    """The pure operations the shell interprets."""

    plan_cycle: Callable[[DeviceState, Instant, Ctx], tuple[PlannedRequest, ...]]
    plausible: Callable[[Ctx, PlannedRequest, Response], bool]
    reduce_cycle: Callable[[DeviceState, tuple[TxResult, ...], Instant, LocalDay, Ctx, EndpointView],
                           tuple[Snapshot, tuple[Effect, ...]]]
    write_begin: Callable[[WriteRequest, WriteCtx], WriteState]
    write_step: Callable[[WriteState, WriteInput, WriteCtx], Step[WriteState]]
    write_finish: Callable[[DeviceState, WriteState, Instant, LocalDay, Ctx],
                           tuple[Snapshot, tuple[Effect, ...], WriteResult]]
    write_result: Callable[[WriteState, Instant], WriteResult]
    write_fallback: Callable[[DeviceState, WriteState, Instant], tuple[DeviceState, WriteResult]]
    plan_action: Callable[[DeviceState, ActionKind, Ctx], tuple[PlannedRequest, ...]]
    reduce_action: Callable[[DeviceState, ActionKind, tuple[TxResult, ...], Instant, LocalDay, Ctx, EndpointView],
                            tuple[Snapshot, tuple[Effect, ...], ActionResult]]
    unlock: Callable[[DeviceState, str, Actor, Instant, LocalDay], tuple[Snapshot, tuple[Effect, ...], ActionResult]]
    reset_energy: Callable[[DeviceState, frozenset[str], Instant, LocalDay],
                           tuple[Snapshot, tuple[Effect, ...], ActionResult]]
    to_persisted: Callable[[DeviceState, Instant], Persisted]
