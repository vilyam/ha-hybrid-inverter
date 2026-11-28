# OPTIONS_FLOW

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | flow |
| Initial | `init` |
| Rest | — |
| Home | — |
| Terminal | `saved`, `outcome`, `closed` |
| Events | `pick`, `close`, `submit`, `task_done`, `done` |
| Lifecycle events | `close` |

## States

| State | Class | Step kind | Alphabet |
|---|---|---|---|
| `init` | initial | menu | `pick`, `close` |
| `advanced` | — | menu | `pick`, `close` |
| `actions` | — | menu | `pick`, `close` |
| `page` | — | form | `submit`, `close` |
| `consent` | — | form | `submit`, `close` |
| `info` | — | form | `submit`, `close` |
| `unlock_pick` | — | form | `submit`, `close` |
| `unlock_confirm` | — | form | `submit`, `close` |
| `reset_energy` | — | form | `submit`, `close` |
| `action_progress` | — | progress | `task_done`, `close` |
| `action_result` | — | result | `done`, `close` |
| `saved` | terminal | — | — |
| `outcome` | terminal | — | — |
| `closed` | terminal | — | — |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| O1 | `init` | `pick` | `picked_page` | `page` | — | user |
| O2 | `init` | `pick` | `picked_status` | `info` | — | user |
| O3 | `init` | `pick` | `picked_actions` | `actions` | — | user |
| O4 | `init` | `pick` | else | `advanced` | — | user |
| O5 | `advanced` | `pick` | `picked_page` | `page` | — | user |
| O6 | `advanced` | `pick` | `picked_info` | `info` | — | user |
| O7 | `advanced` | `pick` | else | `init` | — | user |
| O8 | `actions` | `pick` | `picked_unlock_setting` | `unlock_pick` | — | user |
| O9 | `actions` | `pick` | `picked_reset_energy` | `reset_energy` | — | user |
| O10 | `actions` | `pick` | `picked_task_action` | `action_progress` | — | user |
| O11 | `actions` | `pick` | else | `init` | — | user |
| O12 | `page` | `submit` | `invalid` | `page` | — | user |
| O13 | `page` | `submit` | `raises_risk` | `consent` | — | user |
| O14 | `page` | `submit` | else | `saved` | — | user |
| O15 | `consent` | `submit` | `not_ticked` | `consent` | — | user |
| O16 | `consent` | `submit` | else | `saved` | — | user |
| O17 | `info` | `submit` | — | `init` | — | user |
| O18 | `unlock_pick` | `submit` | `nothing_locked` | `init` | — | user |
| O19 | `unlock_pick` | `submit` | else | `unlock_confirm` | — | user |
| O20 | `unlock_confirm` | `submit` | — | `outcome` | — | user |
| O21 | `reset_energy` | `submit` | `invalid_or_not_ticked` | `reset_energy` | — | user |
| O22 | `reset_energy` | `submit` | else | `outcome` | — | user |
| O23 | `action_progress` | `task_done` | — | `action_result` | — | auto |
| O24 | `action_result` | `done` | — | `outcome` | — | auto |
| O25 | `init` | `close` | — | `closed` | — | — |
| O26 | `advanced` | `close` | — | `closed` | — | — |
| O27 | `actions` | `close` | — | `closed` | — | — |
| O28 | `page` | `close` | — | `closed` | — | — |
| O29 | `consent` | `close` | — | `closed` | — | — |
| O30 | `info` | `close` | — | `closed` | — | — |
| O31 | `unlock_pick` | `close` | — | `closed` | — | — |
| O32 | `unlock_confirm` | `close` | — | `closed` | — | — |
| O33 | `reset_energy` | `close` | — | `closed` | — | — |
| O34 | `action_progress` | `close` | — | `closed` | — | — |
| O35 | `action_result` | `close` | — | `closed` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> init
    init --> page: O1 pick (picked_page)
    init --> info: O2 pick (picked_status)
    init --> actions: O3 pick (picked_actions)
    init --> advanced: O4 pick
    advanced --> page: O5 pick (picked_page)
    advanced --> info: O6 pick (picked_info)
    advanced --> init: O7 pick
    actions --> unlock_pick: O8 pick (picked_unlock_setting)
    actions --> reset_energy: O9 pick (picked_reset_energy)
    actions --> action_progress: O10 pick (picked_task_action)
    actions --> init: O11 pick
    page --> page: O12 submit (invalid)
    page --> consent: O13 submit (raises_risk)
    page --> saved: O14 submit
    consent --> consent: O15 submit (not_ticked)
    consent --> saved: O16 submit
    info --> init: O17 submit
    unlock_pick --> init: O18 submit (nothing_locked)
    unlock_pick --> unlock_confirm: O19 submit
    unlock_confirm --> outcome: O20 submit
    reset_energy --> reset_energy: O21 submit (invalid_or_not_ticked)
    reset_energy --> outcome: O22 submit
    action_progress --> action_result: O23 task_done
    action_result --> outcome: O24 done
    init --> closed: O25 close
    advanced --> closed: O26 close
    actions --> closed: O27 close
    page --> closed: O28 close
    consent --> closed: O29 close
    info --> closed: O30 close
    unlock_pick --> closed: O31 close
    unlock_confirm --> closed: O32 close
    reset_energy --> closed: O33 close
    action_progress --> closed: O34 close
    action_result --> closed: O35 close
    saved --> [*]
    outcome --> [*]
    closed --> [*]
```
