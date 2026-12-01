# Hybrid Inverter (Local)

[![Open this repository in the Marketplace of your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=vilyam&repository=ha-hybrid-inverter&category=integration)
[![Start setting up Hybrid Inverter (Local) in your Home Assistant.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=hybrid_inverter)
[![Validate](https://github.com/vilyam/ha-hybrid-inverter/actions/workflows/validate.yaml/badge.svg)](https://github.com/vilyam/ha-hybrid-inverter/actions/workflows/validate.yaml)
[![Tests](https://github.com/vilyam/ha-hybrid-inverter/actions/workflows/tests.yaml/badge.svg)](https://github.com/vilyam/ha-hybrid-inverter/actions/workflows/tests.yaml)

[Українською](README.uk.md)

> **Beta.** Reading is safe; writing stays off until you allow it. PI30 and PI18 are new in this release and have
> not met a real inverter yet. Reports from real inverters decide what comes next: see
> [Feedback wanted](#feedback-wanted).

## Who is this for

Owners of an off-grid or hybrid solar inverter of the SMG-II class (ANENJI, EASUN, PowMr and other rebrands), of the
CVTE 3KU family, or from Voltronic Power with the PI30 or PI18 protocol (Axpert, MPP Solar, EASUN and other
rebrands), who want Home Assistant to read it locally, over a cable, a network converter or the inverter's own Wi-Fi
collector, with no cloud, and to change its settings only after their consent, with every write read back.

It shows what the inverter is doing (grid, battery, solar, load, faults), counts energy for the Energy dashboard,
tells you when the grid goes off or comes back, and writes only what the control level you chose allows. Each
inverter model is a JSON profile. Four protocol maps ship: the **SMG-II classic** register map (two models with full
support), the **CVTE 3KU** register map (experimental, read-only), and the Voltronic **PI30** and **PI18** text
protocols (new; one generic model each, every write unverified). A new model of a known map is data: a profile, a
fixture and translations, no Python ([docs/DEVELOPING.md](docs/DEVELOPING.md)).

Contents: [Supported inverters](#supported-inverters) · [How it connects](#how-it-connects) ·
[Safety notice](#safety-notice) · [Hardware](#hardware) · [Install](#install) · [Setup](#setup) ·
[Options, actions and consent](#options-actions-and-consent) · [Entities](#entities) ·
[Energy dashboard](#energy-dashboard) · [Grid and outages](#grid-and-outages) · [Writes](#writes) ·
[Events and blueprints](#events-and-blueprints) · [Dashboard example](#dashboard-example) ·
[Troubleshooting](#troubleshooting) · [Known limitations](#known-limitations) · [Removal](#removal) ·
[Feedback wanted](#feedback-wanted) · [Is your inverter not supported yet?](#is-your-inverter-not-supported-yet) ·
[Other ways into Home Assistant](#other-ways-into-home-assistant) ·
[Licence and attributions](#licence-and-attributions) · [FAQ](#faq)

## Supported inverters

The setup dialog reads the inverter's identity and shows its support level before anything is added:

| Support | What you get |
|---|---|
| **FULL** | The model is matched exactly. Everything is read, and you may allow writes in the options. |
| **MONITOR** | The data format (a register map, or a text protocol's replies) is known, the exact model is not verified. Read-only. |
| **EXPERIMENTAL** | A profile that was never verified on real hardware. Read-only; values may be wrong. |
| **UNSUPPORTED** | The inverter answered, but its data format is unknown. It can be added for diagnostics only: the entry then has just the link sensor and offers the diagnostics download you can send to the developers. |

The table is generated from the profiles; the identity values are those the setup dialog shows (model code, map
variant, rated power). [docs/support-matrix.md](docs/support-matrix.md) lists every writable setting per model
with its range, display program and verification source.

<!-- support-matrix:start -->
| Inverter | Profile | Identity | Support | Writes | Verified settings |
|---|---|---|---|---|---|
| ANENJI ANJ-4000W-24V · P1 | `anj_4000w_24v_p1` | `model_code` 13569 · `variant` 1 · `rated_power_w` 4200 | **FULL** | 6 control + 14 advanced; 4 at the owner level | 7 (`owner_lcd_m2`) |
| ANENJI ANL-4200T-24L-W | `anl_4200t_24l_w` | `model_code` 30723 · `variant` 11 · `rated_power_w` 4200 | **FULL** | 6 control + 12 advanced; 0 at the owner level | none yet |
| Other SMG-II inverters | `smg_classic_v1` | `variant == 1 or variant == 11` | **MONITOR** (read-only) | — | — |
| Other SMG-II inverters | `smg_classic_v1` | `variant == 2` | **UNSUPPORTED** (diagnostics only) | — | — |
| Other SMG-II inverters | `smg_classic_v1` | `variant >= 3 and variant <= 6` | **UNSUPPORTED** (diagnostics only) | — | — |
| Other SMG-II inverters | `smg_classic_v1` | any other identity | **UNSUPPORTED** (diagnostics only) | — | — |
| CVTE 3KU · 6.5 kW · 48 V | `cvte_3ku_6k5` | `model_code` 0 · `variant` 0 | **EXPERIMENTAL** (read-only, not verified on hardware) | — | — |
| Other CVTE inverters | `cvte_3ku_v1` | any other identity | **EXPERIMENTAL** (read-only, not verified on hardware) | — | — |
| Voltronic Power PI30 · {rated_power_w} W | `pi30_generic` | `model_code` 30 · `variant` 25, 27, 28 | **FULL** | 2 control + 6 advanced; 0 at the owner level | none yet |
| Other Voltronic Power inverters | `pi30_v1` | any other identity | **MONITOR** (read-only) | — | — |
| Voltronic Power PI18 · {rated_power_w} W | `pi18_generic` | `model_code` 18 · `variant` 25, 26 | **FULL** | 4 control + 5 advanced; 0 at the owner level | none yet |
| Other Voltronic Power inverters | `pi18_v1` | any other identity | **MONITOR** (read-only) | — | — |
<!-- support-matrix:end -->

**Voltronic PI30 and PI18 (new, not tested on hardware).** The rows «Voltronic Power PI30 · {rated_power_w} W» and
«Voltronic Power PI18 · {rated_power_w} W» are the generic model of each protocol: the device card shows the rated
power the inverter reports in place of `{rated_power_w}`. The two «Other Voltronic Power inverters» rows are the
families behind them, `pi30_v1` (PI30) and `pi18_v1` (PI18). On these «FULL» means that the protocol and the layout
of the inverter's rating reply (its number of fields, the `variant`) are matched, not that the model was tested:
every write is unverified and needs the expert level, and neither protocol has met hardware in this project yet. A
unit whose rating reply has another number of fields reads at MONITOR. The setup reads the protocol, not the brand,
so Axpert, MPP Solar, EASUN and other rebrands are found alike; the model code is the protocol's number, 30 or 18.

The CVTE 3KU map is used by inverters sold under several brands, reportedly including MAXHUB PV9000-48 S6.5, Anern
AN-FGI-S6500 and ECGSolax ECG-HVM6.5KP-48V. This project has not verified any of them yet; if you own one,
[your diagnostics file](#is-your-inverter-not-supported-yet) is what moves it forward. Known open points of that
profile: the sign of the battery current and of the grid power, the temperature types, the meaning of the protocol
identifiers, the second PV input on single-tracker units, whether your firmware follows map version 1.20, the
encoding of the total PV power, whether every unit has a serial number programmed (one without cannot be added),
and a 60 Hz grid (the profile assumes 50 Hz, so a 60 Hz site reads Grid «absent»). The CVTE identity check is loose:
an inverter of another make with letters and digits in its first registers can show up as CVTE 3KU. If the setup says
CVTE 3KU and your inverter is another make, do not trust its values, and report it as a new inverter.

## How it connects

| Setup choice | For | Fields |
|---|---|---|
| Cable, Modbus (COM or USB port) | SMG-II and CVTE 3KU: a USB-RS232, RS485 or 3.3 V TTL adapter, a built-in serial port, or an ESPHome serial proxy that Home Assistant lists | port; collapsed «Link settings»: speed, Modbus address (1–247), data bits, parity, stop bits |
| Cable, PI30 or PI18 text protocol | Voltronic: a USB-RS232 adapter or a built-in serial port on the inverter's RS232 port, an ESPHome serial proxy, or a network converter by URL | port, or a URL (`socket://host:port`, `rfc2217://host:port`, `esphome://…`); collapsed «Link settings»: speed, data bits, parity, stop bits (2400 8N1) |
| USB cable to the inverter's own USB port (HID), text protocol (PI30/PI18; beta) | Voltronic: a plain USB cable from the inverter's own USB socket, a USB HID device (ID 0665:5161), to the Linux computer that runs Home Assistant | the device, `/dev/hidrawN` (the setup lists the ones it finds); no link settings |
| Network converter (transparent mode) | Modbus RTU over a TCP socket | host (a name such as `converter.local` survives a router restart), TCP port (8899); address (1–247) |
| Modbus TCP gateway | Modbus TCP to RTU | host, TCP port (502); address (1–255; 0, the broadcast address, is refused) |
| Vendor Wi-Fi collector (SmartESS, EyeBond; beta) | a SmartESS / EyeBond collector in the inverter, which dials Home Assistant: SMG-II, and PI30 and PI18 as a beta | listener port (8899), the collector's IPv4 address (a setup search offers it); address (1–247) |

- A USB adapter's `/dev/ttyUSB…` or `/dev/ttyACM…` path is stored as its stable `/dev/serial/by-id/…` alias, so the
  entry survives a reboot that renumbers the adapters. A path typed by hand is checked for existence first.
- On the Modbus cable, a `socket://host:port` URL typed into the port field is stored as a network converter. On the
  text cable a URL stays a URL: with `socket://` the converter's serial side must already be set to 2400 8N1, while
  `rfc2217://` and an ESPHome serial proxy take the speed from the form.
- **Several inverters on one RS-485 bus** are separate Modbus entries with the same line settings and different
  Modbus addresses. They share one connection, and the integration keeps their requests apart. The form takes the line
  settings from an entry already on that port; different ones are refused, because one port has one set.
- The Modbus cable's port is Home Assistant's shared Modbus connection, so this integration cannot share it with a
  `modbus:` hub in `configuration.yaml` or another program that opens the same device: the setup then says the port
  is busy. The text cable opens its port itself when the first request goes out, so an entry still loads while the
  inverter or its converter is off; an entry and its Reconfigure share the open port, and any other program on it
  makes it busy. The inverter's own USB port opens the same way, but Linux refuses no other program that opens it:
  see [Hardware](#hardware).

## Safety notice

This project is not affiliated with any inverter manufacturer. Reading values is safe. **Writing settings**
changes how your inverter charges and discharges batteries and powers your loads; a wrong value can stop charging,
cut power to your loads or damage the battery. Settings are stored in the inverter's memory, which tolerates a
limited number of writes, so the integration rate-limits writes; do not automate frequent changes. Writes are off
by default. Turning them on asks for your explicit confirmation and lists what becomes writable; settings that
were never verified on your model need the expert level. Every write is read back, and a failed or unconfirmed
write locks that setting until you check the inverter display and unlock it. You use this software at your own
risk; it is provided AS IS under the Apache-2.0 licence, without warranty.

## Hardware

**Use the inverter's monitoring port, never the battery (BMS) port, and only one master at a time:** unplug the
vendor's Wi-Fi dongle or stick from the port you use.

### SMG-II family (RJ45 port marked «RS232»; verified on a real inverter)

| Inverter RJ45 pin | Signal | Measured against pin 8 | PC DB9 |
|---|---|---|---|
| 1 | TX (inverter → PC) | about −13 V idle | 2 (RX) |
| 2 | RX (PC → inverter) | about +0.3 V | 3 (TX) |
| 8 | GND | 0 V | 5 (GND) |
| 4 | **+12 V for the Wi-Fi dongle: NEVER connect** | about +13 V | — |
| 3, 5, 6, 7 | not used | — | — |

- **Never connect pin 4.** It powers the vendor's Wi-Fi dongle and can destroy a USB-RS232 adapter.
- Use an adapter with real RS232 levels (not a 3.3 V TTL one) and only the three wires above.
- Line settings: 9600 baud, 8 data bits, no parity, 1 stop bit (8N1), Modbus address 1. These are the defaults
  of the Modbus cable's form.
- The RJ45 port marked «RS485» is the BMS port: it is for the battery, not for Home Assistant.
- Generation-B units (model names ending in "-W-PRO") have no RS232 port, only 3.3 V TTL pads where the internal
  Wi-Fi module connects; they need a 3.3 V TTL adapter and only three wires:

  | Pad | Signal | Adapter |
  |---|---|---|
  | 1 | TX (inverter → adapter) | RX |
  | 2 | RX (adapter → inverter) | TX |
  | 4 | GND | GND |
  | 3 | **+5 V: NEVER connect** | — |

  This pad order comes from the vendor's drawings; this project has not checked it on a unit. Such a unit reports
  its own model code and map variant, and the setup shows them with the support level they give.

#### The cable (verified on the ANL-4200T-24L-W)

Make it from a standard Cat5e or Cat6 patch cord (T568B colours): keep the RJ45 plug for the inverter's «RS232» port
and wire the cut end to a DB9 **female** connector (a solder one, or a DB9-to-screw-terminal adapter). A PC's COM
port and a USB-RS232 adapter are both DB9 male, so the same cable fits either.

| Inverter RJ45 pin | T568B colour | DB9 female pin |
|---|---|---|
| 1 | white-orange | 2 (RX) |
| 2 | orange | 3 (TX) |
| 8 | brown | 5 (GND) |
| 4 | blue | **cut and insulate: +12 V** |
| 3, 5, 6, 7 | white-green, white-blue, green, white-brown | cut and insulate |

- Before you plug it into the computer, measure on the DB9 end with the inverter on: pin 2 to pin 5 is about −13 V.
  If you see about +13 V anywhere, the blue wire (pin 4) is connected: fix that first.
- The DB9–RJ45 cable that comes with the vendor's Wi-Fi dongle did not work on this inverter in our tests; use the
  three-wire cable above.
- To check the computer side alone, bridge pins 2 and 3 of the DB9 female (without the inverter): a serial terminal
  at 9600 baud then echoes what you type.
- RS232 at 9600 baud is comfortable up to about 15 m.

### Voltronic PI30 and PI18 (RJ45 monitoring port or USB port; not yet verified on hardware by this project)

These inverters talk RS232 on an RJ45 monitoring port at 2400 baud, 8N1, the defaults of the text cable's form. The
published pinout, which this project has not checked on a unit:

| Inverter RJ45 pin | Signal | PC DB9 |
|---|---|---|
| 1 | TX (inverter → PC) | 2 (RX) |
| 2 | RX (PC → inverter) | 3 (TX) |
| 8 | GND | 5 (GND) |
| 4 or 7, by model | **+12 V: NEVER connect** | — |

- The three-wire cable of the SMG-II part fits these pins: it leaves pins 4 and 7 unconnected.
- Swapped TX and RX are the most common first failure; the setup then finds no PI30 or PI18 answer.

#### The inverter's own USB port (beta)

Many of these inverters also have a USB socket. It is a USB HID device (ID 0665:5161), not a serial port, so the text
cable cannot open it: connect it with a plain USB cable to the computer that runs Home Assistant and choose «USB cable
to the inverter's own USB port (HID), text protocol (PI30/PI18; beta)». It needs no adapter and no link settings: the
device itself drives the inverter's serial line.

- **Beta:** this way in is not yet verified on hardware by this project; how the device carries the protocol comes
  from other projects that read it (mpp-solar, inverter-tools).
- **Linux only.** The device is `/dev/hidrawN`; Home Assistant's port list does not show it, so the setup lists the
  devices of this kind it finds, and takes a path typed in too.
- **Home Assistant OS** lets Home Assistant open the device without any setup when the inverter was plugged in before
  Home Assistant started. A device plugged in later may be refused («No access to the port») until Home Assistant
  restarts.
- **In a container**, pass the device through under its own name (for example `--device /dev/hidraw0`).
- **Renumbering.** The number can change at a reboot or a replug. The entry keeps its number and never opens another
  device under it: if the number went to another device or is gone, the repair says that the port is gone, and if two
  inverters swapped numbers, that another inverter is on this connection. Choose «Reconfigure» and type the device's
  new path; while only one such device is attached, sending the form unchanged also finds it under its new number.
  A device path the setup finds or is given is stored as the device itself (a udev name is resolved to it).
- **No exclusive open.** Linux opens the device for every program that asks and gives each one every answer, so the
  integration cannot keep others out: run no other program on it (mpp-solar, a vendor tool), or its requests and ours
  mix up the replies.

### CVTE 3KU family (experimental)

- The USB-A shaped socket marked «WiFi» carries **RS232, not USB**. Remove the Wi-Fi stick first; a USB cable to a
  computer does nothing there.
- The socket's pins, as a [community write-up](https://kivijakola.fi/projektit/2026/06/29/ecgsolax-hybrid-solar-inverter-modbus-control/) reports them for an ECGSolax ECG-HVM6.5KP-48V
  (not verified by this project):

  | «WiFi» socket pin | Signal | PC DB9 |
  |---|---|---|
  | D+ | TX (inverter → PC) | 2 (RX) |
  | D− | RX (PC → inverter) | 3 (TX) |
  | VCC | a control input: high selects the RS232 side instead of the Wi-Fi stick | 4 (DTR), or 7 (RTS) |
  | GND | GND | 5 (GND) |

- So these units answer only while the adapter asserts DTR (or RTS, as wired). Most USB-RS232 adapters assert both
  when the port opens, but not all; the write-up also shows RTS tied to CTS for adapters that need it.
- The RJ45 sockets are the battery (BMS, RS485 and CAN) and the meter or CT input; neither is for Home Assistant.
- Line settings: 9600 8N1, address 1.

### Network converters and gateways

- A **transparent converter** (for example an Elfin EW11, a USR-TCP232 or ser2net) in TCP-server mode passes the
  serial bytes unchanged: choose «Network converter (transparent mode)». Set the converter's serial side to the
  inverter's line settings (9600 8N1).
- A **Modbus TCP ↔ RTU gateway** translates Modbus TCP to the inverter's RTU: choose «Modbus TCP gateway».
- For a PI30 or PI18 inverter, a transparent converter is a URL on «Cable, PI30 or PI18 text protocol»:
  `socket://host:port` (set the converter's serial side to 2400 8N1 yourself) or `rfc2217://host:port` (the
  integration sets the speed). Most converters serve one client at a time: stop any other program that uses it.
- Wire the converter's RS232 side to the inverter exactly as a PC would be wired (tables above).

### The vendor's Wi-Fi collector (beta)

SMG-II inverters sold with the vendor's Wi-Fi collector (SmartESS «Wi-Fi Plug Pro», or an older EyeBond dongle) can
stay on it: choose «Vendor Wi-Fi collector (SmartESS, EyeBond; beta)». Home Assistant listens on a TCP port (8899)
and tells the collector, by a UDP message to its port 58899, to dial in instead of the vendor cloud. Both protocols
of these collectors work, and the integration tells them apart on each connection: AT text lines with the
inverter's frames unchanged, or the older framed protocol, whose tunnel to the inverter it finds itself. PI30 and
PI18 inverters behind a collector are a beta within the beta: other projects saw them work only behind the older
EyeBond collectors, through tunnels the integration tries too.

- While Home Assistant holds the collector, **the SmartESS app shows no data**; there is no relay to the cloud yet.
- Home Assistant must be **reachable on that port in the local network**: Home Assistant OS and a container with
  host networking are; a container in bridge mode is not.
- **Its address.** The setup searches the network once and offers the collectors that dialled in; pick one, or type
  its IPv4 address (another VLAN, say). The integration talks only to that address and refuses every other host, so
  **reserve the collector's address in your router**; after it changes, choose «Reconfigure» and type the new one.
  A router that translates addresses (NAT) between the collector and Home Assistant is not supported.
- The search points every collector in the network at Home Assistant for the moment: one you do not add keeps its
  cloud address and uses it again after its next restart at the latest.
- **Several collectors** need a listener port each.
- **Looking for an inverter** behind a collector tries SMG-II first, then PI30 and PI18, each through every likely
  tunnel: for an inverter that does not answer that takes about two minutes.
- **Beta:** the protocol facts come from what the Svitgrid project and andreas-glaser/ha-dessmonitor published from
  their hardware; the collector path is not yet verified on hardware by this project. A report on how it works for
  you is the most useful feedback.

## Install

Home Assistant 2026.11.0 or newer is required. The integration has no Python requirements of its own: it uses
Home Assistant's built-in `modbus`, `usb` and `network` components, and the text cable the serial library they
bring, serialx.

**Marketplace (HACS).** Open the repository with the Marketplace button at the top of this page, or in Home
Assistant go to Settings → Marketplace → ⋮ → Custom repositories and add `https://github.com/vilyam/ha-hybrid-inverter` with the
category Integration. A custom repository needs the Marketplace's GitHub connection, which it asks for the first
time. Install «Hybrid Inverter (Local)»; updates later appear as update entities and need a restart.

<!-- ha-marketplace:exclude-start -->
**Manually.** Download `hybrid_inverter-<version>.zip` from the
[latest release](https://github.com/vilyam/ha-hybrid-inverter/releases/latest) and extract it into the folder that holds
`configuration.yaml`; it creates `custom_components/hybrid_inverter/`. Restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Setup

1. Settings → Devices & services → Add integration → **Hybrid Inverter (Local)** (or the setup button above).
2. Choose how the inverter is connected, then the port or the host: «Cable, Modbus» for SMG-II and CVTE 3KU,
   «Cable, PI30 or PI18 text protocol» for a Voltronic inverter, or «USB cable to the inverter's own USB port (HID)…»
   for a Voltronic inverter's USB socket (beta; the list holds the devices found). Change the link settings only if
   your inverter is set up differently from the defaults: 9600 8N1 and address 1 on Modbus, 2400 8N1 on the text
   cable.
3. The integration looks for the inverter and **only reads**: on Modbus (function 03) the identity registers of each
   known register map in turn (SMG-II first, then CVTE 3KU), on the text cable and the inverter's USB port the
   identity queries of PI30, then of PI18, and behind the collector SMG-II first, then PI30 and PI18, until one answers
   with a valid identity. If nothing answers, the message says what to check ([Troubleshooting](#troubleshooting)).
4. The confirmation shows the model, its model code, map variant, serial number (masked), rated power, profile and
   connection, and the support level. «Solar panels connected» is ticked; untick it if no panels are connected:
   the PV sensors then start disabled and the weak-sun warning muted.
5. The entry is created at the control level «Monitor only»: **nothing is written to the inverter until you allow
   it** in the options.
6. Next: the counters for the Energy dashboard ([Energy dashboard](#energy-dashboard)) and the ready-made
   notifications (Options → Advanced → Notifications).

An inverter that was found but is not supported can be added for diagnostics only (step «This model is not
supported yet» → «Add for diagnostics only»). That entry has just the link sensor; its purpose is the diagnostics
download for the developers.

**Reconfigure** (⋮ on the entry) changes the transport, port, host or address with the same forms. It never searches,
which would disturb the running entry, so the lists of the collector's address and of the inverter's USB device offer
nothing there: they show the stored one, and take another typed in. The entry keeps working until the new connection is
confirmed. A different inverter on the new connection is refused: add it as a new entry. The line settings of a port in
use cannot be changed this way (see [Known limitations](#known-limitations)).

## Options, actions and consent

Settings → Devices & services → Hybrid Inverter (Local) → **Configure** opens the options. The first line says
the control level, the writes in the last 24 hours against the daily limit, the locked settings, the age of the
last poll and the profile. A read-only entry shows only what it can use.

| Page | What it sets or shows |
|---|---|
| Status | the support level and the profile (version, digest, sources), the identity (serial masked), the link and the number of fresh data blocks, every writable setting with «verified (source)» or «not verified on this model», the locks; for a read-only entry, what to send the developers |
| Control | the control level (Monitor only / Owner / Expert) and «Allow automations» |
| Battery | the battery power source (the battery power the inverter reports, or voltage × current), «Invert the sign», the deadband in W; the model's defaults are shown |
| Grid | the voltage window (automatic from the inverter's AC input range, or custom 50–300 V), polls without grid before «absent» (1–5), seconds of stable grid before «present» (10–600); the window in use is shown |
| Actions | read the settings again · check the inverter model · save the settings to a file · unlock a setting · reset energy counters |
| Advanced → Polling | live values every 3–60 s (default 5), settings every 30–3600 s (default 60); shows the longest gap still counted in energy and the profile's response timeout |
| Advanced → Write limits | the minimum interval per setting (60–86400 s, default 60), writes per 24 hours (1–50, default 20), the highest charge voltage and current your battery takes (the voltage defaults to 1.2 × the nominal battery voltage, e.g. 28.8 V for 24 V; empty means no cap); shows the model's charge ranges and when each recently written setting may be written again |
| Advanced → Warnings | warnings to mute (they no longer turn on the Warning sensor) |
| Advanced → Write log | the last 10 writes: time, setting, old → new, verdict |
| Advanced → Notifications | the blueprint import links and the example dashboard |

A settings page saves and reloads the entry; an action runs in the dialog and ends with its result, without a
reload.

**Consent.** A change that adds risk needs the tick «I understand what I change» on a page that says three things:
what changes (current → proposed), what can go wrong, and how to undo it. This applies when you raise the control
level (the page lists every setting that becomes writable with its current value, range, risk, display program and
whether it is verified on this model), when you allow automations, when you widen the grid window, and when you
loosen a write limit or raise or remove a charge cap.

**Actions.**

- *Read the settings again* reads every settings block now.
- *Check the inverter model* reads the identity again and tells you whether it is the same inverter, whether it
  answered differently, or whether a newer profile exists for it (switch with Reconfigure).
- *Save the settings to a file* writes the decoded settings, with raw value, location (a register, or a reply's
  field), display program and verification, to `hybrid_inverter/<entry id>/settings-<UTC time>.json` in your
  configuration folder (reach it with the File editor, Samba or a backup). The diagnostics download holds the same
  settings.
- *Unlock a setting* lists the locked settings, says why each is locked with the requested and read values, and
  asks you to check the setting on the inverter display first ([Writes](#writes)).
- *Reset energy counters* sets the chosen counters to zero, after a tick; the statistics see a new meter.

## Entities

Every entity belongs to one device, «Inverter». A fresh install enables these 22 entities, plus 2 when solar panels
are connected; every other entity exists but is disabled until you enable it. The disabled ones repeat an enabled
entity, stay at zero on these inverters, or are electrical detail that writes a state on most readings (currents,
frequencies, other voltages, temperatures) and would fill the recorder; enable the ones you watch. PI30 and PI18
report no grid power, so Grid power and Grid import energy do not exist there: 20 entities, plus PV power and PV
energy on PI18 with panels (PI30 reports no total PV power).

| Group | Enabled by default |
|---|---|
| Status | Mode, Grid, Link, Fault, Warning, Battery SOC, Battery voltage, Battery charge power, Battery discharge power, Output power, Grid power, Grid state since |
| Energy | Grid import energy, Output energy, Battery charge energy, Battery discharge energy |
| Events and summaries | Grid event, Fault event, Faults, Warnings |
| Settings | Output source priority, Charger source priority |
| Solar (when panels are connected) | PV power, PV energy |

- **Setting sensors.** Every setting the inverter reports has a read-only diagnostic sensor, at every control
  level.
- **Control entities** (select, number and switch, named like the setting with «(set)») exist only for the
  settings your control level allows, and only after you raised it with consent. They show the value read back
  from the inverter, never an optimistic one. Their attributes: `locked`, `lock_reason`, `verified`,
  `lcd_program`. Lowering the level removes them at the next reload; raising it again brings them back with your
  names.
- **Faults** and **Warnings** are translated states: the most important active fault or warning, or «None». The
  attributes `active` and `count` list every active bit; `muted` lists the muted warnings. Fault and Warning
  (binary sensors) are on while any fault, or any warning that is not muted, is active.
- **Link** is on while the inverter answers; its attribute `last_error` says why it does not.
- **Battery charge power** and **Battery discharge power** are never negative; so are **Grid import power** and
  **Grid export power** (disabled by default). Together they are the two-sensor form the Energy dashboard takes.
- An unknown value shows as unknown, never as a guess: a special raw value of a setting is in the attribute
  `special`, an unnamed status bit as `bit_<n>` in `active`.

Entity ids come from the English names and the device name: `sensor.inverter_battery_soc`,
`binary_sensor.inverter_grid`, `event.inverter_grid_event`. A second inverter gets `_2`; rename the device before
you build automations if you prefer other ids.

## Energy dashboard

The counters are kWh, «total increasing», three decimals, shown at most once a minute, integrated from the inverter's power readings on the real
time between readings. They live in Home Assistant's storage, survive restarts and reloads, and never go down
except by the reset action. Each also has a daily counter (`…_today`, disabled by default).

- **A. The inverter is your only meter.** Grid consumption: Grid import energy (and Grid export energy, if the
  inverter feeds back; neither on PI30 and PI18). Home battery: Battery charge energy and Battery discharge energy,
  with the Battery charge power and Battery discharge power sensors and Battery SOC. Solar: PV energy (not on PI30).
  Individual device: Output energy.
- **B. You also have a grid meter and a BMS with its own counters.** Keep them for the grid and the battery and add
  only Output energy as an individual device; adding the inverter's grid or battery counters as well would count
  that energy twice.

To continue a counter from an earlier meter reading (for example after a lost storage file restarted it at 0), use
Home Assistant's own statistics adjustment: Developer tools → Statistics → the counter → adjust a sum.

Check the battery sign once against your BMS: charging must raise Battery charge power. If it is the other way
round, turn on «Invert the sign» on the Battery page. The SMG-II profile uses the inverter's battery power register
by default, the CVTE profile battery voltage × current, because that map calls its power fields low-accuracy, and
PI30 and PI18 battery voltage × current too, the current being the charging minus the discharging current of one
reply.

## Grid and outages

**Grid** is on while the grid voltage is inside the window and its frequency within ±5 Hz of the nominal one.

- The automatic window follows the inverter's AC input range setting: SMG-II APL 90–280 V, UPS 170–280 V,
  GEN 170–280 V; CVTE APP 90–280 V, UPS 170–264 V, GEN 170–264 V. Until the setting has been read, the UPS window is
  used. PI30 and PI18 use one window, 90–280 V, whatever the range, since 120 V and 230 V units speak the same
  protocols. A custom window (50–300 V) is set on the Grid page.
- **UPS brownouts.** Under UPS (and GEN) a brownout of 90–170 V reads as «absent», because the inverter itself
  does not take such grid then. This is deliberate.
- The grid counts as absent after 2 polls in a row without it, and as present again after 30 s of stable grid
  (both adjustable). A gap in the readings (a restart, a lost link) never counts as an outage or a return; an
  outage that spans one carries `uncertain: true`.
- **Grid state since** is the time of the last change.

Outage statistics need no code of ours: a «History stats» helper (Settings → Devices & services → Helpers) over
`binary_sensor.inverter_grid` with the state `off` counts the hours or the number of outages, for example today or
this week. A `restored` event also carries the outage's duration (next section) when the outage began while the
entry was running; after a restart of Home Assistant or a reload of the entry during the outage, `duration_s` is
empty and `uncertain` is true.

## Writes

**Control levels** (Options → Control):

| Level | What may be written |
|---|---|
| Monitor only (default) | nothing; no control entity exists |
| Owner | the main («control tier») settings that are verified on your model |
| Expert | every writable setting of the model, verified or not |

*Verified* means a write of that setting on that model was read back **and** checked on the inverter's display,
by the source the profile names. On the shipped profiles the ANJ-4000W-24V (protocol 1) has seven verified
settings, four of them main ones (output source priority, charger source priority, back-to-grid and back-to-battery
SOC); the ANL-4200T-24L-W and the PI30 and PI18 models have none yet, so all their writable settings need the expert
level. The support matrix lists them all.

**PI30 and PI18.** The expert level offers output source priority, max charge current (PI30 10–90 A, PI18
10–120 A), the AC input range and the display, buzzer (PI30) and restart flags, and on PI18 also charger source
priority and max grid charge current. Never offered, whatever a profile says: battery type, cut-off, bulk and float
voltage, the equalization voltage and starting an equalization, output voltage and frequency, factory reset and the
other commands the protocol documents rate dangerous. PI30 charger source priority and the re-charge and re-discharge
voltages stay read-only in this release ([Known limitations](#known-limitations)).

**Who may write.** An administrator, from the device page or a dashboard (also a script an administrator starts).
A non-administrator user is refused. Automations, and scripts they start, write only with «Allow automations» on,
and only the verified main settings. **Apps (formerly add-ons) count as automations:** an app that calls Home
Assistant through the Supervisor (Node-RED, AppDaemon and others) acts as Home Assistant's own system user, so the
automation rules apply to it. A long-lived access token acts as the person who created it: give an external tool its own
non-administrator user, whose writes are refused, and let Home Assistant automations do the writing.

**How a write works.** The value is checked against the setting's range, your caps, the model's rules (for example
float ≤ bulk voltage), the inverter's mode, the link and the write limits. Then the integration re-reads the
setting's block, checks again on the fresh values, sends one write (on Modbus one register with function 16, the
only write it ever sends there; on PI30 and PI18 one setter command, which the inverter acknowledges or refuses),
and reads the block back until it shows the value or time runs out. Each write ends with exactly one verdict:

| Verdict | Meaning |
|---|---|
| confirmed | the read-back shows the new value |
| skipped | the inverter already had that value; nothing was sent |
| refused | a check failed before anything was sent; the message says which |
| rejected | the inverter refused: a Modbus error, where «read-only» or «bad address» locks the setting, or a PI30/PI18 refusal (NAK), which locks nothing |
| mismatch | the inverter kept another value; the setting is locked |
| unconfirmed | no reply or no read-back in time; the setting is locked |
| cancelled | the request was withdrawn before anything was sent (for example at a reload) |

**Locks.** A locked setting refuses writes until you unlock it: check the value on the inverter display (the
message names the display program), then unlock it under Options → Actions → Unlock a setting, or through the
repair Home Assistant shows for it.

**Limits.** At most one write per setting per minimum interval, and at most the daily number of writes in any 24
hours (Options → Advanced → Write limits); the profile also spaces consecutive writes (5 s on SMG-II, PI30 and
PI18). The charge-voltage and charge-current caps keep values above your battery's limits out of reach.

After a consented raise the device page writes the allowed settings **without asking again**. A dashboard card can
add `confirmation: true` to its action, as the [example dashboard](#dashboard-example) does.

## Events and blueprints

| Event entity | Event types | Attributes | Enabled by default |
|---|---|---|---|
| Grid event | `lost`, `restored` | `lost_at`, `restored_at`, `duration_s`, `uncertain` | yes |
| Fault event | `raised`, `cleared` | `code`, `bit` | yes |
| Warning event | `raised`, `cleared` | `code`, `bit`, `muted` | no |
| Setting change | `confirmed`, `skipped`, `refused`, `rejected`, `mismatch`, `unconfirmed`, `cancelled` | `setting`, `old`, `requested`, `final`, `reason`, `by` | exists while the control level gives control entities |

The first poll after a start sets the baseline and fires nothing. Events are not queued: an automation that is not
loaded yet when an event fires misses it, while the binary sensors still show the state. Setting change names the
person who wrote in the logbook.

Ready-made automations (each uses only entities that are enabled by default; the default texts are Ukrainian,
change them in the form):

| Blueprint | Import |
|---|---|
| The grid went off or came back, with the battery level | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fvilyam%2Fha-hybrid-inverter%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fhybrid_inverter%2Fgrid_outage_notify.yaml) |
| A fault or a warning appeared or cleared | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fvilyam%2Fha-hybrid-inverter%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fhybrid_inverter%2Ffault_notify.yaml) |
| Low battery while the grid is off (40 % and 25 %) | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fvilyam%2Fha-hybrid-inverter%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fhybrid_inverter%2Flow_soc_during_outage.yaml) |
| No link to the inverter for some minutes | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fvilyam%2Fha-hybrid-inverter%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fhybrid_inverter%2Flink_lost_notify.yaml) |

The same links are on Options → Advanced → Notifications.

## Dashboard example

[examples/dashboard.yaml](examples/dashboard.yaml) is a household dashboard with three views: «Пульт» (now),
«Деталі» (charts and details) and «Налаштування» (the main settings, each change behind a confirmation). Its titles
and labels are Ukrainian: change them in the file as you like. Replace the token `INVERTER` with the device part of
your entity ids (`inverter` on an English system), then paste it into a new dashboard: ⋮ → Edit dashboard → ⋮ → Raw
configuration editor. The settings view works once the control level allows those settings. On PI30 and PI18 the
lines that name grid power and grid import energy stay empty, since neither protocol reports grid power (on PI30
PV power and PV energy too), and the settings view's buttons follow SMG-II's options: delete what your inverter
lacks.

## Troubleshooting

**While setting up:**

| Message | What to do |
|---|---|
| The inverter sent no Modbus frame at all | Check the cable against [Hardware](#hardware) (pin 4 never), the speed and the address; some inverters answer only with DTR/RTS asserted. If everything is right, the inverter probably speaks a text protocol such as PI30 or PI18: choose «Cable, PI30 or PI18 text protocol» (for a transparent converter, its `socket://` URL there). If that finds nothing either, [send us the details](#is-your-inverter-not-supported-yet). |
| The inverter sent no PI30 or PI18 answer at all | Check the RS232 cable to the monitoring port (TX and RX swapped is the usual fault) and the speed (2400 8N1); for a `socket://` converter, the speed set on the converter itself; unplug the vendor's Wi-Fi dongle. A Modbus inverter belongs on «Cable, Modbus». |
| The inverter sent no PI30 or PI18 answer at all through its USB port | Check that the cable goes to the inverter's own USB socket and that the device is the inverter's (ID 0665:5161); stop any other program that uses the device. The RS232 monitoring port, on «Cable, PI30 or PI18 text protocol», is the other way in. |
| There is no such port | Choose a port from the list, or check that the USB adapter, or the inverter's own USB cable, is plugged in. |
| The port is busy | Another integration, an app, or a `modbus:` entry in `configuration.yaml` holds the port; free it. |
| No access to the port | The operating system refuses the device; check its permissions. A device plugged in after Home Assistant started (the inverter's own USB port on Home Assistant OS) may need a restart of Home Assistant. |
| The port is already in use with other link settings | Another entry uses this port with another speed or frame format; use the same, or delete the entries on that port first. |
| The port could not be opened / could not connect to host:port | Check the adapter, or the converter's power, network address and port; a converter URL on the text cable must accept a connection (most serve one client at a time). |
| The port opened, but the inverter stopped answering | Check the cable, the speed and, on Modbus, the address; for a converter, its transparent mode. |
| The answer is garbled | Another speed, RS232 and RS485 mixed up, the wrong converter mode (Modbus TCP versus transparent), on the text cable a cable that sends back what it receives, or on the inverter's own USB port another program that uses the device. |
| The device refused the request with error code N | On a Modbus device, codes 4–6: the inverter could not serve the request just then (a failure, a long operation or busy); try again in a minute. Another code: probably a model this version does not support, or the wrong address. Code 1 on the text cable or the inverter's USB port: the inverter refused one of the identity queries; report it in a [new inverter issue](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=new_inverter.yml). |
| The inverter answered, but not with an identity this version knows | Check the link first. If it is fine, the model is probably not supported yet ([send us the details](#is-your-inverter-not-supported-yet)), or the inverter has no serial number programmed. |
| The address could not be read | Type a converter address as `socket://name:port`. |
| Unknown error | Details are in the log (Settings → System → Logs). |

**Repairs** (Settings → System → Repairs):

| Repair | What to do |
|---|---|
| The inverter does not answer (more than 10 minutes) | Check that it is on, the cable and the link settings; if the port, address or connection changed, use Reconfigure. |
| No connection to the inverter / the port is gone / the port is busy | Check the adapter or the converter; choose the new port with Reconfigure; free a busy port. |
| The inverter answers, but its model cannot be read | Usually another device answers on this connection (on Modbus, a wrong address); check with Reconfigure. |
| Another inverter is on this connection | Replaced: delete the entry and add the new inverter. Cable moved or address changed: Reconfigure. The original is back: the repair clears itself. |
| The inverter model is not verified on hardware / is not supported | Send the developers what the repair lists ([below](#is-your-inverter-not-supported-yet)). |
| «Setting»: locked | Check the setting on the inverter display, then confirm the repair to unlock it. |
| The limit of writes in 24 hours is reached | Wait until the time it names, or raise the limit under Options → Advanced → Write limits. |

**Diagnostics.** Settings → Devices & services → Hybrid Inverter (Local) → ⋮ → Download diagnostics, or the same on
the device page. The file holds the entry, the profile, the link and its last requests, the block states, the
values, the write log, the locks and a fresh raw read of every block: a register block as its registers, a PI30 or
PI18 query as the fields of its reply. A block that got no answer, or a garbled one, is listed under `raw_failed`,
and the rest of the read goes on. The serial number is masked to its last four characters, hosts are hidden, and the
raw read shows the block that holds the serial number as `**REDACTED**`. Debug logs: add
`custom_components.hybrid_inverter: debug` under `logger:` → `logs:`.

## Known limitations

- **Writes on the ANL-4200T-24L-W** are all unverified, so they need the expert level.
- **The CVTE 3KU profile is experimental and read-only**, with the open points listed under
  [Supported inverters](#supported-inverters), the total PV power encoding among them.
- **PI30 and PI18 are not yet verified on hardware by this project.** Every field, value and setter comes from the
  vendor documents and other projects' captures; every write needs the expert level and is read back.
- **PI30 REVO units** answer as PI30, but four of their live fields mean other things: do not trust their battery
  current, battery power and energy, PV current, inverter temperature and output apparent power.
- **PI30 charger source priority is read-only:** some firmware (an LV6548-class table, a 28-field VMII unit) shifts
  its values, and nothing the inverter reports tells such a unit apart, so on such a unit its labels may be shifted
  too.
- **PI18 units that want some requests without a CRC** (reported for EASUN SV and LVX units) answer the live query
  only in part, so they show no live values.
- **On 1–3 kVA PI30 units the inverter temperature** is a raw sensor value, not °C; the entity is disabled by
  default.
- **PI30 and PI18 settings a unit lacks** (a charge current beyond its own list) are refused: rejected, nothing
  locked. PI30 max charge current stops at 90 A. One EASUN PI18 unit is reported to ignore the max grid charge
  current: a write there ends «mismatch» and locks the setting.
- **Parallel and three-phase systems:** the charge currents, and PI18's charger source priority, are written only
  while the inverter reports that it works alone. Their commands address the system's first unit, which may be
  another one than the unit on this connection, so a unit of such a system refuses them («only while the inverter
  works alone»); they still read.
- **A firmware update that changes the number of fields** of a PI30 or PI18 rating reply reads as another inverter;
  choose «Reconfigure» to pin it again. A unit that refuses the serial-number query (QID) cannot be added; the setup
  then says the device refused the request.
- **PI30 and PI18 behind a collector** are a beta within the beta: an AT collector («Wi-Fi Plug Pro») with a text
  inverter is untested, the collector protocol's own bytes reach the inverter ahead of its first query, which a unit
  that keeps bytes until a line end may refuse or ignore, and PI18 replies that come 8–11 s late through a collector
  time out.
- **The inverter's own USB port is a beta within the beta:** not yet verified on hardware; Linux only; on Home
  Assistant OS a device plugged in after Home Assistant started may need a restart; in a container the device must
  be passed through; a device a reboot renumbered needs a «Reconfigure»; and Linux gives the integration no hold of
  its own on the device, so another program on it mixes up the replies ([Hardware](#hardware)).
- **UPS-window brownouts** read as «absent» ([Grid and outages](#grid-and-outages)).
- **The vendor's Wi-Fi collector is beta:** the SmartESS app gets no data while Home Assistant holds the collector,
  and neither of its protocols is yet verified on hardware by this project.
- **DTR/RTS.** Some inverters answer only while the adapter asserts DTR or RTS, and Home Assistant's Modbus
  connection offers no setting for those lines; use an adapter that asserts them, or tie them. The text cable
  raises both when it opens a port of this computer.
- **Diagnostics download only for a loaded entry.** An entry that failed to set up offers no download in the
  interface; that is why an unsupported inverter is «added for diagnostics».
- **Our profile owns the link timing.** If another integration uses the same port or gateway with a longer timeout,
  the effective timeout grows and the write and poll time budgets understate it.
- **Another integration on the same Modbus address** of the same port or gateway can break the protection against
  late replies (the integration keeps the line quiet after a failure only for its own requests).
- **A busy reply (Modbus exception 06).** Home Assistant's Modbus library resends a request answered «busy» for up
  to 60 s inside one call. The resend is safe (06 means nothing was done), but such a request can outlast the time
  budgets: a write can be cut at a reload or a stop and then ends «unconfirmed» with a lock, and the energy counters
  skip the gap. Neither shipped map documents 06; the fix belongs in the Modbus library.
- **Two kinds of write fire no Setting change event:** one ended by an internal error (logged with its traceback, verdict
  «refused» before the write or «unconfirmed» with a lock after it), and one whose verdict arrives while the entry is
  unloading or Home Assistant is stopping. Both are in the write log.
- **A cable moved to another inverter** is noticed at the next poll when a poll failed in between, and at the
  hourly identity check at the latest; until then the other unit's readings, and a write, reach that unit. After a
  reconnect nothing is read into the entities and nothing is written until the identity has been read again.
- **Changing the line settings** (speed, frame format) of a port an entry uses means deleting and re-adding the
  entries on that port.
- **On a Ukrainian system** new entity ids take the translated device name: `sensor.invertor_…`.
- **Energy across outages of the integration.** A gap longer than the poll interval plus the time budgets (about
  20 s at the default 5 s on a serial SMG-II link, 44 s on Modbus TCP, 47 s on the PI30 and PI18 text cable) is
  skipped, not integrated; a power loss of the Home Assistant host can lose up to a minute of energy and a lock
  written in that minute. A lost or damaged storage file restarts the totals at 0, which the statistics read as a new
  meter.
- **Opening a Modbus TCP connection** can take up to 10 s: Home Assistant's Modbus connection opens the socket
  with its library's connect timeout, not with the request timeout. The time budgets allow for it on Modbus TCP, so a
  poll or a write there may take that much longer; the fix (the request timeout for the connect too) belongs in the
  Modbus library. A serial port and RTU over TCP are not affected. The text cable's time budgets allow the same 10 s
  for opening a converter's URL, on a local port too.
- **Residual line risks:** a reconnect done entirely by another program between two of our requests, and a
  converter that delivers a reply later than twice the link timeout.
- **Some option texts follow Home Assistant's own language,** not your profile's: the status list, the consent lists,
  the write log, the write-limit tables and the setting names in repairs are rendered by the integration in the
  language Home Assistant itself is set to.

## Removal

Delete the entry (Settings → Devices & services → Hybrid Inverter (Local) → ⋮ → Delete): its stored energy totals,
locks and write log and its folder of settings exports go with it. Then remove the integration in the Marketplace
(or delete `custom_components/hybrid_inverter/`) and restart Home Assistant. Blueprints and dashboards you imported
stay yours to delete.

## Feedback wanted

This beta needs owners of these inverters most; each report goes into the issue form named in its line.

- **A Voltronic PI30 or PI18 inverter** (Axpert, MPP Solar, EASUN and other rebrands; the setup shows «Voltronic
  Power PI30 · … W», «PI18 · … W» or «Read only»): the diagnostics file, a photo of the ports and the rating label,
  the app name, and a few values compared with the display, the sign of the battery current among them
  ([new inverter issue](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=new_inverter.yml)); and any
  setting you changed at the expert level and checked on the display
  ([setting check](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=setting_check.yml)). Nothing of
  these protocols has met hardware in this project yet, so the first reports decide what works.
- **Another SMG-II model code** (EASUN, PowMr and other rebrands of the platform; the setup shows «Read only» or
  «This model is not supported yet»): the diagnostics file, a photo of the ports and the rating label, the app name,
  and a few values compared with the display. That is what a new model profile is made of
  ([new inverter issue](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=new_inverter.yml)).
- **A CVTE 3KU unit** (reportedly MAXHUB PV9000-48 S6.5, Anern AN-FGI-S6500, ECGSolax ECG-HVM6.5KP-48V and
  others; the setup shows «Not verified on hardware»): the same, and the open points of
  [Supported inverters](#supported-inverters): does Battery charge power rise while the battery charges, is Grid
  power above 0 while the house takes power from the grid, does PV power match the display
  ([new inverter issue](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=new_inverter.yml)).
- **An ANENJI ANL-4200T-24L-W or ANJ-4000W-24V:** a setting you changed at the expert level and compared with
  the display. Only such a check makes a setting verified, and only verified main settings reach the owner level;
  the ANL-4200T-24L-W has none yet
  ([setting check](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=setting_check.yml)).
- **Everyone:** a step of the setup or the options that was unclear, in English or Ukrainian, and bugs, with the
  diagnostics file ([bug report](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=bug_report.yml)).

Code and profiles: [CONTRIBUTING.md](CONTRIBUTING.md).

## Is your inverter not supported yet?

Send three things in a [new inverter issue](https://github.com/vilyam/ha-hybrid-inverter/issues/new?template=new_inverter.yml):

1. **The diagnostics file.** If the setup said «not supported yet», choose «Add for diagnostics only» first; for a
   read-only or experimental entry, download it from the entry (⋮ → Download diagnostics). It holds the identity and
   a raw read of every block, with the serial number masked.
2. **A photo of the communication ports** (and of the rating label, with the serial number covered: the
   diagnostics file masks it, a photo does not).
3. **The name of the app** you use with the inverter (it tells which protocol it speaks).

If the setup found no answer at all, on the Modbus cable and on the text cable, there is no entry and no diagnostics
file: send the photo, the app name and the error text. Contributing a profile yourself:
[CONTRIBUTING.md](CONTRIBUTING.md) and [docs/DEVELOPING.md](docs/DEVELOPING.md) §4.11: a model of a known map is one
JSON file and a fixture.

## Other ways into Home Assistant

Other projects reach the same inverters; which one suits you depends on how the inverter is connected and what you
want from it.

- **SMG-II class.** If yours still has its stock Wi-Fi collector (SmartESS, SmartValue, DESSMonitor) and you would
  rather not run a cable, **EyeBond Local** (`groove-max/ha-eybond-local` on GitHub) reads and controls the inverter
  through that collector, and has a PI30 driver too; [Svitgrid](https://svitgrid.app/) connects the same collector,
  or sensors you already have, to its phone app (it needs a Svitgrid account). **DESS Monitor Local**
  (`Antoxa1081/home-assistant-dess-monitor-local`, with an Anenji-focused fork
  `jul-ienfr/home-assistant-dess-monitor-local`) reads SMG-II over TCP or the collector and also speaks the PI30 and
  PI18 text protocols. An ESP32 with **esphome-smg-ii** (`syssi/esphome-smg-ii`), or one in place of the stock
  collector (`MultiMote/esphome-anenji-4200`), is the do-it-yourself way.
- **Voltronic PI30 and PI18.** `astraliens/home-assistant-inverter-xpert-king`, a HACS integration, reads and writes
  PI30 units of the Axpert King family through an RS232-to-TCP gateway; `ArnyminerZ/ha-axpert-inverter` reads PI30
  and sets the AC input range through the inverter's own USB port;
  **mpp-solar** (`jblance/mpp-solar`), the library with the largest command table for these protocols, runs beside
  Home Assistant and publishes through MQTT; ESPHome's own `pipsolar` component and **esphome-pipsolar**
  (`syssi/esphome-pipsolar`, PI30 and PI18) run on an ESP board at the inverter.
- **Other vendors.** If you own a SolaX, Growatt, Sofar, Solis, SRNE, AlphaESS or another inverter that
  [SolaX Inverter Modbus](https://homeassistant-solax-modbus.readthedocs.io/) covers, use it: it is mature, with
  plugins for many vendors and a large community. It adds vendors as Python plugins; this integration adds them as
  data.

**Pick this integration** when you want Home Assistant itself to talk to the inverter, with no extra board, MQTT broker
or cloud in between: a cable to the computer that runs Home Assistant (to a Voltronic inverter's own USB port too,
beta), a network converter, an ESPHome serial proxy, or the stock collector (beta). It writes only behind consent, reads
each write back, and locks a setting after a failed write; it is made for blackouts (grid events, energy counters that
cope with gaps) and speaks English and Ukrainian. On Modbus it has no Modbus library of its own: it uses Home
Assistant's shared Modbus connection, so other integrations built on that connection can share a port or a gateway with
it. RS232 itself is not the point: Modbus RTU over RS232 or RS485, through a built-in port or a USB adapter, is the same
protocol to the software.

## Licence and attributions

Apache License 2.0 ([LICENSE](LICENSE)). The protocol facts of the profiles and engines come, in our own words, from
the sources named in [NOTICE](NOTICE) and in each profile's `sources`; no code or text of them is included, apart
from the test responses of jblance/mpp-solar (MIT) that the PI30 and PI18 tests quote. Brand icons are drawn by
`tools/gen_brand_icons.py`; no vendor logo is used.

## FAQ

**Why can't `modbus.write_register` reach my inverter?** Home Assistant's `modbus` actions address the hubs of a
`modbus:` section in `configuration.yaml`, not the shared connections integrations open, so they bypass nothing
here. Write through the control entities: their checks, verification and limits apply.

**Why is a household script started by a non-administrator refused?** A script runs as the person who starts it,
and only administrators may write. For a household button, let an automation do the write (automations run without
a user): turn on «Allow automations», then for example trigger an automation from an `input_button` helper that
calls `select.select_option` on a verified main setting. The write limits still apply.

**I connected solar panels after the setup.** Enable PV power and PV energy on the device page, and unmute the
weak-sun warning under Options → Advanced → Warnings.

**I have no solar panels, but «Solar panels connected» stayed ticked.** Disable PV power and PV energy on the device
page, and mute the weak-sun warning under Options → Advanced → Warnings.

**Can the vendor's Wi-Fi dongle stay plugged in?** No: it uses the same port and is a second master on the line.

**Does it need the internet?** No. Everything runs locally.

**How often is the inverter read?** Live values every 5 s, the status words every 15 s (SMG-II, PI30 and PI18; on
CVTE they come with the live values), the settings every 60 s and the identity every hour (adjustable under
Options → Advanced → Polling, except the status and identity periods, which belong to the profile).
