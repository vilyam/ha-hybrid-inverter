"""Builders of the contract values for the tests: a device state, a context, a snapshot, a write context, a host.

They build the contract dataclasses directly, without the loader and the Store bootstrap; the context comes from the
runtime's own builder:

- `make_state` puts every machine in its initial state: LINK idle, IDENTITY unverified (expecting the profile's own
  model), one BLOCK `due` per block, GRID unknown, one ENERGY counter `empty` per counter, one LOCK `unlocked` per
  writable setting, an empty budget and log;
- `make_ctx` takes the options an entry is created with (`core.options.defaults`, read by `effective`), and the
  runtime's own `core.entry.make_ctx` computes the link timeout, quiet gap, poll and write budgets and the
  integration gap from the profile's timing; the link is the first registered transport the profile lists;
- `make_snapshot` and `make_wctx` wrap a state at an instant (the fake clock's start by default);
- `make_host` is the `Host` a transport opens its ports through, for one holder of one process's shared objects;
- `fixture_regs` reads the holding registers of a register fixture, `fixture_replies` the replies of a text one.

Overrides replace whole fields; a dict, set or list given as an override is frozen, so a test never shares a
mutable value with the reducers.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timezone, tzinfo
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast

from tests.support.links import LINKS
from tests.support.transports import TRANSPORTS
from custom_components.hybrid_inverter.core import entry
from custom_components.hybrid_inverter.core.options import defaults, effective
from custom_components.hybrid_inverter.core.profile import Profile
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, Budget, CounterKind, CounterState,
                                                          Ctx, DeviceState, DomainEvent, EffectiveOptions, EntryView,
                                                          GridPhase, GridState, Identity, IdentityKind, IdentityState,
                                                          InstallFacts, LinkKind, LinkState, LockKind, LockState,
                                                          Snapshot, WriteCtx)
from custom_components.hybrid_inverter.core.types import Instant, LocalDay, SupportLevel
from custom_components.hybrid_inverter.shell.connect import Host
from tests.support.fake_clock import FakeClock
from tests.support.mini_profile import MINI_SERIAL

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
START: Instant = FakeClock().now()          # where a FakeClock starts; the default instant of the builders
_EMPTY: Mapping[Any, Any] = MappingProxyType({})


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping) and not isinstance(value, MappingProxyType):
        return MappingProxyType(dict(value))
    if isinstance(value, set):
        return frozenset(value)
    if isinstance(value, list):
        return tuple(value)
    return value


def _expected(profile: Profile) -> Identity:
    # the identity of the profile's own model: the lowest match value of every match field
    return Identity(MINI_SERIAL, MappingProxyType({field: min(values) for field, values in profile.match.items()}))


def make_state(profile: Profile, **over: Any) -> DeviceState:
    """A device state with every machine of `profile` in its initial state; `over` replaces DeviceState fields."""
    initial = DeviceState(
        seq=0, link=LinkState(LinkKind.IDLE), identity=IdentityState(IdentityKind.UNVERIFIED, _expected(profile)),
        blocks=MappingProxyType({block.key: BlockState(BlockKind.DUE) for block in profile.blocks}),
        values=_EMPTY, settings=_EMPTY, status=_EMPTY, status_baseline=False, identity_values=_EMPTY,
        grid=GridState(GridPhase.UNKNOWN),
        energy=MappingProxyType({c.key: CounterState(CounterKind.EMPTY) for c in profile.energy.counters}),
        locks=MappingProxyType({key: LockState(LockKind.UNLOCKED)
                                for key, spec in profile.settings.items() if spec.write is not None}),
        budget=Budget(), write_log=(), writing=frozenset(), requests=(), epoch_seen=0, saved_mono=None,
        shown_energy=_EMPTY, held=_EMPTY)
    initial = replace(initial, shown_energy=initial.energy)
    if "energy" in over and "shown_energy" not in over:      # the entities show what the test set
        over = {**over, "shown_energy": over["energy"]}
    return replace(initial, **{name: _freeze(value) for name, value in over.items()})


def _options(profile: Profile, facts: InstallFacts, over: Mapping[str, Any]) -> EffectiveOptions:
    """The options of a new entry, as the runtime derives them; `over` replaces EffectiveOptions fields."""
    created = effective(defaults(profile, facts), profile)
    return replace(created, **{key: _freeze(value) for key, value in over.items()})





def make_ctx(profile: Profile, transport: str | None = None, *, support: SupportLevel | None = None,
             serial: str = MINI_SERIAL, facts: InstallFacts = InstallFacts(has_pv=True), tz: tzinfo = timezone.utc,
             **options: Any) -> Ctx:
    """The runtime context of `profile` on the transport of kind `transport` (by default the first registered one the
    profile lists); `options` replaces EffectiveOptions fields of the defaults."""
    if support is None:                   # the model's declared support; a family view takes its first fallback's
        support = profile.support if profile.support is not None else profile.identity.fallbacks[0].support
    kind = transport or next(listed for listed in TRANSPORTS if listed in profile.transports)
    addressed = any(name == "device_id" for name, _ in TRANSPORTS[kind].link.fields())   # a link with a unit id
    link = LINKS[kind](**({"device_id": int(profile.link.values.get("device_id", 1))} if addressed else {}))
    view = EntryView(serial, link, profile.family_id, profile.model_id, Identity(serial, _EMPTY), facts)
    return entry.make_ctx(profile, support, view, _options(profile, facts, options),
                          entry.link_timing(profile, kind), tz, TRANSPORTS[kind].opening_s)


def make_snapshot(state: DeviceState, at: Instant | None = None, day: LocalDay | None = None, *,
                  events: tuple[DomainEvent, ...] = ()) -> Snapshot:
    """A snapshot of `state` at `at` (the fake clock's start) on `day` (the UTC day of `at`)."""
    at = START if at is None else at
    return Snapshot(state, tuple(events), at, FakeClock().local_day(at.wall) if day is None else day)


def make_wctx(state: DeviceState, ctx: Ctx, now: Instant | None = None, *, closing: bool = False,
              epoch: int | None = None) -> WriteCtx:
    """The context of one WRITE step at `now` (the fake clock's start), in the state's link session by default."""
    return WriteCtx(state, ctx, START if now is None else now, closing, state.epoch_seen if epoch is None else epoch)


def make_host(holder: str = "entry", shared: dict[str, Any] | None = None, *, present: bool = True) -> Host:
    """The host of `holder`: `shared` holds the process's shared objects (one dict for every holder of one process);
    a device path is present unless `present` says not, and a USB tty has an alias under /dev/serial/by-id."""
    store: dict[str, Any] = {} if shared is None else shared

    def shared_object(key: str, make: Callable[[], Any]) -> Any:
        if key not in store:
            store[key] = make()
        return store[key]

    async def serial_present(path: str) -> bool:
        return present

    async def serial_by_id(path: str) -> str:
        return f"/dev/serial/by-id/usb-adapter-{path[5:]}" if path.startswith("/dev/ttyUSB") else path

    return cast(Host, SimpleNamespace(holder=holder, shared=shared_object, serial_present=serial_present,
                                      serial_by_id=serial_by_id))


def fixture_regs(name: str) -> dict[int, int]:
    """The holding registers of `tests/fixtures/<name>.json`, a register fixture, by address."""
    raw = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return {int(address): int(value) for address, value in raw["holding"].items()}


def fixture_replies(name: str) -> dict[str, Any]:
    """The replies of `tests/fixtures/<name>.json`, a text fixture, by command: each one the list of its fields, as
    the file holds it."""
    return dict(json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["replies"])
