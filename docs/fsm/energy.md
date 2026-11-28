# ENERGY

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `empty` |
| Rest | `empty`, `primed` |
| Home | `primed` |
| Terminal | — |
| Events | `sample_valid`, `sample_none`, `sample_implausible`, `gap`, `reset` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `empty` | initial, rest |
| `primed` | rest, home |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| E1 | `empty` | `sample_valid` | — | `primed` | — | — |
| E2.sample_none | `empty` | `sample_none` | — | `empty` | — | ignore |
| E2.gap | `empty` | `gap` | — | `empty` | — | ignore |
| E3 | `empty` | `sample_implausible` | — | `empty` | — | — |
| E4 | `empty` | `reset` | — | `empty` | Persist | — |
| E5 | `primed` | `sample_valid` | `within_gap` | `primed` | — | — |
| E6 | `primed` | `sample_valid` | else | `primed` | — | — |
| E7.sample_none | `primed` | `sample_none` | — | `empty` | — | — |
| E7.gap | `primed` | `gap` | — | `empty` | — | — |
| E8 | `primed` | `sample_implausible` | — | `empty` | — | — |
| E9 | `primed` | `reset` | — | `empty` | Persist | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> empty
    empty --> primed: E1 sample_valid
    empty --> empty: E3 sample_implausible, E4 reset
    primed --> primed: E5 sample_valid (within_gap), E6 sample_valid
    primed --> empty: E7.sample_none, E7.gap, E8 sample_implausible, E9 reset
```
