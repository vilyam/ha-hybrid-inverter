# IDENTITY

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `unverified` |
| Rest | `confirmed`, `mismatch` |
| Home | `confirmed` |
| Terminal | — |
| Events | `read_same`, `read_different`, `read_glitch`, `read_failed`, `session_started` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `unverified` | initial |
| `confirmed` | rest, home |
| `suspect` | — |
| `mismatch` | rest |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| I1 | `unverified` | `read_same` | — | `confirmed` | — | — |
| I2 | `unverified` | `read_different` | — | `suspect` | — | — |
| I3.read_glitch | `unverified` | `read_glitch` | — | `unverified` | — | ignore |
| I3.read_failed | `unverified` | `read_failed` | — | `unverified` | — | ignore |
| I3.session_started | `unverified` | `session_started` | — | `unverified` | — | ignore |
| I4 | `confirmed` | `read_same` | — | `confirmed` | — | — |
| I5 | `confirmed` | `read_different` | — | `suspect` | Log | — |
| I6.read_glitch | `confirmed` | `read_glitch` | — | `confirmed` | — | ignore |
| I6.read_failed | `confirmed` | `read_failed` | — | `confirmed` | — | ignore |
| I7 | `confirmed` | `session_started` | — | `unverified` | — | — |
| I8 | `suspect` | `read_same` | — | `confirmed` | — | — |
| I9 | `suspect` | `read_different` | `mismatch_confirmed` | `mismatch` | Log | — |
| I10 | `suspect` | `read_different` | else | `suspect` | — | — |
| I11 | `suspect` | `session_started` | — | `unverified` | — | — |
| I12.read_glitch | `suspect` | `read_glitch` | — | `suspect` | — | ignore |
| I12.read_failed | `suspect` | `read_failed` | — | `suspect` | — | ignore |
| I13 | `mismatch` | `read_same` | `return_confirmed` | `confirmed` | Log | — |
| I14 | `mismatch` | `read_same` | else | `mismatch` | — | — |
| I15 | `mismatch` | `read_different` | — | `mismatch` | — | — |
| I16 | `mismatch` | `session_started` | — | `mismatch` | — | — |
| I17.read_glitch | `mismatch` | `read_glitch` | — | `mismatch` | — | ignore |
| I17.read_failed | `mismatch` | `read_failed` | — | `mismatch` | — | ignore |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> unverified
    unverified --> confirmed: I1 read_same
    unverified --> suspect: I2 read_different
    confirmed --> confirmed: I4 read_same
    confirmed --> suspect: I5 read_different
    confirmed --> unverified: I7 session_started
    suspect --> confirmed: I8 read_same
    suspect --> mismatch: I9 read_different (mismatch_confirmed)
    suspect --> suspect: I10 read_different
    suspect --> unverified: I11 session_started
    mismatch --> confirmed: I13 read_same (return_confirmed)
    mismatch --> mismatch: I14 read_same, I15 read_different, I16 session_started
```
