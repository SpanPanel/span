# Entity Reference

[Back to the README](README.md)

The sensors, binary sensors and controls the SPAN Panel integration creates, and the terms they use. Installation, options and troubleshooting are in the
[README](README.md).

## Entity Types

| Type                                | Sections                                                                                                                                                                                                                                                                                  |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [Panel](#panel)                     | [Sensors](#panel-level-sensors) · [Diagnostic Sensors](#panel-diagnostic-sensors) · [Shed Forecast](#shed-forecast-sensors) · [Power Control System](#power-control-system-sensors) · [Power Flow](#power-flow-sensors) · [Binary Sensors](#binary-sensors) · [Controls](#panel-controls) |
| [Circuits](#circuits)               | [Sensors](#circuit-level-sensors-per-circuit) · [Shared Meter or Relay](#circuits-that-share-a-meter-or-relay) · [Remote Current Transformers](#remote-current-transformers) · [Controls](#circuit-controls-per-user-controllable-circuit)                                                |
| [Battery](#battery)                 | [Battery Device](#bess-sub-device-conditional) · [Microgrid Interconnect Device](#microgrid-interconnect-device) · [BESS & Grid Management](#bess--grid-management)                                                                                                                       |
| [Solar](#solar)                     | [PV Metadata Sensors](#pv-metadata-sensors-on-the-solar-sub-device)                                                                                                                                                                                                                       |
| [EV Chargers](#ev-chargers)         | [EVSE Entities](#evse-ev-charger-entities)                                                                                                                                                                                                                                                |
| [Adopted Devices](#adopted-devices) | [Adopted Devices and Readings](#adopted-devices-and-readings) · [The Adopted Tab](#the-adopted-tab)                                                                                                                                                                                       |

---

## Key Terms

The following terms appear throughout this document and in the integration's sensors:

- **Grid-forming entity (GFE)** — The power source that sets the voltage and frequency reference for the home. When the utility grid is up, it is the GFE. When
  islanded on battery, the battery inverter becomes the GFE.
- **Islanded** — The home is electrically disconnected from the utility grid and running on its own power source, typically battery. Circuits may be shed to
  conserve battery life.
- **Microgrid** — When the home is islanded, the battery inverter creates a small, self-contained electrical grid for the home. This local grid functions
  independently of the utility — the inverter generates AC power at the correct voltage and frequency, and the home's circuits run on it just as they would on
  utility power.
- **Microgrid Interconnect Device (MID)** — A switch, part of or alongside the battery system, that disconnects the home from the utility grid during an outage.
  While open, the panel's sensors can only see the home side.
- **Shedding** — Automatically turning off lower-priority circuits to conserve battery during an outage, based on each circuit's configured shed priority.

## Panel

### Panel-Level Sensors

| Sensor                       | Device Class | Unit | Notes                                                                                                                          |
| ---------------------------- | ------------ | ---- | ------------------------------------------------------------------------------------------------------------------------------ |
| Current Power                | Power        | W    | Total panel power (grid import/export)                                                                                         |
| Feed Through Power           | Power        | W    | Feedthrough (non-breaker) power. Off by default                                                                                |
| Main Meter Produced Energy   | Energy       | Wh   | Grid energy exported                                                                                                           |
| Main Meter Consumed Energy   | Energy       | Wh   | Grid energy imported                                                                                                           |
| Main Meter Net Energy        | Energy       | Wh   | Consumed minus produced. Off by default                                                                                        |
| Feed Through Produced Energy | Energy       | Wh   | Feedthrough energy exported. Off by default                                                                                    |
| Feed Through Consumed Energy | Energy       | Wh   | Feedthrough energy imported. Off by default                                                                                    |
| Feed Through Net Energy      | Energy       | Wh   | Feedthrough net energy. Off by default                                                                                         |
| DSM State                    | —            | —    | dsm_on_grid (grid connected), dsm_off_grid (islanded), unknown. Derived from multiple eBus signals. Diagnostic, off by default |
| Current Run Config           | —            | —    | panel_on_grid (grid connected), panel_off_grid (islanded on PV/generator), panel_backup (islanded on battery), unknown         |
| Grid Forming Entity          | —            | —    | GRID, BATTERY, PV, GENERATOR, NONE, UNKNOWN. See [Grid Forming Entity](#grid-forming-entity)                                   |
| Main Relay State             | —            | —    | closed (power flowing), open (disconnected), unknown                                                                           |
| Vendor Cloud                 | —            | —    | CONNECTED, UNCONNECTED, UNKNOWN. Diagnostic, off by default                                                                    |
| Software Version             | —            | —    | Firmware version string                                                                                                        |
| Frequency                    | Frequency    | Hz   | Line frequency. Only where the panel publishes it                                                                              |

### Power Sensor Attributes

Applies to Current Power, Feed Through Power, Battery Power, PV Power, Battery Power Flow, PV Power Flow, Grid Power, and Site Power sensors.

| Attribute  | Type   | Notes                                                             |
| ---------- | ------ | ----------------------------------------------------------------- |
| `voltage`  | number | Nominal panel voltage (240)                                       |
| `amperage` | number | Calculated current (power / voltage); null while power is unknown |

**Current Power** carries three more, because whether it reads grid flow depends on the wiring:

| Attribute             | Type    | Notes                                                                                                                      |
| --------------------- | ------- | -------------------------------------------------------------------------------------------------------------------------- |
| `at_service_entrance` | boolean | Whether this panel's upstream lugs are where the utility actually connects                                                 |
| `fed_by_device_type`  | string  | What feeds this panel: `bess` for a battery, `distribution-enclosure` for another panel. Only where the panel publishes it |
| `service_rating`      | number  | The utility service's rating, in amperes. Only where the panel publishes it                                                |

Current Power reads the upstream lugs. That is grid flow when those lugs are the utility connection point, which is the ordinary case. Put a battery between the
utility and your main lugs, or feed this panel from another panel, and the same reading becomes **this panel's** supply while **Grid Power** stays the
whole-site figure — so the two legitimately disagree. When `at_service_entrance` is `false`, use Grid Power for site-level grid import and export.
`fed_by_device_type` names what sits ahead of the lugs: `bess` for a battery, `distribution-enclosure` for another panel.

**Feed Through Power** carries one more:

| Attribute    | Type   | Notes                                                                                                                        |
| ------------ | ------ | ---------------------------------------------------------------------------------------------------------------------------- |
| `feeds_role` | string | What the feedthrough lugs supply, such as `LOADS`, or `UNUSED` where nothing is connected. Only where the panel publishes it |

### Panel Energy Sensor Attributes

Applies to Main Meter and Feed Through energy sensors.

| Attribute | Type   | Notes                       |
| --------- | ------ | --------------------------- |
| `voltage` | number | Nominal panel voltage (240) |

### Panel Diagnostic Sensors

| Sensor                     | Device Class | Unit | Notes                                                                                                  |
| -------------------------- | ------------ | ---- | ------------------------------------------------------------------------------------------------------ |
| L1 Voltage                 | Voltage      | V    | L1 leg actual voltage                                                                                  |
| L2 Voltage                 | Voltage      | V    | L2 leg actual voltage                                                                                  |
| Upstream L1 Current        | Current      | A    | Upstream lugs L1 current. Off by default                                                               |
| Upstream L2 Current        | Current      | A    | Upstream lugs L2 current. Off by default                                                               |
| Downstream L1 Current      | Current      | A    | Downstream lugs L1 current. Off by default — see below                                                 |
| Downstream L2 Current      | Current      | A    | Downstream lugs L2 current. Off by default — see below                                                 |
| Main Breaker Rating        | —            | A    | Main breaker amperage. Off by default                                                                  |
| Busbar Current             | Current      | A    | Busbar current. Only where the panel publishes it                                                      |
| Upstream Protection Rating | —            | A    | Rating of the protection ahead of the upstream lugs. Off by default. Only where the panel publishes it |

L1/L2 Voltage and Main Breaker Rating are off by default; enable them from the panel's device page if you want them.

Current monitoring judges the mains against the panel's **mains rating**: its main breaker, or on a panel with no main breaker the Upstream Protection Rating.
Current Power's `service_rating` attribute describes the utility service rather than the protection that limits this panel, so monitoring does not judge against
it.

**The three Feedthrough sensors and the two Downstream current sensors are off by default.** The eBus specification's maintainer has documented that the panel's
feedthrough (downstream lugs) figures cannot be relied on: the energy registers can decrease or go negative, the power reading is inverted relative to every
other terminal, and the downstream currents report the **upstream** service conductors.

### Software Version Sensor Attributes

| Attribute            | Type   | Notes                                                                                                                                 |
| -------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------- |
| `panel_size`         | int    | Total breaker spaces (e.g., 32, 40)                                                                                                   |
| `data_model_version` | string | The eBus data model version the panel's firmware follows; worth including when you report an issue. Only where the panel publishes it |

### Grid Forming Entity Sensor Attributes

| Attribute             | Type   | Notes                                                                                                                                      |
| --------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `grid_forming_device` | string | Name of the device forming the grid (e.g., `Battery`), where the panel names one. Omitted while the grid forms, and on a panel with no MID |

The sensor's state says which kind of source forms the grid; this attribute says which device it is, using the name the panel gives that device.

### Shed Forecast Sensors

Created only when your panel publishes the `shed-forecast` capability, and only for the estimates it actually publishes.

| Sensor                | Device Class | Unit | Notes                                                            |
| --------------------- | ------------ | ---- | ---------------------------------------------------------------- |
| Time to Priority Shed | Duration     | min  | Estimated time before the next priority tier of circuits is shed |
| Backup Time Remaining | Duration     | min  | Estimated time before every sheddable circuit is shed (off-grid) |

#### Shed Forecast Sensor Attributes

Present only when the panel publishes them.

| Attribute                           | Type   | On                    | Notes                                                  |
| ----------------------------------- | ------ | --------------------- | ------------------------------------------------------ |
| `full_charge_time_to_priority_shed` | int    | Time to Priority Shed | The same estimate assuming the battery starts full     |
| `full_charge_total_time_remaining`  | int    | Backup Time Remaining | The same estimate assuming the battery starts full     |
| `forecast_confidence`               | string | both                  | The panel's own assessment: `LOW`, `MEDIUM`, or `HIGH` |

### Power Control System Sensors

Created only when your panel publishes the `pcs` capability, and created whether or not the PCS is switched on — a PCS reporting a limit of 0 A is reporting a
state, not an absence.

| Sensor             | Device Class | Unit | Notes                                                                                                                      |
| ------------------ | ------------ | ---- | -------------------------------------------------------------------------------------------------------------------------- |
| Import Limit       | Current      | A    | The limit actually being enforced: the most restrictive active constraint (diagnostic)                                     |
| Binding Constraint | Enum         | —    | Which constraint sets that limit: Firm Service Rating, Grid Envelope, Voltage Support, Off-Grid, Requested, Operator, None |

#### Power Control System Sensor Attributes

On **Import Limit**, and present only when the panel publishes them. These are the inputs the panel reconciled to produce the enforced limit above.

| Attribute                | Type   | Notes                                                           |
| ------------------------ | ------ | --------------------------------------------------------------- |
| `pcs_enabled`            | bool   | Whether the panel's PCS is enabled at all                       |
| `feed_import_limit`      | float  | The Firm Service Rating: the commissioned, always-on floor (A)  |
| `operator_import_limit`  | float  | A cap imposed by a fleet or aggregator operator (A)             |
| `off_grid_import_limit`  | float  | The import cap while islanded (A)                               |
| `requested_import_limit` | float  | A voluntary limit requested by the owner or installer (A)       |
| `<name>_enablement`      | string | Per limit: `UNSPECIFIED`, `UNCONFIGURED`, `DISABLED`, `ENABLED` |
| `<name>_active`          | bool   | Per limit: whether that constraint is currently enforcing       |

### Power Flow Sensors

| Sensor             | Device Class | Unit | Notes                                                                                                                          |
| ------------------ | ------------ | ---- | ------------------------------------------------------------------------------------------------------------------------------ |
| Grid Power         | Power        | W    | Grid power flow                                                                                                                |
| Site Power         | Power        | W    | Total site power (grid + PV + battery)                                                                                         |
| Battery Power Flow | Power        | W    | The site's battery charge/discharge (**+discharging, −charging**). Only when the panel has a battery                           |
| PV Power Flow      | Power        | W    | The site's PV generation (+producing). Only when the panel reports solar, by the Solar device's **When it appears** test below |

These are on the panel's device. Battery Power, on the Battery device, and PV Power, on the Solar device, read the circuit that feeds their battery or inverter
where one does, and these flows otherwise.

Grid Power, Site Power, Battery Power Flow and PV Power Flow read unknown until the panel publishes them, and every power sensor reads unknown while the panel
is offline. They read 0 W only when the panel reports 0 W, so an automation or template that uses them needs to handle unknown.

### Binary Sensors

| Sensor          | Device Class | Notes                                                                                                                                        |
| --------------- | ------------ | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Door State      | Tamper       | Panel door open/closed                                                                                                                       |
| Ethernet Link   | Connectivity | Wired network status                                                                                                                         |
| Wi-Fi Link      | Connectivity | Wireless network status                                                                                                                      |
| Panel Status    | Connectivity | Overall panel online/offline                                                                                                                 |
| Grid Islandable | —            | Whether the panel can island from the grid. Off on a panel with no MID — see [Microgrid Interconnect Device](#microgrid-interconnect-device) |
| PCS Active      | Running      | Whether the Power Control System is limiting import right now. Only when the panel runs one                                                  |
| PV Panel Link   | Connectivity | Whether the panel can reach the solar inverter. Only when the feeding circuit reports it                                                     |

### Wi-Fi Link Binary Sensor Attributes

| Attribute   | Type   | Notes                                                                  |
| ----------- | ------ | ---------------------------------------------------------------------- |
| `wifi_ssid` | string | Network this link is to. Present only when the panel publishes an SSID |

### Panel Controls

| Entity                       | Type   | Notes                                                             |
| ---------------------------- | ------ | ----------------------------------------------------------------- |
| GFE Override: Grid Connected | Button | Tell the panel the grid is up when BESS communication interrupted |

## Circuits

### Circuit-Level Sensors (per circuit)

Each circuit is a device of its own under the panel's device. It holds the sensors below and, on a user-controllable circuit, the
[circuit controls](#circuit-controls-per-user-controllable-circuit). The circuit that feeds a charger is the exception: its sensors are on the
[charger's device](#evse-device-naming). A circuit's device takes the circuit's name from the SPAN app, and
[Entity Naming Pattern](README.md#entity-naming-pattern) describes how its entities' IDs are built.

| Sensor          | Device Class | Unit | Notes                                                                                         |
| --------------- | ------------ | ---- | --------------------------------------------------------------------------------------------- |
| Power           | Power        | W    | Instantaneous circuit power (+producing for PV and solar-role circuits, +consuming otherwise) |
| Produced Energy | Energy       | Wh   | Cumulative energy produced                                                                    |
| Consumed Energy | Energy       | Wh   | Cumulative energy consumed                                                                    |
| Net Energy      | Energy       | Wh   | Net energy (sign depends on what the circuit feeds — PV and solar-role circuits invert)       |
| Current         | Current      | A    | Measured circuit current. Only when panel reports `current_a`                                 |
| Breaker Rating  | —            | A    | Circuit breaker amperage (diagnostic, off by default). Only when reported                     |

### Circuit Power Sensor Attributes

| Attribute              | Type   | Notes                                                                                                                                                                                    |
| ---------------------- | ------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tabs`                 | string | Breaker slot position(s)                                                                                                                                                                 |
| `voltage`              | number | The nominal voltage the circuit declares, otherwise 120 for a one-pole circuit or 240 for a two-pole one. Present where either is known                                                  |
| `always_on`            | bool   | Whether the circuit's relay is locked on. Present only where the circuit has a relay                                                                                                     |
| `relay_state`          | string | OPEN / CLOSED / UNKNOWN. Present only where the circuit has a relay                                                                                                                      |
| `relay_requester`      | string | Who requested relay state. Present only where the circuit has a relay                                                                                                                    |
| `shed_priority`        | string | API value: NEVER / SOC_THRESHOLD / OFF_GRID / UNKNOWN. Present only where the circuit's relay is controllable: a relay locked on stays on, whatever priority the panel stores for it     |
| `is_sheddable`         | bool   | Whether circuit can be shed. Present only where the circuit has a relay                                                                                                                  |
| `pcs_managed`          | bool   | Whether the panel's Power Control System manages this circuit. Present only when the circuit reports it and its relay is controllable                                                    |
| `pcs_priority`         | int    | This circuit's shed order under an active import limit — distinct from `shed_priority`, which is the backup tier. Present only when the circuit reports it and its relay is controllable |
| `protection_functions` | list   | The protections the circuit's breaker provides: OVERCURRENT, SHORT_CIRCUIT, GROUND_FAULT, ARC_FAULT. Present only where the breaker lists them                                           |
| `tags`                 | list   | The kinds of load the circuit serves, such as HEAT_STRIP or OVEN. Present only where the circuit publishes them                                                                          |
| `locations`            | list   | Where in the home the circuit's loads are, such as BEDROOM or KITCHEN. Present only where the circuit publishes them                                                                     |
| `dedicated`            | bool   | Whether the circuit serves a single appliance. Present only where the circuit publishes it                                                                                               |
| `poles`                | int    | The breaker's pole count: 1 for a 120 V circuit, 2 for a 240 V one. Present only where the circuit publishes it                                                                          |
| `connection_point`     | string | BRANCH for a circuit on one of the panel's own breakers, MONITORED for one the panel only measures. Present only where the circuit publishes it                                          |
| `meter_shared_with`    | list   | Names of the other circuits measured by this circuit's meter. Present only where the circuit declares the list                                                                           |
| `relay_shared_with`    | list   | Names of the other circuits switched by this circuit's relay. Present only where the circuit declares the list                                                                           |

### Circuit Energy Sensor Attributes

| Attribute | Type   | Notes                                                                                                                                   |
| --------- | ------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| `tabs`    | string | Breaker slot position(s)                                                                                                                |
| `voltage` | number | The nominal voltage the circuit declares, otherwise 120 for a one-pole circuit or 240 for a two-pole one. Present where either is known |

### Circuits That Share a Meter or Relay

Some circuits share one meter or one relay, as the breakers of a tandem, quad or tandem-quad do on SPAN panels other than the MAIN 32. Each keeps its own
entities and names the circuits it shares with in `meter_shared_with` and `relay_shared_with`, which also appear on its Breaker switch. Circuits that share a
meter report that one meter's readings, so their power and energy should not be added together. See [Tandem and Multi-Load Breakers](tandems.md) for how the
panel view and current monitoring treat them, and for the MAIN 32.

### Remote Current Transformers

A remote current transformer (CT) the panel reads appears as **Remote CT** followed by its number, with Power, Produced Energy, Consumed Energy and Net Energy
sensors, and Current where the panel reports it. Its Power is positive for power flowing into the panel. It has no breaker, so those sensors are all it has: a
Breaker switch, a Circuit Priority select, current monitoring, and the relay and shed attributes of a Power sensor come with a breaker. The panel view draws it
outside the breaker grid.

### Circuit Controls (per user-controllable circuit)

| Entity           | Type   | Notes                                             |
| ---------------- | ------ | ------------------------------------------------- |
| Breaker          | Switch | On/off relay control                              |
| Circuit Priority | Select | Controls when the circuit is shed during off-grid |

## Battery

### BESS Sub-Device (conditional)

When a Battery Energy Storage System (BESS) is commissioned, the integration creates a separate BESS sub-device linked to the panel via `via_device`. The BESS
device uses manufacturer, model, serial number, and software version from battery metadata as device info attributes.

- **More than one battery:** each additional battery gets its own **Battery** device, named after the circuit that feeds it, else its model, else a number. Each
  Battery device stays with its battery, keeping its entity IDs and history. A battery that reports its own meter has Meter Power; one that does not, fed by a
  circuit, has Battery Power from that circuit, and keeps it beside Meter Power if its meter starts reporting later.

#### BESS Sensors

| Sensor              | Device Class   | Unit | Notes                                                                                                                                                 |
| ------------------- | -------------- | ---- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Battery Level       | Battery        | %    | State of energy as percentage                                                                                                                         |
| Battery Power       | Power          | W    | The battery's charge/discharge (**+discharging, −charging**), from the circuit that feeds it, else the panel's battery flow                           |
| Meter Power         | Power          | W    | The BESS's own meter (**+discharging, −charging**), agreeing with Battery Power                                                                       |
| Communication State | —              | —    | The BESS's report of its own link health (diagnostic, disabled by default)                                                                            |
| BESS Vendor         | —              | —    | Battery system vendor (diagnostic)                                                                                                                    |
| BESS Model          | —              | —    | Battery system model (diagnostic)                                                                                                                     |
| BESS Part Number    | —              | —    | Battery system part number (diagnostic, **off by default**)                                                                                           |
| BESS Serial Number  | —              | —    | Battery system serial number (diagnostic)                                                                                                             |
| BESS Firmware       | —              | —    | Battery system firmware (diagnostic)                                                                                                                  |
| Nameplate Capacity  | Energy Storage | kWh  | Rated battery capacity. Its `unit_count` attribute gives the number of battery modules where the panel publishes one (diagnostic, **off by default**) |
| Stored Energy       | Energy Storage | kWh  | Current stored energy (diagnostic)                                                                                                                    |

#### BESS Binary Sensors

| Sensor         | Device Class | Notes                                                                                                                   |
| -------------- | ------------ | ----------------------------------------------------------------------------------------------------------------------- |
| BESS Connected | Connectivity | Whether the panel can communicate with the BESS, whether it is connected ahead of the panel or wired to a breaker in it |

### Microgrid Interconnect Device

Your panel publishes its Microgrid Interconnect Device — the switch that disconnects your home from the utility during an outage — as a device of its own,
linked to the panel. It appears automatically where the panel reports one.

| Sensor     | Device Class | Unit | Notes                                                                      |
| ---------- | ------------ | ---- | -------------------------------------------------------------------------- |
| Grid State | Enum         | —    | Health of the utility supply itself: `up`, `down`, `degraded` or `unknown` |

**Grid State** is not **DSM Grid State**, which is whether **your home** is islanded: the grid can be down while your home runs happily off the battery.

**A panel with no battery has no MID.** The specification makes backup capability structural — having a MID is what says a panel can island — so **Grid
Islandable** reads `Off` and **Grid Forming Entity** reads `Grid` rather than either going unavailable.

`DSM Grid State` reads the islanding state the MID senses, or your GFE override while the panel is acting on one.

### BESS & Grid Management

This section explains how the SPAN panel manages power sources and load shedding when a Battery Energy Storage System (BESS) is installed, and what the
integration can and cannot tell you about grid status.

#### Grid Forming Entity

The Grid Forming Entity (GFE) sensor identifies which power source provides the voltage and frequency reference for the home — not which source is producing the
most watts. When GFE is Grid, the utility grid sets the reference and circuits are not shed, even if 100% of consumption comes from solar. When GFE is Battery,
the battery inverter is the reference and circuits are shed based on each circuit's configured shed priority.

| GFE Value | Meaning                                                           |
| --------- | ----------------------------------------------------------------- |
| GRID      | Panel is grid-connected (includes generator power, see deep dive) |
| BATTERY   | Panel is islanded, running on battery                             |
| PV        | Panel is islanded, running on solar (future)                      |
| GENERATOR | Panel is islanded, running on generator (future)                  |
| NONE      | Panel is islanded with no power source                            |
| UNKNOWN   | State not yet determined or fault condition                       |

When a BESS is installed, the panel relies on the BESS to determine whether the grid is online and to set the GFE accordingly. If BESS communication is lost
while the panel is islanded, the GFE value becomes stale — it may show Battery when the grid has actually been restored, causing unnecessary shedding to
continue.

**On a panel with no battery, GFE is Grid.** The panel publishes this value on the Microgrid Interconnect Device, which is part of a battery system, so a panel
without one does not publish it, and the value follows by elimination: Battery needs a BESS (which brings a MID), PV forms a grid only through a grid-forming
inverter (which is a MID), and None would mean a panel supplying nothing, which could not report it. That leaves a generator, which SPAN, having no generator
interface, treats as the grid.

#### What the Panel Can Detect

**Grid loss** — The panel independently detects grid loss via its own voltage monitoring, even if BESS communication is already lost. The MID is still closed at
this point, so the panel's sensors see the real voltage drop and respond immediately.

**Grid restoration while islanded** — Not detectable by the panel. While the MID is open, the panel's sensors are on the home side and measure only
battery-supplied power. Grid restoration on the utility side of the open MID is invisible to any panel-side measurement. This is a physical limitation, not a
software gap. A utility-side sensor — such as a current clamp (e.g., Emporia Vue), ATS/MTS contact closure, or any device that can see the grid side of the MID
— integrated into Home Assistant as a binary sensor can provide this signal.

#### DSM State Sensor

The integration's `DSM State` sensor combines multiple panel signals to provide defense-in-depth for grid status detection. It corroborates the Grid Forming
Entity with BESS grid state and power measurements, which adds confidence during transient inconsistencies and detects some edge cases — for example, when BESS
communication is lost while on-grid and the grid subsequently drops, the panel self-corrects via voltage detection and the corroborating signals confirm it.

However, when the panel is islanded and the MID is open, all of the panel's signals measure the home side, so only an external signal (a utility-side sensor) or
manual confirmation via the GFE Override button can establish that the grid is back.

#### GFE Override Button

The **GFE Override: Grid Connected** button tells the panel that the grid is back and shedding can stop. When the BESS restores communication, it automatically
reclaims control and the override is superseded — no manual undo is needed.

The button is available only while the panel is not already on grid and the battery's **Communication State** is anything other than OK, which is when the panel
accepts the override. On firmware that does not publish that state, it is available unless **BESS Connected** is on.

**Risk asymmetry** — Telling the panel to shed (conservative direction) is low-risk; worst case is unnecessary circuit disruption. Telling the panel the grid is
back when it is not means unmanaged battery drain and reduced runtime, which could affect critical equipment. Use the override button only with confidence that
the grid has actually been restored — via a utility-side sensor or manual confirmation.

**WARNING** — Do _not_ automate the GFE override button based on `DSM State` — it inherits the same MID blind spot described above and will read `dsm_off_grid`
even after the grid is restored. Manual confirmation or an external sensor is required before pressing the button.

For a detailed discussion of failure scenarios, the MID topology, generator and non-integrated BESS behavior, and `/set` risk analysis, see
[BESS & Grid Management Deep Dive](bess-grid-management.md).

## Solar

### PV Metadata Sensors (on the Solar sub-device)

A panel that reports solar gets a **Solar** device holding PV Power, PV Panel Link, and the sensors below.

| Sensor                | Device Class | Unit | Notes                                                                                                                                                                                             |
| --------------------- | ------------ | ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| PV Vendor             | —            | —    | PV inverter vendor (e.g., "Enphase", "Other")                                                                                                                                                     |
| PV Product            | —            | —    | PV inverter product (e.g., "IQ8+")                                                                                                                                                                |
| PV Nameplate Capacity | —            | W    | DC array size recorded at installation; informational, never a limit. Its `unit_count` attribute gives the number of units, such as microinverters, where the panel publishes one. Off by default |

- **When it appears:** the panel reports a PV power reading (0 W counts), a solar inverter, or, on panels other than MAIN 32, a circuit marked as a solar feed.
- **More than one inverter:** each additional inverter gets a **Solar Inverter** device, named after the circuit that feeds it where one does, with its own PV
  Vendor, PV Product and PV Nameplate Capacity, and PV Panel Link where the panel reports one. The Solar device's sensors describe the first inverter the
  integration found, or all inverters together when the panel cannot tell them apart, such as behind a Tesla Gateway.
- **PV Power** (+producing) is the power of the circuit that feeds the inverter the Solar device describes. Where no circuit feeds it, or the device describes
  all inverters together, it is the panel's solar total, as PV Power Flow is.
- **Inverter power:** each Solar Inverter device that a circuit feeds has PV Power, the power of that circuit. An inverter upstream of the panel counts toward
  PV Power Flow only.
- **Solar circuits:** a circuit marked as a solar feed reports its Power and Net Energy as generation.
- **Solar without an inverter**, such as solar DC-coupled into a battery: PV Power still reports it, and PV Vendor, PV Product and PV Nameplate Capacity are
  unknown.

**Deprecated:**

| Sensor         | Reason                                                                                                                   |
| -------------- | ------------------------------------------------------------------------------------------------------------------------ |
| DSM Grid State | Deprecated — still available, but users should rely on`DSM State` as `DSM Grid State` may be removed in a future version |

## EV Chargers

### EVSE (EV Charger) Entities

Created when a SPAN Drive or other EVSE is commissioned on the panel. Each EVSE appears as a separate sub-device linked to the panel via `via_device`. Vendor,
product, serial number, and software version are surfaced as device info attributes — not separate entities.

#### EVSE Device Naming

The EVSE device name includes the panel device name prefix. A display suffix differentiates multiple chargers on the same panel:

- **Circuit names** (`USE_CIRCUIT_NUMBERS=False`): suffix is the fed circuit's panel name (e.g., "Garage")
- **Circuit numbers** (`USE_CIRCUIT_NUMBERS=True`): suffix is the EVSE serial number (e.g., "SN-EVSE-001")
- **No suffix available**: the display suffix is omitted (no empty parentheses)

| Naming Mode     | Example Device Name                   | Example Entity ID                                         |
| --------------- | ------------------------------------- | --------------------------------------------------------- |
| Circuit names   | `Main House SPAN Drive (Garage)`      | `sensor.main_house_span_drive_garage_charger_status`      |
| Circuit numbers | `Main House SPAN Drive (SN-EVSE-001)` | `sensor.main_house_span_drive_sn_evse_001_charger_status` |
| No suffix       | `Main House SPAN Drive`               | `sensor.main_house_span_drive_charger_status`             |

The circuit that feeds a charger has its sensors shown on the charger's device. Their entity IDs name the charger alone —
`sensor.main_house_span_drive_garage_power` — matching the charger's other sensors. A feed sensor you already have keeps its current id until you press
**Recreate entity IDs**, which offers the charger-named one.

#### EVSE Sensors (per charger)

| Sensor             | Device Class | Unit | Notes                                                                            |
| ------------------ | ------------ | ---- | -------------------------------------------------------------------------------- |
| Charger Status     | Enum         | —    | OCPP-based states: AVAILABLE, PREPARING, CHARGING, SUSPENDED_EV, etc. Translated |
| Advertised Current | Current      | A    | Amps offered to the vehicle. Not created where the charger does not declare it   |
| Lock State         | Enum         | —    | LOCKED, UNLOCKED, UNKNOWN. Translated                                            |
| Part Number        | —            | —    | Charger part number (diagnostic, **off by default**)                             |

#### EVSE Binary Sensors (per charger)

| Sensor          | Device Class     | Notes                                                                                            |
| --------------- | ---------------- | ------------------------------------------------------------------------------------------------ |
| Charging        | Battery Charging | ON when status is CHARGING                                                                       |
| EV Connected    | Plug             | ON when status is PREPARING, CHARGING, SUSPENDED\_\*, or FINISHING — a vehicle is plugged in     |
| EVSE Panel Link | Connectivity     | Whether the panel can reach the charger. A different fact from EV Connected, and it can disagree |

**EVSE Panel Link is not EV Connected.** EV Connected is what the charger says about the cable in front of it; EVSE Panel Link is what the panel says about
whether it can reach the charger at all. A charger part-way through a session behind a lost link reports a plugged-in vehicle and a dead link at the same time.
EVSE Panel Link is a diagnostic and appears only where the circuit feeding that charger publishes the link record.

#### EVSE Controls (per charger)

| Control                   | Platform | Unit | Notes                                                                                   |
| ------------------------- | -------- | ---- | --------------------------------------------------------------------------------------- |
| EVSE Charge Current Limit | Number   | A    | The charge-current ceiling you can lower. Bounded by the installer-commissioned maximum |
| EVSE Lock                 | Lock     | —    | Locks and unlocks the charger. Only where the panel lets the charger be locked          |

The maximum is read from the panel: it is the current the charger was commissioned for. Where the charger declares the range its limit accepts, the control
offers only that range, so it offers nothing below the charger's minimum. The control is created only where the panel declares the limit settable, and reports
unavailable while the panel has not published the commissioned maximum that bounds it. A change the panel has acknowledged but not yet applied appears as a
`charge_current_limit_target` attribute while the state stays the limit the charger is still enforcing.

#### EVSE Device Info Attributes

| Attribute        | Source             |
| ---------------- | ------------------ |
| Manufacturer     | `vendor-name`      |
| Model            | `product-name`     |
| Serial Number    | `serial-number`    |
| Software Version | `software-version` |

## Adopted Devices

### Adopted Devices and Readings

The eBus schema is vendor-extensible, so your panel can publish a device type this integration has not modeled. Rather than ignoring it, the integration gives
it a card of its own hanging off the panel, carrying whatever identity it publishes, with its readings as entities beneath it.

Everything adopted arrives **disabled** and **filed under Diagnostics until you promote it** from the dashboard [Adopted tab](#the-adopted-tab); the new-entity
notification names the device so you can find it. A property the device accepts writes to becomes a control rather than a reading — a `boolean` becomes a
switch, an enumeration becomes a select, a number becomes a number entity — and those arrive switched off too.

Three things worth knowing before you build on one:

- **An adopted entity enters long-term statistics only when you say it should.** Adopted entities arrive with no statistics class, because the correct one is
  not published on the wire. You are welcome to supply it in the [Adopted tab](#the-adopted-tab).
- **A new property on a device this integration already models is adopted too**, but as a reading on that device's existing card rather than as a device of its
  own.
- **The delete button hides a reading that is still adopted until the next reload, and clears out one that is not:**

  - Delete a reading that is still adopted — your panel still publishes it and it has not been modeled since — and it comes back, switched off, at the next
    reload, carrying whatever you curated for it. Curation is keyed on the wire address rather than on the entity, so it survives deleting the entity. To
    suppress the entity, leave it switched off.
  - Delete one after your panel has stopped publishing it, or after it has been modeled properly, and it stays gone, since only a reading that is still adopted
    is recreated.

**These entities are permanent in id, not in identity.** If one of these readings is later modeled properly (delivered as an official part of the integration),
that entity is a new entity with its own id and its own history — the adopted one is not renamed into it. The adopted one stops updating and is left behind
until you delete it. That is why a vendor reading you have come to depend on is worth raising in an issue: being modeled is what turns it into something with a
real name, a proper category and statistics out of the box.

### The Adopted Tab

The integration will not guess what an adopted reading means. The built-in dashboard has an **Adopted** tab where you can tell the integration about the
reading.

A row that arrived as a control rather than a reading — a switch, a select or a number box — offers prominence alone, because a device class and a statistics
class both describe a value being read.

You are only offered choices your panel's own declaration allows. A statistics class is offered only on a reading whose declared datatype is numeric; the device
classes listed are the ones that fit both what the panel says the reading is and the unit it publishes, so a class that expects a number is listed only for a
numeric reading, and the unit itself stays whatever the publisher sends.

**Saving reloads the integration**, and setting or clearing a statistics class asks you to confirm before it does.

Two consequences are what that confirmation is about:

- **`total_increasing` tells Home Assistant the reading is a meter that only counts up.** The recorder treats a drop of more than a tenth as the meter being
  reset and starts a new cycle, so choosing it for a reading that legitimately falls will manufacture consumption that did not happen. Choose it only for a
  genuine lifetime total.
- **Removing a statistics class stops statistics, and Home Assistant will say so.** If an entity already has statistics and then loses its statistics class,
  Home Assistant raises a repair notice against it — a warning rather than something with a fix button — and stops compiling new statistics for it. The
  statistics already collected are kept, and the notice clears by itself if you put a statistics class back.

---

[Back to the README](README.md)
