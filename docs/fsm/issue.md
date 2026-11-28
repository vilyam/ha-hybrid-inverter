# ISSUE

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `clear` |
| Rest | `clear`, `open` |
| Home | `clear` |
| Terminal | — |
| Events | `eval` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `clear` | initial, rest, home |
| `holding` | — |
| `open` | rest |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| Q1 | `clear` | `eval` | `cond_immediate` | `open` | — | — |
| Q2 | `clear` | `eval` | `cond` | `holding` | — | — |
| Q3 | `clear` | `eval` | else | `clear` | — | ignore |
| Q4 | `holding` | `eval` | `cond_held` | `open` | — | — |
| Q5 | `holding` | `eval` | `cond` | `holding` | — | ignore |
| Q6 | `holding` | `eval` | else | `clear` | — | — |
| Q7 | `open` | `eval` | `cond` | `open` | — | ignore |
| Q8 | `open` | `eval` | else | `clear` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> clear
    clear --> open: Q1 eval (cond_immediate)
    clear --> holding: Q2 eval (cond)
    holding --> open: Q4 eval (cond_held)
    holding --> clear: Q6 eval
    open --> clear: Q8 eval
```
