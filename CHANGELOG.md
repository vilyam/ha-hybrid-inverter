# Changelog

All notable changes of Hybrid Inverter (Local). Versions follow the manifest; a release tag equals its version.

## [0.6.1] - 2026-11-30

A security and setup update of the vendor's Wi-Fi collector (beta), and two fixes.

### Security

- **The collector link talks only to its collector.** In 0.6.0 any host on the local network could dial the
  listener port and take the collector's place: answer the reads and acknowledge writes. The listener now takes a
  connection only from the entry's collector address and closes any other before reading it, leaving the session
  as it was.
- **A new collector connection is a new link session.** When the collector redials, the integration reads the
  inverter's identity again before any write, and a write never goes on over another connection.
- **No broadcasts at run time.** Without an address, 0.6.0 re-pointed every collector in the network whenever it
  waited for its own. The command now goes only to the entry's collector, and never as a broadcast.

### Features

- **The setup finds the collectors.** Choosing the collector starts a search of a few seconds. The form offers the
  collectors that dialled in, prefills the only one, and still takes a typed address. Reconfigure changes the
  address by hand and never searches, so the running entry is left alone. The search points every collector in the
  network at Home Assistant for the moment; one that is not added keeps its cloud address and uses it again after
  its next restart at the latest.

### Changed

- **The collector's address is required:** the IPv4 address of one device (no name, IPv6, broadcast, multicast or
  loopback address). The integration talks only to it, so reserve it in the router. A collector entry from 0.6.0
  without one no longer loads: choose «Reconfigure», the collector, and its address. Reconfigure cannot read the
  «has solar panels» answer of an entry that no longer loads, and stores yes.
- A NAT between the collector and Home Assistant is not supported: the connection must come from the collector's
  own address.
- An entry that no longer loads now says to choose «Reconfigure» instead of deleting it.

### Fixes

- The debug log no longer prints the serial device path (a `/dev/serial/by-id/…` path names the adapter's serial
  number) when an entry takes its Modbus unit.
- Decoding a poll's values reads each value's own registers instead of copying the whole reply for every value.

## [0.6.0] - 2026-11-30

A beta update: inverters with the vendor's Wi-Fi collector connect without a cable, and the integration is now built
as a core with protocols and connections that plug into it, ready for the next protocols.

### Features

- **The vendor's Wi-Fi collector (beta).** SMG-II inverters with the vendor's Wi-Fi collector connect without a
  cable: Home Assistant listens on a TCP port and tells the collector to dial in instead of the vendor cloud. Both
  protocols of these collectors work, told apart on each connection: AT lines with bare Modbus RTU (SmartESS «Wi-Fi
  Plug Pro»), and the older framed EyeBond protocol, whose tunnel to the inverter is found automatically. While Home
  Assistant holds the collector, the SmartESS app shows no data. One collector per listener port.

### Changed

- **Diagnostics.** A request of the diagnostics ring shows its type and its fields (`"request": {"type":
  "ReadRegisters", "address": 201, "count": 34}`); the raw dump shows the serial's block as `**REDACTED**` instead of
  zeroed registers; the endpoint's timing has names (`timeout_s`, `spacing_s`). The settings export gives a setting's
  location as `"at"`, its protocol's own location fields (Modbus: address, codec, words, low).
- **Serial line.** The form and the entry take 7 or 8 data bits, the ones Home Assistant's Modbus library takes;
  an entry stored with 5 or 6 data bits no longer loads and is set up again with Reconfigure.
- **Requirements.** The integration depends on Home Assistant's `network` integration, which gives the address
  the collector dials; Home Assistant OS and the default configuration load it.
- **Profile digest.** The SMG-II classic family lists the collector, so its digest in the diagnostics and on the
  status page changes; its version stays 1, as no register changed.
- **Texts.** The setup's «device refused the request» message no longer assumes Modbus, and the collector form calls
  its unit the inverter's address.

### Fixes

- A `socket://` typed into the serial port with an unusable host now shows «invalid address» instead of failing to
  connect, as the RTU-over-TCP form does.

### Architecture

- **Protocols and connections plug into the core.** A device protocol is an engine under `engines/` (Modbus holding
  registers is the first): it reads its own part of the profile documents and builds its protocol's requests and
  writes, and its blocks read the replies, so the core plans, checks and decodes every protocol's data the same way.
  A way to reach an inverter is a transport under `transports/` (serial, RTU over TCP, Modbus TCP, the Wi-Fi
  collector): its link states each field once, which gives the setup form, the stored entry and the family defaults
  it takes. Both are registered in `extensions.py`, so a new protocol (PI30 and PI18 are next) or a new connection
  is a new package and one line there; the test suite proves it with a protocol of the PI30 kind that only the tests
  define (DEVELOPING §2.4). Stored entries, profiles and translations keep their keys.
- **Profile checks.** V1 names the transport whose link defaults do not suit a family, by that transport's own
  limits, and a family's `link.tcp_ports` names only transports it lists.
- **Type checks in CI.** The core's contract and every engine and transport are type-checked with mypy.

## [0.5.0] - 2026-11-29

The first public release, a beta. Reading is safe on every supported inverter, and nothing is written until you
allow it. The register maps come from real SMG-II units and from published community notes; the CVTE 3KU profile
has not met hardware yet. What feedback helps most is in the README, section
[Feedback wanted](https://github.com/vilyam/ha-hybrid-inverter/blob/main/README.md#feedback-wanted).

### Features

- **Connections.** Local Modbus RTU over a serial port (USB adapters by their stable `/dev/serial/by-id/` path,
  built-in ports, ESPHome serial proxies), Modbus RTU over a transparent network converter, and Modbus TCP gateways,
  all on Home Assistant's shared Modbus connection. Several inverters on one RS-485 bus are separate entries.
- **A setup that only reads.** It finds the register map (SMG-II first, then CVTE 3KU), shows the model, the serial
  number (masked), the rated power and the support level, and starts every entry at «Monitor only».
- **Profiles as data.** A family JSON per register map, a model JSON per verified model, the installation's own
  caps in the options; a new model needs no Python.
- **Entities from the profile.** Live values, every setting as a read-only diagnostic sensor, translated fault and
  warning summaries, grid presence and a link sensor; 22 entities are enabled on a fresh install, 24 with solar
  panels. A temperature shows a new reading once it has held for a minute, or at once 2 °C away, so a reading that
  toggles between two degrees does not fill the recorder.
- **Energy.** Grid import and export, output, charger, PV, battery charge and discharge counters with daily
  counterparts, kept in Home Assistant's storage, integrated over the real time between readings, with a gap rule
  and a spike guard; directional power sensors for the Energy dashboard; a reset action. The entities show each
  counter as of its last save, at most once a minute, so what Home Assistant shows is what a restart restores.
- **Grid and outages.** Grid presence from the inverter's AC input range (UPS, APL and GEN windows, or a custom one),
  with a debounce that never spans a gap in the readings; `lost` and `restored` events with the outage duration.
  The SMG-II warning «No grid» (bit 0, seen on every outage) can be muted, since the Grid sensor already says it.
- **Writes behind consent.** Control levels Monitor only, Owner (the main settings verified on the model) and Expert
  (every writable setting), and «Allow automations» for the verified main settings; the Control page says how many
  settings each level gives on your model. Each write is checked against the ranges, your caps, the model's rules,
  the inverter's mode and the write limits, before and again after a fresh read under the device lock; it is sent as
  a single Modbus function 16 and read back. A failed or unconfirmed write locks the setting until you unlock it.
  After a reconnect nothing is read or written until the inverter's identity has been read again. Apps (formerly
  add-ons) acting through the Supervisor count as automations.
- **Write limits.** A minimum interval per setting, a daily limit, and charge-voltage and charge-current caps.
- **Options in one place.** Status, control, battery, grid, polling, write limits, warnings, write log and
  notifications, and the actions: read the settings again, check the model, save the settings to a file, unlock a
  setting, reset energy.
- **Repairs** for a lost link, another inverter on the connection, an experimental or unsupported model, a locked
  setting (fixable) and the daily write limit.
- **Diagnostics** with a fresh raw read of every register block, the serial number masked.
- **Events** for the grid, faults, warnings and setting changes; four blueprints, whose default texts are Ukrainian
  (write your own in the blueprint's form), and an example dashboard with Ukrainian titles.
- **English and Ukrainian** throughout.

### Support

- ANENJI ANJ-4000W-24V (protocol 1): full; 20 writable settings, 7 verified, 4 of them at the owner level.
- ANENJI ANL-4200T-24L-W: full; 18 writable settings, none verified on the display yet, so all of them need the
  expert level.
- Other SMG-II classic map variants 1 and 11: monitor (read-only); variants 2 to 6 and others: diagnostics only.
- The CVTE 3KU map (6.5 kW class and its variants): experimental, read-only, not verified on hardware.

The full matrix is in [docs/support-matrix.md](docs/support-matrix.md).

### Known limitations

- Under the UPS and GEN input ranges a 90–170 V brownout reads as «no grid».
- The CVTE 3KU profile is experimental; among its open points is the encoding of the total PV power.
- Some inverters answer only while the adapter asserts DTR or RTS; Home Assistant's Modbus connection has no
  setting for those lines.
- The diagnostics download is offered only for a loaded entry, so an unsupported inverter is added for diagnostics.
- Opening a Modbus TCP connection can take up to 10 s; the time budgets allow for it.
- Inverters that speak the Voltronic PI30/PI18 text protocol are not supported yet.
- More in the README: [Known limitations](https://github.com/vilyam/ha-hybrid-inverter/blob/main/README.md#known-limitations).

[0.6.1]: https://github.com/vilyam/ha-hybrid-inverter/releases/tag/0.6.1
[0.6.0]: https://github.com/vilyam/ha-hybrid-inverter/releases/tag/0.6.0
[0.5.0]: https://github.com/vilyam/ha-hybrid-inverter/releases/tag/0.5.0
