# REPAIR_FLOW

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | flow |
| Initial | `confirm` |
| Rest | — |
| Home | — |
| Terminal | `fixed`, `not_loaded`, `closed` |
| Events | `submit`, `close` |
| Lifecycle events | `close` |

## States

| State | Class | Step kind | Alphabet |
|---|---|---|---|
| `confirm` | initial | form | `submit`, `close` |
| `fixed` | terminal | — | — |
| `not_loaded` | terminal | — | — |
| `closed` | terminal | — | — |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| P1 | `confirm` | `submit` | `runtime_loaded` | `fixed` | — | user |
| P2 | `confirm` | `submit` | else | `not_loaded` | — | user |
| P3 | `confirm` | `close` | — | `closed` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> confirm
    confirm --> fixed: P1 submit (runtime_loaded)
    confirm --> not_loaded: P2 submit
    confirm --> closed: P3 close
    fixed --> [*]
    not_loaded --> [*]
    closed --> [*]
```
