# WRITE

_Generated from `custom_components/hybrid_inverter/core/tables.py` by `tools/gen_fsm_docs.py`; do not edit. `tools/fsm_check.py` proves the table sound (C1-C9); the module that steps the machine binds its guards and updates (`core.fsm.Executable`)._

| Property | Value |
|---|---|
| Kind | dag |
| Initial | `admitting` |
| Rest | — |
| Home | — |
| Terminal | `refused`, `skipped`, `cancelled`, `rejected`, `confirmed`, `mismatch`, `unconfirmed` |
| Events | `check`, `write_locked`, `slot_ready`, `device_locked`, `read_ok`, `read_failed`, `acked`, `no_ack`, `rejected`, `not_sent`, `caller_cancelled`, `shutdown` |
| Lifecycle events | `caller_cancelled`, `shutdown` |

## States

| State | Class | Alphabet |
|---|---|---|
| `admitting` | initial | `check` |
| `waiting` | — | `write_locked`, `caller_cancelled`, `shutdown` |
| `spacing` | — | `slot_ready`, `caller_cancelled`, `shutdown` |
| `queued` | — | `device_locked`, `caller_cancelled`, `shutdown` |
| `pre_reading` | — | `read_ok`, `read_failed`, `caller_cancelled`, `shutdown` |
| `sending` | — | `acked`, `no_ack`, `rejected`, `not_sent`, `caller_cancelled`, `shutdown` |
| `verifying` | — | `read_ok`, `read_failed`, `caller_cancelled`, `shutdown` |
| `refused` | terminal | — |
| `skipped` | terminal | — |
| `cancelled` | terminal | — |
| `rejected` | terminal | — |
| `confirmed` | terminal | — |
| `mismatch` | terminal | — |
| `unconfirmed` | terminal | — |

## Edges

| Edge | From | Event | Guard | To | Effects | Flags |
|---|---|---|---|---|---|---|
| W1 | `admitting` | `check` | `static_refusal` | `refused` | — | — |
| W2 | `admitting` | `check` | else | `waiting` | — | — |
| W3 | `waiting` | `write_locked` | — | `spacing` | — | — |
| W4 | `spacing` | `slot_ready` | — | `queued` | — | — |
| W5 | `queued` | `device_locked` | — | `pre_reading` | — | — |
| W6 | `pre_reading` | `read_ok` | `admission_refusal` | `refused` | — | — |
| W7 | `pre_reading` | `read_ok` | `already_set` | `skipped` | — | — |
| W8 | `pre_reading` | `read_ok` | else | `sending` | — | — |
| W9 | `pre_reading` | `read_failed` | — | `refused` | — | — |
| W10 | `sending` | `acked` | — | `verifying` | — | — |
| W11 | `sending` | `no_ack` | — | `verifying` | — | — |
| W12 | `sending` | `rejected` | `rejected_lockable` | `rejected` | — | — |
| W13 | `sending` | `rejected` | `rejected_unchanged` | `rejected` | — | — |
| W14 | `sending` | `rejected` | else | `verifying` | — | — |
| W15 | `sending` | `not_sent` | — | `cancelled` | — | — |
| W16 | `verifying` | `read_ok` | `read_back_matches` | `confirmed` | — | — |
| W17 | `verifying` | `read_ok` | `can_retry` | `verifying` | — | variant |
| W18 | `verifying` | `read_ok` | else | `mismatch` | — | — |
| W19 | `verifying` | `read_failed` | `can_retry` | `verifying` | — | variant |
| W20 | `verifying` | `read_failed` | `had_read_back` | `mismatch` | — | — |
| W21 | `verifying` | `read_failed` | else | `unconfirmed` | — | — |
| W22 | `waiting` | `caller_cancelled` | — | `cancelled` | — | — |
| W23 | `waiting` | `shutdown` | — | `cancelled` | — | — |
| W24 | `spacing` | `caller_cancelled` | — | `cancelled` | — | — |
| W25 | `spacing` | `shutdown` | — | `cancelled` | — | — |
| W26 | `queued` | `caller_cancelled` | — | `cancelled` | — | — |
| W27 | `queued` | `shutdown` | — | `cancelled` | — | — |
| W28 | `pre_reading` | `caller_cancelled` | — | `cancelled` | — | — |
| W29 | `pre_reading` | `shutdown` | — | `cancelled` | — | — |
| W30 | `sending` | `caller_cancelled` | — | `sending` | — | ignore |
| W31 | `sending` | `shutdown` | — | `unconfirmed` | — | — |
| W32 | `verifying` | `caller_cancelled` | — | `verifying` | — | ignore |
| W33 | `verifying` | `shutdown` | — | `unconfirmed` | — | — |

## Diagram

Self-loops flagged `ignore` are left out.

```mermaid
stateDiagram-v2
    [*] --> admitting
    admitting --> refused: W1 check (static_refusal)
    admitting --> waiting: W2 check
    waiting --> spacing: W3 write_locked
    spacing --> queued: W4 slot_ready
    queued --> pre_reading: W5 device_locked
    pre_reading --> refused: W6 read_ok (admission_refusal), W9 read_failed
    pre_reading --> skipped: W7 read_ok (already_set)
    pre_reading --> sending: W8 read_ok
    sending --> verifying: W10 acked, W11 no_ack, W14 rejected
    sending --> rejected: W12 rejected (rejected_lockable), W13 rejected (rejected_unchanged)
    sending --> cancelled: W15 not_sent
    verifying --> confirmed: W16 read_ok (read_back_matches)
    verifying --> verifying: W17 read_ok (can_retry), W19 read_failed (can_retry)
    verifying --> mismatch: W18 read_ok, W20 read_failed (had_read_back)
    verifying --> unconfirmed: W21 read_failed, W33 shutdown
    waiting --> cancelled: W22 caller_cancelled, W23 shutdown
    spacing --> cancelled: W24 caller_cancelled, W25 shutdown
    queued --> cancelled: W26 caller_cancelled, W27 shutdown
    pre_reading --> cancelled: W28 caller_cancelled, W29 shutdown
    sending --> unconfirmed: W31 shutdown
    refused --> [*]
    skipped --> [*]
    cancelled --> [*]
    rejected --> [*]
    confirmed --> [*]
    mismatch --> [*]
    unconfirmed --> [*]
```
