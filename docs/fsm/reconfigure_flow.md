# RECONFIGURE_FLOW

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | flow |
| Initial | `r_user` |
| Rest | — |
| Home | — |
| Terminal | `r_done`, `r_abort_other`, `r_abort_unsupported`, `r_closed` |
| Events | `pick`, `close`, `submit`, `probe_done`, `done` |
| Lifecycle events | `close` |

## States

| State | Class | Step kind | Alphabet |
|---|---|---|---|
| `r_user` | initial | menu | `pick`, `close` |
| `r_form` | — | form | `submit`, `close` |
| `r_probe` | — | progress | `probe_done`, `close` |
| `r_result` | — | result | `done`, `close` |
| `r_done` | terminal | — | — |
| `r_abort_other` | terminal | — | — |
| `r_abort_unsupported` | terminal | — | — |
| `r_closed` | terminal | — | — |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| R1 | `r_user` | `pick` | — | `r_form` | — | user |
| R2 | `r_form` | `submit` | `input_invalid_or_port_missing` | `r_form` | — | user |
| R3 | `r_form` | `submit` | else | `r_probe` | — | user |
| R4 | `r_probe` | `probe_done` | — | `r_result` | — | auto |
| R5 | `r_result` | `done` | `failed_or_identity_unusable` | `r_form` | — | auto |
| R6 | `r_result` | `done` | `other_serial` | `r_abort_other` | — | auto |
| R7 | `r_result` | `done` | `unsupported` | `r_abort_unsupported` | — | auto |
| R8 | `r_result` | `done` | else | `r_done` | — | auto |
| R9 | `r_user` | `close` | — | `r_closed` | — | — |
| R10 | `r_form` | `close` | — | `r_closed` | — | — |
| R11 | `r_probe` | `close` | — | `r_closed` | — | — |
| R12 | `r_result` | `close` | — | `r_closed` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> r_user
    r_user --> r_form: R1 pick
    r_form --> r_form: R2 submit (input_invalid_or_port_missing)
    r_form --> r_probe: R3 submit
    r_probe --> r_result: R4 probe_done
    r_result --> r_form: R5 done (failed_or_identity_unusable)
    r_result --> r_abort_other: R6 done (other_serial)
    r_result --> r_abort_unsupported: R7 done (unsupported)
    r_result --> r_done: R8 done
    r_user --> r_closed: R9 close
    r_form --> r_closed: R10 close
    r_probe --> r_closed: R11 close
    r_result --> r_closed: R12 close
    r_done --> [*]
    r_abort_other --> [*]
    r_abort_unsupported --> [*]
    r_closed --> [*]
```
