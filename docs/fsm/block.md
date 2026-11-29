# BLOCK

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | cyclic |
| Initial | `due` |
| Rest | `due`, `waiting`, `backoff`, `unsupported` |
| Home | `waiting` |
| Terminal | — |
| Events | `tick`, `read_ok`, `read_failed`, `skipped`, `force` |
| Lifecycle events | — |

## States

| State | Class |
|---|---|
| `due` | initial, rest |
| `waiting` | rest, home |
| `backoff` | rest |
| `unsupported` | rest |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| B1 | `due` | `read_ok` | — | `waiting` | — | — |
| B2 | `due` | `read_failed` | `optional_absent` | `unsupported` | Log | — |
| B3 | `due` | `read_failed` | `device_answered` | `backoff` | — | — |
| B4 | `due` | `read_failed` | `answered_elsewhere` | `backoff` | — | — |
| B5 | `due` | `read_failed` | else | `due` | — | — |
| B6.tick | `due` | `tick` | — | `due` | — | ignore |
| B6.skipped | `due` | `skipped` | — | `due` | — | ignore |
| B6.force | `due` | `force` | — | `due` | — | ignore |
| B7 | `waiting` | `tick` | `due_now` | `due` | — | — |
| B8 | `waiting` | `tick` | else | `waiting` | — | ignore |
| B9 | `waiting` | `read_ok` | — | `waiting` | — | — |
| B10 | `waiting` | `force` | — | `due` | — | — |
| B11.read_failed | `waiting` | `read_failed` | — | `waiting` | — | ignore |
| B11.skipped | `waiting` | `skipped` | — | `waiting` | — | ignore |
| B12 | `backoff` | `tick` | `due_now` | `due` | — | — |
| B13 | `backoff` | `tick` | else | `backoff` | — | ignore |
| B14 | `backoff` | `read_ok` | — | `waiting` | — | — |
| B15 | `backoff` | `force` | — | `due` | — | — |
| B16.read_failed | `backoff` | `read_failed` | — | `backoff` | — | ignore |
| B16.skipped | `backoff` | `skipped` | — | `backoff` | — | ignore |
| B17 | `unsupported` | `read_ok` | — | `waiting` | — | — |
| B18 | `unsupported` | `force` | — | `due` | — | — |
| B19.tick | `unsupported` | `tick` | — | `unsupported` | — | ignore |
| B19.read_failed | `unsupported` | `read_failed` | — | `unsupported` | — | ignore |
| B19.skipped | `unsupported` | `skipped` | — | `unsupported` | — | ignore |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> due
    due --> waiting: B1 read_ok
    due --> unsupported: B2 read_failed (optional_absent)
    due --> backoff: B3 read_failed (device_answered), B4 read_failed (answered_elsewhere)
    due --> due: B5 read_failed
    waiting --> due: B7 tick (due_now), B10 force
    waiting --> waiting: B9 read_ok
    backoff --> due: B12 tick (due_now), B15 force
    backoff --> waiting: B14 read_ok
    unsupported --> waiting: B17 read_ok
    unsupported --> due: B18 force
```
