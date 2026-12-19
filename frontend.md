# Frontend Dashboard

[Back to the README](README.md)

The SPAN Panel integration includes a built-in frontend dashboard accessible from the Home Assistant sidebar. The dashboard provides real-time visualization of
your panel's electrical activity, circuit-level monitoring configuration, and integration settings — all without requiring a separate Lovelace card.

## Enabling the Dashboard

The dashboard is enabled via the integration's configuration options:

1. Go to `Settings` > `Devices & Services` > `SPAN Panel` > `Configure` > `General Options`
2. Check **Show Dashboard in Sidebar** to add a sidebar entry
3. Optionally check **Admin Users Only** to restrict access to administrator accounts; it appears only while **Show Dashboard in Sidebar** is checked, and keeps
   its value while the sidebar entry is off

![Configuration Options](images/config_flow.png)

## Panel View

The Panel tab displays your SPAN panel layout with real-time circuit-level power graphs. Each circuit card shows:

- **Breaker rating** and **current power draw** in the card header
- **Circuit priority icons** indicating always-on, never-shed, SoC threshold, or off-grid shed behavior
- **Historical power or current graph** with configurable time horizon globally or per circuit
- **Switch control** for user-controllable circuits (via the safety slider in the card header)

The top banner summarizes panel-level metrics: site power, grid state, upstream/downstream current, and solar production. A firmware version badge and legend
for circuit priority icons are displayed alongside.

Use the **Enable Switches** toggle in the banner to globally enable or disable circuit switch controls.

![Panel Dashboard](images/frontend.png)

## List Views — By Activity and By Area

Beyond the panel grid, each panel (and the cross-panel Favorites view) exposes two list-oriented tabs:

- **By Activity** — circuits sorted by live power (or current, when the unit toggle is on Amps), highest first. A search box filters rows by name.
- **By Area** — circuits grouped by their Home Assistant area: the area of the circuit's device first, then an area one of its entities has of its own, then the
  area of a device its entities are on, such as a charger's, then the panel's. Unassigned circuits land in a dedicated group at the bottom.

Each row shows breaker rating, live utilization %, circuit name, shedding-priority icon, an ON/OFF toggle (tappable once the **Enable Switches** slider is
armed), live power / current value, a gear icon that opens the side panel, and a chevron to expand the row's chart.

### List view columns

By default the list views stack circuits one per row. You can switch to a **2** or **3** column grid from the **Graph Settings** side panel (gear icon at the
top of the panel header) → **List View Columns**.

- Rows flow left-to-right, top-to-bottom, so the existing sort order (value-desc for By Activity, alphabetical-within-area for By Area) becomes top-left through
  bottom-right.
- Expanding a row shows its chart directly below, constrained to the same column as the row.
- Viewports narrower than 600 px force single-column regardless of the setting.
- The choice is stored per browser in `localStorage`, so you can keep a phone in single-column and a desktop in three columns.

## Monitoring View

The Monitoring tab provides current-based alerting for individual circuits. It detects sustained high utilization and transient spikes relative to each
circuit's breaker rating, then delivers notifications through configurable channels. On a MAIN 32, a tandem's second rating can be copied from the SPAN app so
that monitoring judges both breakers together; see [Tandem and Multi-Load Breakers](tandems.md).

Changing monitoring's settings, thresholds or copied ratings, or sending a test notification, takes a Home Assistant administrator or an automation, whichever
of the [options restricting who can operate the panel](README.md#restricting-who-can-operate-the-panel) are chosen; a script a person runs carries that person's
user. Any user can read monitoring's settings and status.

### Global Settings

- **Continuous (%)** — Sustained utilization threshold as a percentage of breaker rating. When a circuit draws more than this percentage continuously for the
  configured window duration, an alert is triggered. For example, a 15A breaker at 80% fires when the circuit sustains above 12A.
- **Spike (%)** — Instantaneous spike threshold as a percentage of breaker rating. A single reading above this level triggers an immediate alert without waiting
  for the window duration. For example, a 15A breaker at 100% fires the moment current exceeds 15A.
- **Window (min)** — How long a circuit must continuously exceed the continuous threshold before an alert fires. Short windows (e.g., 1–2 min) catch brief
  overloads; longer windows (e.g., 5–15 min) filter out transient loads like motor startup surges.
- **Cooldown (min)** — Minimum quiet period after an alert before the same circuit can trigger another alert. Prevents notification floods when a circuit
  oscillates around the threshold. For example, a 15-minute cooldown means you receive at most one alert per circuit every 15 minutes.

### Notification Settings

- **All Targets** — Select all notification targets at once
- **Notify Targets** — Individual notification targets including mobile devices, persistent notification, and the HA event bus
- **Priority** — Notification priority level (controls iOS interruption level and Android notification channel)
- **Title/Message Templates** — Customizable templates with the following variables:

  | Variable             | Description                                                                                                                                                                                                                | Example                     |
  | -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- |
  | `{name}`             | The circuit's name as Home Assistant shows it, the name you gave its device where you renamed it, which the event's `alert_name` carries; for circuits that share a meter, their names joined with " + "; or the mains leg | Kitchen Oven                |
  | `{entity_id}`        | The entity ID of the circuit's Current sensor, or its Power sensor where it has none; for circuits that share a meter, that of the circuit the event's `alert_id` names; for the mains, the leg's Current sensor           | sensor.kitchen_oven_current |
  | `{alert_type}`       | Alert category                                                                                                                                                                                                             | spike, continuous_overload  |
  | `{current_a}`        | Current draw in amps                                                                                                                                                                                                       | 18.3                        |
  | `{breaker_rating_a}` | Rating in amps the circuit is judged against                                                                                                                                                                               | 20                          |
  | `{threshold_pct}`    | Configured threshold percentage                                                                                                                                                                                            | 80                          |
  | `{utilization_pct}`  | Actual utilization percentage                                                                                                                                                                                              | 91.5                        |
  | `{window_m}`         | Window duration in minutes                                                                                                                                                                                                 | 5                           |
  | `{local_time}`       | Local time of the alert                                                                                                                                                                                                    | 2:15 PM                     |

  `{breaker_rating_a}` keeps its name so existing templates still work, but it carries the rating the circuit is judged against: both breakers of a tandem whose
  ratings you copied from the SPAN app, else the breaker rating the panel publishes.

- **Event bus** — With the HA event bus selected, each alert fires a `span_panel_current_alert` event for automations. Its data:

  | Key                          | Description                                                                                                                                                                                                                                                                                                               |
  | ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
  | `alert_source`               | `circuit` or `mains`                                                                                                                                                                                                                                                                                                      |
  | `alert_id`                   | The circuit's id, or the mains leg (such as `upstream_l1`)                                                                                                                                                                                                                                                                |
  | `alert_name`                 | The circuit's name as Home Assistant shows it, the name you gave its device where you renamed it, which the notification's `{name}` carries; for circuits that share a meter, their names joined with " + "; or the mains leg (such as `Mains Upstream L1`). An automation that must not follow a rename reads `alert_id` |
  | `alert_type`                 | `spike` or `continuous_overload`                                                                                                                                                                                                                                                                                          |
  | `current_a`                  | Current draw in amps                                                                                                                                                                                                                                                                                                      |
  | `breaker_rating_a`           | The breaker rating the panel publishes; for circuits that share a meter, the group's capacity over those ratings, and null if any has none                                                                                                                                                                                |
  | `monitoring_rating_a`        | The rating the alert judged against: both breakers of a tandem whose ratings you copied from the SPAN app, else the panel's rating                                                                                                                                                                                        |
  | `monitoring_rating_user_set` | Whether `monitoring_rating_a` comes from ratings you copied                                                                                                                                                                                                                                                               |
  | `package_ratings_a`          | The ratings you copied from the SPAN app, such as `[20, 30]`; null where there are none, and for a shared meter and the mains                                                                                                                                                                                             |
  | `package_ratings_state`      | `applies`, or `averaged_legs` where a copy across two spaces is kept but not applied; null where `package_ratings_a` is                                                                                                                                                                                                   |
  | `threshold_pct`              | Configured threshold percentage                                                                                                                                                                                                                                                                                           |
  | `utilization_pct`            | Actual utilization percentage, against `monitoring_rating_a`                                                                                                                                                                                                                                                              |
  | `panel_serial`               | The panel's serial number                                                                                                                                                                                                                                                                                                 |
  | `local_time`                 | Local time of the alert                                                                                                                                                                                                                                                                                                   |
  | `window_duration_s`          | Seconds spent over the continuous threshold (continuous overloads; the test event carries a sample)                                                                                                                                                                                                                       |
  | `over_threshold_since`       | When the circuit went over the continuous threshold, as an ISO 8601 time (continuous overloads only)                                                                                                                                                                                                                      |
  | `test`                       | Present, and true, only on the event the test notification fires                                                                                                                                                                                                                                                          |

  Copied ratings never change `breaker_rating_a`, which is the panel's rating, as the Breaker Rating sensor shows. The rating the `{breaker_rating_a}` text
  placeholder carries is `monitoring_rating_a` here. For the mains both are its rating, `monitoring_rating_user_set` is false and `package_ratings_a` and
  `package_ratings_state` null.

### Monitored Points

Each circuit can be individually enabled or disabled for monitoring, with per-circuit overrides for continuous threshold, spike threshold, window, and cooldown
values.

![Monitoring Configuration](images/monitoring.png)

![Monitored Points](images/monitoring2.png)

### Copying a Tandem's Ratings from the SPAN App

On a MAIN 32, the Monitoring tab's **Rating** column and the **Monitoring** section of a circuit's side panel let you copy the second rating the SPAN app shows
for a tandem, such as the 30 of a 20-30A, so current monitoring judges the space against both breakers together. Other SPAN panels publish every breaker's
rating, so they offer no field. See [Tandem and Multi-Load Breakers](tandems.md) for what to copy, examples of both places, quads and tandem-quads, the
services, and the notifications.

## Adopted View

The Adopted tab is where you tell the integration what an adopted entity means. Your panel's schema is vendor-extensible, so it can publish devices and readings
this integration has never modeled; those arrive carrying only what the wire says about them, and the rest is yours to assert. The tab is shown to administrator
accounts only, and on a panel rather than in the Favorites view.

Rows are grouped by the device card they render on — one group per adopted device, one per modeled device carrying vendor readings — and each row expands into a
small form. A badge marks a row you have already curated, and another marks one whose saved values the panel has stopped supporting.

Three of the fields are the integration's own, because Home Assistant has nowhere to keep them for an entity built from a vendor declaration:

- **Device class** — what kind of quantity the reading is, which gives it a sensible icon and, for the classes Home Assistant knows how to convert, a choice of
  display unit.
- **Statistics class** — Home Assistant's `state_class`, which is what enrolls the reading in long-term statistics and makes it usable on an Energy dashboard.
- **Prominence** — whether the entity stays filed under Diagnostics or is promoted out of it.

The rest of the form — **name**, **display unit** and **precision**, and whether the entity is **enabled** — is Home Assistant's own entity settings, shown here
so you do not have to go elsewhere, and written straight into Home Assistant's registry exactly as if you had edited the entity there. Those fields appear once
the entity exists in the registry; until then the row offers the integration's three and says so. The icon and the area are Home Assistant's own settings too
and are not restated here — set them from the entity's settings dialog.

You are offered only what your panel's declaration allows: a statistics class on numeric readings, and the device classes that fit both the declared datatype
and the unit the panel publishes, so a text reading is never offered a class that expects a number. Setting or clearing a statistics class asks you to confirm
first, because that choice is written into recorded history and correcting the class afterwards does not repair what was already recorded. Saving reloads the
integration, which is how the setting takes effect — the reload rebuilds the entity already carrying what you asserted.

See [The Adopted Tab](entities.md#the-adopted-tab) in the Entity Reference for the fuller account of what gets adopted and why.

## Favorites View

The dashboard supports a cross-panel **Favorites** view that lets you curate a single workspace from circuits and sub-devices (BESS, EVSE) belonging to any of
your configured SPAN panels. This is useful when you want a single place to keep an eye on a small set of important loads — say, the EV charger on Panel A and
the heat pump on Panel B — without switching panels in the dropdown.

### Marking favorites

Favorites are marked from the **side panels** that open via the gear icons in the dashboard. The standalone span-card (used in Lovelace dashboards) does not
expose hearts because it has no Favorites view.

There are three places to toggle a favorite:

- **Panel-level "Graph Settings" side panel** — opened from the gear icon at the top of the panel header. The per-circuit and per-sub-device lists each render a
  heart icon next to the time-horizon dropdown. Click the heart to favorite or un-favorite that target without leaving the list.
- **Per-circuit side panel** — opened from a circuit's gear icon in the breaker grid (or in the By Activity / By Area rows). A "Favorite" section with a switch
  sits between the relay control and the shedding priority.
- **Per-sub-device side panel** — opened from the gear icon on a BESS or EVSE tile. Same Favorite section as the per-circuit panel.

A circuit or sub-device can be favorited on any panel. The integration stores the favorites under the configured SPAN integration's storage, so they sync across
browsers and devices.

### The Favorites entry

When you have at least one favorite configured, a synthetic **Favorites** entry appears at the top of the panel dropdown. Switching to it loads the aggregated
view. Removing the last favorite while the Favorites view is active automatically switches the dropdown and view back to the first real panel.

### Tabs in the Favorites view

The Favorites view exposes **By Activity**, **By Area**, and **Monitoring** tabs. **By Panel** is not available because the physical breaker grid is inherently
single-panel.

- **By Activity / By Area** — Show the favorited circuits sorted by power (or grouped by area). Sub-device tiles render above the circuit list. When more than
  one panel contributes favorites, circuit and sub-device names are prefixed with their panel name so you can tell them apart.
- **Monitoring** — Stacks one Monitoring block per contributing panel, since threshold and notification settings are per-panel.

The Favorites view is **stateful**: the active tab, expanded rows, and search query are remembered in the browser and restored when you come back to it.

### Editing from the Favorites view

Opening a circuit's or sub-device's gear from the Favorites view targets the originating panel for any side-panel edits (graph horizon, monitoring thresholds,
relay state, etc.). Settings always go to the right panel even though the targets are aggregated in the Favorites view.

### Services

The favorites map is also exposed as services for automations and scripts:

- `span_panel.get_favorites` — Returns the current map.
- `span_panel.add_favorite` / `span_panel.remove_favorite` — Take a single `entity_id` (any sensor on the circuit or sub-device — current, power, SoC, etc.).
  The integration resolves the entity to its panel and target, so you never need to know internal circuit UUIDs or HA device IDs.

---

[Back to the README](README.md)
