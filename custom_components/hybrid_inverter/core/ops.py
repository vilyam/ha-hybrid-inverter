"""CORE_OPS: the pure operations the shell interprets, bound once (DEVELOPING §3.3: the shell's injected core)."""
from __future__ import annotations

from .blocks import plan, plausible
from .cycle import plan_action, reduce_action, reduce_cycle
from .diagnostics import dump_entry
from .effects import CoreOps, PlannedRequest, Response, TxResult
from .energy import reset_energy
from .lock import unlock
from .persist import to_json
from .schedule import plan_cycle
from .state import Ctx
from .write import fallback_finish, write_begin, write_finish, write_result, write_step


def _plausible(ctx: Ctx, planned: PlannedRequest, response: Response) -> bool:
    """A reply's fit and its block's canary on the runtime's profile."""
    return plausible(ctx.profile, planned, response)


def _plan_dump(ctx: Ctx) -> tuple[PlannedRequest, ...]:
    """The raw dump's requests: every block the profile can read, in its order."""
    return plan(ctx.profile, tuple(block.key for block in ctx.profile.every_block))


def _dump_entry(ctx: Ctx, result: TxResult) -> object:
    """One block of the raw dump (core.diagnostics.dump_entry)."""
    return dump_entry(ctx.profile, result)


CORE_OPS = CoreOps(plan_cycle=plan_cycle, plausible=_plausible, reduce_cycle=reduce_cycle, write_begin=write_begin,
                   write_step=write_step, write_finish=write_finish, write_result=write_result,
                   write_fallback=fallback_finish, plan_action=plan_action, reduce_action=reduce_action, unlock=unlock,
                   reset_energy=reset_energy, to_persisted=to_json,
                   plan_dump=_plan_dump, dump_entry=_dump_entry)
