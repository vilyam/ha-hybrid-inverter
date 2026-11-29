"""The write guard (DEVELOPING §8.2-§8.5): every admission row in order, the first failure winning, the writable set,
the actor matrix, bounds, and the one encoder and decoder of setting values.

The helpers at the top build a device that every row admits a write on; the other write-path tests import them.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta, timezone
from types import MappingProxyType
from typing import Any

import pytest

from custom_components.hybrid_inverter.engines.modbus_blocks.registers import RegisterBlock
from custom_components.hybrid_inverter.core import guard
from custom_components.hybrid_inverter.core.i18n import fmt_local_time
from custom_components.hybrid_inverter.core.expr import Cmp, Key, Lit
from custom_components.hybrid_inverter.core.profile import ModeRule, Profile, Rule, SettingSpec
from custom_components.hybrid_inverter.engines.modbus_blocks.registers import Reg
from custom_components.hybrid_inverter.core.state import (BlockKind, BlockState, Ctx, DeviceState, IdentityKind,
                                                          LinkKind, LinkState, LockKind, LockState, Refusal,
                                                          WriteCtx, WriteRequest)
from custom_components.hybrid_inverter.core.types import (Actor, Cadence, ControlLevel, Instant, Kind, LockReason,
                                                          RefusalReason, SupportLevel)
from tests.support.builders import START, make_ctx, make_state, make_wctx
from tests.support.mini_profile import MINI_PROFILE, MINI_REGISTERS
from tests.support.fixtures import shipped_profile
from custom_components.hybrid_inverter.core.blocks import decode

KEY = "max_ac_charge_current"            # MINI: number, control tier, unverified, 20-600 step 10, cap charge current
R = RefusalReason


# --------------------------------------------------------------------- a device every row admits a write on

def block_words(profile: Profile, key: str, registers: Mapping[int, int]) -> tuple[int, ...]:
    """The reply words of one block from a register image (0 where the image has none)."""
    block = next(b for b in (*profile.blocks, *profile.identity.blocks) if b.key == key)
    return tuple(registers.get(address, 0) for address in range(block.start, block.start + block.count))


def ready_ctx(profile: Profile = MINI_PROFILE, **options: Any) -> Ctx:
    """The context of a FULL profile on a serial link at the expert level (every write policy allowed)."""
    return make_ctx(profile, **{"control": ControlLevel.EXPERT, **options})


def ready_state(profile: Profile = MINI_PROFILE, registers: Mapping[int, int] = MINI_REGISTERS, *,
                at: Instant = START, **over: Any) -> DeviceState:
    """Identity confirmed, LINK up, every block read at `at` from `registers` and ingested; `over` replaces fields."""
    decoded = decode(
        profile, {b.key: block_words(profile, b.key, registers) for b in profile.blocks})
    state = make_state(profile)
    fields = dict(
        link=LinkState(LinkKind.UP, since=at, session=1),
        identity=replace(state.identity, kind=IdentityKind.CONFIRMED, next_read_mono=at.mono + 3_600.0),
        blocks={b.key: BlockState(BlockKind.WAITING, at.mono + 60.0, 0, at.mono) for b in profile.blocks},
        values=decoded.values, settings=decoded.settings, status=decoded.status, status_baseline=True)
    return make_state(profile, **{**fields, **over})


def pre_read(profile: Profile = MINI_PROFILE, registers: Mapping[int, int] = MINI_REGISTERS,
             block: str = "config") -> Mapping[str, int]:
    """The setting raws a pre-read of `block` gives."""
    return decode(profile, {block: block_words(profile, block, registers)}).settings


def ask(value: object = 30.0, key: str = KEY, actor: Actor = Actor.ADMIN, at: Instant = START) -> WriteRequest:
    """A write request of an admin (the default) for `key`."""
    return WriteRequest("request-1", key, value, actor, None if actor == Actor.SYSTEM else "user-1", at)


def raw_of(req: WriteRequest, profile: Profile = MINI_PROFILE) -> int | None:
    try:
        return guard.encode(profile.settings[req.key], req.value, profile.enums)
    except guard.EncodeError:
        return None


def with_setting(profile: Profile, key: str, **fields: Any) -> Profile:
    """A profile whose setting `key` has other fields (a WritePolicy field when given as `write_<field>`)."""
    spec = profile.settings[key]
    write = {name[6:]: value for name, value in fields.items() if name.startswith("write_")}
    own = {name: value for name, value in fields.items() if not name.startswith("write_")}
    spec = replace(spec, **own, **({"write": replace(spec.write, **write)} if write else {}))
    return replace(profile, settings=MappingProxyType({**profile.settings, key: spec}))


# --------------------------------------------------------------------- every row in order, the first failure winning

@dataclass(frozen=True)
class Case:
    """One admission question: a request, its raw, and the moment it is asked in."""

    req: WriteRequest
    raw: int | None
    state: DeviceState
    ctx: Ctx
    closing: bool = False

    @property
    def wctx(self) -> WriteCtx:
        return make_wctx(self.state, self.ctx, closing=self.closing)

    def static(self, *, arrival: bool = True) -> Refusal | None:
        return guard.static_check(self.req, self.raw, self.wctx, arrival=arrival)

    def dynamic(self, fresh: Mapping[str, int] | None = None,
                values: Mapping[str, object] | None = None) -> Refusal | None | str:
        """The dynamic rows on a pre-read of the config block (setting raws), with `values` its channel values."""
        return guard.dynamic_check(self.req, self.raw, pre_read() if fresh is None else fresh,
                                   MappingProxyType(dict(values or {})), self.wctx)


def ready_case(value: object = 30.0, key: str = KEY) -> Case:
    req = ask(value, key)
    return Case(req, raw_of(req), ready_state(), ready_ctx())


def _state(case: Case, **fields: Any) -> Case:
    return replace(case, state=replace(case.state, **fields))


def _ctx(case: Case, **fields: Any) -> Case:
    return replace(case, ctx=replace(case.ctx, **fields))


def _options(case: Case, **fields: Any) -> Case:
    return _ctx(case, options=replace(case.ctx.options, **fields))


def _budget(case: Case, **fields: Any) -> Case:
    return _state(case, budget=replace(case.state.budget, **fields))


def _locked(case: Case) -> Case:
    lock = LockState(LockKind.LOCKED, LockReason.MISMATCH, START.wall, 300, 250)
    return _state(case, locks=MappingProxyType({**case.state.locks, KEY: lock}))


def _value(value: object) -> Callable[[Case], Case]:
    def apply(case: Case) -> Case:
        req = replace(case.req, value=value)
        return replace(case, req=req, raw=raw_of(req))
    return apply


def _stale_live(case: Case) -> Case:
    blocks = {**case.state.blocks, "live": replace(case.state.blocks["live"], ok_mono=START.mono - 1_000.0)}
    return _state(case, blocks=MappingProxyType(blocks))


NEVER_WRITTEN = replace(MINI_PROFILE, unwritable=MINI_PROFILE.unwritable | {KEY})   # the engine refuses KEY
DAY_OF_WRITES = tuple(START.wall - 3_600.0 + i for i in range(20))       # the default limit of 20, an hour ago

# (row, its refusal, the change that breaks only that row), in the order of DEVELOPING §8.2
STATIC_ROWS: tuple[tuple[int, RefusalReason, Callable[[Case], Case]], ...] = (
    (1, R.SHUTTING_DOWN, lambda c: replace(c, closing=True)),
    (2, R.NOT_WRITABLE, lambda c: _ctx(c, profile=NEVER_WRITTEN)),
    (3, R.SUPPORT_LEVEL, lambda c: _ctx(c, support=SupportLevel.MONITOR)),
    (4, R.CONTROL_LEVEL, lambda c: _options(c, control=ControlLevel.OWNER)),
    (5, R.ACTOR, lambda c: replace(c, req=replace(c.req, actor=Actor.USER))),
    (6, R.IDENTITY, lambda c: _state(c, identity=replace(c.state.identity, kind=IdentityKind.SUSPECT))),
    (7, R.LOCKED, _locked),
    (8, R.BUSY, lambda c: _state(c, writing=frozenset({KEY}))),
    (9, R.INVALID_VALUE, _value("thirty")),
    (10, R.OUT_OF_RANGE, _value(70.0)),
    (11, R.LINK_DOWN, lambda c: _state(c, link=replace(c.state.link, kind=LinkKind.DEGRADED))),
    (12, R.LIVE_STALE, _stale_live),
    (13, R.RATE_SETTING, lambda c: _budget(c, last_by_key=MappingProxyType({KEY: START.wall - 10.0}))),
    (14, R.RATE_DAILY, lambda c: _budget(c, stamps=DAY_OF_WRITES)),
)


def broken(row: int) -> Case:
    """A case that breaks `row` and every later row (applied from the last, so the earlier row wins a conflict)."""
    case = ready_case()
    for number, _, change in reversed(STATIC_ROWS):
        if number >= row:
            case = change(case)
    return case


def test_the_ready_case_passes_every_row() -> None:
    case = ready_case()
    assert case.raw == 300
    assert case.static() is None
    assert case.static(arrival=False) is None
    assert case.dynamic() is None


@pytest.mark.parametrize("row, reason, change", STATIC_ROWS, ids=[f"row{r[0]}-{r[1]}" for r in STATIC_ROWS])
def test_each_static_row_refuses_alone(row: int, reason: RefusalReason, change: Callable[[Case], Case]) -> None:
    refusal = change(ready_case()).static()
    assert refusal is not None and refusal.reason == reason


@pytest.mark.parametrize("row, reason", [(r[0], r[1]) for r in STATIC_ROWS], ids=[f"row{r[0]}" for r in STATIC_ROWS])
def test_the_first_failing_static_row_wins(row: int, reason: RefusalReason) -> None:
    refusal = broken(row).static()
    assert refusal is not None and refusal.reason == reason


def test_busy_only_on_arrival() -> None:
    case = _state(ready_case(), writing=frozenset({KEY}))
    assert case.static().reason == R.BUSY
    assert case.static(arrival=False) is None
    assert case.dynamic() is None                    # the request's own key is in `writing` at the pre-read


@pytest.mark.parametrize("row, reason, change", [r for r in STATIC_ROWS if r[0] != 8],
                         ids=[f"row{r[0]}-{r[1]}" for r in STATIC_ROWS if r[0] != 8])
def test_the_dynamic_check_reruns_every_static_row_but_busy(row: int, reason: RefusalReason,
                                                            change: Callable[[Case], Case]) -> None:
    refusal = change(ready_case()).dynamic()
    assert isinstance(refusal, Refusal) and refusal.reason == reason


def test_raw_none_is_an_invalid_value() -> None:
    case = replace(ready_case(), raw=None)
    assert case.static() == Refusal(R.INVALID_VALUE, placeholders=MappingProxyType({"value": "30.0"}))


def test_a_missing_lock_counts_as_unlocked() -> None:
    case = _state(ready_case(), locks=MappingProxyType({}))
    assert case.static() is None and case.dynamic() is None


def test_a_locked_setting_names_its_display_program() -> None:
    refusal = _locked(ready_case()).static()
    assert refusal == Refusal(R.LOCKED, placeholders=MappingProxyType({"program": "11"}))
    no_program = _ctx(_locked(ready_case()), profile=with_setting(MINI_PROFILE, KEY, write_lcd_program=None))
    assert no_program.static().placeholders == {"program": "—"}


def test_out_of_range_gives_the_writable_range_in_engineering_units() -> None:
    assert _value(70.0)(ready_case()).static() == Refusal(R.OUT_OF_RANGE, placeholders=MappingProxyType(
        {"min": "2.0", "max": "60.0", "unit": "A"}))
    capped = _options(_value(40.0)(ready_case()), charge_current_max_a=35.0)
    assert capped.static().placeholders == {"min": "2.0", "max": "35.0", "unit": "A"}
    assert _value(25.55)(ready_case()).raw is None            # between two raws: does not encode
    assert _value(25.5)(ready_case()).static().reason == R.OUT_OF_RANGE      # raw 255 is off the step of 10
    assert _value(25.0)(ready_case()).static() is None                       # raw 250 is on it


def test_special_raws_are_refused() -> None:
    assert MINI_PROFILE.settings[KEY].special == {0: "off"}
    assert _value(0.0)(ready_case()).static().reason == R.OUT_OF_RANGE      # raw 0, outside the range
    assert _value("off")(ready_case()).static().reason == R.INVALID_VALUE   # a slug is no number


def test_a_value_outside_the_writable_values_is_refused() -> None:
    case = ready_case("sol", "output_source_priority")         # in the enum, not in write.values (uti, sbu)
    assert case.raw == 2
    assert case.static() == Refusal(R.INVALID_VALUE, placeholders=MappingProxyType({"value": "SOL"}))
    assert ready_case("sbu", "output_source_priority").static() is None
    assert ready_case("nope", "output_source_priority").static().placeholders == {"value": "nope"}


def test_retry_at_is_local_time_in_the_context_zone() -> None:
    kyiv = timezone(timedelta(hours=2))
    case = _ctx(_budget(ready_case(), last_by_key=MappingProxyType({KEY: START.wall - 10.0})), tz=kyiv)
    refusal = case.static()
    assert refusal == Refusal(R.RATE_SETTING, placeholders=MappingProxyType(
        {"retry_at": fmt_local_time(START.wall + 50.0, kyiv)}))
    assert refusal.placeholders["retry_at"] == "12:00"         # 10:00:50 UTC is 12:00 at UTC+2
    daily = _ctx(_budget(ready_case(), stamps=DAY_OF_WRITES), tz=kyiv).static()
    assert daily == Refusal(R.RATE_DAILY, placeholders=MappingProxyType(
        {"limit": "20", "retry_at": fmt_local_time(DAY_OF_WRITES[0] + 86_400.0, kyiv)}))


def test_freshness_comes_only_from_block_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    stale: set[str] = set()

    def fresh(state: DeviceState, block: str, at: Instant, ctx: Ctx) -> bool:
        asked.append(block)
        return block not in stale
    monkeypatch.setattr(guard, "block_fresh", fresh)
    assert _stale_live(ready_case()).static() is None and "live" in asked     # the state alone would say stale
    stale.add("live")
    assert ready_case().static().reason == R.LIVE_STALE
    stale.clear()
    assert limits_case(ok_mono=START.mono - 1_000.0).dynamic() is None       # stale by the state, fresh by the rule
    stale.add("limits")
    assert limits_case(ok_mono=START.mono).dynamic() == Refusal(R.UNKNOWN_CURRENT)


def test_an_optional_live_block_the_device_does_not_have_does_not_hold_writes_back() -> None:
    blocks = ready_case().state.blocks
    absent = _state(ready_case(), blocks=MappingProxyType({**blocks, "pv": BlockState(BlockKind.UNSUPPORTED)}))
    assert absent.static() is None
    backing_off = BlockState(BlockKind.BACKOFF, START.mono + 30.0, 2, START.mono - 1_000.0)
    stale = _state(ready_case(), blocks=MappingProxyType({**blocks, "pv": backing_off}))
    assert stale.static().reason == R.LIVE_STALE


# --------------------------------------------------------------------- the dynamic rows (DEVELOPING §8.3)

def test_row_16_a_mode_rule_refuses_with_its_id() -> None:
    fault = _state(ready_case(), values=MappingProxyType({**ready_state().values, "mode": "fault"}))
    assert fault.dynamic() == Refusal(R.MODE, "fault_mode")
    renamed = replace(MINI_PROFILE, mode_rules=(ModeRule("no_writes_in_fault", None, Cmp(Key("mode"), "!=", Lit(3))),))
    assert _ctx(fault, profile=renamed).dynamic() == Refusal(R.MODE, "no_writes_in_fault")


def test_a_mode_rule_covers_only_its_settings() -> None:
    other = replace(MINI_PROFILE, mode_rules=(ModeRule("standby_only", frozenset({"bulk_charge_voltage"}),
                                                       Cmp(Key("mode"), "==", Lit(0))),))
    case = _ctx(ready_case(), profile=other)                       # the mode is line (1), not standby
    assert case.dynamic() is None
    bulk = replace(case, req=ask(28.0, "bulk_charge_voltage"), raw=280)
    assert bulk.dynamic() == Refusal(R.MODE, "standby_only")


def test_row_17_an_unknown_mode_is_never_guessed() -> None:
    unknown = _state(ready_case(), values=MappingProxyType({**ready_state().values, "mode": None}))
    assert unknown.dynamic() == Refusal(R.UNKNOWN_CURRENT)
    assert ready_case().dynamic(values={"mode": None}) == Refusal(R.UNKNOWN_CURRENT)     # an unmapped raw read now


def test_the_pre_read_s_mode_wins_over_the_last_poll_s() -> None:
    """A mode rule is judged on the mode read under the device lock, whatever the snapshot still says."""
    assert ready_case().dynamic(values={"mode": "fault"}) == Refusal(R.MODE, "fault_mode")
    fault = _state(ready_case(), values=MappingProxyType({**ready_state().values, "mode": "fault"}))
    assert fault.dynamic(values={"mode": "line"}) is None


def test_row_6_a_link_session_since_the_last_poll_refuses_on_identity() -> None:
    """A reconnect after the poll that confirmed the identity: refused on arrival and on the pre-read alike."""
    case = ready_case()
    later = make_wctx(case.state, case.ctx, epoch=case.state.epoch_seen + 1)
    assert guard.static_check(case.req, case.raw, later, arrival=True) == Refusal(R.IDENTITY)
    assert guard.dynamic_check(case.req, case.raw, pre_read(), MappingProxyType({}), later) == Refusal(R.IDENTITY)


def test_admission_blocks_are_what_the_dynamic_rows_judge_with_the_setting_s_own_last() -> None:
    assert guard.admission_blocks(MINI_PROFILE, KEY) == ("live", "config")      # fault_mode reads the live mode
    assert guard.admission_blocks(replace(MINI_PROFILE, mode_rules=()), KEY) == ("config",)
    assert guard.admission_blocks(LIMITS, KEY) == ("live", "limits", "config")  # a rule key in another block
    model_2 = shipped_profile("anj_4000w_24v_p1")
    assert {guard.admission_blocks(model_2, key) for key, spec in model_2.settings.items() if spec.write} == {
        ("live", "config"), ("live", "reg350")}


# a second settings block whose setting bounds the written one: a rule key outside the pre-read block
LIMITS = replace(
    MINI_PROFILE,
    blocks=(*MINI_PROFILE.blocks, RegisterBlock("limits", Cadence.SETTINGS, start=210, count=1)),
    settings=MappingProxyType({**MINI_PROFILE.settings, "max_discharge_current": SettingSpec(
        "max_discharge_current", Reg(210), "limits", Kind.NUMBER, 0.1)}),
    rules=(*MINI_PROFILE.rules, Rule("ac_le_discharge", Cmp(Key(KEY), "<=", Key("max_discharge_current")))))


def limits_case(*, ok_mono: float | None, registers: Mapping[int, int] | None = None) -> Case:
    image = {**MINI_REGISTERS, 210: 350} if registers is None else registers
    state = ready_state(LIMITS, image)
    blocks = {**state.blocks, "limits": BlockState(BlockKind.WAITING, START.mono + 60.0, 0, ok_mono)}
    return Case(ask(), 300, replace(state, blocks=MappingProxyType(blocks)), ready_ctx(LIMITS))


def test_row_17_a_stale_rule_key_outside_the_pre_read_block_is_unknown() -> None:
    assert limits_case(ok_mono=START.mono).dynamic() is None                       # 30.0 <= 35.0, read just now
    assert limits_case(ok_mono=START.mono - 1_000.0).dynamic() == Refusal(R.UNKNOWN_CURRENT)
    assert limits_case(ok_mono=None).dynamic() == Refusal(R.UNKNOWN_CURRENT)       # never read
    no_value = limits_case(ok_mono=START.mono)
    no_value = _state(no_value, settings=MappingProxyType(
        {k: v for k, v in no_value.state.settings.items() if k != "max_discharge_current"}))
    assert no_value.dynamic() == Refusal(R.UNKNOWN_CURRENT)
    over = limits_case(ok_mono=START.mono, registers={**MINI_REGISTERS, 210: 250})
    assert over.dynamic() == Refusal(R.RULE, "ac_le_discharge", MappingProxyType(
        {"max_ac_charge_current": "20.0", "max_discharge_current": "25.0"}))


def test_row_18_a_failed_rule_names_its_id_and_the_current_values() -> None:
    fresh = pre_read(registers={**MINI_REGISTERS, 202: 250})       # the total charge current is now 25.0 A
    assert ready_case().dynamic(fresh) == Refusal(R.RULE, "ac_charge_le_total", MappingProxyType(
        {"max_ac_charge_current": "20.0", "max_charge_current": "25.0"}))


@pytest.mark.parametrize("total", [250, 300, 700])    # max_charge_current, which bounds the AC charge current
def test_every_value_the_rows_admit_lies_within_the_bounds_the_ui_shows(total: int) -> None:
    """The derived bounds are necessary conditions of the rules row 18 checks (DEVELOPING §8.4): no row of their own."""
    fresh = pre_read(registers={**MINI_REGISTERS, 202: total})
    for raw in range(0, 1_000, 5):
        case = replace(ready_case(), raw=raw)
        low, high, _ = guard.bounds(KEY, case.wctx, fresh)
        assert case.dynamic(fresh) not in (None, "skip") or low <= raw <= high


def test_row_20_skip_only_on_fresh_values() -> None:
    case = ready_case()
    assert case.dynamic(pre_read(registers={**MINI_REGISTERS, 203: 300})) == "skip"
    polled = _state(case, settings=MappingProxyType({**case.state.settings, KEY: 300}))   # the poll says 30.0 A
    assert polled.dynamic() is None                                 # the pre-read says 20.0 A: write
    assert ready_case(20.0).dynamic() == "skip"


def test_rules_come_before_the_skip() -> None:
    fresh = pre_read(registers={**MINI_REGISTERS, 202: 250, 203: 300})    # set already, but against the rule now
    assert ready_case().dynamic(fresh).reason == R.RULE


# --------------------------------------------------------------------- bounds (DEVELOPING §8.4)

def test_bounds_are_static_range_cap_and_derived() -> None:
    wctx = ready_case().wctx
    assert guard.bounds(KEY, wctx, {}) == (20, 400, 10)                       # max_charge_current 40.0 A bounds it
    assert guard.bounds(KEY, wctx, pre_read(registers={**MINI_REGISTERS, 202: 700})) == (20, 600, 10)  # static max
    capped = _options(ready_case(), charge_current_max_a=35.0).wctx
    assert guard.bounds(KEY, capped, {}) == (20, 350, 10)
    assert guard.bounds("bulk_charge_voltage", wctx, {}) == (270, 288, 1)     # float 27.0 V below, 1.2 x 24 V cap above
    assert guard.bounds("output_source_priority", wctx, {}) is None
    assert guard.bounds("max_charge_current", wctx, {}) is None               # no write policy


def test_a_cap_between_two_steps_rounds_down() -> None:
    wctx = _options(ready_case(), charge_voltage_max_v=28.86).wctx
    assert guard.bounds("bulk_charge_voltage", wctx, {})[1] == 288


def test_bounds_never_use_a_stale_rule_key() -> None:
    assert guard.bounds(KEY, limits_case(ok_mono=START.mono).wctx, {}) == (20, 350, 10)
    assert guard.bounds(KEY, limits_case(ok_mono=START.mono - 1_000.0).wctx, {}) == (20, 400, 10)


def test_an_empty_interval_refuses_every_value() -> None:
    case = _options(ready_case(), charge_current_max_a=1.0)                   # cap 10 raw, below the minimum of 20
    assert guard.bounds(KEY, case.wctx, {}) == (20, 10, 10)
    assert case.static() == Refusal(R.OUT_OF_RANGE, placeholders=MappingProxyType(
        {"min": "2.0", "max": "1.0", "unit": "A"}))


# --------------------------------------------------------------------- who may write what (DEVELOPING §8.5)

def test_writable_keys_of_the_mini_profile() -> None:
    keys = {level: guard.writable_keys(MINI_PROFILE, SupportLevel.FULL, level) for level in ControlLevel}
    assert keys == {ControlLevel.MONITOR: frozenset(), ControlLevel.OWNER: {"output_source_priority"},
                    ControlLevel.EXPERT: {"output_source_priority", KEY, "bulk_charge_voltage"}}
    assert guard.writable_keys(NEVER_WRITTEN, SupportLevel.FULL, ControlLevel.EXPERT) == {
        "output_source_priority", "bulk_charge_voltage"}


@pytest.mark.parametrize("profile_id, owner, expert", [
    ("anl_4200t_24l_w", set(), 18),
    ("anj_4000w_24v_p1", {301, 331, 341, 342}, 20),
])
def test_writable_keys_of_the_shipped_models(profile_id: str, owner: set[int], expert: int) -> None:
    profile = shipped_profile(profile_id)
    at_owner = guard.writable_keys(profile, SupportLevel.FULL, ControlLevel.OWNER)
    assert {profile.settings[key].at.address for key in at_owner} == owner
    assert len(guard.writable_keys(profile, SupportLevel.FULL, ControlLevel.EXPERT)) == expert
    assert guard.writable_keys(profile, SupportLevel.FULL, ControlLevel.MONITOR) == frozenset()
    for support in SupportLevel:
        if support != SupportLevel.FULL:
            assert all(guard.writable_keys(profile, support, level) == frozenset() for level in ControlLevel)


@pytest.mark.parametrize("profile_id", ["cvte_3ku_6k5", "cvte_3ku_v1"])
def test_no_cvte_profile_writes(profile_id: str) -> None:
    profile = shipped_profile(profile_id)
    assert all(guard.writable_keys(profile, support, level) == frozenset()
               for support in SupportLevel for level in ControlLevel)


def test_automation_writable_is_the_verified_control_tier() -> None:
    settings = MINI_PROFILE.settings
    assert guard.automation_writable(settings["output_source_priority"])
    assert not guard.automation_writable(settings[KEY])                         # control tier, unverified
    assert not guard.automation_writable(settings["bulk_charge_voltage"])       # advanced tier
    assert not guard.automation_writable(settings["max_charge_current"])        # no write policy
    verified_advanced = with_setting(MINI_PROFILE, "bulk_charge_voltage", write_verified="mini_bench")
    assert not guard.automation_writable(verified_advanced.settings["bulk_charge_voltage"])


@pytest.mark.parametrize("actor, automations, key, refused", [
    (Actor.ADMIN, False, "output_source_priority", None),
    (Actor.ADMIN, False, KEY, None),
    (Actor.USER, True, "output_source_priority", R.ACTOR),
    (Actor.USER, False, KEY, R.ACTOR),
    (Actor.SYSTEM, False, "output_source_priority", R.AUTOMATIONS_OFF),
    (Actor.SYSTEM, True, "output_source_priority", None),
    (Actor.SYSTEM, True, KEY, R.ACTOR),                                         # not automation-writable
    (Actor.SYSTEM, False, KEY, R.AUTOMATIONS_OFF),
])
def test_the_actor_matrix(actor: Actor, automations: bool, key: str, refused: RefusalReason | None) -> None:
    value = "uti" if key == "output_source_priority" else 30.0
    case = _options(ready_case(value, key), allow_automations=automations)
    case = replace(case, req=replace(case.req, actor=actor))
    refusal = case.static()
    assert (None if refusal is None else refusal.reason) == refused


# --------------------------------------------------------------------- encode and decode_setting

def test_encode_numbers_on_the_scale_grid() -> None:
    spec = MINI_PROFILE.settings["bulk_charge_voltage"]
    assert guard.encode(spec, 28.8, MINI_PROFILE.enums) == 288          # 28.8 / 0.1 is 287.99999999999997
    assert guard.encode(spec, 29, MINI_PROFILE.enums) == 290
    for value in (28.85, "28.8", True, float("nan"), float("inf"), 10 ** 400):
        with pytest.raises(guard.EncodeError):
            guard.encode(spec, value, MINI_PROFILE.enums)


def test_encode_enum_and_bool_slugs() -> None:
    enums = MINI_PROFILE.enums
    assert guard.encode(MINI_PROFILE.settings["output_source_priority"], "sbu", enums) == 1
    restart = MINI_PROFILE.settings["overload_restart"]
    assert (guard.encode(restart, True, enums), guard.encode(restart, False, enums)) == (1, 0)
    assert guard.encode(restart, "on", enums) == 1
    for value in ("SBU", 1, None):
        with pytest.raises(guard.EncodeError):
            guard.encode(MINI_PROFILE.settings["output_source_priority"], value, enums)


def test_decode_setting() -> None:
    settings, enums = MINI_PROFILE.settings, MINI_PROFILE.enums
    assert guard.decode_setting(settings[KEY], 200, enums) == (20.0, {})
    assert guard.decode_setting(settings[KEY], 0, enums) == (None, {"special": "off"})
    assert guard.decode_setting(settings["rated_output_frequency"], 5000, enums) == (50.0, {})
    assert guard.decode_setting(settings["output_source_priority"], 1, enums) == ("sbu", {})
    assert guard.decode_setting(settings["output_source_priority"], 9, enums) == (None, {"raw": 9})
    assert guard.decode_setting(settings["overload_restart"], 1, enums) == ("on", {})
    assert guard.decode_setting(replace(settings[KEY], scale=1.0), 7, enums) == (7, {})
    assert isinstance(guard.decode_setting(replace(settings[KEY], scale=1.0), 7, enums)[0], int)


@pytest.mark.parametrize("key", sorted(guard.writable_keys(MINI_PROFILE, SupportLevel.FULL, ControlLevel.EXPERT)))
def test_encode_and_decode_round_trip_every_writable_raw(key: str) -> None:
    spec, enums = MINI_PROFILE.settings[key], MINI_PROFILE.enums
    raws = (range(spec.write.range.min, spec.write.range.max + 1) if spec.write.range is not None
            else [raw for raw, slug in enums[spec.enum].values if slug in spec.write.values])
    for raw in raws:
        value, extra = guard.decode_setting(spec, raw, enums)
        assert extra == {} and guard.encode(spec, value, enums) == raw
