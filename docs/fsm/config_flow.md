# CONFIG_FLOW

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | flow |
| Initial | `user` |
| Rest | — |
| Home | — |
| Terminal | `created`, `abort_already_configured`, `abort_unsupported`, `closed` |
| Events | `pick`, `close`, `submit`, `probe_done`, `done` |
| Lifecycle events | `close` |

## States

| State | Class | Step kind | Alphabet |
|---|---|---|---|
| `user` | initial | menu | `pick`, `close` |
| `form` | — | form | `submit`, `close` |
| `probe` | — | progress | `probe_done`, `close` |
| `probe_result` | — | result | `done`, `close` |
| `confirm` | — | form | `submit`, `close` |
| `unsupported` | — | menu | `pick`, `close` |
| `created` | terminal | — | — |
| `abort_already_configured` | terminal | — | — |
| `abort_unsupported` | terminal | — | — |
| `closed` | terminal | — | — |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| F1 | `user` | `pick` | — | `form` | — | user |
| F2 | `form` | `submit` | `input_invalid` | `form` | — | user |
| F3 | `form` | `submit` | `port_missing` | `form` | — | user |
| F4 | `form` | `submit` | else | `probe` | — | user |
| F5 | `probe` | `probe_done` | — | `probe_result` | — | auto |
| F6 | `probe_result` | `done` | `failed` | `form` | — | auto |
| F7 | `probe_result` | `done` | `identity_unusable` | `form` | — | auto |
| F8 | `probe_result` | `done` | `configured` | `abort_already_configured` | — | auto |
| F9 | `probe_result` | `done` | `unsupported` | `unsupported` | — | auto |
| F10 | `probe_result` | `done` | else | `confirm` | — | auto |
| F11 | `confirm` | `submit` | — | `created` | — | user |
| F12 | `unsupported` | `pick` | `add_for_diagnostics` | `created` | — | user |
| F13 | `unsupported` | `pick` | else | `abort_unsupported` | — | user |
| F14 | `user` | `close` | — | `closed` | — | — |
| F15 | `form` | `close` | — | `closed` | — | — |
| F16 | `probe` | `close` | — | `closed` | — | — |
| F17 | `probe_result` | `close` | — | `closed` | — | — |
| F18 | `confirm` | `close` | — | `closed` | — | — |
| F19 | `unsupported` | `close` | — | `closed` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> user
    user --> form: F1 pick
    form --> form: F2 submit (input_invalid), F3 submit (port_missing)
    form --> probe: F4 submit
    probe --> probe_result: F5 probe_done
    probe_result --> form: F6 done (failed), F7 done (identity_unusable)
    probe_result --> abort_already_configured: F8 done (configured)
    probe_result --> unsupported: F9 done (unsupported)
    probe_result --> confirm: F10 done
    confirm --> created: F11 submit
    unsupported --> created: F12 pick (add_for_diagnostics)
    unsupported --> abort_unsupported: F13 pick
    user --> closed: F14 close
    form --> closed: F15 close
    probe --> closed: F16 close
    probe_result --> closed: F17 close
    confirm --> closed: F18 close
    unsupported --> closed: F19 close
    created --> [*]
    abort_already_configured --> [*]
    abort_unsupported --> [*]
    closed --> [*]
```
