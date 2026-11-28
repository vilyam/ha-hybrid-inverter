"""CORE_OPS: the pure operations the shell interprets, bound once (DEVELOPING §3.3: the shell's injected core)."""
from __future__ import annotations

from .cycle import plan_action, reduce_action, reduce_cycle
from .effects import CoreOps, PlannedRequest, Response
from .energy import reset_energy
from .lock import unlock
from .persist import to_json
from .schedule import plan_cycle
from .state import Ctx
from .write import fallback_finish, write_begin, write_finish, write_result, write_step


def _plausible(ctx: Ctx, planned: PlannedRequest, response: Response) -> bool:
    """The engine's block canary on the runtime's profile."""
    return ctx.engine.plausible(ctx.profile, planned, response)


CORE_OPS = CoreOps(plan_cycle=plan_cycle, plausible=_plausible, reduce_cycle=reduce_cycle, write_begin=write_begin,
                   write_step=write_step, write_finish=write_finish, write_result=write_result,
                   write_fallback=fallback_finish, plan_action=plan_action, reduce_action=reduce_action, unlock=unlock,
                   reset_energy=reset_energy, to_persisted=to_json)
