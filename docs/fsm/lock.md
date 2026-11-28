# LOCK

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `unlocked`, `locked` |
| Rest | `unlocked`, `locked` |
| Home | `unlocked` |
| Terminal | — |
| Events | `verdict`, `unlock` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `unlocked` | initial, rest, home |
| `locked` | initial, rest |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| K1 | `unlocked` | `verdict` | `lockable` | `locked` | Persist | — |
| K2 | `unlocked` | `verdict` | else | `unlocked` | — | ignore |
| K3 | `unlocked` | `unlock` | — | `unlocked` | — | ignore |
| K4 | `locked` | `unlock` | — | `unlocked` | Persist | — |
| K5 | `locked` | `verdict` | — | `locked` | — | ignore |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> unlocked
    [*] --> locked
    unlocked --> locked: K1 verdict (lockable)
    locked --> unlocked: K4 unlock
```
