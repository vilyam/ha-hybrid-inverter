# Developing Hybrid Inverter (Local)

This is the public architecture of the integration: how the code is cut, what each part promises, and how to
extend it. The code is the final word: the state machines in `core/tables.py` (rendered into
[docs/fsm/](fsm/)), the shipped profiles (rendered into [docs/support-matrix.md](support-matrix.md)) and the
contract modules of `core/`. The numbered sections below are what the code's docstrings cite as
«DEVELOPING §n».

Conventions. `cc/` is `custom_components/hybrid_inverter/`. `HA:path Ln` is `homeassistant/<path>` of Home
Assistant 2026.11.2 at line n; `MC:` is modbus-connection 4.12.7 and `TM:` tmodbus 1.1.0. An inverter's
«family» is a register map, its «model» one inverter on that map.

Contents: [0 In brief](#0-in-brief) · [1 Principles and invariants](#1-principles-and-invariants) ·
[2 Layout and rings](#2-layout-and-rings) · [3 Interfaces](#3-interfaces) · [4 Profiles](#4-profiles) ·
[5 Entities](#5-entities) · [6 State machines](#6-state-machines) ·
[7 Concurrency, cancellation and timing](#7-concurrency-cancellation-and-timing) · [8 The write path](#8-the-write-path) ·
[9 Energy, grid and events](#9-energy-grid-and-events) · [10 Flows](#10-flows) · [11 Repairs](#11-repairs) ·
[12 Translations](#12-translations) · [13 Diagnostics and redaction](#13-diagnostics-and-redaction) ·
[14 Packaging and CI](#14-packaging-and-ci) · [15 Tests and tools](#15-tests-and-tools) ·
[16 Contributing and contract changes](#16-contributing-and-contract-changes) · [17 Roadmap](#17-roadmap)

**Why this design.** The integration exists for inverter families nobody covered locally (SMG-II class, CVTE
3KU) and for writes that must not hurt a battery or an inverter. Hence the three rings, profiles as data, the
machine-checked state tables and the guarded write path below. Vendor-plugin integrations such as SolaX Inverter
Modbus add each vendor in Python; here a model or a Modbus family is a JSON file, and the core never changes.

## 0. In brief

1. **Three rings and data.** `core/` is pure and vendor-free; `shell/` runs the core's effects over Home Assistant's
   shared Modbus unit and never imports `homeassistant`; the glue (`cc/*.py`) wires, renders and translates.
   Profiles are JSON under `cc/profiles/`.
2. **A new inverter is data.** A family JSON maps registers to canonical keys; a model JSON adds naming, hardware and
   the write allow-list; the options add the installation's caps. No Python names a family or a model.
3. **One immutable `Snapshot` per step.** Entities are pure views of it. A poll never raises, so an inverter that is
   off never fails setup.
4. **Twelve state machines are data** in `core/tables.py`, checked by `tools/fsm_check.py`, covered edge by edge,
   attacked by mutants, and rendered into `docs/fsm/`.
5. **Writes**: FC16 only, the profile's allow-list, a pure guard before and again on a fresh read under the device
   lock, a read-back of the containing block, exactly one verdict, a lock after a failed or unconfirmed write, a
   daily budget, and a bounded drain at unload and stop.
6. **Transport** is Home Assistant's shared unit: one link timing per endpoint, one request of ours at a time per
   endpoint, and every sequence stops at its first failure, after which the endpoint stays quiet (R-SEQ).
7. **Energy** lives in the Store, with a gap rule, a spike guard, daily counters and a reset action.
8. **Grid and events**: a gap-aware presence machine; the first poll after setup is the event baseline; nothing is
   queued.
9. **Controls**: every readable setting has a sensor; control entities exist only while the control and support
   levels allow them.
10. **Options**: an `OptionsFlowWithReload` hub; settings pages save and reload; actions run inside the flow; risky
    changes need consent.
11. **Repairs** for what the owner can act on.
12. **Text is keys**: en and uk are generated from phrasebooks and the catalogue; no English prose comes from code.

## 1. Principles and invariants

### 1.1 Principles

- **P1. Functional core, imperative shell.** Core functions take values and return values; effects are data that
  the shell executes and feeds back as events.
- **P2. State machines are executable tables.** A `Machine` is data; an `Executable` binds its guard names and
  per-edge updates; `step()` takes the first matching edge in table order.
- **P3. One clock.** `Clock.now()` returns `Instant(mono, wall)`: durations use `mono`, stored stamps `wall`.
  Reducers never read a clock.
- **P4. Data over code.** Families, models, translations, state-machine pages and the support matrix are data or
  generated from data.
- **P5. Text is keys plus values.** No user-visible English comes from code; logs are for developers.
- **P6. The platform first.** HA's shared Modbus unit, `SerialPortSelector`, `OptionsFlowWithReload`, Repairs,
  event entities, the entity registry's memory of deleted entities and `history_stats` come before anything of
  ours.
- **P7. Keep it simple.** No module above about 400 lines except data and declarations; no feature without an owner
  need or a protection of the inverter or the user behind it; no compatibility code.

### 1.2 Invariants

Each invariant has a test.

| Id | Invariant | Tests |
|---|---|---|
| INV1 | `core/` imports only the pure standard-library modules (no I/O, clock or entropy) and `core.*`; `engines/` follows core's rules within its own ring; `shell/` adds `asyncio`, `inspect`, `logging`, `pathlib`, `time`, `uuid` and `modbus_connection`, never `homeassistant`; `transports/` also `serialx`. Core calls no `open`, `print`, `eval`…, reads no clock, keeps no global state and declares coroutines only in `Protocol` classes. No package module imports `pymodbus`, `pytest`, `tests`, `hypothesis`, `yaml` or `PIL` | `tests/static/test_layering.py` |
| INV2 | No vendor token in `core/` or `shell/` | `tests/static/test_vendor_free.py`; the family-is-data scan of the conformance kit |
| INV3 | No FC06 anywhere; a `Port` takes its engine's requests, and Home Assistant's Modbus unit (`UnitPort`) only `ReadRegisters` and `WriteRegisters` | `tests/static/test_fc16_only.py`, `tests/shell/test_port.py` |
| INV4 | Every write request ends in exactly one verdict. Every admitted request (past W2) fires exactly one `setting_change` event, except one whose verdict a bug decides (the fallback verdict of §7.4, logged with its traceback) and one whose verdict comes after quiesce has latched (INV19 forbids its publish); both are in the Store | `tests/core/test_walks_write.py`, `test_write.py`, `tests/shell/test_device_write.py`, `tests/ha/test_unload_during_write.py` |
| INV5 | A setting is locked if and only if its `setting_locked` issue is desired; issues are reconciled after every publish and at setup | `tests/core/test_issues.py`, the runtime scenarios |
| INV6 | Energy totals never decrease except through the reset action; a lost Store restarts them at 0 | `tests/core/test_energy.py`, `test_walks_read.py` |
| INV7 | No energy integration step spans more than `Ctx.max_gap_s` | `tests/core/test_energy.py` |
| INV8 | No grid debounce and no identity strike or match count spans a gap or a link session | `tests/core/test_grid.py`, `test_identity.py`, `test_cycle.py`, `test_walks_read.py` |
| INV9 | Entity availability, value and attributes are pure functions of `(Snapshot, Ctx)` | `tests/core/test_entities.py` |
| INV10 | Every user-visible string is a key present in `en.json` and `uk.json` with equal placeholders; a placeholder is a value, or a label from our own files | `tests/core/test_translations.py`, `tests/static/test_no_prose_placeholders.py`, `tests/ha/test_translations_runtime.py` |
| INV11 | No entity class defines an add or remove hook (`async_added_to_hass`, …): no identifier or string literal names one | `tests/static/test_entity_lifecycle.py` |
| INV12 | R-SEQ: every sequence stops at its first abort-class failure; after every `QUIETS` failure and after a request cancelled in flight, no request of ours on that endpoint starts before `quiet_until_mono`; every request of ours holds the endpoint lock from its gap check through its reply | `tests/shell/test_run_sequence.py`, `tests/wire/test_k05_sequence.py` |
| INV13 | No request is wrapped in a timeout of ours | `tests/static/test_no_request_timeout.py`, `tests/shell/test_run_sequence.py` |
| INV14 | `require_timeout` and `set_message_spacing` are called once per unit, before its first request, with the endpoint's one link timing | `tests/shell/test_port.py`, `tests/wire/test_wire_loopback.py`, V11 |
| INV15 | `plan_cycle` never returns an empty plan | `tests/core/test_schedule.py`, `test_walks_read.py` |
| INV16 | Every `HomeAssistantError` the glue raises carries `translation_domain` and `translation_key` | `tests/static/test_translation_domain.py`, `tests/ha/test_translations_runtime.py` |
| INV17 | Nothing outside the coordinator's own refresh re-arms the poll timer (`async_set_updated_data`, `async_request_refresh`, `async_refresh`, `_async_refresh`, `_schedule_refresh`; HA:helpers/update_coordinator.py L600-601, L634-648); `async_config_entry_first_refresh` appears only in `cc/__init__.py` | `tests/static/test_no_set_updated_data.py`, `tests/ha/test_publish_timing.py` |
| INV18 | When a write task ends, however it ends, the shell holds neither its write lock nor its device lock | `tests/shell/test_device_mutations.py`, `test_device_write.py` |
| INV19 | After quiesce has latched, a runtime publishes nothing, saves nothing but its final save and reconciles no issue | `tests/shell/test_device_quiesce.py`, `tests/ha/test_stale_runtime.py` |
| INV20 | The entity set is a pure function of `(profile, support, control level, install facts)`; setup removes our other registry entries | `tests/core/test_entities.py`, `test_entity_budget.py`, `tests/ha/test_control_entities.py`, the golden entity snapshots |
| INV21 | Every option is stored when the entry is created; only an options-flow submission changes one | `tests/core/test_options.py`, the flow scenarios |
| INV22 | No file of the repository holds a private lab string | `tests/static/test_no_lab_strings.py` |
| INV23 | No syntax newer than Python 3.13 | `tests/static/test_py313_syntax.py` |
| INV24 | No flow step unloads an entry or awaits an unload: Reconfigure probes next to the loaded entry | `tests/glue/test_flow_scenarios.py` |

## 2. Layout and rings

### 2.1 Rings

```text
HA glue  (cc/*.py)                 imports: homeassistant, core, shell, engines, transports
   │  the composition root (extensions.py); composes CORE_OPS + DeviceShell; renders Snapshot; flows; repairs
   ▼
transports/  (shell's modules)     a way to reach an inverter: a Link and its Connector; imports core, shell, engines
   ▼
shell/   (pure stdlib + asyncio, inspect, logging, pathlib, time, uuid, modbus_connection; never homeassistant)
   │  clock, endpoint records, run_sequence, CodecPort and Carrier, Connector and Host, the log decorators,
   │  DeviceShell, profile file reader
   ▼
engines/ (core's rules)            a device protocol: Engine and its own locations, blocks, requests, frames, rules
   ▼
core/    (pure standard-library modules only; vendor-free; names no engine and no transport)
   │  contracts: types fsm tables effects engine transport extensions expr profile state specs i18n keys
   │  data/text: catalogue validation canon
   │  read path: identity link schedule grid energy cycle
   │  write path: guard budget write lock
   │  product:   entities options entry persist issues diagnostics flow ops
   ▲
profiles/*.json (data)             read once per HA process, in the executor
```

Arrows point down only. The extension points are three: the profile folder, the engines and the transports (§2.4).

### 2.2 File tree

```text
custom_components/hybrid_inverter/
  __init__.py  setup, unload, remove (wiring only, §7.5)      const.py  DOMAIN, PLATFORMS, STORE_KEY, REPOSITORY
  runtime.py   the loaded entry's runtime, errors, actors      coordinator.py  the poll timer and the effect sink
  entity.py    the spec-driven entity                          sensor/binary_sensor/number/select/switch/event.py
  config_flow.py  setup and Reconfigure                        options_flow.py  the options hub
  flow_forms.py   forms, probe and server-side texts           repairs.py  the unlock fix flow
  diagnostics.py  store.py  ha_port.py  registry.py            icons.json, translations/  (generated)
  extensions.py   the composition root: the engines and the transports, registered once
  brand/  (generated)   profiles/families/*.json  profiles/models/*.json   core/  shell/
  engines/modbus_blocks/      the Modbus block engine: registers.py rules.py rtu.py
  transports/ha_modbus.py     serial, RTU over TCP, Modbus TCP over Home Assistant's Modbus connection
  transports/collector/       the vendor's Wi-Fi collector: frame.py link.py
blueprints/automation/hybrid_inverter/  examples/  docs/  tests/  tools/  .github/
```

### 2.3 Static checks

`tests/static` enforces the rings and the invariants on the source: import allow-lists and core purity (INV1),
vendor tokens (INV2), FC16 only (INV3), no entity lifecycle hooks (INV11), no request timeouts (INV13), Python 3.13
syntax (INV23), no prose in placeholder mappings (INV10), `translation_domain` on every HA error (INV16), no
timer-re-arming coordinator call (INV17), entry, option and page key names spelled only in `core/keys.py` and the
Store's only in `core/persist.py`, every generated file up to date, no lab string (INV22), no citation of a private
document in the tree, the CHANGELOG's newest entry naming the manifest's version, the quality-scale rules the package
claims, and, against an HA source tree, every HA name the glue imports (`tools/check_ha_api.py`).

### 2.4 Extension points

The framework is a contract: a new device protocol or a new way to reach an inverter is a new class (a small
package) that implements an interface, registered once in the composition root, `extensions.py`. The core, the shell,
the glue (entities, energy and grid code, diagnostics, flows) and the CI tools do not change. The static checks
(§2.3) and `tests/contracts/test_extension_points.py` keep it so: the test plugs a text protocol of the PI30 kind
(decimal fields, a paired setter, a NAK) and a transport the package does not ship into the core through `Extensions`
alone, and drives them through the catalogue, a probe, a poll, three writes and the support matrix.

**Engine** (`core/engine.py`), a device protocol. It declares `kind`; `schema` (its block type's own fields, its own
top-level fields and object kinds, the V1 text of a bad location); `block_type` (its `Block`); `requests` (the request
types its blocks and locations send: a library transport carries the engines whose requests it maps); `frames`
(`Frames`: `encode`, `size`, `decode`, raising `Refused(code)` or `Garbled`: any byte link carries an engine that has
them); and it parses its locations (`location`). Where it has them: `unwritable` (the settings it never writes, from
its own top-level fields: a second line of defence, §8.2) and `problems` (its own catalogue rules), both on the built
profile and its null-free document. Its values know themselves:

- a `Block[L]`, a frozen dataclass whose own fields are named as its documents name them: `request()`, `fits(reply)`
  (the reply's shape), `holds(at)`, `raw(reply, at, scale)` (the raw in units of the spec's scale, 1.0 for a status
  word or an identity field) and `absent` (the refusal codes that mean «no such block» to an optional block);
- a `Location`, a frozen dataclass with `text` and `width` as properties (what it holds, for V10 and V4),
  `write(raw, scale, reply)` (the request that writes it, from the fresh pre-read reply of the setting's own block, so
  a setter that sends a partner's value with its own can: PI18's `MCHGV<bulk>,<float>`; a ValueError for a location
  that cannot be written is a bug, which the engine's own rules keep out of written settings, and ends the write in
  the fallback verdict), and `str()`, how the documentation shows it;
- its requests, frozen dataclasses of `core.effects.Request`. A refusal code is always a number, 1–255 (V1, §4.5): a
  protocol with one refusal, a text protocol's NAK, names it, and its families say what it means in `exceptions`.

Every block and location of a profile is made by its engine, so a block is only asked about its own engine's
locations (its type parameter `L` names them). The rest is done once for every engine by `core/blocks.py`:
`holders`, `plan`, `plausible` (a reply's fit and its block's canary), `decode` (each value from its own block's
reply) and the arithmetic of raws (`scaled`, `scale_places`, `channel_value`).

**Transport** (`core/transport.py`, `shell/connect.py`), a way to reach an inverter.

- Its `Link`: a frozen, keyword-only dataclass without defaults whose fields carry their facts (`Field`, given by
  `facts(kind, …)`: one of `serial_port`, `host`, `number`, `choice`; in the collapsed section or not; optional; a
  number's range; a choice's stored values and form options; whether the families' link defaults give it). From them
  alone a link reads and writes itself: `parse` and `data` (the entry data), `from_form` and `form_values` (its form)
  and `placeholders`. A field's name is one key across every transport: the stored entry key (so it never changes),
  the key of the families' `link` defaults and of the form. One name therefore has one kind and one role as a family
  value, and `link` (the form's section) and the entry's own keys are no field's name
  (`tests/contracts/test_extension_points.py` holds it for the registry). A field kind beyond these four is a change
  of the contract.
- `Transport[L]`, pure: `link`; `diagnoses` (its flow errors by `LinkError`) and `silent` (when nothing framed came
  back), which give `diagnose`, total, and `errors`; `carries(engine)`; `opening_s` (what opening the link adds to a
  first request, §7.3) and `example`; derived from the link's fields: `kind`, `defaults` (what its families agree
  on), `accepts` (V1 on a family's link defaults), `takes_port` and `address_field`; its translation paths are
  `core.i18n.extension_keys`'s. It overrides only what is its own: the serial transport's `from_form` (a typed `socket://` is RTU over TCP) and `prefill` (a shared port's
  line settings).
- `Connector[L]` (shell), the same class with its I/O: `open(link, engine, host, timing)` (`timing`, the endpoint's
  `LinkTiming`), an async context manager of a `Port` that raises `PortError`, `prepare` (check a link on this
  host before a probe; `LinkRefused`) and `discover(host, defaults)` (the addresses of devices it finds on the
  network, which a setup form offers on its address field; none by default; the collector's search, §7.8). It
  reaches Home Assistant only through the injected `Host` (`holder`,
  `modbus_unit`, `source_address`, `shared`, `serial_present`, `serial_by_id`), which `ha_port.HaHost` implements:
  one host per holder, an entry or a probe. A transport may open a byte serial port itself with `serialx`, Home
  Assistant's serial layer (INV1).
- On a byte link the port is `shell.carrier.CodecPort`: an engine's `Frames` over the transport's `Carrier`, so an
  engine and a byte link meet without knowing each other. `CodecPort` alone turns the engine's `Refused` and
  `Garbled` into the `PortError`s every link raises; a carrier raises its link's own failures.

**Extensions** (`core/extensions.py`): the engines and the transports by kind, and `transport_of(link)`. The
composition root builds `Extensions[Connector]`, which the core takes as `Extensions[Transport]`: its type parameter
is declared covariant (a dataclass's generated `__replace__` would make an inferred one invariant).

The rules:

- The classes hold no state: their methods are pure functions of their arguments, and a `Connector`'s I/O runs
  inside the context `open` returns, in `prepare`, or in `discover`, which only a setup's transport form calls (once
  per form; a Reconfigure never searches, so it cannot disturb the running entry). One instance of each serves every
  profile or entry of its kind.
- Dependencies are injected: the core takes `Extensions` (`build_catalogue`) or the value it needs (`parse_entry` the
  transports by kind, `make_ctx` the transport's `opening_s`, `probe_outcome` the transport); the transports take a
  `Host`; the shell
  reaches the core through `CoreOps` (§3.3). Only the composition root names the concrete classes; the glue reads it
  because Home Assistant instantiates the flows and the entries itself.
- A link's transport is found by the link (`Extensions.transport_of`), never by the form on screen.
- The contract and every module under `engines/` and `transports/` pass `mypy` (CI's `core` job, §15.1), so a new
  engine or transport is type-checked against the contract it implements.
- A protocol's versions and its firmware's variants live in data (families, models, `variant`) or inside its
  package (the collector tells its two protocols apart by itself), never in the core.
- A transport brings its texts in `tools/i18n/transports/<kind>.<lang>.json`, which `tools/gen_translations.py` merges
  into the translations; an engine's families bring theirs as today.
- Logging at the I/O edge is the decorator `shell.log.logged` where a function boundary exists, a plain logger call
  where none does (the events of a read loop); the core logs nothing and returns `Log` effects.

Adding a protocol (PI30 or PI18): a package under `engines/` with its `Engine`, its `Block` and `Location`, its
requests, `Frames` and rules; its families and models as data, their `exceptions` naming its refusals; one line in
`extensions.py`. The collector carries it as it is, its families giving `link.device_id`, the address behind the
collector, as every family that offers it does; a text protocol behind it first meets the heartbeat by which the
collector's protocol is told apart (§7.8). A cable is a transport of its own kind that opens the port as a
byte stream with `serialx` and yields a `CodecPort` over a stream `Carrier`; the serial transport stays Modbus. Out
of the contract by design: PI18's dated energy queries (the core integrates energy itself) and USB-HID units; the
tools that are Modbus by nature (`dump_registers`, `scrub`, `new_profile`, `validate_profiles --research`) stay so.
Adding a transport: a module under `transports/` with its link and its connector, its phrasebooks, one line in
`extensions.py`.

## 3. Interfaces

The contract modules of `core/` are `types.py`, `fsm.py`, `tables.py`, `effects.py`, `engine.py`, `transport.py`,
`blocks.py`, `extensions.py`, `expr.py`, `profile.py`, `state.py`, `specs.py`, `i18n.py` and `keys.py`. Their names and signatures are the interfaces of the other modules; a
change to one goes with every consumer in the same pull request (§16).

### 3.1 – 3.2 Values and the table kernel

`core/types.py` holds the enums and small values (`Instant`, `LocalDay` (a local day by its ISO key),
`SupportLevel`, `ControlLevel`, `LinkError` with the sets `ABORTS`, `QUIETS` and `LINK_FAILS`,
`Verdict`, `RefusalReason`, `FlowError`, …). `core/fsm.py` is the table kernel, and holds only the machines as data and
what the runtime runs: `Edge` (`ELSE` is the guard of an unguarded edge), `Machine` (`accepted(state)` is the events a
state accepts), `Step`, `FsmError` and `Executable` with its `step`. The checker `check` (C1–C9, §6.1) is in
`tools/fsm_check.py`, next to its mutants; the Markdown renderer behind `docs/fsm/` (`to_markdown`) is in
`tools/gen_fsm_docs.py`; `validate_executable` and `coverage` are in `tests/support/fsm_coverage.py`.

### 3.3 Effects, the engine and CORE_OPS

`core/effects.py`:

- requests and results: `PlannedRequest(key, request)`, `TxOk`, `TxFailed(error, code)`, `PortError(kind, code)`;
  a request and its response are the engine's own values (the Modbus engine's `ReadRegisters`, FC03 of one whole
  declared block, and `WriteRegisters`, FC16 of one value, are in `engines/modbus_blocks/registers.py`);
- the effects reducers return: `Persist` (save the whole state), `RecycleLink` (drop a wedged link, under the device
  lock), `Log(level, code, params)`. There is no publish effect: the shell publishes every snapshot it commits
  outside a poll exactly once (§7.7);
- the pending actions of a WRITE state (`AwaitWriteLock`, `AwaitUntil`, `AwaitDeviceLock`, `Transact`) and the shell
  results fed back to WRITE (`Check`, `WriteLocked`, `SlotReady`, `DeviceLocked`, a `TxOk`/`TxFailed`,
  `CallerCancelled`, `Shutdown`); a bug is not an input, the shell takes the fallback verdict (§7.4);
- the protocols `Port` (`connected`, `transact`, `recycle`; never sleeps, never times out itself) and `Clock`
  (`now`, `local_day`, `sleep_until`);
- `Request`, the frozen dataclass an engine's requests subclass, and `Decoded`, what `core.blocks.decode` returns;
  the `Engine` contract itself is `core/engine.py` and the reading every engine shares `core/blocks.py` (§2.4);
- `CoreOps`, the pure operations the shell interprets, bound once in `core/ops.py` as `CORE_OPS`: `plan_cycle`,
  `plausible`, `reduce_cycle`, `write_begin`, `write_step`, `write_finish`, `write_result`, `write_fallback`,
  `plan_action`, `reduce_action`, `unlock`, `reset_energy`, `to_persisted`, and the raw dump's `plan_dump`. This is
  the shell's dependency injection; tests bind fakes.

### 3.4 – 3.6 Profile, state and specs

- `core/expr.py` is the expression language: its AST, its parser with the type rules and its pure semantics (§4.4).
- `core/profile.py` is the frozen profile schema (§4.3). `Profile.every_block` lists the identity blocks, the blocks,
  then the probe blocks (the raw dump's order); `BatterySourceSpec.channels` names the channels a battery source reads
  (the power, or the voltage and the current); `Counter.daily_key` is `canon.daily_key` (`<key>_today`). A
  `Catalogue` holds the `families` and the `models` by id.
- `core/state.py` holds the aggregate `DeviceState`, the `Snapshot`, the contexts `Ctx` and `WriteCtx`, the write
  types, the machine events and the caps of the two logs (`WRITE_LOG_CAP`, `REQUEST_LOG_CAP`). `Ctx` is the profile,
  the support, the serial, the options, the time zone and the derived timing of §7.3 (link timeout, quiet
  gap, poll and write budgets, `max_gap_s`).
- `core/specs.py` holds the `EntitySpec`, `Availability` (always, fresh, grid; the energy specs are always available,
  their totals coming from the Store), `block_period` (0 for a live block, `timing.status_s` for a status block, the
  settings interval for a settings block) and `block_fresh`.
- `core/i18n.py` is the one place where translation keys are spelled; `core/keys.py` the one place where entry,
  option and page key names are spelled (the Store's are in `core/persist.py`).

### 3.7 Pure module functions

By ring section: `catalogue` merges, shape-checks (V1) and builds profiles; `validation` holds V2–V15; `canon` the
canonical vocabulary; `engine`, `identity`, `link`, `schedule`, `grid`, `energy`, `cycle` the read path (`energy`
also holds the `reset_energy` action); `guard`, `budget`, `write`, `lock` the write path; `entities`, `options`,
`entry`, `persist`, `issues`, `diagnostics`, `flow` the product logic. `options.INTEGERS` names the whole-number
options (`effective` rounds them, and their boxes step by 1). `persist` is the Store's shape (`STORE_VERSION`,
`STORE_MINOR`, the records, `Persisted` and the `STORE_*` key names), its check and its mapping. Every public function
has a docstring that says what it decides.

### 3.8 Shell

- `shell/clock.py`: `SystemClock(tz)`, the one clock.
- `shell/port.py`: `EndpointRecord` (§7.1) and `run_sequence`, R-SEQ in one place (§7.2), over any `Port`.
- `shell/connect.py`: `Connector`, a transport with its I/O side, `Host`, what the platform lends it, and
  `LinkRefused` (§2.4). `shell/carrier.py`: `Carrier` and `CodecPort`, an engine's frames over a byte link. `shell/log.py`:
  `logged`, the decorator that logs a call of the I/O edge once it returns or fails.
- `transports/ha_modbus.py`: `UnitPort(unit, timing)` sets the endpoint's `LinkTiming` on the unit before any
  request (INV14) and maps `ReadRegisters` to `read_holding_registers` and `WriteRegisters` to `write_registers`;
  `classify_exception`, total: an errno behind the failure first (`transports/common.ERRNO_KINDS`: EBUSY and
  EADDRINUSE → `port_busy`, ENOENT → `port_missing`, EACCES → `port_access`), then HA's `device_in_use`
  (→ `conflict`), then modbus-connection's classes (an exception reply → `rejected` with its code, timeout, protocol,
  closed, connection) and an ESPHome proxy's `ConfigEntryNotReady` (→ `connection`), anything else `unknown`; the transports
  `Serial`, `RtuOverTcp` and `ModbusTcp` with their links and their `params` (RTU over TCP is a serial link on
  `socket://host:port` at 115200, Modbus TCP takes no framer).
- `shell/cancel.py`: a write task's `Ticket` (its cancel flag and the verdict a quiesce leaves), `HeldLocks` (released
  in the task's `finally`, the last acquired first) and the waits a cancel ends at once, `acquire_or_cancel` (a lock
  granted in the same loop iteration as the cancel is given back) and `sleep_or_cancel` (§7.1).
- `shell/device.py`: `DeviceShell` with `snapshot`, `closing`, `write_active` (an admitted write request is
  unfinished), `async_poll_cycle` (never raises, never publishes),
  `async_write` (raises only a cancelled caller's `CancelledError`), `async_action` (`refresh_settings`,
  `reprobe_identity`), `async_raw_dump`, `unlock`, `reset_energy` and `async_quiesce` (§7.5).
  - `async_raw_dump` reads every identity block, block and probe block under the device lock (waited for at most 10 s),
    block by block: each block is a one-request sequence of its own (R-SEQ: the quiet gap and the session rule hold
    for each) with no canary, so a block of another layout is recorded. It returns each block's result
    (`{block: TxResult}`): a reply, a refusal, or a `SILENT` failure (no frame back), which ends only that block's
    sequence, so a unit that ignores one query keeps the rest of its dump. The diagnostics render them (§13:
    `core.diagnostics.dump_entry` shows a reply as it came, the serial's block blanked whole and a refusal as
    `exception_NN`; the glue lists a silent block in `raw_failed`). It raises the `PortError` of any other failure
    (the port itself), `TIMEOUT` without the lock, `CLOSED` after the latch.
  - After the latch, writes refuse with `shutting_down`, actions and unlock/reset return `not_loaded`, and polls
    return the last snapshot.
- `shell/catalogue_files.py`: `read_profile_documents(root)`, blocking (run it in the executor).

### 3.9 Glue surface and patch points

- `const.py`: `DOMAIN`, `PLATFORMS`, `STORE_KEY`, `REPOSITORY` (rewritten by `tools/set_repo.py`; every URL placeholder
  of the flows is built from it).
- `runtime.py`: `InverterRuntime` (catalogue, ctx, shell, coordinator, persistence, specs, device info, issue states,
  clock; the running profile is `runtime.ctx.profile`) with `async_write_entity` and `async_run_action`;
  `live_runtime(entry)` (the current loaded runtime, or None; flows and repairs call it at every step);
  `resolve_actor`; `ha_error`, the only constructor of HA errors in the glue (INV16); `raise_for(result, profile)`
  (§8.6); `async_catalogue` (read once per process).
- `coordinator.py`: `InverterCoordinator(DataUpdateCoordinator[Snapshot])`, also the shell's `EffectSink`:
  `_async_update_data` awaits a poll; `publish` assigns the data and notifies the listeners (never a timer re-arm);
  `save` is a 0-s delayed Store save; issues are reconciled after every publish; all of it is a no-op once the shell
  is closing.
- `entity.py`: `InverterEntity`, spec-driven (`unique_id = f"{serial}_{key}"`, `translation_key = key`); event
  entities fire their snapshot's events in `_handle_coordinator_update`, once per snapshot.
- `store.py`: `StatePersistence` (§9.6). `registry.py`: `async_reconcile_entities` (§5.8).
- `extensions.py`: the composition root, `EXTENSIONS`, §2.4.
- `ha_port.py` imports `async_get_unit` and `async_get_temporary_unit` from `homeassistant.components.modbus` at module
  level (the two names that package binds, HA:components/modbus/__init__.py L8-20). **Tests patch them, and
  `async_port_present` and `async_canonical_port`, on `custom_components.hybrid_inverter.ha_port` by dotted path**;
  that is a contract. `HaHost` (`entry_host`, `probe_host`) is the transports' `Host` over them; `async_open_port`
  opens an entry's port through its transport, held until the entry unloads; it also keeps the endpoint records
  (`hass.data[DOMAIN]["endpoints"]`), their holders and timing (§7.3), and `Host.shared`'s objects
  (`hass.data[DOMAIN]["shared"]`). The glue bench patches the collector's `Collector.open` with in-memory units.
- `flow_forms.py`: `transport_schema` (a transport's `fields` rendered, its section fields in the collapsed `link`
  section), `async_probe` (§10.1, a port per family from its transport), `error_placeholders`, and `FlowTexts`, which
  renders the server-side texts of §12.4. `config_flow.py` makes one `async_step_<kind>` per registered transport.
- `repairs.py`: `async_create_fix_flow` and `UnlockRepairFlow(ConfirmRepairFlow)` (§6.14).

## 4. Profiles

### 4.1 Three layers

| Layer | Lives in | Holds |
|---|---|---|
| Family | `profiles/families/<id>.json` | line defaults and timing, the identity plan and its fallbacks, blocks, decoding, enums, status words, flags, grid and energy policy, exception meanings, never-write ranges, mode rules |
| Model | `profiles/models/<id>.json` (`extends` a family) | match values, naming, hardware, declared support, the per-setting `write` policy (tier, range or values, risk, cap, display program, `verified`), cross-setting rules, overlays |
| Installation | the entry's options | charge caps, a custom grid window, muted warnings, the battery power source |

Whether a write is verified on a model is profile data with a cited source; nothing the integration observes
changes it.

### 4.2 Documents, inheritance and merge rules

A family has `kind: "family"`; a model has `kind: "model"` and `extends: <family id>`; depth is exactly 2. A family
alone is the read view used for MONITOR and EXPERIMENTAL resolutions; families carry no `write`. A model merges onto
its family (`catalogue.merge_overlay`):

1. objects merge recursively, key by key;
2. arrays of objects with an identifier merge by it (`key`, or `id` for `rules`, `mode_rules` and `sources`); a new
   identifier is appended in overlay order;
3. any other array replaces the inherited one;
4. JSON `null` deletes the inherited field;
5. `{"key": "<k>", "remove": true}` deletes an inherited array entry.

Metadata (`schema`, `kind`, `id`, `version`, `extends`) is never inherited. Unknown fields are an error, and every
problem is reported at once (`CatalogueError(problems)`). `Profile.digest` is the SHA-256 of the canonical JSON of the
merged document; diagnostics and the options status page show it.

### 4.3 Field reference

Locations: `{"u16": 202}`, `{"s16": 204}`, `{"u32": [hi, lo]}` (two addresses, high word first) and
`{"ascii": [start, words]}`; addresses are decimal. An engineering value is raw × `scale`; `enum` names an `enums`
table; `special` maps a raw to a slug (`{"0": "auto"}`).

| Object | Fields |
|---|---|
| top | `schema` (1), `kind`, `id`, `version`, `extends` (model), `engine` (family), `probe_order` (family; unique), `transports` (family), `support` (model: `full` / `monitor` / `experimental`), `sources[]` {`id`, `title`, `url`, `licence`}, `naming`, `warnings_without_pv[]` (the warning bits that are noise without panels: muted then, and listed last) |
| `link` (family) | the value fields of the transports' links (`baudrate`, `bytesize`, `parity`, `stopbits`, `device_id`) and `tcp_ports` {`rtu_over_tcp`, `modbus_tcp`, `collector`}: the transport forms' defaults (§10.1) |
| `timing` (family; a model may override all but the link-level three) | `message_spacing_s`, `response_timeout_s`, `transport_allowance_s` {per transport}, `quiet_after_failure_s` (null: the link timeout), `settle_s`, `readback_attempts`, `readback_gap_s`, `verify_deadline_s`, `write_spacing_s`, `status_s`, `identity_s`, `stop_grace_s`, `max_slow_per_cycle`, `healthy_cycle_s` |
| `identity` (family) | `blocks[]` {`key`, `start`, `count`}, `fields{}` (an identity field of the vocabulary → location: `serial` (ascii, required), `model_code`, `variant`, `rated_power_w`), `serial_pattern`, `empty_fields[]`, `match_fields[]`, `accept` (expression or null), `fallbacks[]` {`when` (expression or null), `support`, `reason`} |
| `blocks[]` | `key`, `start`, `count` (1–125), `cadence` (`live`, `status`, `settings`), `optional`, `canary` (expression) |
| `probe_blocks[]` | {`key`, `start`, `count`}: blocks read only by the raw dump of the diagnostics. Identity and probe blocks take their cadence from their place, so a `cadence`, `optional` or `canary` there is an unknown field (V1) |
| `enums{}` | name → `[{"raw": 0, "key": "uti", "lcd": "UTI"}]`; `lcd` is the code the display shows |
| `channels[]` | `key`, `at`, `scale`, `enum`, `extension` |
| `settings[]` | `key`, `at`, `kind` (`number`, `enum`, `bool`), `scale`, `enum`, `special`, `extension`, `write` (models only) |
| `settings[].write` | `tier` (`control` / `advanced`), `range` {`min`, `max`, `step`} (raw) or `values[]` (writable slugs), `risk`, `cap` (`charge_voltage` / `charge_current`), `lcd_program`, `verified` (a source id of this model, or null), `notes[]` |
| `status_words[]` | `key` (`fault` / `warning`), `at` (u16 or u32), `numbering`, `bits[]` {`bit`, `key`} in importance order |
| `flags[]` | `key`, `channel` (an enum channel), `slug` |
| `rules[]` (model) | `id`, `expr`, `basis` |
| `mode_rules[]` | `id`, `settings[]` or `"*"`, `require` (expression); a failed rule refuses as `refused_mode_<id>` |
| `grid`, `energy` (family) | the `GridPolicy` and `EnergyPolicy` of `core/profile.py`; `energy.counters[]` are {`key`, `source`}, the daily counter is `<key>_today`, and canon decides whether either is enabled by default (§5.3) |
| `exceptions{}` (family) | Modbus exception code → `read_only` / `bad_address` / `value` / `mode`; any other code is `uncertain` |
| `never_write[]` | `{key, ranges: [[first, last]], reason}` |
| `match{}`, `naming{}`, `hardware{}` (model) | match values per identity field; manufacturer, model, model_id (may hold `{field}` placeholders); rated power, nominal battery voltage, AC outputs, ports and their pins |

### 4.4 Expressions

```text
expr := disj      disj := conj ("or" conj)*      conj := cmp ("and" cmp)*
cmp  := "(" expr ")" | sum (CMP sum)+            a chain a < b <= c is (a < b) and (b <= c)
sum  := term (("+" | "-") INT)*                  offsets are integer literals only
term := KEY | INT | SLUG
CMP  := "<" | "<=" | "==" | "!=" | ">=" | ">"    KEY := [a-z][a-z0-9_]*     INT := -?[0-9]+     SLUG := '[a-z0-9_]+'
```

Parentheses group whole predicates, so `mode == 'standby' and (battery_soc > 10 or grid_voltage > 0)` is a
disjunction inside a conjunction; a parenthesised predicate is not a term, so `(battery_soc > 10) < 5` is refused.

One module, `core/expr.py`, holds the grammar, the AST, the parser with the type rules and the semantics (`keys`,
`evaluate`, `derive_bounds`). Values are raw integers, so evaluation is exact; an unknown key evaluates to `None`,
and the guard then refuses (`refused_unknown_current`), never guesses. Compared keys share scale and unit; an enum
key compares only with a literal of its own slugs. `derive_bounds` reads every comparison of a conjunction to bound a
setting (§8.4). There are no register numbers, floats, calls or `eval`.

### 4.5 Validation

`catalogue.problems` runs at load and in CI. V1 is the loader's shape check against the field reference
(`core/catalogue.py`); V2–V15 are the rule groups of `core/validation.py` on the built profile.

| Id | Rule |
|---|---|
| V1 | `schema == 1`; known fields only; the types of §4.3; `extends` resolves; depth 2; the `link` block suits each listed transport's link (each of its value fields there and within its limits, a TCP port within its field's range; a unit id within each listed transport's range), and `tcp_ports` names only listed transports that take a port, since the transport forms suggest it; the keys of `grid.nominal_by_raw` are raw integers and those of `exceptions` codes 1–255 (decimal digits that `int()` takes) |
| V2 | keys match `[a-z0-9_]+`, unique per profile across channels, settings, flags and identity fields; every key is canonical or marked `extension: true` |
| V3 | blocks do not overlap and count 1–125; every location lies inside exactly one block |
| V4 | enums exist; slugs are unique per enum; `special` raws lie outside `range`; a flag names an enum channel and one of its slugs |
| V5 | a canonical key uses the canonical unit and class; an extension key has phrasebook entries in en and uk |
| V6 | `write` only in models; tier control or advanced; a number needs `range`, an enum or bool `values` within the enum; the address is not never-write; `verified` names a source of the same document; a monitor or experimental model has no `write` |
| V7 | the write allow-list and `never_write` are disjoint |
| V8 | expressions parse under the type rules; every key exists; rule ids are unique |
| V9 | canary keys lie in their own block; `accept` and `fallbacks[].when` use identity fields only; `naming` names identity fields only and holds codes, units and names, no lowercase word (it is shown untranslated as the device and the entry title) |
| V10 | identity fields come from the identity vocabulary (`serial`, `model_code`, `variant`, `rated_power_w`) and `serial` is an ascii field; model `match` sets are disjoint within a family; `fallbacks` end with an unconditional row; a full model has at least one `write` |
| V11 | `response_timeout_s`, `message_spacing_s` and `transport_allowance_s` come from families only, so every unit on one endpoint asks for one timing |
| V12 | for every transport `verify_deadline_s ≥ quiet_s + link_timeout_s`, so an FC16 without an ack always gets one read-back after the quiet gap |
| V13 | `max_slow_per_cycle ≥ 1`; the conformance kit simulates the schedule at live intervals of 3, 5, 10, 30 and 60 s, and no slow block loses freshness in steady state |
| V14 | energy sources name a channel or `battery_charge` / `battery_discharge`; grid and battery keys exist; a battery source's channels lie in one block |
| V15 | `probe_order` is unique across families |
| V16 | `tools/validate_profiles.py --research <path>` cross-checks fingerprints, enum sets and write evidence against research data the maintainers keep; without it (as in CI) it prints a notice and skips |
| V17 | every value a write policy admits keeps its block's canary true, so a written value can always be read back and verified |

### 4.6 Support levels, the probe and pinning

| Level | Meaning | Writes | Control entities |
|---|---|---|---|
| FULL | an exact model match whose model declares `full` | the model's allow-list, by control level (§8.5) | per level |
| MONITOR | a known map variant without a matching model, or a model declaring `monitor` | none | none |
| EXPERIMENTAL | a profile not verified on hardware | none | none |
| UNSUPPORTED | the identity was read but no usable profile exists | none | none. An entry exists only when the owner adds it for diagnostics: it loads in diagnostics-only mode on the family view, with the `link` entity only, the identity group as its poll, the `unsupported_model` repair and the diagnostics download |

`identity.resolve(identity, catalogue, family_id)`, first match wins: (1) an EMPTY reading (every `empty_fields`
value 0 and the serial empty) or an IMPLAUSIBLE one (the serial fails `serial_pattern`, or `accept` is false) decides
nothing: flow error `identity_empty`, at runtime a glitch; (2) a model of the family matching every `match_fields`
value gives its declared support, reason `exact`; (3) else the first `fallbacks` row whose `when` holds.

**Probe** (setup and Reconfigure; `core.flow.probe_outcome` decides, the glue does the I/O): families are tried in
`probe_order` among those that list the chosen transport. Each family's identity group is read once over a
temporary unit, under R-SEQ on the endpoint record, reads only. The first valid reading wins. Without one, the error
is the most specific: `identity_empty`, then `device_exception`, then the transport errors, and `no_modbus_*` when no
family received any Modbus frame. On an endpoint one of our entries holds, every family uses the holders' timing
(§7.3). An SMG-II unit answers zeros for rows its map does not list, so another family's identity read on it is
EMPTY, never an identity.

**Pinning.** `entry.data` holds `family_id` and `profile_id`. At every setup the pinned model gives its declared
support, and a pinned family view runs the family's fallbacks again on the stored identity. A pinned id the release
no longer has fails setup with `profile_missing` (published profile ids are never renamed); Reconfigure probes and
pins again. Nothing is promoted silently: when a release adds a better profile for the stored identity, the action
*check the inverter model* reports it, and Reconfigure switches.

### 4.7 Family `smg_classic_v1` (SMG-II classic)

- Line 9600 8N1, address 1, TCP ports 8899 (RTU over TCP) and 502 (Modbus TCP); response timeout 1.5 s, spacing
  0.15 s, transport allowance 1.0 s on the TCP kinds; settle 0.3 s, 3 read-backs 0.5 s apart within 5 s; write
  spacing 5 s; status every 15 s, identity every hour; stop grace 8 s; 3 slow slots.
- Identity: 171 `model_code`, 184 `variant` (the register-map variant), 186×12 ASCII serial, 643 `rated_power_w`;
  EMPTY on model code and variant; match on all three numbers; fallbacks: variants 1 and 11 MONITOR, variant 2 and 3–6
  UNSUPPORTED (other enums, other map), anything else UNSUPPORTED.
- Blocks: `live` 201×34, `status` 100×10, settings blocks 300×44, 350×2, 406×1, 420×1; probe blocks 626×8 (firmware
  text), 352×5, 696×49.
- Status words: `fault` u32 [100, 101] one-based, `warning` u32 [108, 109] zero-based; `pv_low_voltage` is the one
  warning muted without panels (`warnings_without_pv`), and it is listed last. Warning bit 0, `grid_absent`, is
  set while the grid is absent: on an ANL-4200T-24L-W it rose and fell within 5 s of each of 7 outages. It comes
  just before `pv_low_voltage`, so every other warning outranks it, and an owner who has the Grid sensor may mute it.
- An unsupported or misaligned FC03 read answers zeros, not an exception. Exceptions 1 read-only, 2 bad address,
  3 value, 7 mode; the mode rule `fault_mode` covers every setting; never-write ranges cover the status words, the
  identity, the live values, vendor-internal and destructive commands and the 600–709 map.

### 4.8 – 4.9 The two SMG-II models

`anl_4200t_24l_w` (model code 30723, variant 11, 4200 W, 24 V): 18 writable settings, none verified, so every one
needs the expert level. `anj_4000w_24v_p1` (13569, variant 1, 4200 W, 24 V): 20 writable settings, 7 verified from an
owner's display-checked writes, 4 of them control tier (the owner level). It also declares a Standby-only mode rule
(`standby_only`) for the rated output voltage and frequency, two settings it does not make writable, so the rule
refuses nothing yet. The full lists are in the support matrix.

### 4.10 Family `cvte_3ku_v1` (CVTE 3KU, experimental)

Facts from the community register map cited in `NOTICE` (a conversion of the vendor sheet "INV-Modbus 3KU V1.20"),
taken as facts only.

- Line 9600 8N1, address 1; response timeout 2.0 s, spacing 0.25 s, transport allowance 1.0 s on the TCP kinds;
  settle 0.5 s, 3 read-backs within 6 s; write spacing 1 s; 2 slow slots.
- Identity: ASCII serial 0x0000×10, `model_code` and `variant` at 0x0038/0x0039; EMPTY on both identifiers;
  `accept`: both ≤ 255; one fallback, EXPERIMENTAL. The model `cvte_3ku_6k5` matches 0 / 0 and declares
  `experimental`. The map contradicts itself on the meaning of the identifiers, so matching on them is a hypothesis.
- **Read plan: every register in it is one the vendor's own logger reads**, and no block spans the rows the map leaves
  out (0x0054–0x0057):

  | Block | Registers (hex) | Cadence | Gives |
  |---|---|---|---|
  | `id_serial`, `id_protocol` | 0x0000×10, 0x0038×2 | identity | serial, identifiers |
  | `status_grid` | 0x0040–0x0053 | live | fault and alarm words, grid V / A / Hz / W |
  | `load` | 0x0058–0x005D | live | output V / A / Hz / W / VA / % |
  | `battery_pv` | 0x0080–0x009D | live | battery V / A / SOC / W, BMS SOC and temperature, PV inputs 1 and 2 |
  | `pv_total` | 0x0260–0x026E | live | the total PV power |
  | `work_mode` | 0x0140–0x0144 | live | output mode, parallel mode, priorities, state machine |
  | `battery_info`, `charge`, `temperatures` | 0x0150, 0x0176–0x0178, 0x0330–0x0334 | settings (optional) | battery type; charge stage and voltages; temperatures |

- The writable user settings (0x4100–0x414C) are not read: their read-back semantics are unclear. The read-only
  mirrors give the setting sensors. Reset, calibration, admin, test and OTA areas are never-write.
- Status words: `fault` u32 [71, 70], `warning` u32 [73, 72], zero-based; `pv_weak` is the one warning muted
  without panels, listed last.
- Every read or write touching a row the map does not list answers exception 02.
- Open points: the sign of the battery current and grid power, the temperature types, the identifiers, PV2 on
  single-tracker units, firmware other than V1.20, the encoding of the total PV power, the output-priority codes,
  units without a programmed serial (a blank one reads EMPTY), and the grid's nominal frequency (`nominal_setting` is
  null, so grid presence assumes 50 Hz ± 5 Hz and a 60 Hz site reads absent). A wrong block is a data fix.

### 4.11 Adding a model or a family

1. **A model of a known family** needs no Python:
   1. Get a register dump: the diagnostics download of a MONITOR or EXPERIMENTAL entry, or of an entry added for
      diagnostics (each holds a raw read of every identity block, block and probe block), or
      `python tools/dump_registers.py --profile <family> --port <device>` on a computer next to the inverter (FC03
      only; install `tests/requirements-core.txt` there first, since the tool uses Home Assistant's Modbus library).
   2. Scrub it into a fixture: `python tools/scrub.py <download.json> --serial <synthetic serial> --out
      tests/fixtures/<id>.json`. A diagnostics download needs `--serial`, because its serial's block is blanked; a
      dump gets a synthetic serial in the real one's format by itself.
   3. `python tools/new_profile.py tests/fixtures/<id>.json --family <family> --id <model id> --manufacturer <name>
      --model <name>` writes `profiles/models/<id>.json` with `support: "monitor"`, no `write`, and the fixture's
      identity as `match`.
   4. Add phrasebook entries for new keys only (`tools/i18n/`), then regenerate: `python tools/gen_translations.py`,
      `python tools/gen_support_matrix.py`, and the golden entity snapshots, `python -m
      tests.integration.test_golden_entities` (review their diff: they are the reviewed inventory of entities).
   5. Run the suite. The conformance kit takes the new document and fixture as they are: the tests iterate the
      catalogue and the fixtures, a fixture belongs to the profile its identity resolves to, and its serial must match
      the family's `serial_pattern`. No simulator oracle is needed; an oracle (`<name>.sim.json`) only serves the wire
      suites.
   6. Promote writes one setting at a time, each backed by a source in the model's `sources`; `verified` names the
      source that wrote the register on this model and checked the result on the display. A model with at least one
      `write` may then declare `full`. Give it a `hardware` block first (rated power, nominal battery voltage, AC
      outputs, ports): without `battery_nominal_v` a `charge_voltage` cap has no default (§10.4).
2. **A Modbus family** is a family JSON (with `probe_order`, and an identity plan whose `accept` and fallbacks make
   foreign devices fail), phrasebooks and a fixture; a simulator oracle (`tests/fixtures/<name>.sim.json`) only if a
   wire suite should run on it. Nothing in `core/`, `shell/` or the glue changes; the conformance kit runs on it, with
   the identity its own fixture reads. A family that maps no warning word, or another source of the default set, gets
   that set restricted to what it maps (§5.3).
   - **The probe order cuts both ways.** Families are tried in `probe_order` and the first valid reading wins, so the
     new family must refuse the other families' units, and every family tried before it must refuse the new one's:
     `identity_of(<fixture>)` of `tests/support/fixtures.py` shows which family reads a fixture. The CVTE plan
     (`probe_order` 20) accepts any unit whose registers 0x0000–0x0009 hold 6–20 letters, digits, «-» or «_» and whose
     identifiers at 0x0038–0x0039 are ≤ 255.
   - **Texts are shared by key.** A canonical enum slug, a status bit, a special, a rule id or a mode-rule id that
     another family also uses must have the same text in both families' phrasebooks (the generator reports «two
     families give different texts», §12.1). A family that needs its own text for one of them gives it its own slug or
     id; a mode rule's id is its refusal key (§8.3).
3. **A non-Modbus family** (a text protocol such as PI30) needs a new engine: a package under `engines/` (its
   `Engine`, `Location`, `Block`, requests, `Frames` and rules) and one line in `extensions.py` (§2.4). Nothing in the
   core changes: the collector's byte link carries it as it is, and a cable is a transport of its own kind (§2.4).

## 5. Entities

### 5.1 Generation

`entities.build_specs(profile, support, level, facts)` returns the single list of entity specs; the platforms, the
translations, the icons, the golden snapshots and the tests all read it. `unique_id = f"{serial}_{key}"` and
`translation_key = key`. The order:

1. **Channels** → sensors (enum channels are enum sensors). Units, classes and precision come from `canon.CANON`; an
   extension key has none and takes its translated unit from its phrasebook.
2. **Status summaries** `faults` and `warnings` → diagnostic enum sensors (`ok`, every bit key, `other`), one per
   status word. An entity exists only with its source.
3. **Settings** → one read-only diagnostic sensor per setting, always.
4. **Control entities** → for each key of `guard.writable_keys(profile, support, level)`: enum → select, bool → switch,
   number → number (box mode); category config; enabled; named like the sensor plus «(set)».
5. **Energy** → `{counter}` (kWh, total increasing, precision 3) and `{counter}_today` (disabled by default).
6. **Directional power** → `battery_charge_power`, `battery_discharge_power`, `grid_import_power`,
   `grid_export_power` (W, ≥ 0).
7. **Binary sensors** → `link` (diagnostic, connectivity), `grid` (power), `fault` (problem: the `fault_mode` flag or
   any fault bit), `warning` (problem: any warning bit not muted), then every other profile flag (`on_battery`).
8. **`grid_since`** → the timestamp of the last grid change.
9. **Events** → `grid_event`, `fault_event`, `warning_event`, and `setting_change` only when step 4 produced a control
   entity.

There are no identity entities (serial, model and model id are on the device card) and no buttons (actions live in
the options). An entry added for diagnostics gets `link` only.

### 5.2 Canonical vocabulary

`core/canon.py` freezes every canonical key: platform, category, unit, device class, state class, precision and the
default-enabled flag. Groups: `mode`; grid V / A / Hz / W (signed, + import); output V / A / Hz / W / VA / %;
inverter bridge values; battery V / A / W (+ charge) / SOC / °C; `pv_power` (the **total** PV power), `pv_voltage`,
`pv_current`, `pv2_*`, PV charging values; charger values and `charge_stage`; temperatures; the setting keys
(`soc_*` are % without a device class); the builtins; the energy counters; the binaries; the summaries; the events.
A family may add extension keys, disabled by default, with their own phrasebook entries.

### 5.3 Default-enabled set

| Group | Enabled on a fresh install |
|---|---|
| Status (12) | `mode`, `grid`, `link`, `fault`, `warning`, `battery_soc`, `battery_voltage`, `battery_charge_power`, `battery_discharge_power`, `output_power`, `grid_power`, `grid_since` |
| Energy (4) | `grid_import_energy`, `output_energy`, `battery_charge_energy`, `battery_discharge_energy` |
| Events and summaries (4) | `grid_event`, `fault_event`, `faults`, `warnings` |
| Settings (2) | `output_source_priority`, `charger_source_priority` |
| PV (2), only with panels | `pv_power`, `pv_energy` |

22 entities without panels, 24 with, for a profile that maps every source of the set (a fault word, a warning word,
`grid_power`, `battery_soc`, `battery_voltage`, `output_power`, the four counters' channels and the two priority
settings); a profile that lacks one gets the set
restricted to what it maps, which the conformance kit asserts. The set is what an owner checks every day: the grid
and each outage, what the inverter does and the two settings that decide it, whether anything is wrong (the fault
event is the only record of every fault bit, since `faults` keeps the top one), what the battery holds, and the
Energy dashboard's figures. The rest repeats an enabled entity (signed or directional twins, `on_battery`, the daily
counters, the inverter-side values), stays at zero on these inverters (grid export), is electrical detail that
writes a state on most polls (currents, frequencies, other voltages, temperatures), or is another setting. `core/canon.py` decides the default-enabled flag for
every profile; a document cannot change it. Golden-tested for every profile. `has_pv` is asked in the confirm step; it
also sets the initial muted warnings. Control entities and `setting_change` appear only after a consented level raise.

### 5.4 Control entities

- **Existence:** exactly the keys of `writable_keys(profile, support, level)` (§8.5). Raising the level adds them at
  the reload the options save triggers; lowering it removes them at the next setup (§5.8).
- **Availability** is the setting sensor's (fresh on the setting's block); a control entity never goes unavailable for
  a permission reason, and a refused write raises a translated `ServiceValidationError`.
- **Value:** always the read value, never optimistic.
- **Attributes:** `locked`, `lock_reason`, `verified`, `lcd_program`.
- **Select options** are the whole enum, so a current value outside the writable subset still shows; choosing one
  outside `write.values` is refused (`refused_invalid_value`).
- **Number bounds** are `static range ∩ cap ∩ derived bounds` on the current snapshot, from the same `guard.bounds`
  the guard uses. A special raw is not writable through an entity; while the register holds one, the value is `None`
  with the `special` attribute.

### 5.5 Values Home Assistant would reject

A sensor with a unit, class or precision must get a number, and an enum sensor a state inside its options, or the
state write raises. One decoder (`guard.decode_setting`, `core.blocks.decode`) therefore renders:

| Raw | State | Attribute |
|---|---|---|
| a `special` raw of a number setting | `None` | `special: <slug>` |
| an enum raw of a **setting** without a slug | `None` | `raw: <int>` |
| an enum raw of a **channel** without a slug | `None` | none (the raw dump has it) |
| status bits whose first active bit (importance order) has no name | `other` | `active` lists `bit_<n>` |

A test enumerates every u16 raw of every setting and channel of every profile, and every bit of every status word.

### 5.6 Attributes and recorder hygiene

`faults` / `warnings`: `active`, `count`, and on `warnings` `muted`. `link`: `last_error`. Control entities: §5.4.
Energy and grid entities carry none. Each platform class declares `_unrecorded_attributes = canon.UNRECORDED[platform]`
as a class attribute (HA combines it once per class, HA:helpers/entity.py L593-600); a test checks that the set
covers every spec of the platform. Attributes carry values and slugs, never prose.

A state the recorder would write on every poll for nothing is not published. The energy entities show each
counter as of the last save (`DeviceState.shown_energy`, at most once a minute, §9.6), rounded to its precision:
what Home Assistant shows is what a restart restores, and the Store keeps the full value. A temperature shows a
new reading once it has held for a minute, or at once when it is 2 °C away (`DeviceState.held`, step 4 of §6.5);
a new link session shows its first reading at once. Measured on an ANL-4200T-24L-W polled every 5 s: a counter
wrote 633-705 states an hour before, at most 60 after; a temperature toggling 19/20 °C wrote about 390.

### 5.7 Device

`DeviceInfo(identifiers={(DOMAIN, serial)}, manufacturer, model, model_id, serial_number, sw_version,
translation_key="inverter")`; the profile's naming may hold identity placeholders. The device is «Inverter» /
«Інвертор». On a `uk` system new entity ids take the translated device name, because the entity part comes from the
English names and the device part from the system language.

### 5.8 Registry reconciliation

At setup, before the platforms, `registry.async_reconcile_entities` removes every registry entry of the config entry
whose `(domain, unique_id)` is not in `entities.wanted_registry(specs, serial)`. HA keeps a removed entry's entity id,
name, area, labels and options in its deleted-entities memory and gives them back to a later entry with the same key
(HA:helpers/entity_registry.py L1685-1708, L1812-1858), so lowering and raising the level loses nothing.

### 5.9 Rename safety

No entity defines an add or remove hook (INV11), so a rename never re-adds an entity, and the energy totals come from
the Store anyway. A test on real HA renames each entity kind and asserts the energy value is unchanged.

## 6. State machines

### 6.1 Conventions, the checker, witnesses and mutants

Every machine is a `core.fsm.Machine` in `core/tables.py`, listed in `MACHINES`; nothing else is stepped. Each reducer
module binds the machine's guard names and updates through an `Executable` (`validate_executable`, in
`tests/support/fsm_coverage.py`, makes it bind exactly the table's names). `docs/fsm/<machine>.md` is generated from
the tables (`tools/gen_fsm_docs.py --check`).

- **Columns.** A guard is a pure predicate named in the table; `else` is a group's trailing unguarded edge. An edge's
  *effects* are the kinds its update returns (`Log`, `Persist`, `RecycleLink`, GRID's `DomainEvent`). Flags:
  `ignore` (a self-loop with no change), `variant` (a DAG self-loop with a decreasing measure), `user`, `auto`.
- **State classes.** *Rest*: may be held indefinitely. *Terminal*: no outgoing edge. *Home* (cyclic machines):
  reachable from every non-terminal state. *Lifecycle* events (`close`, `caller_cancelled`, `shutdown`) never count
  as progress.
- **Progress and result steps.** After a progress step HA accepts only another progress result or
  `async_show_progress_done(next_step_id=…)` (HA:data_entry_flow.py L434-457), so every progress state has one `auto`
  edge to its result state, which renders nothing and dispatches.

| Id | `tools/fsm_check.py` property |
|---|---|
| C1 | well-formed: known kind; unique states, events and edge ids; classes, alphabets and step kinds name known things; every edge names known states and events and has a guard; `ignore`/`variant` edges are self-loops, and an `ignore` edge has no effect |
| C2 | no edge leaves a terminal state |
| C3 | totality: every non-terminal state × every event of its alphabet has an edge; each guard group ends with `else` and repeats no guard; no edge uses an event outside its source's alphabet |
| C4 | reachability: every state is reachable from an initial state |
| C5 | liveness: every state that is neither rest nor terminal reaches one through non-lifecycle events |
| C6 | DAG machines: no cycle except `ignore`/`variant` self-loops; every non-terminal state reaches a terminal |
| C7 | flows: every cycle has a `user` edge; every non-terminal state has a `close` exit and another exit; edges out of menus and forms are `user`, out of progress and result steps `auto` |
| C8 | cyclic machines: every non-terminal state reaches a home state without lifecycle events |
| C9 | flows: a progress state's only non-lifecycle edge is one `auto` edge to a result state, entered only from it |

**Witnesses.** `tests/core/witnesses.py` holds one `(state, event, ctx)` per edge of every reducer machine that takes
exactly that edge (WRITE's are built by driving the mini profile's requests). `tests/core/test_witnesses.py` checks, for
the eight machines at once, that `coverage(executable, witnesses) == ()` (`tests/support/fsm_coverage.py`) and that
each step returns exactly its edge's effect kinds. A step's context type is public next to its executable
(`BlockCtx`, `IdentityCtx`, `GridCtx`; the others step with the time, the gap limit or a `WriteCtx`). The flows are
covered edge by edge by the scenario tables of `tests/glue`.

**Mutants.** Next to the checker, `tools/fsm_check.py` builds thirteen structural mutants (a dead end, a flow state
without `close`, a cycle in a DAG, a guard group without `else`, an unreachable state, an edge out of a terminal, an
automatic flow cycle, a flow state with one exit, a lock that only a lifecycle event leaves, an event missing from an
alphabet, an issue that cannot leave `holding`, an `ignore` edge that changes the state, a progress state with an edge
to a form); each is rejected by exactly one clause of its property. A behavioural mutant, an FC16 before the fresh
pre-read, makes the exhaustive WRITE walk fail.

**Behaviour, not only tables.** Seeded random walks (seeds 0–199, at least 2,000 steps, the seed printed on failure)
for LINK, BLOCK, IDENTITY, GRID, ENERGY, LOCK and ISSUE; an exhaustive enumeration of every WRITE path × a lifecycle
event at every step × a state change between steps; the schedule simulation (V13); composition walks of the read
path; the shell's lock-ownership mutations; and the glue scenarios on HA's semantics.

### 6.2 LINK

Is the inverter answering? `idle`, `up`, `degraded`, `down`; fed once per poll cycle: `ok` when any reply arrived (a
data reply, an exception reply or an implausible one), `fail` when none did. A failure from `up` makes it `degraded`,
the third in a row `down`; a first cycle that fails goes `down` at once.
A `down` link whose endpoint got no reply of ours for 300 s and saw three timeouts is recycled (`RecycleLink`, at most
every 300 s); on a shared endpoint every holder must be silent first. `binary_sensor.link` is on in `up ∪ degraded`;
writes need `up`. Table: [docs/fsm/link.md](fsm/link.md).

### 6.3 BLOCK

One instance per block: `due`, `waiting`, `backoff`, `unsupported`. The period is 0 for live blocks (due every
cycle), `timing.status_s` for status blocks and the `settings_interval_s` option for settings blocks; a failure backs
off `min(max(period, live interval) × 2ⁿ, 600 s)`. An optional block answered with exception 02 becomes `unsupported`.
A live block that fails while nothing answered stays `due` and goes after the healthy live blocks next cycle. The
action *read the settings again* forces the settings blocks; *check the inverter model* forces every optional block.
Table: [docs/fsm/block.md](fsm/block.md).

### 6.4 IDENTITY

`unverified`, `confirmed`, `suspect`, `mismatch`. Events from comparing the identity read with the stored one:
`read_same`, `read_different`, `read_glitch` (EMPTY or IMPLAUSIBLE), `read_failed`, `session_started`. Only
`confirmed` ingests data and allows writes. A different reading makes it `suspect` at once; three in a row
(`STRIKES`) make it `mismatch` (the `identity_changed` repair). One `read_same` brings `suspect` back, two in a row
(`MATCHES`) bring `mismatch` back. A new link session sends `confirmed` and `suspect` to `unverified`. No count spans a session (INV8). Table: [docs/fsm/identity.md](fsm/identity.md).

### 6.5 Cycle composition

Not a machine: two pure functions in `core/schedule.py` and `core/cycle.py`.

**`plan_cycle(state, now, ctx)`**, never empty (INV15):

1. identity `suspect` or `mismatch`, or an entry added for diagnostics: the identity group only, every cycle;
2. identity `unverified`, or LINK not `up` (a session start, or the last cycle got no reply): the identity group, then
   the due live blocks, then the slow items;
3. otherwise the identity group when its hourly read is due, then the due live blocks, then the slow items;
4. live order: the due live blocks in table order, those with failures after the others;
5. slow items: due status and settings blocks by overdue ratio `(now − next_due) / period`, status first, at most
   `timing.max_slow_per_cycle`;
6. if the plan is still empty, the first live block.

**Why the slow slots suffice** (SMG-II: one status block every 15 s, four settings blocks at the default 60 s, three
slots; a cycle takes `P = live_interval_s + poll_budget_s`):

| Live interval | P (serial) | Slow reads due per cycle | With 3 slots |
|---|---|---|---|
| 3 s | 7 s | 0.9 | every block on time |
| 10 s | 14 s | 1.9 | every block on time |
| 30 s | 34 s | 3.3 | status every cycle; each settings block every 2 cycles (68 s) |
| 60 s | 64 s | 5 | status every cycle; each settings block every 2 cycles (128 s) |

`tests/core/test_schedule_sim.py` checks the rule behind the table on two simulated hours of the real `plan_cycle`
and `reduce_cycle`: a block is on time while the slow reads due per cycle fit the slots, else the status block is read
every cycle and each settings block once per round of the remaining slots. It runs every shipped profile at live
intervals of 3, 5, 10, 30 and 60 s with settings every 30 and 60 s, and checks the SMG-II rows above one by one. The
conformance kit checks freshness at the same five live intervals (V13).

**`reduce_cycle(state, results, now, day, ctx, endpoint)`**, in order:

1. **LINK** `ok` if any reply arrived, else `fail` with the cycle's first link error and whether the endpoint has been
   silent for 300 s.
2. **Session.** A new LINK session or another endpoint epoch sends IDENTITY `session_started`.
3. **IDENTITY** gets `read_*` when the identity group was read, `read_failed` when one of its requests failed.
4. **Ingest** only when IDENTITY is `confirmed` after step 3: `core.blocks.decode` over the replies whose canaries
   passed.
   Otherwise the cycle's data is dropped, ENERGY gets `gap` and GRID sees no sample.
5. **BLOCK** `read_ok`, or `read_failed` with whether the cycle had a reply, per executed request; `skipped` for the
   planned tail after an abort.
6. **GRID** gets a sample when the grid voltage and frequency blocks were both read and ingested in this cycle; a gap
   longer than `max_gap_s` first makes it `stale`. A sample is never reused.
7. **ENERGY** gets an event per counter only when every channel of its source was read and ingested in this cycle; a
   failed cycle sends none, so one failed cycle between two good ones is integrated while it fits the gap (§9.3).
8. **Status words.** The first ingested read is the baseline and fires nothing; later reads fire `fault_event` /
   `warning_event` per bit that changed (warnings carry `muted`).
9. **Persist** at most once: when the grid record changed, or when energy changed and 60 s passed since the last save.
   The poll path never publishes; the coordinator publishes the returned snapshot.

### 6.6 GRID

`unknown`, `present`, `losing`, `absent`, `returning`; events `sample_present`, `sample_absent`, `stale`. `losing`
needs `grid_loss_samples` absent samples in a row to become `absent` (event `lost`); `returning` needs
`grid_restore_after_s` of present samples to become `present` (event `restored`, with `duration_s` from the monotonic
clock). A gap longer than `max_gap_s` (`stale`) cancels a debounce in progress (`losing` goes back to `present`,
`returning` to `absent`), and an outage first seen after a gap, or spanning one, carries `uncertain`. A restart during
an outage starts at `unknown`, takes the absent grid as its baseline without a second `lost`, and a later return has
`duration_s = None`. The entity is on in `present ∪ losing`, off in `absent ∪ returning`, unavailable
in `unknown`, while LINK is `down` or while identity is not ingesting. Table: [docs/fsm/grid.md](fsm/grid.md).

### 6.7 ENERGY

One instance per counter: `empty`, `primed`; events `sample_valid`, `sample_none`, `sample_implausible`, `gap`,
`reset`, each after a day pre-step (a later local day zeroes `today`; a clock moving back never moves the day back).
A valid sample after a primed one adds a left Riemann step on the real sample times when the span is at most
`max_gap_s`, and only re-primes after a longer span; no sample, a gap or an implausible sample empties the counter.
The last sample is never stored, so no interval across a restart or reload is integrated. Table: [docs/fsm/energy.md](fsm/energy.md).

### 6.8 WRITE

One DAG per request: `admitting` → `waiting` (write lock) → `spacing` (the write spacing) → `queued` (device lock) →
`pre_reading` → `sending` → `verifying` → one terminal of `refused`, `skipped`, `cancelled`, `rejected`, `confirmed`,
`mismatch`, `unconfirmed`. Every non-terminal state has exactly one pending action (§3.3), and each state accepts only
the events of that action plus the lifecycle events `caller_cancelled` and `shutdown`.

- **The adapter** `write.event_of` turns shell results into events: a read's reply → `read_ok` / `read_failed`; the
  FC16's reply → `acked`; an exception reply → `rejected` with the family's meaning of its code (else `uncertain`);
  a failure where the frame never left (closed, port busy, missing or denied, conflict) → `not_sent`; any other
  failure (timeout, garbled, connection, implausible, unknown) → `no_ack`, because the frame may have arrived.
- **Commit point W8.** Before it a cancellation gives CANCELLED with nothing sent; from it on the request runs to its
  verdict, and a shutdown gives UNCONFIRMED and a lock. Nothing is journaled: a process killed after W8 leaves no
  record, and the next write of the setting is again pre-read and verified.
- **Admission runs twice**, on arrival (W1) and on the fresh pre-read under both locks (W6), each on a `WriteCtx` built
  at that moment.
- **Read-back:** a first read after `settle_s`, then up to `readback_attempts` reads `readback_gap_s` apart while one
  can still finish before `verify_deadline_s`; an uncertain exception reply verifies too.
- **Every terminal of an admitted request** (`write_finish`, pure): exactly one `setting_change` event (INV4), a write
  record (the log keeps 50), the LOCK event, the budget consumed once at the FC16's time unless the verdict is
  CANCELLED, and `Persist` when a lock or the budget changed. A refusal on arrival changes nothing and fires nothing.

Table: [docs/fsm/write.md](fsm/write.md).

### 6.9 LOCK

One per writable setting, stored: `unlocked`, `locked`; events `verdict` (MISMATCH, UNCONFIRMED, and REJECTED with
the meaning read-only or bad address lock) and `unlock` (the owner, from the options action or the repair). A stored
lock is kept at setup whenever the profile still has a `write` policy for its key, whatever the control level.
Table: [docs/fsm/lock.md](fsm/lock.md).

### 6.10 ISSUE

One per issue id: `clear`, `holding`, `open`; the event `eval` runs after every published snapshot and every action,
with the condition and the hold time of §11. ISSUE only debounces; latching lives in LINK, IDENTITY and LOCK. The glue
reconciles the desired set with `ir.async_refresh_issues` (HA deletes the rest and keeps the owner's ignore flags).
Table: [docs/fsm/issue.md](fsm/issue.md).

### 6.11 CONFIG_FLOW

`user` (menu: the three transports) → `form` → `probe` (progress) → `probe_result` → `confirm` (variants
`confirm_full`, `confirm_monitor`, `confirm_experimental`) → created; or `unsupported` (menu: add for diagnostics, or
close); or an abort (`already_configured`, `unsupported`). Every error returns to the form with the values kept.
Table: [docs/fsm/config_flow.md](fsm/config_flow.md).

### 6.12 RECONFIGURE_FLOW

`r_user` (menu) → `r_form` → `r_probe` → `r_result` → success (`async_update_reload_and_abort`, merging into
`entry.data`), or the aborts `different_inverter` and unsupported. The entry stays loaded during the probe (INV24);
only the success edge reloads it. A change of line settings on a port the entry holds is refused by HA's shared
connection (`link_settings_conflict`). Table: [docs/fsm/reconfigure_flow.md](fsm/reconfigure_flow.md).

### 6.13 OPTIONS_FLOW

An `OptionsFlowWithReload` hub: `init` (menu; variants `init_unloaded`, `init_unsupported`, `init_read_only`,
`init_monitor`, `init_owner`, `init_expert`), `advanced` and `actions` (menus), `page`, `consent`, `info`,
`unlock_pick`, `unlock_confirm`, `reset_energy` (forms), `action_progress` and `action_result`. HA updates the options
and reloads only when a `CREATE_ENTRY` changed them, so settings pages reload and actions (which end with an abort)
do not (HA:config_entries.py L4159-4196). Every step reads the stored options and the live runtime at submit time.

**`raises_risk`** (pure `options.risk_change`): a higher control level, automations turned on, a shorter minimum
interval or a higher daily limit, a charge cap raised or removed, or a custom grid window that reaches outside the
profile's automatic window for an unknown range and outside the custom window it replaces. Such a change goes
through the consent step. Table: [docs/fsm/options_flow.md](fsm/options_flow.md).

### 6.14 REPAIR_FLOW

`UnlockRepairFlow(ConfirmRepairFlow)` for the `setting_locked` issues only: the `confirm` form shows the issue's
values; submitting unlocks the setting (`fixed`), or ends `not_loaded` without a runtime. The other issues are
informational. Table: [docs/fsm/repair_flow.md](fsm/repair_flow.md).

### 6.15 Config entry lifecycle

HA owns it. LOADED is the normal outcome, also for an inverter that is off and for an entry added for diagnostics.
SETUP_ERROR comes only from a translated `ConfigEntryError`: `invalid_entry`, `catalogue_invalid`, `profile_missing`,
`link_settings_conflict`. We never raise `ConfigEntryNotReady`. There is no `async_migrate_entry` until a version 2 of
the entry exists. `async_setup_entry` and `async_unload_entry` return `None` (HA:config_entries.py L356-382).

## 7. Concurrency, cancellation and timing

### 7.1 Objects and locks

| Object | Owner | Serialises |
|---|---|---|
| the shared connection and its pacer | HA `modbus` | every request of every unit on the link |
| the entry's unit hold | the entry (released at unload) | — |
| write lock | `DeviceShell` | write requests, with their spacing wait |
| device lock | `DeviceShell` | our sequences: a poll cycle, a write from pre-read to verdict, an action, a raw dump |
| endpoint record | the glue, one per endpoint for the HA process (it survives reloads) | through its lock, every request of ours from its quiet-gap check through its reply; it also keeps the quiet gap, the session epoch, the last reply, the holders and their link timing |

Our sequences never interleave: a poll never lands between our FC16 and its read-backs. Lock order is always write
lock → device lock → endpoint lock → pacer. One helper, `acquire_or_cancel`, performs every interruptible lock wait:
if the lock and the request's cancel arrive in the same loop iteration, it releases the lock it just got (INV18).

### 7.2 R-SEQ and the quiet gap

The hazard: after a timeout or a cancellation, the next request of the same shape can receive the late reply of the
previous one, and tmodbus tracks only one timed-out request per unit (TM:transport/async_rtu.py L361, L455-466). The
rules (INV12):

1. Every sequence (a poll, the identity group, a settings refresh, each block of a raw dump, a probe, each read-back
   of a write) stops at its first abort-class failure (every `LinkError` but an exception reply). A reply that fails
   its block canary is IMPLAUSIBLE and aborts too.
2. After every `QUIETS` failure the endpoint's `quiet_until_mono` moves to the failure time plus `quiet_s`, and no
   request of ours on the endpoint, of any entry, probe or later instance, starts before it. Every request takes the
   endpoint lock, waits the gap out inside it and releases it after its reply, because a request queued in the
   library's pacer behind a failing one starts as soon as that one returns.
3. A request cancelled in flight sets the same gap in a `finally`.
4. We never cancel a request ourselves before the quiesce grace, and never wrap one in a timeout (INV13).
5. `unit.disconnect()` runs only for a wedged link (§6.2), under the device lock.

**Sessions.** modbus-connection reconnects silently at the next request after a loss. `run_sequence` therefore
counts sessions itself: it increments `endpoint.epoch` whenever a request starts on a disconnected port, and stamps
`endpoint.last_reply_mono` at every reply. Only the first request of a sequence may open a new session: a later one
that finds the link down ends the sequence unsent, and a write's FC16 and read-backs are pinned to the session its
pre-read was judged in, so they go out in it or not at all. A cycle or a read action that ends in another epoch
sends IDENTITY `session_started`, GRID takes `stale` (no debounce spans the boundary, INV8), and nothing it read is
ingested until the identity group has read the expected inverter in the new session; until then a write is refused
`identity` (§8.2 row 6). `DeviceState.epoch_seen` is the epoch the state last followed.

**Residuals** (in the README's known limitations): another integration using our unit id on the same endpoint; a
reconnect done entirely by another consumer between two of our requests; a gateway that delivers a reply later than
twice the link timeout (`quiet_after_failure_s` is the data knob, and V12 then raises `verify_deadline_s` with it); and
a device that answers exception 06, which modbus-connection 4.12.7 lets tmodbus resend for up to 60 s inside one call
(such a request outlasts the budgets below).

### 7.3 Timing composition

`require_timeout` and `set_message_spacing` are stored per unit by overwrite, and raising the timeout on a connected
link schedules a disconnect in modbus-connection 4.12.7. So the family owns the link-level timing (V11): the first
loaded entry on an endpoint stores its timing in the endpoint record, every later entry and probe there uses exactly
that, and the last holder's unload clears it. A probe on an endpoint no entry holds uses its own family's timing and
stores nothing.

```text
link_timeout_s = response_timeout_s + transport_allowance_s[transport]
quiet_s        = quiet_after_failure_s or link_timeout_s
open_s         = 10 on Modbus TCP, else 0
poll_budget_s  = open_s + link_timeout_s + healthy_cycle_s
write_budget_s = open_s + (pre_reads + 1) × link_timeout_s + verify_deadline_s
max_gap_s      = live_interval_s + poll_budget_s + write_budget_s + 1.5          (fixed per runtime)
```

- `pre_reads` is the most requests a write's pre-read sends: the blocks its mode rules and rules judge, then its own
  block (§8.3). It is 2 on the SMG-II models (the live block that `fault_mode` judges, then the setting's) and 1 on
  CVTE.
- `open_s` is the time Home Assistant's modbus connection may take to open the link. It opens a Modbus TCP socket
  within tmodbus's connect timeout (10 s), not within the request timeout. A serial port and RTU over TCP open within
  the request timeout. A poll and a write open the link only with their first request, because the session rule
  (§7.2) never lets a later one reconnect.

| Value | SMG-II serial | SMG-II RTU over TCP | SMG-II Modbus TCP | CVTE serial | CVTE RTU over TCP | CVTE Modbus TCP |
|---|---|---|---|---|---|---|
| link timeout | 1.5 s | 2.5 s | 2.5 s | 2.0 s | 3.0 s | 3.0 s |
| poll budget | 4.0 s | 5.0 s | 15.0 s | 5.0 s | 6.0 s | 16.0 s |
| write budget | 9.5 s | 12.5 s | 22.5 s | 10.0 s | 12.0 s | 22.0 s |
| `max_gap_s` at a 5 s live interval | 20.0 s | 24.0 s | 44.0 s | 21.5 s | 24.5 s | 44.5 s |

The integration assumes its profile owns the link timing: another integration on the same endpoint with a longer
timeout makes our budgets understate it.

### 7.4 Cancellation matrix

| Source | Pre-commit write | Post-commit write | Poll cycle |
|---|---|---|---|
| the caller is cancelled (a script stopped, a service timeout) | CANCELLED, nothing sent; a cancel during the pre-read wins over its result | runs to its verdict; the log and `setting_change` record it | — |
| a flow closed during a probe or an action | — | — | the request cut in flight sets the quiet gap |
| reload or unload (`async_quiesce(grace)`) | CANCELLED at once | waits up to the grace, then is cancelled: UNCONFIRMED + lock; a caller still waiting gets that verdict | latched: no new request; one in flight finishes |
| HA stop (stage-1 shutdown job → `async_quiesce`) | CANCELLED | as above; the verdict is in the final save | latched |
| the job overran, or the process was killed | CANCELLED | UNCONFIRMED + lock, saved at HA's final write; a killed process records nothing | dropped |
| a bug (an exception in a WRITE step, `_perform` or `write_finish`) | REFUSED `internal` (the fallback verdict, logged with its traceback) | UNCONFIRMED + lock (the fallback) | — |
| an effect that raises (publish, save, log) | — | logged; the committed verdict stands | logged; the next poll runs |
| an exception below `classify_exception` | becomes `TxFailed(UNKNOWN)`: REFUSED `pre_read_failed` | `no_ack` / `read_failed` | the cycle aborts; locks released |

No row leaves a request without exactly one verdict.

### 7.5 Setup, unload and stop

Setup (`cc/__init__.py`): read the catalogue once per process; parse the entry; resolve the pinned profile (§4.6);
compute the effective options; hold the endpoint and take its timing; build the context; open the port through the
link's transport (`ha_port.async_open_port`, held until the unload); load the Store and bootstrap the state; build the specs and reconcile the registry; create the
coordinator and the `DeviceShell`; run the first refresh (it never fails: a silent device reads as link down);
register the stop job (stage 1, before HA cancels tasks); forward the platforms. Unload: `async_quiesce`, unload the
platforms, then the final save. Remove: delete the Store and the folder of settings exports.

**`DeviceShell.async_quiesce(grace)`** is idempotent and shielded; every caller awaits the same task:

1. latch `closing`: new writes refuse with `shutting_down`; polls and actions return at once; unlock and reset return
   `not_loaded`; pre-commit writes get their cancel ticket set;
2. await the in-flight write task for at most `grace`;
3. cancel whatever still runs and await it; its verdict is committed, and a waiting caller receives it;
4. acquire the device lock and keep it (a poll in flight finishes its current request and commits its state without
   effects);
5. execute no effect from here on: no publish, save or issue reconcile (INV19);
6. return `ops.to_persisted(state, now)`. A later call, after HA's stop stage 2 cancelled the drain, returns the last
   committed state.

If HA's stage-1 timeout cancels the stop job, the job registers a one-shot final-write listener that saves the last
committed state at HA's final write.

### 7.6 Shared links, several inverters, flows next to a loaded entry

Several inverters on one RS-485 bus are separate entries with the same line settings and different unit ids; they
share one connection and one endpoint record, so the lock and the quiet gap keep one inverter's late reply away from
the other's request. Different line settings raise `device_in_use`, so the flow prefills the line settings from an
entry on the same port. Flow probes use `async_get_temporary_unit`, which shares a held connection; on a held endpoint
the probe uses the holders' timing, takes the endpoint lock and honours the quiet gap. A YAML `modbus:` hub on the
same device is its own link and makes the port busy.

### 7.7 Shell interpreter

- **Poll** (`async_poll_cycle`): if closing, return the last snapshot; under the device lock (checking `closing`
  again), `plan_cycle`, then `run_sequence` with `stop=closing`; no result (latched before the first request) returns
  the last snapshot; otherwise `reduce_cycle`, commit, and, unless closing, execute the effects. A poll never
  publishes: the coordinator's refresh does.
- **`run_sequence`** (module level, the only code that sends our requests): for each planned request, under the
  endpoint lock: sleep until the quiet gap ends; bump the epoch on a disconnected port; transact; classify a failure
  (never a timeout of ours); stamp the last reply; turn a reply that fails its canary into IMPLAUSIBLE; set the quiet
  gap after a `QUIETS` failure (and in a `finally` for a request cancelled in flight); stop at the first abort-class
  failure.
- **Write** (`async_write`): `write_begin` and the synchronous W1/W2 step; a refusal returns at once with no task,
  state, record or event. Otherwise mark the key as writing, spawn the write task and await it shielded; a cancelled
  caller sets the ticket. The task runs the pending actions (`AwaitWriteLock` and `AwaitDeviceLock` through
  `acquire_or_cancel`, `AwaitUntil` racing the ticket, `Transact` as a one-request `run_sequence`), steps WRITE with a
  fresh `WriteCtx`, commits the verdict through `write_finish` (or `write_fallback` if that raises), runs each effect in
  its own `try` and publishes once; the locks are released in a `finally` (INV18).
- **Actions, unlock, reset:** read actions run a planned sequence under the device lock and publish once; `unlock` and
  `reset_energy` are synchronous reducer calls that commit, save and publish.
- **Publishing:** every snapshot committed outside a poll is published exactly once, after its other effects;
  nothing after the latch.

### 7.8 Collector links

A vendor Wi-Fi collector is a TCP client that dials its cloud. The UDP command `set>server=<address>:<port>;` to its
port 58899 points it at us instead, and it dials in within about a second; firmware differs in the line end it
expects after the semicolon (none, CRLF or LF), so the announces try them in turn and keep the one that worked. A
collector told to re-point while it is connected redials. On the socket it speaks one of two protocols.

- **AT lines and bare RTU** (SmartESS «Wi-Fi Plug Pro»). AT text lines end at CRLF; Modbus RTU frames carry no
  transaction id and go strictly one at a time, so the reply to a request is the next frame. These are the
  measurements of the Svitgrid project (`docs/anenji-eybond-at.md` of `svitgrid/home-assistant-svitgrid`, MIT).
- **The framed protocol** (older EyeBond dongles): an eight-byte header (transaction id, device code, length, address,
  function). We send a heartbeat (function 1: the UTC time and our interval) at once and then every interval, and
  the collector answers with its product number and a device code. Function 4 forwards a payload, here an RTU frame
  with its CRC, through a tunnel named by (device code, address), and the answer comes back under the same
  transaction id. Collectors seen tunnelling Modbus report device code 1 or 258 and answer through code 1 on address
  255, the collector's own serial port; the reported code and the unit's own address are the fallbacks. These and
  the three line ends are the facts of `andreas-glaser/ha-dessmonitor` (MIT); that a framed collector may speak
  first, AT lines ahead of its first frame, is a fact of the ha-eybond-local sources (MPL-2.0). No code of either is
  used.

The link itself:

- The collector dials us, so Home Assistant's shared Modbus connection cannot carry it. `transports/collector/` is
  its transport (`Collector`, §2.4): `link.py` holds `CollectorListener` (one TCP listener per port for the process,
  through `Host.shared`; the newest connection is the session) and `CollectorCarrier`, the `Carrier` that
  `CodecPort` sends the engine's frames through, raising `PortError`s, so R-SEQ, LINK and the diagnoses are
  unchanged; `frame.py` is the framed protocol. The Modbus engine's frames are `engines/modbus_blocks/rtu.py`; the
  carrier needs nothing of them but `Frames.size` and `Frames.decode`, so any engine with frames rides it. For this
  transport the carrier holds the link timeout (INV13).
- **Telling the protocols apart.** A new connection gets a heartbeat whose transaction id reads, as RTU, as unit 255
  with function 0, which no inverter takes. A framed collector answers it or speaks first; nothing framed within
  `IDENTIFY_S` (2 s) means AT lines and bare RTU. No announce goes out meanwhile, and the whole wait stays inside
  `CONNECT_WAIT_S`.
- **Bare RTU.** A frame that does not answer the request (CRC, unit, function, size), and a request that timed out,
  whose reply could still arrive, end the session; the next request announces again. AT lines are skipped.
- **Framed.** A timeout keeps the session, since a late answer is discarded by its transaction id, and sends a
  heartbeat at once: no frame within `BEAT_WAIT_S` (10 s) after a heartbeat ends the session. The first request for
  a unit tries the likely tunnels in turn, each but the last waiting twice the link timeout, so that a late answer
  still proves its tunnel and the collector, busy on its serial port until then, does not lose the next request. A
  reply, even a Modbus refusal, proves a tunnel; the listener keeps it per (device code, unit) for the process. The
  trial runs once per collector and unit in a run, so the budgets of `core.entry` leave it out.
- **The collector's address.** A link names its collector by an IPv4 address that one device can have
  (`CollectorLink.__post_init__` refuses a name, an IPv6 literal and an unspecified, loopback, multicast or reserved
  address, as `EntryError`: `invalid_address` on the form, an unusable entry that Reconfigure mends). The listener
  binds IPv4 only and takes a connection only from an address that one of its holders named (`join(holder,
  address)`); any other is closed before it is told apart and never touches the session. A NAT between the collector
  and Home Assistant is therefore not supported: the peer must be the collector itself. An owner reserves the
  collector's address in the router.
- **Link sessions.** A session counts only for the holder whose collector it comes from (`_Session.peer`), and a new
  connection is a new link session until a request of ours goes out on it (`_Session.used`, set when `session()`
  hands it out): `connected_to(address)` is False until then, so the endpoint's epoch advances once for a redial,
  whichever holder's request comes first, and the identity is read again before any write (§7.1, INV8); a probe that
  joins a used session advances nothing.
- The announce goes out only while a request waits for a session, only to the collector's address, every 3 s for at
  most 10 s (`Collector.opening_s` allows for it), without SO_BROADCAST, so no address can make it a broadcast. The
  address announced is Home Assistant's source address towards the collector (the `network` component).
- **The setup search** (`Collector.discover`, `CollectorListener.search`). A setup's collector form first holds the
  listener on its default port, broadcasts the command once in each line end over `SEARCH_S` (5 s), and offers the
  addresses that dialled in, each once, in the order they came, without those other entries use (a single one is
  prefilled; a typed one is taken too). The search leaves the runtime's line-end state alone and adopts no session.
  Every collector that hears it is re-pointed here for the moment, which keeps its saved cloud endpoint (the
  «Cloud + Home Assistant» mode of the ha-eybond-local docs): one that is not added is refused and uses its cloud
  again after its next restart at the latest; the collector of a running entry redials, which is one new link session
  for that entry, and one on another port comes back with its entry's next announce. A busy port gives no addresses
  (the probe then reports it).
- One listener port serves one collector: its link's endpoint is `collector://:<port>`, and an entry and its flow
  probes share the listener. Several collectors need a port each; two live collectors on one port take the session
  from each other.
- Not yet: a relay that keeps the vendor app fed.

## 8. The write path

### 8.1 Sequence

`number.set_value`, `select.select_option`, `switch.turn_on` / `turn_off` → `runtime.async_write_entity`: resolve the
actor from the context (no user, or a system-generated one such as the Supervisor's → SYSTEM; an administrator → ADMIN;
else USER), build the `WriteRequest`, await `shell.async_write`, then `raise_for(result, profile)`. In the shell: W1
static check on arrival; W2 admitted, take the write lock; W3 wait the write spacing outside the device lock (polls go
on); W4/W5 take the device lock and pre-read the containing block; W6 static check again, then the dynamic check on the
fresh values; W8 commit and send the FC16; then verify. The entity shows the read value afterwards, never an optimistic
one.

### 8.2 Static admission

`guard.static_check`, the first failure wins:

| # | Check | Refusal |
|---|---|---|
| 1 | quiesce has latched | `refused_shutting_down` |
| 2 | unknown key, no `write` policy, or a never-write location (V7 already keeps every written setting out of `never_write`; the check stays as a second line of defence on the FC16 path) | `refused_not_writable` |
| 3 | support is not FULL | `refused_support_level` |
| 4 | the key is not writable at the control level (§8.5) | `refused_control_level` |
| 5 | a USER; a SYSTEM write without `allow_automations`; a SYSTEM write of a setting that is not automation-writable | `refused_actor` / `refused_automations_off` / `refused_actor` |
| 6 | identity not `confirmed`, or not yet read in the link's current session (a reconnect starts a new one, §7.2) | `refused_identity` |
| 7 | the setting is locked | `refused_locked` (`{program}`) |
| 8 | on arrival only: another admitted request for the key is unfinished | `refused_busy` |
| 9 | the value does not encode, or a slug outside `write.values` | `refused_invalid_value` |
| 10 | a number outside `static range ∩ cap`, or off its step | `refused_out_of_range` (`{min}`, `{max}`, `{unit}`) |
| 11 | LINK is not `up` | `refused_link_down` |
| 12 | a live block that is not `unsupported` is not fresh (an optional live block that answered 02 is never read again) | `refused_live_stale` |
| 13 | the setting's minimum interval has not passed | `refused_rate_setting` (`{retry_at}`) |
| 14 | the daily limit is reached | `refused_rate_daily` (`{limit}`, `{retry_at}`) |

It runs at W1 (every row) and at W6 (every row but 8), so a request queued behind another never writes a setting
that was locked, rate-limited or left unverified meanwhile. The broadcast address 0 needs no row: the forms refuse it
and the entry parser rejects it.

### 8.3 Dynamic admission

`guard.dynamic_check`, on the fresh pre-read under the device lock. The pre-read is one sequence: first the blocks
whose channels or settings the setting's mode rules and rules judge (`guard.admission_blocks`; the SMG-II models'
`fault_mode` reads the live block), then the setting's own block, so a mode rule is judged on values read under the
lock, never on a poll's. A key's current value is the pre-read's when it read the key's block, else the committed
state's while that block is fresh.

| # | Check | Result |
|---|---|---|
| 15 | every static row but `busy`, on the current state | that row's refusal |
| 16 | a mode rule covering the key fails (`fault_mode`; on one model `standby_only`, which covers no writable setting yet) | `refused_mode_<id>`, the failed rule's id |
| 17 | a key of a covering mode rule or rule is unknown, or its block is not fresh (`specs.block_fresh`, the predicate entity availability uses) | `refused_unknown_current` |
| 18 | a rule containing the key fails on the fresh values with the new raw | `refused_rule_<rule id>`, with the rule's keys formatted |
| 20 | the fresh value already equals the raw | SKIPPED (not a refusal) |

There is no row 19: the derived bounds of §8.4 are necessary conditions of the rules row 18 has just found true on the
same values, so a value inside rows 10 and 18 lies inside `guard.bounds`.

### 8.4 Bounds

```text
bounds(key) = [ max(range.min, derived_min), min(range.max, cap_max, derived_max) ],   step = range.step
cap_max     = floor(charge_voltage_max_v / scale)   for write.cap == charge_voltage, when the option is set
            = floor(charge_current_max_a / scale)   for write.cap == charge_current, when the option is set
derived_*   = expr.derive_bounds(key, the model's rules, the fresh values)
```

The floor tolerates float noise, so a cap off the scale's grid never admits the next step up. The number entity shows
the same bounds in engineering units (`entities.number_bounds`); the interval may be empty while the current values
break a rule.

### 8.5 Control levels, verification and actors

```text
writable_keys(profile, support, level) =
    ∅                                                    if support ≠ FULL or level is MONITOR
    { k | write.tier == CONTROL and write.verified }     if level is OWNER
    { k | write is not None }                            if level is EXPERT
automation_writable(spec) = write.tier == CONTROL and write.verified
```

*Verified* means a write of that register on that model was read back **and** checked on the inverter's display, by
the source the profile names; read-back alone is not verification. Unverified settings are reachable only at the
expert level, whose consent lists them separately.

| | ADMIN | USER (not an administrator) | SYSTEM (no user in the context, or a system-generated one) |
|---|---|---|---|
| who | an administrator in the UI, a script an administrator started | the same for others | automations and the scripts they start, bridges, voice without a user, apps (add-ons) acting through the Supervisor |
| control-entity writes | yes, within the level | no (`refused_actor`) | only with `allow_automations`, and only automation-writable settings |

New entries start at MONITOR, and nothing raises the level by itself.

### 8.6 Verdicts as the user sees them

| Verdict | Entity action | `setting_change` | Lock |
|---|---|---|---|
| CONFIRMED, SKIPPED | returns | yes | — |
| REFUSED | `ServiceValidationError` `refused_*` | only when refused at W6 | — |
| REJECTED | `HomeAssistantError` `write_rejected_<meaning>` | yes | read-only / bad address: `rejected` |
| MISMATCH | `HomeAssistantError` `write_mismatch` (`{requested}`, `{final}`, `{program}`) | yes | `mismatch` |
| UNCONFIRMED | `HomeAssistantError` `write_unconfirmed` | yes | `unconfirmed` |
| CANCELLED | a cancelled caller already got `CancelledError`; a caller still waiting gets `write_cancelled` | yes | — |

Every error carries `translation_domain`, so the frontend localises the message (`raise_for`).

### 8.7 Exception replies

| Code | Meaning | Verdict | Lock |
|---|---|---|---|
| 01 | read-only | REJECTED | yes: the profile is wrong about this register |
| 02 | bad address | REJECTED | yes |
| 03 | value (range or dependency) | REJECTED | no: the value is known unchanged |
| 07 | mode (SMG-II: Standby only) | REJECTED | no |
| 04, 05, 06, any other | uncertain | verify: it may have been applied | by the verification |

## 9. Energy, grid and events

### 9.1 Counters and sources

| Counter | Source | Default |
|---|---|---|
| `grid_import_energy` / `grid_export_energy` | the positive / negative part of `grid_power` | on / off |
| `output_energy` | `output_power` | on |
| `charger_energy` (SMG-II) | `charger_power` | off |
| `pv_energy` | `pv_power`, the total PV power | on with panels |
| `battery_charge_energy` / `battery_discharge_energy` | the battery power of §9.2 | on |

Each is kWh, energy, total increasing, precision 3, a left Riemann sum on the real sample times, with a daily
`…_today` counterpart. The energy sensors are plain sensors whose value is the Store-backed total in the snapshot: no
restore-state and no maximum with a restored value.

### 9.2 Battery power source and sign

```text
p (W, positive = charging) = values[power]                 × (1 if positive_is_charge else −1)   for battery_power
                           = values[voltage] × values[current] × (1 if positive_is_charge else −1) for voltage_x_current
p = −p if battery_power_inverted;   |p| < deadband → 0
battery_charge_power = max(0, p);   battery_discharge_power = max(0, −p)
```

The default source is family data (SMG-II the power register, CVTE voltage × current). The sign conventions are not
proven on both families, so the option `battery_power_inverted` exists; a source change applies from the reload on.

### 9.3 Gap rule

HA schedules the next refresh one interval after the previous one finished, and a poll may wait behind a write
holding the device lock. Hence `max_gap_s = live_interval_s + poll_budget_s + write_budget_s + 1.5` (§7.3), fixed per
runtime because an options change reloads the entry. One failed cycle between two good ones is integrated while the
span fits (live intervals up to about 10 s on serial); longer spans, restarts and reloads are skipped and counted.

### 9.4 Spike guard

A sample above `plausible_factor (2.0) × rated power` is implausible: counted, and the counter re-primes; it is never
clamped. The rated power is the identity's `rated_power_w`, else the model's hardware, else the family's
`max_power_w`.

### 9.5 Daily counters

`{counter}_today` shows today's value while the snapshot's day is the stored day, and 0 on a later day, so it drops
at local midnight even without a sample. A day earlier than the stored one (the clock moved back) never resets it.

### 9.6 The Store

- Key `hybrid_inverter.state.<entry_id>`, `Store(hass, 1, key, minor_version=1, atomic_writes=True)`. Content
  (`persist.Persisted`): energy, the grid record, locks, the budget and the write log.
- **Load never raises.** A missing, corrupt, newer or unreadable file, or content of another shape, gives a fresh
  state (totals 0, no locks, empty budget and log); the next save overwrites it.
- **Bootstrap:** energy totals (and today's values on the same local day); the grid phase and since; one LOCK per
  setting with a `write` policy (a stored lock of such a key stays, any other is dropped); budget stamps pruned to
  24 h, with the write spacing carried over a reload; the write log (last 50).
- **Saves:** every `Persist` is a 0-s delayed save (HA's delayed save is a trailing debounce, so we never pass a
  longer delay). Energy is saved at most every 60 s, plus one interval. The final save is an awaited save at unload
  and in the stop job.
- A power loss can lose up to about a minute of energy, and a lock written in that window; the next write of that
  setting is still pre-read and verified.

### 9.7 Grid presence

```python
def presence(values, settings, profile, options) -> bool | None:
    v, f = values.get(grid.voltage), values.get(grid.frequency)
    if v is None or f is None:
        return None                                              # no sample
    slug = enum_slug(settings.get(grid.range_setting))           # the last known range, whatever its age
    v_min, v_max = options.grid_window_v or grid.windows_v.get(slug, grid.windows_v[grid.unknown_window])
    nominal = grid.nominal_by_raw.get(settings.get(grid.nominal_setting), grid.nominal_default_hz)
    return v_min <= v <= v_max and abs(f - nominal) <= grid.tolerance_hz
```

Windows are family data (SMG-II APL 90–280 V, UPS and GEN 170–280 V; CVTE APP 90–280 V, UPS and GEN 170–264 V); the
UPS window applies until the range setting is read, and a stale range keeps its window. Under UPS a 90–170 V brownout
reads as absent, by design. A custom window needs both bounds with min < max (`invalid_window`).

### 9.8 Events

| Key | Event types | Attributes |
|---|---|---|
| `grid_event` | `lost`, `restored` | `lost_at`, `restored_at`, `duration_s`, `uncertain` |
| `fault_event` | `raised`, `cleared` | `code`, `bit` |
| `warning_event` | `raised`, `cleared` | `code`, `bit`, `muted` |
| `setting_change` | the 7 verdicts | `setting`, `old`, `requested`, `final`, `reason`, `by` |

The baseline is the first poll after setup; nothing is stored or queued for events. `Snapshot.events` belong to the
step that built the snapshot; each event entity fires the events of its key once per snapshot, and `setting_change`
sets the context's user first so the logbook names the person.

## 10. Flows

Schemas are `probatio` schemas; every field has a `data_description`; only step ids with an `async_step_<id>` method
are returned, so the fixed variants have alias methods. No URL is written into a translation: documentation and
blueprint links are placeholders built from `const.REPOSITORY`.

### 10.1 Config flow

- `user`: a menu of the registered transports, in the composition root's order; each has its form, its `fields`
  rendered (§2.4). `serial`: `SerialPortSelector` and a collapsed `link` section (speed, unit id 1–247, data bits,
  parity as `none`/`even`/`odd`, stop bits). `rtu_over_tcp`: host, TCP port, unit id 1–247. `modbus_tcp`: host, TCP
  port, unit id 1–255 (0 refused). `collector`: the listener port, the collector's address (optional), unit id
  1–247. Each link states its limits once, in its fields' facts (`transports/ha_modbus.py`,
  `transports/collector/`): its form, its entry parser (`Link.parse`) and the V1 rule (`Transport.accepts`) read
  them. The defaults are the families' `link` blocks
  (`Transport.defaults`): each field on which every family offering the transport agrees, so today 9600 8N1, unit 1,
  TCP ports 8899 and 502; a field the families differ on has no default, and the owner types it from the support
  matrix.
- Probe (`flow_forms.async_probe`): first the transport's `prepare` (the serial one checks a local path with
  `usb.async_is_serial_port_present`, and makes `/dev/ttyUSB*` / `/dev/ttyACM*` their `/dev/serial/by-id/` alias); a
  typed `socket://` is RTU over TCP; then §4.6, family by family, each over a port its transport opens for the
  family's engine, with progress after each.
- Results: a serial already configured aborts; UNSUPPORTED goes to the `unsupported` menu; otherwise `confirm_<support>`
  with `has_pv`, ticked by default (an owner without panels unticks it). The created entry's options are
  `options.defaults(profile, facts)`, every option stored (INV21).

**Diagnosis** (`core.flow.probe_outcome` with `Transport.diagnose`, total, vendor-neutral): an EMPTY or IMPLAUSIBLE
identity (any answer that is no known identity: zeros, an empty serial, another layout) gives `identity_empty`
(check the link, then report the model); a refusal `device_exception` (`{code}`; 4–6 of a Modbus device: not served
just then, try again); a failure of the link the transport's own text: its `silent` key when no frame came back from
any family (every failure a timeout, garbled or implausible: `no_modbus_serial`, `no_modbus_tcp`,
`no_modbus_collector`), else its `diagnoses` key for the error (each transport's module lists them:
`transports/ha_modbus.py`, `transports/collector/`), else the shared `link_settings_conflict` or `unknown`. An
unusable typed address (a host, or a `socket://` typed into the serial port) is `invalid_address` on the
transport's address field.

The `no_modbus_*` texts name a likely text protocol (PI30) and what to send.

**What to send.** Every text for an inverter we cannot serve yet names the same items: (1) a photo of the
communication ports and of the rating label, (2) the name of the app used with the inverter, (3) the diagnostics
file. Without an entry (`no_modbus_*`) there is no diagnostics file, so those texts ask for 1, 2 and the error text.
The `unsupported` step offers «Add for diagnostics only», which makes item 3 possible. The read-only confirm variants,
the options status page, the `experimental_model` and `unsupported_model` issues, the README and the new-inverter
issue form all ask for the same.

### 10.2 Reconfigure

The same forms and probe as setup, prefilled from `entry.data` through `Link.form_values` (the nested `link`
section and the parity slugs). The entry stays loaded during the probe; another serial aborts with
`different_inverter`; success is `async_update_reload_and_abort(entry, data_updates=…)`, which merges into
`entry.data` and reloads.

### 10.3 Options hub

The menu of each variant (`options.MENUS`) offers what its entry can use: `init_unloaded` only `status`;
`init_unsupported` `status` and the identity re-check; `init_read_only` the status, battery and grid pages, the read
actions and the advanced menu without write limits and write log; the FULL variants everything. The summary line
holds numbers and codes only (`writes_today`, `daily_limit`, `locks`, `age_s`, `profile`).

- A settings page ends with `async_create_entry(data=options.apply_page(stored, page, user_input))`, writing every key
  of the page (a field the form hid, or left empty, is written as its reset value).
- The control page shows how many settings each level makes writable on the model (`owner_count`, `expert_count`,
  from `guard.writable_keys`), so an Owner level that gives nothing says so before any consent.
- **Consent:** one required `i_understand`; the `consent_<page>` text says what changes (current → proposed; for the
  control page every setting that becomes writable with its value, range, risk, display program and verification),
  what can go wrong (one sentence per risk) and how to undo it.
- **Actions** run inside the flow and end with a translated abort, no reload: `refresh_settings`,
  `reprobe_identity` and `export_settings` as progress tasks; `unlock_setting` (pick, then confirm, then
  `shell.unlock`); `reset_energy` (a form with the counters and a tick). The export writes
  `<config>/hybrid_inverter/<entry_id>/settings-<UTC>.json` in the executor, serial masked.

### 10.4 Stored keys

`InverterConfigFlow.VERSION = 1`, `MINOR_VERSION = 1`. Every key is spelled in `core/keys.py`.

**`entry.data`** (`unique_id` = the serial): `transport`; the link's fields by their attribute names (serial: `port`,
`baudrate`, `bytesize` 7 or 8, `parity` N/E/O, `stopbits`; TCP kinds: `host`, `tcp_port`; the collector: `tcp_port`,
`host`, null for a broadcast; every kind: `device_id`); `family_id`, `profile_id` (null for an entry added for
diagnostics); `identity` (the identity fields read at creation); `has_pv`.

**`entry.options`** (every key stored at creation; `options.effective` clamps out-of-range values without
rewriting them):

| Key | Default | Range | Page |
|---|---|---|---|
| `control_level`, `allow_automations` | `monitor`, false | monitor / owner / expert | control |
| `battery_power_source`, `battery_power_inverted`, `battery_deadband_w` | the family's default source, false, its deadband | 0–100 W | battery |
| `charge_voltage_max_v`, `charge_current_max_a` | `round(1.2 × nominal battery V, 1)` (null without hardware), null | ≥ 0 or null | write_limits |
| `grid_window`, `grid_window_min_v`, `grid_window_max_v` | auto, null, null | custom 50–300 V | grid |
| `grid_loss_samples`, `grid_restore_after_s` | the family's (2, 30 s) | 1–5, 10–600 s | grid |
| `live_interval_s`, `settings_interval_s` | 5, 60 | 3–60, 30–3600 s | polling |
| `write_min_interval_s`, `write_daily_limit` | 60, 20 | 60–86400 s, 1–50 | write_limits |
| `ignored_warnings` | none, or the family's `warnings_without_pv` without panels | the profile's warning keys | warnings |

## 11. Repairs

Every issue has the entry's id in its own id, `config_entry_id`, a `translation_key` and `is_persistent=False`. Issues
are desired by pure rules (`issues.desired_issues`), debounced by ISSUE (§6.10) and reconciled with
`ir.async_refresh_issues`.

| Issue | Variants | Condition | Hold | Severity | Kind |
|---|---|---|---|---|---|
| `link_down` | `no_answer`, `cannot_connect`, `port_busy`, `port_missing`, `identity_unreadable` | LINK `down`; or identity never valid while replies arrive | 600 s (port busy 120 s) | warning | informational |
| `identity_changed` | — | IDENTITY `mismatch` | 0 | error | informational |
| `unsupported_model` | — | an entry added for diagnostics | 0 | warning | informational |
| `experimental_model` | — | support EXPERIMENTAL | 0 | warning | informational |
| `setting_locked_<key>` | `mismatch`, `unconfirmed`, `rejected` | LOCK `locked` | 0 | error (rejected: warning) | fixable (§6.14) |
| `write_budget_exhausted` | — | writes in 24 h ≥ the daily limit | 0 | warning | informational |

`{setting}` is the setting's name from our own translations in HA's language: the core carries the key, and the glue
renders the name. Every other placeholder is a value; `{program}` is the display program or «—». Not issues: grid
outages, MONITOR support, faults and warnings, a degraded link, refusals, a corrupt Store (HA raises its own).

## 12. Translations

### 12.1 Files and generator

Shipped: `cc/translations/en.json` (complete), `uk.json` and `cc/icons.json`, all generated by
`tools/gen_translations.py` from `tools/i18n/core.<lang>.json` (vendor-neutral texts) and
`tools/i18n/families/<family>.<lang>.json` (enum labels with display codes, bit names, rule texts, extension keys).
The generator walks `core.i18n.STATIC_KEYS`, the enums, `build_specs` over every profile, support, level and fact,
the rule ids and the step variants; a missing phrase in either language fails (a missing family phrase names the
phrasebook entry to add, and a missing or broken family phrasebook is one problem, not a traceback), `--check` runs in
CI, and keys and values must pass hassfest's own patterns (no URL in a value). Texts are keyed by their translation
key, so families share them: a canonical enum slug, status bit, special, rule id or mode-rule id that two families
use needs the same text in both phrasebooks (§4.11 item 2). hassfest validates only `en.json` of a custom
integration, so CI also runs it with `uk.json` in its place.

### 12.2 Key scheme

Entity names `entity.<platform>.<key>.name`; states `…state.<slug>`; attribute states
`…state_attributes.<attr>.state.<slug>`; event types under `state_attributes.event_type`; the device
`device.inverter.name`; `config.step/progress/error/abort.*`; `options.step/error/abort/progress.*`;
`selector.<name>.options.<value>` (also the label sets of §12.4);
`exceptions.<key>.message`; `issues.<key>.*`.

### 12.3 Rules that keep English prose out

1. Placeholders carry values only (numbers, local times, register and program numbers, display codes, paths, hosts),
   except a label rendered server-side from our own files (§12.4).
2. Enum and verdict states are slugs, translated by the frontend.
3. Logs are developer-facing English; `Log` effects carry a code and parameters.
4. **English entity names are frozen**: on a `uk` system the object part of a new entity id comes from English
   (HA:helpers/entity_platform.py L233), so a test freezes the English names.
5. Display codes stay visible in both languages (SBU, «програма 43»).
6. No plural forms: wording avoids them.
7. **Length budget**: a uk name of a default-enabled entity is at most 24 characters.

### 12.4 Server-side texts

Rendered from our own files in `hass.config.language` with `helpers.translation.async_get_translations`, always as
one placeholder each, every path built by a `core.i18n` builder: `{setting}` (issues, unlock steps), `{reason}`
(unlock), `{status}` (the status page), `{log}` (write log), `{changes}` and `{risks}` (consent), `{default_source}`
and `{window_source}` (battery and grid pages), `{budget_table}` and `{charge_ranges}` (write limits), `{diagnosis}`
(a failed settings refresh). The flow scenarios fail on a path our files lack and on a placeholder a text names but
its step does not pass. The label sets these texts use are spelled once, as constants of `core/i18n.py`:
`status_label`, `setting_note`, `risk`, `verification`, `support_level` and `what_to_send` are static keys, and
`setting_name`, `warning_bit` and `energy_counter` come from the catalogue.

### 12.5 Glossary

Household wording: Grid / Present / Absent = Світло / Є / Немає; Mode = Режим роботи; Link = Зв'язок; Output power =
Навантаження; Monitor only / Owner / Expert = Лише спостереження / Власник / Експерт; (set) = (задати).

## 13. Diagnostics and redaction

`async_get_config_entry_diagnostics` (and the device variant) returns `redact(core.diagnostics.build_diagnostics(…))`.
HA's frontend offers the download only for a loaded entry, which is why an entry added for diagnostics loads. Without
a runtime the file carries the entry and the stored identity, with no I/O.

| Section | Content |
|---|---|
| `entry` | data and options, plus the entry's version |
| `profile` | id, version, digest, support and reason, sources, the derived timing (§7.3) |
| `identity` | the IDENTITY state, stored and read identity |
| `link` | the LINK state, the endpoint record (quiet gap, epoch, last reply, timing, holders), the last 100 requests |
| `blocks` | per block: state, freshness, failures, last error, age |
| `values` | the last values, setting raws, status words, the age of the range setting |
| `grid`, `energy` | the machine states, skipped gaps, rejected samples |
| `writes` | the write log, locks, budget, writes in 24 h |
| `issues` | the desired issues |
| `raw` | `DeviceShell.async_raw_dump()`: a fresh read of every identity block, block and probe block (§3.8), each reply as it came and each refusal as `exception_NN`; a `PortError` becomes `raw: null` and `read_error` |
| `raw_failed` | only when a block got neither a reply nor a refusal (a `SILENT` failure: a timeout, garbled bytes): `{block: "<link error>"}`, the block left out of `raw`; the glue adds it, since `dump_entry` labels a refusal only |

**One redaction policy** (`core.diagnostics.redact`, also used by `tools/scrub.py`): a serial anywhere shows `…`
plus its last 4 characters, and the serial's block of a raw dump is blanked whole; `host` is `**REDACTED**`; `port` keeps
a `/dev/ttyXXn` name, keeps the first 12 and last 6 characters of a `/dev/serial/` link, and hides a URL after its
scheme; `user_id` is dropped. Redacting twice changes nothing.

## 14. Packaging and CI

- `manifest.json`: domain `hybrid_inverter`, `config_flow`, `dependencies: ["modbus", "usb"]` (modbus-connection and
  tmodbus come with HA's `modbus`; `usb` is needed by `SerialPortSelector`), `integration_type: device`,
  `iot_class: local_polling`, no `requirements`, and the release `version`. The version is spelled only there and in
  `CHANGELOG.md`, whose newest entry names it (`tests/static/test_changelog.py`). `hacs.json` names the minimum HA,
  2026.11.0. The repository placeholder `OWNER/REPO` is replaced by `tools/set_repo.py OWNER/REPO`.
- `cc/brand/icon.png` (256×256) and `icon@2x.png` (512×512) come from `tools/gen_brand_icons.py`, our own pictogram.
- `.github/workflows/validate.yaml`: hassfest (the action's latest image, an early warning), hassfest at 2026.11.2,
  hassfest on `uk.json`, the HACS action (`category: integration`, no `ignore`; it also checks the repository's
  description, topics, issues and licence), and every generator `--check`, `validate_profiles.py` and `fsm_check.py`.
  Action SHAs are pinned.
- `.github/workflows/tests.yaml`: `core` on Python 3.13 and 3.14 (every local suite, `ruff check`, `mypy` on the
  extension points as `[tool.mypy]` in `pyproject.toml` names them; the optional secret
  `LAB_STRINGS_KEY` reaches the lab-string scan through `env:`), and `ha` on Python 3.14 with pytest-homeassistant
  2026.11.0, 2026.11.2, the latest 2026.11 patch and the current beta (experimental). Each `ha` job installs the
  requirements of HA's `modbus`, `usb` and `hassio` manifests at its tag and fetches the modules
  `tools/check_ha_api.py` needs. Coverage gates: 100 % of `config_flow.py`, `options_flow.py` and `repairs.py`, 95 %
  overall.
- `.github/workflows/release.yaml`: the manifest version must equal the release tag; `tools/build_zip.py` builds
  `hybrid_inverter-<version>.zip`, which is attached to the release.

## 15. Tests and tools

### 15.1 Suites

| Suite | What | Needs |
|---|---|---|
| `tests/contracts` | the contract modules, the checker and its mutants, the machine tables | Python ≥ 3.13 |
| `tests/static` | §2.3 | the same; `test_ha_api.py` needs `HA_SRC_ROOT` |
| `tests/core` | every pure module: walks, witnesses, the schedule simulation, translations, profiles | the same |
| `tests/shell` | the shell over `MockModbusUnit`, a scripted port and a fake clock | modbus-connection |
| `tests/wire` | Modbus RTU frames over a TCP loopback to the simulator built from a fixture and its oracle, and an in-order slave on a virtual clock: the sequencing measurements, named K05 in their files (`test_k05_sequence.py`, `k05_slave.py`, `RESULTS.md`), which give the same outcome on an idle and on a loaded machine (`python -m tests.wire.test_k05_sequence --k05-report` reproduces `tests/wire/RESULTS.md`) | pymodbus, modbus-connection |
| `tests/glue` | the glue on the local Home Assistant stand-in (below): the runtime and flow scenario tables, and the stand-in's own kernel tests | probatio |
| `tests/integration`, `tests/conformance` | end to end, and the conformance kit over every shipped profile | the same |
| `tests/tools` | the release tools | the same |
| `tests/ha` | the same scenario tables on real Home Assistant | Python ≥ 3.14.2, pytest-homeassistant (CI) |

`tests/fixtures` holds the register fixtures (synthetic serials), the simulator oracles and, in
`tests/fixtures/profiles/`, the two documents of the mini test profile (family `mini_v1`, model `mini_3000`), which
the real loader validates and builds. `tests/support` holds the stub installer, the scripted port, the fake clock, the
fixture helpers, the mini profile, the builders, the machines' binding and witness checks (`fsm_coverage.py`), the
schedule simulation, the simulator and the in-order slave of the sequencing measurements (`k05_slave.py`) with its
virtual clock. The fixtures `smg_m1` and `smg_m2` are the ANL-4200T-24L-W and the ANJ-4000W-24V; tests call them
Model 1 and Model 2.

**The local Home Assistant stand-in** is not thin: `tests/glue/stubs_kernel.py`, `stubs_runtime.py`, `stubs_flows.py`
and `tests/support/stubkit.py` (about 3,800 lines) re-implement the parts of Home Assistant 2026.11.2 that the glue
uses (config entries, flows, the Store, the coordinator, the registries, the issue registry), each behaviour citing
the HA line it copies, and `tests/glue/test_stubs_kernel.py` tests the kernel against the behaviour it mirrors. It
is a local convenience, so that the scenario tables run on Python 3.13 without Home Assistant; CI runs the same
tables on real Home Assistant (`tests/ha`), which is the judge. At each Home Assistant bump: fetch the new tag's
modules (`tools/fetch_ha_modules.py`), run `tests/static/test_ha_api.py` against them, re-check every cited line that
moved and update the stand-in with it, then let `tests/ha` confirm.

### 15.2 Commands

```bash
python -m venv .venv && .venv/bin/pip install -r tests/requirements-core.txt
export PYTHONDONTWRITEBYTECODE=1
.venv/bin/python -m pytest -p no:cacheprovider -q            # every local suite; tests/ha is not collected without HA
.venv/bin/python -m pyflakes custom_components tools tests
.venv/bin/ruff check custom_components tools tests
.venv/bin/mypy                                               # the contract and every engine and transport (pyproject)
.venv/bin/python tools/fsm_check.py                          # the 12 machines pass, the 13 mutants fail
.venv/bin/python tools/validate_profiles.py                  # V1-V15, V17 (V16 skips without research data)
.venv/bin/python tools/gen_translations.py --check           # and without --check: regenerate
.venv/bin/python tools/gen_fsm_docs.py --check
.venv/bin/python tools/gen_support_matrix.py --check
.venv/bin/python tools/gen_brand_icons.py --check
.venv/bin/python tools/set_repo.py --check
.venv/bin/python tools/fetch_ha_modules.py --tag 2026.11.2 --out /tmp/ha-src    # read-only, from GitHub
HA_SRC_ROOT=/tmp/ha-src .venv/bin/python -m pytest -p no:cacheprovider -q tests/static/test_ha_api.py
```

If `check_ha_api.py` reports a missing module, the tree was fetched before the glue imported that module; the checker
then prints the `fetch_ha_modules.py` command that completes it (the fetcher adds only what is missing).

The lab-string scan (`tests/static/test_no_lab_strings.py`) holds only keyed digests of a private list. The scan
itself runs with the key (`LAB_STRINGS_KEY`) or the list (`LAB_STRINGS_FILE`); its two self-tests need the list.
Without either, its three tests skip, and with the one of `test_ha_api.py` these are the four skips a contributor
sees. If a pytest plugin installed in your environment breaks collection, disable it with
`PYTEST_ADDOPTS="-p no:<plugin>"`.

### 15.3 Tools

| Tool | Does |
|---|---|
| `gen_translations.py`, `gen_fsm_docs.py`, `gen_support_matrix.py`, `gen_brand_icons.py` | regenerate their outputs (`gen_fsm_docs.py` holds the page renderer `to_markdown`); `--check` compares |
| `validate_profiles.py` | V1–V15 and V17; V16 with `--research` |
| `fsm_check.py` | the C1–C9 checker (`check`), run on every machine and on its thirteen mutants |
| `new_profile.py` | a model stub from a fixture (§4.11) |
| `dump_registers.py` | a read-only FC03 dump of every block of a profile, from an inverter, outside Home Assistant |
| `scrub.py` | a fixture with a synthetic serial from a dump or a diagnostics download (§4.11) |
| `set_repo.py` | the repository placeholder; `--check` |
| `build_zip.py` | the release archive |
| `check_ha_api.py`, `fetch_ha_modules.py` | the HA names the glue imports, against an HA source tree |

The tools that import the core bootstrap through `tools/_core.py`, so they run from any directory without Home
Assistant. The tests load a tool by its path, never as `tools.<name>`: `tools/` has no `__init__.py`, so an installed
package named `tools` would shadow it.

## 16. Contributing and contract changes

[CONTRIBUTING.md](../CONTRIBUTING.md) is the way in: what helps without code, the setup, and the rules the checks
enforce. This section is what a pull request that changes the code follows.

- One pull request per change, with its tests; every generator's `--check` and every suite green.
- **A contract module changes only together with every consumer, in one pull request that says so.** The machine
  tables are data: change a table, its reducer's updates and witnesses together, and regenerate `docs/fsm/`.
- Published profile ids are never renamed: a new map is a new family id, a new model a new model id. A `verified`
  needs a source that wrote the register on that model and checked the display.
- No compatibility code: the entry version stays 1 until a real migration is needed.
- Keep the rings (§2.1), the invariants (§1.2) and the size budget (P7). New user-visible text goes into the
  phrasebooks of both languages.

## 17. Roadmap

Not yet: household scenarios (one select applying several verified settings); the CVTE family with writes, after
display-checked writes and the read-back semantics of its settings area; a text-protocol engine (PI30/PI18) with a
stream transport; the inverter's own energy registers as sources; firmware on the SMG-II device card; restoring an
exported settings file; config subentries for several units on one entry.
