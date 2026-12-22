# SPAN Panel Integration for Home Assistant

[Home Assistant](https://www.home-assistant.io/) Integration for [SPAN Panel](https://www.span.io/panel), a smart electrical panel that provides circuit-level
monitoring and control of your home's electrical system.

[![Marketplace](https://img.shields.io/badge/Home%20Assistant-Marketplace-41BDF5.svg)](https://www.home-assistant.io/integrations/marketplace)
[![GitHub Release](https://img.shields.io/github/release/SpanPanel/span.svg?style=flat-square)](https://github.com/SpanPanel/span/releases)
[![GitHub Activity](https://img.shields.io/github/commit-activity/y/SpanPanel/span.svg?style=flat-square)](https://github.com/SpanPanel/span/commits)
[![License](https://img.shields.io/github/license/SpanPanel/span.svg?style=flat-square)](LICENSE)

[![Python](https://img.shields.io/badge/python-3.14.3%2B-blue.svg)](https://www.python.org/downloads/)
[![Ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![Mypy](https://img.shields.io/badge/mypy-checked-blue)](http://mypy-lang.org/)
[![prettier](https://img.shields.io/badge/code_style-prettier-ff69b4.svg)](https://github.com/prettier/prettier)
[![prek](https://img.shields.io/badge/prek-enabled-brightgreen)](https://github.com/j178/prek)

The software is provided as-is with no warranty or guarantee of performance or suitability to your particular setting.

**IMPORTANT:** This integration controls real electrical equipment. Circuit switches open and close physical relays. The GFE override button changes how the
panel manages load shedding during power outages. These actions carry the same consequences as operating the panel manually — because they are. Automations can
execute these actions without user presence; design them with the same care you would apply to any unattended electrical control. This integration is not a
safety device and must not be relied upon for life-safety applications. Use this software at your own risk. If you cannot accept that risk, do not use this
software. See [LICENSE](LICENSE) for the full warranty disclaimer.

The SPAN Client documentation has warnings regarding the use of the API (the API used by this integration) which should be heeded just as if you were using that
API directly:

> An API client that attempts to implement its own load-shedding decisions, grid-state detection, or other critical automation is operating outside the scope of
> what SPAN API was designed and engineered for. Such use is entirely at the client developer's and homeowner's own risk and may void the SPAN Panel Limited
> Warranty. See the SPAN API Scope & Responsibility Model in the [SPAN API documentation](https://github.com/spanio/SPAN-API-Client-Docs).

This integration provides sensors and controls for understanding an installation's power consumption, energy usage, and controlling user-manageable panel
circuits.

The integration includes a built-in dashboard accessible from the Home Assistant sidebar, providing real-time circuit-level power visualization, current
monitoring with configurable alerts, and circuit settings for relays and load shedding. See [Frontend Dashboard](frontend.md) for details. You can optionally
use the [span-card](https://github.com/SpanPanel/span-card) Lovelace card for visualization and switch control.

The [SPAN Panel PanelBench](https://github.com/SpanPanel/panelbench) HA App lets you clone your panel's circuit layout for testing, or model an upgrade to
evaluate firmware or integration changes in a sandbox before applying them to your real panel.

This integration communicates with the SPAN Panel over your local network using SPAN's official
[Electrification Bus (eBus)](https://github.com/spanio/SPAN-API-Client-Docs) framework — an open, multi-vendor integration standard for home energy
infrastructure. eBus uses the [Homie Convention](https://homieiot.github.io/) for MQTT topics and messages, with the panel's built-in MQTT broker delivering
real-time state updates without polling.

## Prerequisites

- [Home Assistant](https://www.home-assistant.io/) 2026.11 or later, whose built-in [Marketplace](https://www.home-assistant.io/integrations/marketplace)
  installs this integration
- SPAN Panel firmware newer than spanos2
- Panel passphrase (found via the SPAN app) **or** physical access to the panel door; a panel that registers by passphrase only needs the passphrase

## Installation

1. As an administrator, go to `Settings` > `Marketplace`. The first time you open it, read and accept its warning about community content
2. Search for "SpanPanel", the GitHub organization this integration's repository belongs to, and open the SPAN Panel integration it finds
3. Select `Install`, check the version, and select `Install` again
4. If Home Assistant needs a restart, a repair under `Settings` > `System` > `Repairs` says so and can restart it for you
5. Continue in the setup page that opens after the install, or go to `Settings` > `Devices & Services`, click `+ Add Integration` and search for "Span"
6. Pick your panel from the discovered list, or enter its IP address or `.local` name (both shown in the mobile app)
7. The integration detects the panel as v2 and presents an authentication choice:
   - **Enter Panel Passphrase** — type the passphrase found in the SPAN mobile app under On-premise settings
   - **Proof of Proximity** — open and close the panel door 3 times, then click Submit

   A panel that registers by passphrase only skips the choice and asks for the passphrase. If the panel is limiting registration attempts, setup says how long
   to wait before trying again.

8. Choose your entity ID naming pattern (see [Entity Naming Pattern](#entity-naming-pattern))
9. Optionally adjust the snapshot update interval — 0 is real-time, up to 15 seconds based on CPU

If you encounter issues, restore from your backup or check the [troubleshooting section](#troubleshooting) below.

## Configuration Options

### Snapshot Update Interval

Controls how often the integration rebuilds the panel snapshot from incoming MQTT data. The SPAN panel publishes high-frequency MQTT messages (~100/second), but
each individual message is a cheap dictionary write. The expensive operation — rebuilding the full snapshot and dispatching entity updates — is rate-limited by
this timer.

- **Default:** 1 second
- **Range:** 0–15 seconds
- **Set to 0** for no debounce (every MQTT message triggers a snapshot rebuild)
- **Increase on low-power hardware** (e.g., Raspberry Pi) to reduce CPU usage

Configure via `Settings` > `Devices & Services` > `SPAN Panel` > `Configure` > `General Options`.

### Entity Naming Pattern

The naming pattern, chosen during initial setup, decides the entity ID a new circuit entity is created with. It also decides the suffix in the name of a
charger's device and of an additional solar inverter's or battery's: the feeding circuit's name under circuit names, and the charger's serial number or the
feeding circuit's breaker position under circuit numbers (see [EVSE Device Naming](entities.md#evse-device-naming)). A battery no circuit feeds is named by its
model in either. The names of a circuit's own device and its entities follow the SPAN app either way.

1. **Circuit names** (Recommended for new installations)

   - Example: `sensor.span_panel_kitchen_outlets_power`
   - Home Assistant builds each new entity's ID from the panel's name, the circuit's name and what the entity measures
   - More intuitive for automations and scripts

2. **Circuit numbers**

   - Example: `sensor.span_panel_circuit_15_power`, or `sensor.span_panel_circuit_30_32_power` for a two-pole breaker
   - The integration builds each new entity's ID from its breaker's position in place of the circuit's name, so the ID does not depend on what the circuit is
     called when the entity is created

In either mode, an entity ID changes only when you accept a **Recreate entity IDs** offer, which is the ID Home Assistant builds from the panel's name, the name
of the circuit's device and what the entity measures:

- After a circuit is renamed in the SPAN app, Recreate offers an ID with the new name.
- With circuit numbers, Recreate offers the ID the circuit would have under circuit names, such as `sensor.span_panel_kitchen_outlets_power` for
  `sensor.span_panel_circuit_15_power`, which matches the displayed name. The circuit-number ID stays unless you accept, and entities created later still get
  circuit-number IDs.

### Energy Dip Compensation

SPAN panels occasionally report lower energy readings for cumulative energy sensors after firmware updates or resets. Home Assistant's statistics engine
interprets a drop of more than a tenth as a counter reset and adds the lower reading to the energy dashboard as new energy, creating a spike. A smaller drop is
recorded as negative energy.

When enabled, the integration automatically detects these dips and maintains a cumulative offset per sensor so Home Assistant sees a monotonically increasing
value.

- **Default:** ON
- **Threshold:** 1.0 Wh minimum to avoid false triggers from float precision noise
- **Disabling:** Clears all accumulated offsets (starts fresh if re-enabled)

If lifetime energy totals suddenly drop to zero, as they can while the panel restarts, the integration treats the panel as offline until the totals return.

A dip is compensated as soon as it is seen, but not believed straight away. A counter reset is permanent — the counter restarts low and counts up from there —
so a reading that drops and then returns to where it was is a transport artifact rather than a reset, and its offset is taken back. The offset stays provisional
until a later reading disproves it (the counter comes back) or the dip settles, a few readings after it is corroborated (the counter climbs from the new, lower
base).

**The persistent notification lists a dip once it settles**, because the offset can be taken back and a notification cannot. A dip that is disproved is not
listed: the sensor was compensated the whole time and needs no attention. Later dips join the list until you dismiss it.

**Diagnostic attributes** (visible when compensation is active):

| Attribute        | Description                                   |
| ---------------- | --------------------------------------------- |
| `energy_offset`  | Cumulative Wh compensation applied (when > 0) |
| `last_dip_delta` | Size of the most recent dip in Wh             |

Configure via `Settings` > `Devices & Services` > `SPAN Panel` > `Configure` > `General Options`.

### Customizing Entity Precision

The power sensors report with the exact precision from the SPAN panel, which may be more decimal places than you need. By default, sensors display with
precision 2 (e.g., `0.00`), except battery percentage which uses precision 0 (e.g., `39`).

You can change the display precision for any entity via `Settings` > `Devices & Services` > `Entities` tab. Find the entity, click on it, click the gear wheel,
and select your preferred precision from the "Display Precision" menu.

## Entity Reference

**[See the Entity Reference](entities.md)** for the sensors, binary sensors and controls the integration creates, and the terms they use.

## Security

**The integration cannot enforce much on its own.** Anything holding the eBus broker password — including another integration in the same Home Assistant process
— talks to the panel directly, outside Home Assistant's permission model.

**What pinning the panel's certificate authority implies**:

- A **listener** cannot read your passphrase or the credentials the panel returns for it.
- A device **actively in the path at that first fetch** can answer with an authority of its own and read both. Pinning alone cannot detect this (see deployment
  recommendations).

Comparing the fingerprint against another source closes the second case. It is in diagnostics under `panel_ca`, and in the log of the setup that pinned it — at
`INFO` from the config flow, at `WARNING` for an entry pinned on upgrade. After the first pin, any change stops the integration and raises a repair — see
Troubleshooting.

| Situation                                           | What happens                                                                                                                                                                                                                                                                                                  |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Setting up by hostname                              | Verified throughout. A domain joins the certificate's SAN only after you authenticate; everything before that runs against an address the certificate already names.                                                                                                                                          |
| Panel announces a new address, or you re-add it     | An announcement moves the entry only once its current address stops answering for the panel, so a panel on both Ethernet and Wi-Fi stays where it is. Either way, the entry moves only if the candidate serves a certificate its own anchor validates. Otherwise the move is refused and logged at `WARNING`. |
| The panel really has moved                          | Use **Reconfigure**. A host that does not chain is refused, one that does not answer is reported unreachable — move it to an **FQDN** (the panel regenerates its certificate around that name) or the panel's **`.local` name** (already covered). A bare new IP the certificate does not name is refused.    |
| The entry has no anchor, or a stored one won't load | **Reauthenticate** acquires one before either sign-in method is offered.                                                                                                                                                                                                                                      |

### Restricting who can operate the panel

Four options in **Settings → Devices & Services → Span Panel → Configure**. Each is enforced where commands are published rather than only at the entity, so a
refusal holds however the command arrived. While **Who may operate the panel** is `Nobody`, the form hides the other three, and each keeps its value for when
you choose who may operate the panel again.

| Option                                     | Default                               | What it refuses                                                                                                                                                                                                                                 | What it does not do                                                                                                        |
| ------------------------------------------ | ------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| **Who may operate the panel**              | Administrators only                   | `Administrators only` refuses circuit switches, priority selects, the GFE override, EVSE limits and locks, and adopted controls from non-admin users. `Nobody` also stops those entities and the control lock's switch being created.           | Neither touches sensors. Neither reaches an automation, which runs with no user at all — pair it with the next option.     |
| **Allow control without a logged-in user** | Off                                   | While off, refuses every command with no user attached: all automations, and any script or integration an automation calls. A script a person runs keeps that person's user and is unaffected. Turn it on if your automations operate circuits. | It cannot tell a well-behaved automation from a runaway one — only that neither has a user.                                |
| **Control lock auto-relock**               | Off, and no switch exists             | A switch that, while armed, refuses every control command. Anyone can arm it; only a logged-in administrator can disarm it. `0` holds the disarm until someone re-arms; any other value re-arms after that many minutes.                        | It is not a password. It defends against misclicks and runaway automations, which is what a local control can actually do. |
| **Relay debounce**                         | 2 seconds; `0` turns the debounce off | A second command to the same circuit's relay inside the window. Refused rather than queued.                                                                                                                                                     | It is per circuit, so an automation cycling many circuits still gets through.                                              |

**Current monitoring has its own rule, whichever option is chosen.** Changing its settings, thresholds or copied ratings, or sending a test notification, takes
a Home Assistant administrator or an automation; a script a person runs carries that person's user. Any user can read monitoring's settings and status.

**What none of this defends against.** These options constrain only callers arriving through Home Assistant. Anything already holding the broker credential — a
second Home Assistant instance, a script you wrote, a malicious custom integration reading it out of this process's memory — publishes to the panel directly;
see [Recommended deployment](#recommended-deployment), where network topology and a locked enclosure are the real boundary.

**Choosing `Nobody` is reversible.** The control entities stop being created and read as unavailable, but their registry entries, names, areas and
customizations are kept, so turning the option back on restores exactly the entities you had. The control lock comes back armed or disarmed as you left it, with
any auto-relock still due at the same moment, and armed if Home Assistant no longer holds its last state. The shipped SPAN Panel card and dashboard offer no
breaker switch or priority while `Nobody` is chosen, and other dashboards show those entities unavailable. For a user who may not operate the panel — anyone but
an administrator while `Administrators only` is chosen, or an account whose Home Assistant permissions allow control of none of its relay and priority controls
— the card and dashboard show those controls disabled.

### The record of what was commanded

Every control command fires a `span_panel_control_command` event and appears in the logbook, whether it succeeded, was refused, or did not reach the panel. When
there is no user — an automation — the originating automation or script is named instead, so an unattended write is attributed to _what_ rather than left blank.
Every command is also logged at `INFO`.

Commands report one of four outcomes, or a refusal, and the distinctions matter:

| Outcome       | Meaning                                                                                  |
| ------------- | ---------------------------------------------------------------------------------------- |
| `confirmed`   | The panel reported the value you asked for.                                              |
| `accepted`    | The broker acknowledged the message and the panel did not report a change.               |
| `unconfirmed` | Nothing came back within the deadline. **Not an error** — see the troubleshooting entry. |
| `failed`      | The command was not handed to the broker and will not be delivered.                      |
| `refused:…`   | This integration refused it, for the named reason.                                       |

### Rotating panel credentials

This asks the panel to replace its passphrase, which is currently also the password for the connection the integration uses, stores the new broker password, and
reloads. Access tokens the panel has already issued, including the integration's, are not revoked. Run it after a contractor visit, a suspected exposure, or
anything else that put someone in front of your panel.

```yaml
action: span_panel.rotate_credentials
data: {}
```

**Run it yourself, from the interface, and save the new passphrase.** Only a Home Assistant administrator can, and an automation or script cannot. The new panel
passphrase is shown only in the action's response: the integration does not store it. With more than one panel, set the **Config entry** field to say which —
the action refuses to guess.

**Anything else talking to your panel stops until you set it up again.** A second Home Assistant, a script, third-party tooling: each has to be given the new
password before it reconnects. This integration handles itself: the broker may not accept the new password as soon as the panel returns it, so the integration
keeps retrying with the new password for about a minute.

**A refused rotation leaves the panel and the integration as they were, so fix the cause and run it again.** If the panel rejects the integration's sign-in, or
says its access token has reduced privileges, reauthenticate it with the panel passphrase first. If a repair about the panel's certificate is open, resolve that
first — a new password is sent only over a connection that can be verified.

**If the panel does not report the outcome, assume the passphrase may have changed.** Run the action again: its response gives you a passphrase you know. It
works whether or not the integration is loaded, because the panel does not revoke the integration's access token. If the panel refuses that rotation,
reauthenticate the integration, using proof of proximity if the old passphrase is no longer accepted, or the passphrase shown in the SPAN app on a panel that
registers by passphrase only.

**If the response says `reconnected: false`, save the passphrase, then rotate again.** The integration has stored the new password, but the broker was still
refusing it after about a minute. Run the action again, even though the integration is not loaded: the integration uses the newly returned password, and the
passphrase in that response is the one to keep. As a last resort, restart the panel.

### Recommended deployment

The panel credential is a single all-or-nothing secret, and anyone standing at the panel can mint a fresh one with three presses of the door switch, except on a
panel that registers by passphrase only. Network topology and physical control of the panel are the real boundary; everything above is defense in depth behind
it.

- **Put the panel on a trusted VLAN**, with default-deny between VLANs, and allow only the Home Assistant host to reach it. Open `tcp/443` (REST), `tcp/8883`
  (MQTTS) and `tcp/80` (the plaintext certificate-authority fetch, and REST too until the entry pins), and deny `tcp/9001` and `tcp/9002` unless you are
  actively using the SPAN Home on-premise UI.
- **Use the IP address or an FQDN, and the `.local` name only** if you have an mDNS repeater like Avahi. The panel's IP is already in its certificate SAN, and
  for an FQDN the integration registers it so the panel adds it.
- **Secure the panel enclosure**, because, on a panel that offers proof of proximity, the three-press bypass hands full credentials to anyone who can open the
  door — the equivalent of a printed root password. This matters more than the software controls on this page.
- **Put dashboard-only household members in Home Assistant's read-only group.** Home Assistant's default user policy grants every non-admin user control of
  every entity, which includes this integration's circuit switches and priority selects.
- **Encrypt your Home Assistant backups.** An unencrypted backup contains `.storage/core.config_entries`, and the panel credentials in it are in plaintext.
- **Enable multi-factor authentication on Home Assistant** and do not expose its API directly to the Internet. A compromised Home Assistant administrator
  account is a compromised panel. Consider the use of Tailscale, a free and secure mesh network service, if you need to reach Home Assistant from your own
  devices over the Internet.
- **A proxy may forward traffic, but must not answer for the panel.** One that passes the traffic through untouched as raw TCP works normally, as long as Home
  Assistant still reaches the panel by a name the certificate covers: its IP address, its `.local` name, or a domain set through **Reconfigure**. Point that
  name at the proxy in DNS rather than entering the proxy's own address, which is refused.

## WebSocket API

The integration provides a `span_panel/panel_topology` WebSocket command that returns the full physical layout of a panel in a single call — circuits with their
breaker slot positions, entity IDs grouped by role, and sub-devices (BESS, MID, EVSE, PV) with their entities, and for each solar device the inverter it
describes and the circuit reading that is its power. Any logged-in user can call it.

See [WebSocket API Reference](websocket-api.md) for the full schema, response format, and usage examples.

## Troubleshooting

| Issue                                                                        | Symptoms                                                                                                                                                                                                                                            | Resolution                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ---------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Energy Dashboard spikes after firmware updates**                           | Huge energy-consumption spikes after panel firmware updates; charts showing untracked values that dwarf normal usage; negative energy values in statistics. Caused by the panel reporting decreased values on otherwise `TOTAL_INCREASING` sensors. | **Prevention:** enable [Energy Dip Compensation](#energy-dip-compensation) in General Options (on by default). **Fix existing spikes:** in **Developer Tools → Statistics**, search for the affected sensor (e.g. `sensor.span_panel_main_meter_consumed_energy`) and use **Adjust sum** to correct the errant entry. The integration also posts a persistent notification when a compensated dip on any energy sensor settles (see [Energy Dip Compensation](#energy-dip-compensation)). **If a spike appeared while compensation was on:** check `energy_offset` on your energy sensors in **Developer Tools → States**. An offset that appeared with the spike and is about as large as the circuit's whole lifetime total is usually compensation for a reset that never happened, most often booked by 2.4.0 or earlier. The integration cannot tell it from a genuine one afterwards, so updating does not remove it. Toggling Energy Dip Compensation off discards the offsets of every energy sensor on that panel. Each sensor then drops by its offset, which Home Assistant can count as a meter reset and record as another spike, so check the statistics again after toggling. The spikes already in statistics still need **Adjust sum** either way. |
| **High CPU usage**                                                           | Elevated CPU on low-power hardware (e.g. Raspberry Pi). The integration rebuilds a full panel snapshot from MQTT messages at a configurable interval (default 1 s).                                                                                 | Increase **Snapshot Update Interval** in **General Options**. 10–15 s is recommended for resource-constrained systems. Setting it to 0 disables debouncing and rebuilds on every MQTT message — not recommended.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| **A replaced battery or EV charger appears as a new device**                 | After a battery or an EV charger's Drive is replaced, Home Assistant shows a new device whose entity IDs may end in `_2`, and the old device stays with its entities unavailable.                                                                   | The panel reported the replacement as a different device, so the integration treats it as a new device and its history starts fresh. Where the panel reports a replacement in the old unit's place, the existing device carries on with the new unit's details instead. Once you no longer need the old device's history, delete it in **Settings → Devices & Services → Span Panel**; you can then rename the new entities to the old entity IDs. The **Battery** device can be deleted once the panel no longer reports the battery it shows, its Battery Power with it; the site's battery flow stays on the panel's device as Battery Power Flow.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Door sensor unknown**                                                      | The SPAN API returns UNKNOWN if the cabinet door has not been operated recently. This is a defect in the SPAN API.                                                                                                                                  | The integration shows the sensor as unknown until a proper value arrives. Opening or closing the door publishes the correct state. The door is classified as a tamper sensor (`Detected` / `Clear`) to differentiate it from a normal entry door.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **No switch on a circuit**                                                   | A circuit has no switch entity exposed in Home Assistant.                                                                                                                                                                                           | The panel does not let you control the circuit, so no switch is created. That is the case for circuits set in the SPAN App as "Always on Circuits"; for a remote CT, which has no breaker; and, on panel firmware r202639 or later, for the Commissioned PV System and Commissioned Backup System circuits. A solar or EV charger circuit is treated like any other: it has a switch and a priority select where the panel lets you control it. A circuit set to never back up keeps its switch but has no priority select.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| **Reinstalling to change the entity ID style gives back the old entity IDs** | The naming style is chosen at install and cannot be changed from the options, so reinstalling looks like the way to switch. It is not: every entity returns with the entity ID it had before.                                                       | Home Assistant remembers a removed entity for **30 days**, keyed on its unique ID, and restores that record's entity ID — along with its name, area, labels and icon — as soon as an entity with the same unique ID appears again. This integration's unique IDs do not change with the naming style, so the remembered ID wins over the one the new style asks for. Either clear the leftover registry entries between removing and reinstalling, or wait out the 30 days and let Home Assistant discard them. A tool such as [ha-registry-clean](https://github.com/LegoTypes/ha-registry-clean) can do the clearing; it is a separate project, not part of this integration. Clearing also discards the names, areas and labels you had assigned.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| **Setup fails after downgrading the integration**                            | After installing an older release, the SPAN Panel config entry fails to set up and Home Assistant reports an unsupported configuration version.                                                                                                     | An older release refuses to load a config entry that a newer release migrated. Reinstall the newer release, or restore a backup taken before the upgrade.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **"SPAN Panel certificate authority changed" repair**                        | The integration has stopped connecting and a repair reports two fingerprints: the one it pinned and the one the panel now advertises. Entities are unavailable.                                                                                     | The panel is presenting a different certificate authority than the one you accepted at setup. Two things look identical from here and only you can tell them apart: a firmware upgrade or a factory reset rotates the authority legitimately, and so does a device on your network standing in for your panel. **If you know why it changed**, open the repair, compare the new fingerprint, and accept it — that re-pins and reconnects. **If nothing should have changed**, do not accept. Check what else is on the panel's network segment first. The integration leaves reconnecting and re-pinning to you, deliberately: retrying would mean waiting to succeed against whatever is answering.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| **A circuit re-commissioned in the SPAN App has the wrong controls**         | A circuit whose configuration changed in the SPAN App — made controllable, locked, or set to never back up — seems to have the wrong controls.                                                                                                      | This corrects itself: when the panel changes which controls a circuit allows, the integration reloads on its own and creates or removes that circuit's Breaker switch and priority select to match. A removed control returns with its entity ID, name and area when the panel offers it again. If a control still looks wrong, reload the integration (**Settings → Devices & Services → Span Panel → ⋮ → Reload**).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **"SPAN Panel hardware not validated with this release" repair**             | Setup has stopped with a repair naming the panel's hardware version and model, and no entities are created for that panel.                                                                                                                          | This release has not been validated with that panel hardware, so it does not set the panel up; a MAIN 32 is set up whatever its hardware version.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **"SPAN panel firmware needs an update" repair**                             | The panel does not load, and a repair says it is on spanos2 firmware; its entities are unavailable.                                                                                                                                                 | spanos2 firmware publishes the older flat eBus schema, which this integration does not support. Update the panel's firmware. Home Assistant keeps retrying in the background, so the panel reconnects on its own once updated and the repair clears. If the update also changed the panel's certificate authority, it reconnects once you act on the **"SPAN Panel certificate authority changed"** repair above, and this repair stays until you do.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **The Adopted tab is missing from the dashboard**                            | The dashboard offers By Activity, By Area and Monitoring, but neither **Adopted** nor **By Panel**.                                                                                                                                                 | The panel dropdown at the top of the dashboard is on **Favorites**, which merges every configured panel into one workspace rather than being a panel itself, so the tabs that only mean something for a single panel are not offered there. Switch the dropdown to a panel and both come back; the selection is remembered per browser. Adopted is also administrator-only.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| **A control reports `unconfirmed`**                                          | The logbook or the `span_panel_control_command` event says a command was `unconfirmed`. Nothing appears broken.                                                                                                                                     | **This is not an error.** It means the panel took the command and did not report a change within the deadline, usually because there was no change to report — the relay was already open, the priority was already that value. It is also indistinguishable from a silent rejection by the panel, because SPAN's firmware sends no reason code; the integration reports what it observed rather than guessing. The two outcomes that do mean something went wrong are `failed`, which means the command was not sent, and `refused:…`, which means this integration refused it and names why.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

### Constant high-current alerts on a tandem or multi-load breaker

**Symptom:** on a MAIN 32, a circuit raises current alerts again and again. In the SPAN app its rating reads as two values, such as "20-20A" or "20-30A", while
the integration shows one, such as "20A".

**Cause:** a MAIN 32 publishes a multi-load breaker as one circuit, with one current reading and only its first breaker's rating, so current monitoring compares
the current of both breakers against one.

**Fix:** for a tandem in one space, copy the second rating the SPAN app shows into the Monitoring tab's Rating column or the circuit's side panel, logged in as
a Home Assistant administrator. For a quad or tandem-quad across two spaces, the dashboard recommends turning monitoring off instead, which takes an
administrator too. See [Tandem and Multi-Load Breakers](tandems.md) for examples and details.

### Debug logging

To collect debug logs, use **Enable debug logging** on the integration's page (**Settings → Devices & Services → Span Panel**), which covers this integration
and `span_panel_api`. Do not enable debug logging for the `homie` logger: it logs every value the panel publishes, including its postal code and Wi-Fi network
name, and a log attached to an issue would publish them.

### Diagnostics

**Download diagnostics** on the integration's page includes the panel's device tree, every device and property it publishes, with serial numbers, device ids and
site details masked. The panel's own serial number is masked throughout the download. Circuit names are replaced by the breaker spaces each circuit occupies,
such as `Circuit 14-16`, and in a circuit's entity ID any other text you chose reads `masked`. The entry's title and the panel's name in Home Assistant are
kept, so check those before you post a download. A battery's or a charger's serial number is masked wherever else the download names that device, including in
its entities' unique IDs. It also lists the ratings you copied from the SPAN app for each circuit, with the spaces they were copied for and whether they apply,
are waiting on a value the panel has not sent yet, or are kept without being applied on a circuit across two spaces, and any the integration removed that a
notification reported and you have not yet dismissed.

## Development

See [Developer Documentation](developer.md) for setup instructions, prerequisites, and tooling.

## License

This integration is published under the MIT license.

## Attribution and Contributions

This repository is set up as part of an organization so a single committer is not the weak link. The repository is a fork in a long line of SPAN forks that may
or may not be stable (from newer to older):

- SpanPanel/span (current GitHub organization, current repository, currently listed in the Home Assistant Marketplace)
- cayossarian/span
- haext/span
- gdgib/span
- thetoothpick/span-hacs
- wez/span-hacs
- galak/span-hacs

Additional contributors:

- pavandave
- sargonas
- NickBorgersOnLowSecurityNode

## Issues

If you have a problem with the integration, feel free to [open an issue](https://github.com/SpanPanel/span/issues), but please know that issues regarding your
network, SPAN configuration, or home electrical system are outside of our purview.

For those motivated, please consider offering suggestions for improvement in the discussions or opening a
[pull request](https://github.com/SpanPanel/span/pulls). We're generally very happy to have a starting point when making a change.
