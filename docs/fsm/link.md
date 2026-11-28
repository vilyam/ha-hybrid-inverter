# LINK

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `idle` |
| Rest | `up`, `down` |
| Home | `up` |
| Terminal | — |
| Events | `ok`, `fail` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `idle` | initial |
| `up` | rest, home |
| `degraded` | — |
| `down` | rest |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| L1 | `idle` | `ok` | — | `up` | — | — |
| L2 | `idle` | `fail` | — | `down` | Log | — |
| L3 | `up` | `ok` | — | `up` | — | — |
| L4 | `up` | `fail` | — | `degraded` | — | — |
| L5 | `degraded` | `ok` | — | `up` | — | — |
| L6 | `degraded` | `fail` | `down_confirmed` | `down` | Log | — |
| L7 | `degraded` | `fail` | else | `degraded` | — | — |
| L8 | `down` | `ok` | — | `up` | Log | — |
| L9 | `down` | `fail` | `wedged` | `down` | RecycleLink | — |
| L10 | `down` | `fail` | else | `down` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> up: L1 ok
    idle --> down: L2 fail
    up --> up: L3 ok
    up --> degraded: L4 fail
    degraded --> up: L5 ok
    degraded --> down: L6 fail (down_confirmed)
    degraded --> degraded: L7 fail
    down --> up: L8 ok
    down --> down: L9 fail (wedged), L10 fail
```
