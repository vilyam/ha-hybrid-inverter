"""The schedule simulation (V13) and the read-path test helpers it is built from.

- `simulate(profile, live_s, settings_s, hours)` runs the real `plan_cycle` and `reduce_cycle` on a `FakeClock`
  against a healthy device, the unit of the profile's own fixture whatever its engine: every reply is plausible, the
  identity reads as the profile's own model, and the next poll starts as Home Assistant schedules it. The report
  says which slow blocks lost freshness in steady state and how far apart their reads were.
- `run_plan` runs one plan the way the shell's `run_sequence` does (DEVELOPING §7.7): one request at a time, the
  endpoint's quiet gap honoured, the last reply stamped, an implausible reply failed, and the first abort-class
  failure ending the sequence. It is synchronous: the device is a function of the request. A request takes
  `request_s(profile)`: the family's healthy cycle shared by the requests a cycle may send, so a slow line pays its
  own time.
- `own_identity` and `identity_registers` give the identity a profile reads on its own fixture (a synthetic one for a
  profile without a fixture, such as the mini profile) and the registers that read as it: the device of a profile
  without a fixture.
- `shipped_catalogue`, `shipped_profile` and `SHIPPED` come from `tests/support/fixtures.py`.
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType

from custom_components.hybrid_inverter.core.canon import SERIAL
from custom_components.hybrid_inverter.core.cycle import reduce_cycle
from custom_components.hybrid_inverter.core.effects import (Effect, PlannedRequest, PortError, Response, TxFailed,
                                                            TxOk, TxResult)
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ReadRegisters
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import ascii_words
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.core.schedule import plan_cycle
from custom_components.hybrid_inverter.core.specs import block_fresh
from custom_components.hybrid_inverter.core.state import (Ctx, DeviceState, EndpointView, Identity, IdentityKind,
                                                          IdentityState, Snapshot)
from custom_components.hybrid_inverter.core.types import ABORTS, QUIETS, Cadence, LinkError
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Codec
from tests.support.builders import make_ctx, make_state
from tests.support.fake_clock import FakeClock
from tests.support.fixtures import fixtures_of, identity_of, responses, shipped_ids
from custom_components.hybrid_inverter.core.blocks import plausible as core_plausible

HA_OFFSET_S = 0.05       # the earliest sub-second offset of HA's poll timer (HA:helpers/event.py L87)
SHIPPED = shipped_ids()

type Device = Callable[[PlannedRequest], Response | PortError]


@dataclass
class Endpoint:
    """The part of the shell's endpoint record a cycle reads and run_sequence writes."""

    epoch: int = 1
    last_reply_mono: float | None = None
    quiet_until_mono: float = 0.0

    def view(self) -> EndpointView:
        """What reduce_cycle reads."""
        return EndpointView(self.epoch, self.last_reply_mono)


@dataclass(frozen=True)
class ScheduleReport:
    """The outcome of a schedule simulation; intervals and staleness count from the steady state on."""

    cycles: int
    cycle_s: float                                   # the longest time from one poll's start to the next
    busy_s: float                                    # the longest poll sequence
    intervals_s: Mapping[str, float]                 # per slow block: the longest time between two of its reads
    stale: tuple[str, ...]                           # slow blocks that were not fresh at some steady-state poll
    reads: Mapping[str, int] = field(default_factory=dict)   # per slow block: how often it was read


def request_s(profile: Profile) -> float:
    """What one answered request takes: the family's healthy cycle over the most requests a cycle sends (the identity
    group, every live block and the slow slots), so a slow line pays its own time (DEVELOPING §7.3)."""
    timing = profile.timing
    live = sum(1 for block in profile.blocks if block.cadence == Cadence.LIVE)
    return timing.healthy_cycle_s / (len(profile.identity.blocks) + live + timing.max_slow_per_cycle)


def run_plan(plan: tuple[PlannedRequest, ...], device: Device, clock: FakeClock, *,
             plausible: Callable[[PlannedRequest, Response], bool], link_timeout_s: float, quiet_s: float,
             per_request_s: float, endpoint: Endpoint) -> tuple[TxResult, ...]:
    """Run a plan as R-SEQ does: honour the quiet gap, stamp replies, fail implausible ones, stop at an abort; a
    request takes `per_request_s`, a timeout the link timeout."""
    out: list[TxResult] = []
    for planned in plan:
        clock.advance(max(0.0, endpoint.quiet_until_mono - clock.mono))
        reply = device(planned)
        took = link_timeout_s if isinstance(reply, PortError) and reply.kind == LinkError.TIMEOUT else per_request_s
        clock.advance(took)
        at = clock.now()
        if isinstance(reply, PortError):
            result: TxResult = TxFailed(planned.key, planned.request, reply.kind, reply.code, at, took)
        else:
            result = TxOk(planned.key, planned.request, reply, at, took)
        if isinstance(result, TxOk) or result.error == LinkError.REJECTED:
            endpoint.last_reply_mono = at.mono
        if isinstance(result, TxOk) and not plausible(planned, result.response):
            result = TxFailed(planned.key, planned.request, LinkError.IMPLAUSIBLE, None, at, took)
        if isinstance(result, TxFailed) and result.error in QUIETS:
            endpoint.quiet_until_mono = max(endpoint.quiet_until_mono, at.mono + quiet_s)
        out.append(result)
        if isinstance(result, TxFailed) and result.error in ABORTS:
            break
    return tuple(out)


def image_device(registers: Mapping[int, int]) -> Device:
    """A device that answers every read from a register image (zeros elsewhere)."""
    def answer(planned: PlannedRequest) -> Response:
        request = planned.request
        assert isinstance(request, ReadRegisters)
        return tuple(registers.get(request.address + offset, 0) for offset in range(request.count))
    return answer


def fixture_device(profile: Profile, fixture: str) -> Device:
    """A device that answers every block of a profile as the fixture's unit does, whatever its engine."""
    replies = responses(profile, fixture)
    return lambda planned: replies[planned.key]


def _serial_for(pattern: str) -> str:
    serial = next((text for size in range(1, 65) if re.fullmatch(pattern, text := "1" * size)), None)
    if serial is None:
        raise ValueError(f"no synthetic serial matches {pattern}")
    return serial


def own_identity(profile: Profile) -> Identity:
    """The identity the profile reads on its own first fixture; without one, a synthetic serial and the lowest match
    value of each field (never invented zeros for a shipped profile, whose `accept` may refuse them)."""
    for fixture in fixtures_of(profile):
        read = identity_of(fixture)
        assert read is not None
        return read[1]
    plan = profile.identity
    fields = {name: min(profile.match.get(name, {0})) for name in plan.fields if name != SERIAL}
    return Identity(_serial_for(plan.serial_pattern), MappingProxyType(fields))


def _encode(reg: Reg, value: int | str) -> dict[int, int]:
    if reg.codec == Codec.ASCII:
        return dict(enumerate(ascii_words(str(value), reg.words), reg.address))
    number = int(value)
    if reg.codec == Codec.U32:
        return {reg.address: number >> 16 & 0xFFFF, reg.low or 0: number & 0xFFFF}
    return {reg.address: number & 0xFFFF}


def identity_registers(profile: Profile, identity: Identity) -> dict[int, int]:
    """The registers of the identity group that read as `identity`."""
    plan = profile.identity
    values = dict(identity.flat())
    return {address: word for name, spec in plan.fields.items()
            for address, word in _encode(spec.at, values[name]).items()}


def poll(state: DeviceState, ctx: Ctx, device: Device, clock: FakeClock, endpoint: Endpoint, *,
         plausible: Callable[[PlannedRequest, Response], bool] | None = None
         ) -> tuple[Snapshot, tuple[Effect, ...], tuple[TxResult, ...]]:
    """One poll as the shell runs it: plan, R-SEQ (the engine's canaries by default), reduce when it ended."""
    now = clock.now()
    check = plausible or partial(core_plausible, ctx.profile)
    results = run_plan(plan_cycle(state, now, ctx), device, clock, plausible=check, link_timeout_s=ctx.link_timeout_s,
                       quiet_s=ctx.quiet_s, per_request_s=request_s(ctx.profile), endpoint=endpoint)
    later = clock.now()
    snapshot, effects = reduce_cycle(state, results, later, clock.local_day(later.wall), ctx, endpoint.view())
    return snapshot, effects, results


def next_poll(clock: FakeClock, live_s: float) -> None:
    """Wait for the next poll as HA's timer starts it: whole seconds, an offset, the interval."""
    # HA:helpers/update_coordinator.py L283: int(loop.time()) + self._microsecond + update_interval
    clock.advance(math.floor(clock.mono) + HA_OFFSET_S + live_s - clock.mono)


def _longest(times: list[float], since: float) -> float:
    gaps = [later - earlier for earlier, later in zip(times, times[1:]) if earlier >= since]
    return max(gaps, default=math.inf)


def simulate(profile: Profile, live_s: float, settings_s: float, hours: float) -> ScheduleReport:
    """Poll a healthy device for `hours` of fake time; steady state begins once every slow block was read."""
    clock = FakeClock()
    ctx = make_ctx(profile, live_interval_s=int(live_s), settings_interval_s=int(settings_s))
    expected, fixtures = own_identity(profile), fixtures_of(profile)
    state = make_state(profile, identity=IdentityState(IdentityKind.UNVERIFIED, expected))
    device = fixture_device(profile, fixtures[0]) if fixtures else image_device(identity_registers(profile, expected))
    endpoint = Endpoint()
    slow = [block.key for block in profile.blocks if block.cadence in (Cadence.STATUS, Cadence.SETTINGS)]
    reads: dict[str, list[float]] = {key: [] for key in slow}
    starts: list[float] = []
    busy = 0.0
    stale: set[str] = set()
    steady: float | None = None
    end = clock.mono + hours * 3600
    while clock.mono < end:
        now = clock.now()
        starts.append(now.mono)
        if steady is not None:
            stale |= {key for key in slow if not block_fresh(state, key, now, ctx)}
        snapshot, _, results = poll(state, ctx, device, clock, endpoint, plausible=lambda *_: True)
        state, busy = snapshot.state, max(busy, clock.mono - now.mono)
        for result in results:
            if isinstance(result, TxOk) and result.key in reads:
                reads[result.key].append(result.at.mono)
        if steady is None and all(reads.values()):
            steady = clock.mono
        next_poll(clock, live_s)
    since = math.inf if steady is None else steady
    return ScheduleReport(
        cycles=len(starts), cycle_s=max((b - a for a, b in zip(starts, starts[1:])), default=0.0), busy_s=busy,
        intervals_s=MappingProxyType({key: _longest(times, since) for key, times in reads.items()}),
        stale=tuple(sorted(stale)), reads=MappingProxyType({key: len(times) for key, times in reads.items()}))
