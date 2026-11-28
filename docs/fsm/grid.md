# GRID

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `unknown` |
| Rest | `unknown`, `present`, `absent` |
| Home | `present` |
| Terminal | — |
| Events | `sample_present`, `sample_absent`, `stale` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `unknown` | initial, rest |
| `present` | rest, home |
| `losing` | — |
| `absent` | rest |
| `returning` | — |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| G1 | `unknown` | `sample_present` | — | `present` | Persist | — |
| G2 | `unknown` | `sample_absent` | — | `absent` | Persist | — |
| G3 | `unknown` | `stale` | — | `unknown` | — | ignore |
| G4 | `present` | `sample_present` | — | `present` | — | — |
| G5 | `present` | `sample_absent` | `single_sample_loss` | `absent` | DomainEvent, Persist | — |
| G6 | `present` | `sample_absent` | else | `losing` | — | — |
| G7 | `present` | `stale` | — | `present` | — | — |
| G8 | `losing` | `sample_absent` | `loss_confirmed` | `absent` | DomainEvent, Persist | — |
| G9 | `losing` | `sample_absent` | else | `losing` | — | — |
| G10 | `losing` | `sample_present` | — | `present` | — | — |
| G11 | `losing` | `stale` | — | `present` | — | — |
| G12 | `absent` | `sample_present` | — | `returning` | — | — |
| G13 | `absent` | `sample_absent` | — | `absent` | — | ignore |
| G14 | `absent` | `stale` | — | `absent` | — | — |
| G15 | `returning` | `sample_present` | `restore_confirmed` | `present` | DomainEvent, Persist | — |
| G16 | `returning` | `sample_present` | else | `returning` | — | ignore |
| G17 | `returning` | `sample_absent` | — | `absent` | — | — |
| G18 | `returning` | `stale` | — | `absent` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> unknown
    unknown --> present: G1 sample_present
    unknown --> absent: G2 sample_absent
    present --> present: G4 sample_present, G7 stale
    present --> absent: G5 sample_absent (single_sample_loss)
    present --> losing: G6 sample_absent
    losing --> absent: G8 sample_absent (loss_confirmed)
    losing --> losing: G9 sample_absent
    losing --> present: G10 sample_present, G11 stale
    absent --> returning: G12 sample_present
    absent --> absent: G14 stale
    returning --> present: G15 sample_present (restore_confirmed)
    returning --> absent: G17 sample_absent, G18 stale
```
