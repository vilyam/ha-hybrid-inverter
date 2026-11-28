# K05 sequencing results

The local run of `python -m tests.wire.test_k05_sequence --k05-report`: modbus-connection 4.12.7, tmodbus 1.1.0, Python 3.13.14, a TCP loopback to the in-order K05 slave (one request at a time, in order; every FC03 reply carries the address it answers and its sequence number), on a virtual clock that jumps to the next timer whenever nothing is ready. Prompt replies take 5 ms.

On that clock every number below, the seconds included, is the same on every run with these versions, however busy the machine is. Another version of the libraries may give other numbers: that is a change in the library, to record here, not a flake.

## Scenarios (link timeout T = 0.10 s)

| Scenario | Without R-SEQ (S7: without the quiet gap) | With R-SEQ, quiet gap = T |
|---|---|---|
| S1: 300x4 late (1.6 T), then 300x4 twice | ModbusTimeoutError, ok [300, 1, 0, 0], ok [300, 2, 0, 0] | timeout, ok [300, 2, 0, 0], ok [300, 3, 0, 0] |
| S5: 300x4 late (1.15 T), then 406x1, 420x1 | ModbusTimeoutError, ModbusProtocolError, ok [406] | timeout, ok [406], ok [420] |
| S6: 406x1 late (1.15 T), then 420x1 | ModbusTimeoutError, ok [406] | timeout, ok [420] |
| S7: FC16 ack late (2.5 T), then 300x4 read-backs | timeout, timeout, protocol; link up after: False | timeout, ok [300, 2, 0, 0]; link up after: True |

Without R-SEQ, S1, S5 and S6 go straight to the unit and fail with the library's exceptions; everything else goes through run_sequence and fails with our LinkError, and S7 sends the write path's one-request sequences, with a quiet gap of 0 on the left. Each FC03 word list starts with the address that reply answers and then the sequence number of the request it answers, so a reply that belongs to an earlier request shows there.

## Seeded failure sequences (link timeout T = 0.05 s, quiet gap = T, four lines at once)

Each seed draws 2-5 requests (FC03 of 2 or 4 words, or an FC16), each at an address of its own, and makes one of them late; each sequence runs under R-SEQ after the previous one. A misattributed reply or a protocol error is traced to the reply that caused it. "Unexplained" counts those not traced to a reply later than 2 x T after its own request, directly or through the request that reply reached first: R-SEQ rules them out. Beyond 2 x T, misattributions and protocol errors are the documented residual.

| Late reply | Sequences | Requests | Timeouts | Replied within 2 x T | Misattributed | Protocol errors | Unexplained | Seconds |
|---|---|---|---|---|---|---|---|---|
| 1.2-1.6 x T | 200 (seeds 0-199) | 448 | 200 | 200 | 0 | 0 | 0 | 5.6 |
| 2.2-3.0 x T | 200 (seeds 0-199) | 336 | 144 | 21 | 17 | 55 | 0 | 5.7 |
