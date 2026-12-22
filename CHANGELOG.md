# Changelog

All notable changes to this project will be documented in this file.

## [2.4.2] - 12/2026

### Fixed

- **The diagnostics download no longer contains circuit names or the panel's serial number.** Each circuit is shown by the breaker spaces it occupies, such as
  `Circuit 14-16`, in the device tree, the circuit list and entity IDs alike.

## [2.4.1] - 12/2026

### Fixed

- **Energy dip compensation no longer adds a circuit's whole lifetime total when the panel briefly reports zero and then resumes slightly below its earlier
  reading.**

## [2.4.0] - 12/2026

- **Upgrading keeps the entity ID, device and name of each entity you have.**

### Added

See the README.md for an explanation of the new attributes.

- **The Current Power sensor carries a `service_rating` attribute giving the utility service rating, on panels that publish one at their upstream lugs**, while
  current monitoring goes on judging the mains against the main breaker, or the Upstream Protection Rating where there is none.
- **Circuit sensors carry `tags`, `locations`, `dedicated`, `poles` and `connection_point` attributes where the circuit publishes them**, and the
  `span_panel/panel_topology` WebSocket response carries the same fields for each circuit.
- **The Current Power sensor carries a `fed_by_device_type` attribute naming what feeds the panel's upstream lugs**, such as `bess` for a battery or
  `distribution-enclosure` for another panel, where the panel publishes it.
- **The Feed Through Power sensor carries a `feeds_role` attribute saying what the feedthrough feeds**, such as `LOADS`, or `UNUSED` where nothing is connected,
  where the panel publishes it.
- **The Software Version sensor carries a `data_model_version` attribute**, the eBus data model version the panel publishes.
- **The battery and PV Nameplate Capacity sensors carry a `unit_count` attribute giving how many physical units stand behind the battery or inverter**, such as
  battery modules or microinverters, where the panel publishes a count.
- **When the panel publishes more than one battery, each battery after the first gets a Battery device of its own**, named after the circuit that feeds it, else
  its model, else a number, and the existing Battery device keeps showing the battery it showed before.
- **A Battery device follows its battery**, keeping its entity IDs and history when its battery publishes its serial number late or when the panel renumbers its
  batteries.
- **The integration reloads on its own when the panel adds or removes a device or changes what one declares**, such as a newly commissioned circuit or a second
  battery, so the new device and its entities appear without a manual reload.
- **The panel's device gains PV Power Flow, the panel's total for its solar.**
- **The panel's device gains Battery Power Flow, the panel's total for its batteries.**
- **A second or later solar inverter gains a PV Power sensor where a circuit feeds it.**
- **A second or later battery gains a Battery Power sensor where a circuit feeds it and it reports no power of its own.**

### Changed

- **Circuit, panel, battery and solar power sensors, Breaker switches, Circuit Priority selects and the Software Version and Nameplate Capacity sensors keep
  their fixed attributes, such as tags, tabs, voltage, service rating and unit count, out of the recorder database**, and still show them on the entity.
- **PV Power now reads the circuit that feeds the solar inverter, where there is one.**
- **Battery Power now reads the circuit that feeds the battery, where there is one.**
- **With more than one inverter or battery, PV Power and Battery Power now show their own unit instead of the panel's total.**
- **PV Power now shows the inverter's own small draw at night, as its circuit does.**
- **Where the panel lets you control a circuit that feeds an EV charger, the integration reloads once shortly after starting to add that circuit's controls.**
- **The SPAN Panel card's Battery tile shows the battery's own power, with the panel's battery total beneath it.**

### Fixed

- **A circuit that feeds an EV charger or a solar inverter now gets its Breaker switch and Circuit Priority select where the panel lets you control it**, on the
  circuit's own device, where these circuits had neither.
- **The Grid Forming Entity sensor now carries the `grid_forming_device` attribute naming the device that forms the grid**, which the integration read but did
  not show.
- **Diagnostics now mask an EV charger's serial number wherever the download names the charger**, including its entities' unique IDs, as they already did for a
  battery.
- **An install first set up on a 1.x release now moves its old solar entities, with their entity IDs and history, onto the circuit feeding its inverter where
  two circuits feed it, and onto its one solar circuit where the panel shows no inverter**, where before it left them waiting or removed them.
- **The notice about old solar entities from a 1.x release that could not be moved now says why and that nothing needs doing**, rather than pointing to solar
  options that no longer exist, and no longer returns on each update after you dismiss it.
- **An install whose old solar entities from a 1.x release were still waiting to move now loads when its panel shows a single solar circuit**, where it failed
  to set up, and a notice says the old entities stay as they are.
- **A panel connected by both Ethernet and Wi-Fi no longer has its integration entry flip between its two addresses and reload on every discovery**, because a
  discovered address now replaces the configured one only after the configured address stops answering for that panel.
- **The Microgrid Interconnect and Power Control System sensors, including the Power Control System active sensor, now show unavailable when an update arrives
  without the panel's microgrid interconnect or power control data**, instead of logging a "Value function failed" warning or reading unknown.
- **The battery, microgrid interconnect, EV charger and solar inverter devices now pick up a manufacturer, model or firmware version the panel publishes after
  setup without waiting for a reload**, keep their published details and an EV charger's device name through a restart that reads them late, and take a replaced
  unit's details whole when the panel reports a new serial number.
- **An EV charger keeps its device and entity IDs when the panel reports its serial number late or reports a replacement charger in the old one's place**, where
  a restart could give it a second device whose entities end in `_2`.
- **Deleting the device of a battery, EV charger, solar inverter or microgrid interconnect that the panel no longer reports now keeps it deleted**, including a
  Battery or Solar device whose unit was replaced, while a device the panel still reports can't be deleted, since it would return at the next restart.
- **A panel you add after renaming another panel's entry no longer takes that panel's name, which gave its entity IDs a `_2` ending.**
- **The dashboard, the SPAN Panel card and its editor name each panel as you named it, and the dashboard and card show a rename without a reload.**
- **Notifications and Repairs now name the panel they are about in their title**, by the name you gave the panel's device in Home Assistant, else its entry's
  title, so the notices of several panels can be told apart.
- **Downloading a panel's diagnostics no longer makes Home Assistant log warnings about blocking calls in the event loop.**

## [2.3.4] - 11/2026

This release is a dashboard focused release.

### Fixed

- **A panel, circuit or device you rename in Home Assistant now shows its new name on the SPAN Panel card and in the sidebar dashboard.** Before, they kept
  showing its original name.

- **While Home Assistant is starting, or keeps retrying a panel it can't reach, the SPAN Panel card and the sidebar dashboard say they're waiting for the panel
  and show it as soon as it's ready.** Before, the card said "Unable to connect to SPAN Panel" until you pressed Retry, and the sidebar showed errors,
  monitoring as off, or no favorites.

- **When a panel can't start because it needs you to sign in again, needs Home Assistant restarted, or is disabled, the card and the sidebar dashboard now say
  so and what to do, and show the panel once it starts.** Before, the card said "Unable to connect to SPAN Panel" and the sidebar "SPAN Panel integration is not
  loaded".

- **A SPAN Panel card left on a dashboard after you remove its panel now says it can't connect, and the sidebar dashboard says when you have no SPAN Panel.**
  Before, the card was blank and the sidebar showed "Panel device not found. Check device_id in card config."

- **After a panel reloads, for example when you change its options, the card and the sidebar dashboard show its monitoring again.** Before, anything opened
  during the reload could show monitoring as off until you opened it again.

- **The sidebar dashboard's list of panels updates once the connection to Home Assistant comes back.** Before, a panel added, removed or renamed while the
  connection was down stayed listed as it was.

- **The Monitoring tab's Event Bus help now says what the `span_panel_current_alert` event is for, and links to the full list of its fields.** Before, it showed
  a bare list of field names.

- **Current monitoring notifications, including your own notification text through `{name}`, and the `alert_name` that automations read from the
  `span_panel_current_alert` event now use the name you gave a circuit in Home Assistant instead of its SPAN app name.** If an automation compares `alert_name`
  to a circuit's name, check it still matches.

- **`{entity_id}` in your own current monitoring notification text now gives the entity ID of the circuit's current sensor, or its power sensor where it has
  none.** Before, it gave an internal circuit id.

- **Current monitoring actions, such as Get monitoring status or turning monitoring off, now fail with a clear error when the panel hasn't finished loading or
  the panel named doesn't exist.** Before, Get monitoring status said monitoring was off and turning it off seemed to work but didn't, so check any script that
  calls these while Home Assistant starts.

- **Turning current monitoring off now stays off after Home Assistant restarts.** Before, on panels first set up with an older release, it came back on at every
  restart.

## [2.3.3] - 11/2026

**Install 2.3.3 before your panel updates to firmware r202645**, which gives the panel's circuits new device IDs: 2.3.3 carries every circuit entity, device,
setting and favorite across to them, and each entity keeps its entity ID and history.

### Added

- **The card picker suggests the SPAN Panel card, set up for the right panel, when you pick any of that panel's entities**, those of its circuits, battery,
  chargers and solar devices included.

- **The dashboard editor offers a SPAN Panel section under Community sections**, which holds the panel's card at the section's full width.

### Changed

- **Only a Home Assistant administrator or an automation can now change a panel's monitoring**, whichever control mode is chosen, while any user can still see
  its settings and status.

- **The options form now hides settings that have no effect under the current choices**, such as the control settings while no one may operate the panel, and
  keeps their values for when they show again.

- **Choosing Nobody for "Who may operate the panel" now also stops the control lock's switch being created**, and choosing who may operate the panel again
  brings the same switch back, armed or disarmed as it was left.

- **A SPAN repair is now removed when you delete its panel's entry, and hidden while that entry is disabled.**

- **For a user who is not an administrator, the Monitoring tab and each circuit's Monitoring section show monitoring read-only**, with every setting still in
  view and a note saying only an administrator can change it.

- **The side panel's switches are drawn in the colors of Home Assistant's own switches**, and in a theme's switch colors where it sets them.

- **An automation or script that names a circuit by the device ID it had before firmware r202645 still reaches that circuit**, and the log says what to name it
  by instead.

### Fixed

- **A panel whose setup fails after adding its entities no longer leaves them frozen, and reloading it brings them back.**

- **Adding a panel that is already set up now says it is already configured, rather than that only one panel can be configured.**

- **Reauthenticating a panel whose entry was removed during the reauthentication now ends with a message rather than a bare text key.**

- **The card editor and the sidebar dashboard list each panel once**, where a panel that a helper was linked to before Home Assistant 2026.8 appeared a second
  time and that second entry did not load.

- **For a user who is not an administrator, the card shows each battery, charger and solar device once**, where one that a helper was linked to before Home
  Assistant 2026.8 could appear a second time.

- **For a user who may not operate a panel, its breaker switches, priority selects and Enable Switches are shown disabled with the reason**, where a breaker
  switch they changed was refused and went on showing the change.

- **With two panels, the reload each one needs no longer hangs.** A panel reloads once its new entities first update, on a fresh install or after an upgrade
  that adds some, and two panels' reloads waited for each other, so neither ran. A reload also no longer waits for unrelated work.

- **A panel reloads once, not twice, after reauthentication, reconfiguration or re-pinning its certificate authority.** Reconfiguring no longer logs Home
  Assistant's warning that the integration "has an update listener and should use it for scheduling a reload".

- **A reload no longer starts in the middle of the panel's own update**, and a change that nothing in the integration reads, such as the system option for new
  entities, or a rediscovery that changes nothing, no longer reloads the panel.

- **A change made while a panel is setting up is applied.** An options save that landed during setup was stored but not used until the next restart, and a
  reconfigure completed while the panel was retrying waited for Home Assistant's next retry, up to ten minutes later. Both now reload the panel straight away.

- **Rotating credentials no longer asks to reauthenticate a panel whose password is fine**, which could happen when the panel was already reloading as the
  rotation began. A certificate-authority repair raised again by the reload after a re-pin now stays raised instead of disappearing.

- **A monitoring alert for a circuit the panel has not named now names it by its breaker positions**, rather than by its internal device ID.

## [2.3.2] - 11/2026

**Read [Upgrading to Circuit Devices](circuit-devices-upgrade.md) before you upgrade.** 2.3.0 moves each circuit's entities to a device of its own and requires
Home Assistant 2026.11.

- **The upgrade is designed to be non-destructive:** each entity keeps its entity ID, unique ID and history, and a name you set is kept, less a leading circuit
  name that would show twice. Going back means restoring a backup (or a copy of config/.storage) taken before the upgrade.

- **A repair lists every displayed name and area the move to circuit devices changed**, and another says when a breaker switch the panel adds later joins its
  circuit's area, where an area-wide turn-off would reach it. Repairs are normal and not a sign of fault but take action if recommended.

- **Home Assistant 2026.11 or later is now required**, because each circuit now has its own device under the panel, and Home Assistant shows the resulting names
  correctly only from 2026.11.

### Fixed

- **Discovering or adding a panel no longer logs a warning that its credentials are being sent over plaintext HTTP**, which the schema read that set it off
  never carries.

## [2.3.1] - 11/2026

**Read [Upgrading to Circuit Devices](circuit-devices-upgrade.md) before you upgrade.** 2.3.0 moves each circuit's entities to a device of its own and requires
Home Assistant 2026.11.

- **The upgrade is designed to be non-destructive:** each entity keeps its entity ID, unique ID and history, and a name you set is kept, less a leading circuit
  name that would show twice. Going back means restoring a backup (or a copy of config/.storage) taken before the upgrade.

- **A repair lists every displayed name and area the move to circuit devices changed**, and another says when a breaker switch the panel adds later joins its
  circuit's area, where an area-wide turn-off would reach it. Repairs are normal and not a sign of fault but take action if recommended.

- **Home Assistant 2026.11 or later is now required**, because each circuit now has its own device under the panel, and Home Assistant shows the resulting names
  correctly only from 2026.11.

### Changed

- **The grace-period attributes on energy sensors, such as `last_valid_state` and `last_valid_changed`, now appear only while the panel is offline**, the only
  time the grace period they describe applies.

### Fixed

- **The SPAN Panel card loads on dashboards whose resources are defined in YAML**, and the dashboard resource earlier versions added for the card is removed
  because the integration now loads it on every dashboard itself.
- **Energy sensors no longer write a new recorder database row on every snapshot when their reading has not changed**, which greatly reduces database growth
  (#361).

## [2.3.0] - 11/2026

**Read [Upgrading to Circuit Devices](circuit-devices-upgrade.md) before you upgrade.** 2.3.0 moves each circuit's entities to a device of its own and requires
Home Assistant 2026.11.

- **The upgrade is designed to be non-destructive:** each entity keeps its entity ID, unique ID and history, and a name you set is kept, less a leading circuit
  name that would show twice. Going back means restoring a backup (or a copy of config/.storage) taken before the upgrade.

- **A repair lists every displayed name and area the move to circuit devices changed**, and another says when a breaker switch the panel adds later joins its
  circuit's area, where an area-wide turn-off would reach it. Repairs are normal and not a sign of fault but take action if recommended.

- **Home Assistant 2026.11 or later is now required**, because each circuit now has its own device under the panel, and Home Assistant shows the resulting names
  correctly only from 2026.11.

### Added

- **On MAIN 32, a tandem's other breaker rating can be copied from the SPAN app in the Monitoring tab or a circuit's side panel**, so current monitoring judges
  that space against both breakers together; the Breaker Rating sensor keeps showing the panel's rating.
- **On MAIN 32, the second breaker rating the SPAN app shows for a circuit across two spaces, such as the 30 in 20-30A, can be entered in the Monitoring tab or
  the circuit's side panel**; since the panel reports only the average of its two legs, the dashboard keeps that rating without applying it and recommends
  turning monitoring off for that circuit.

### Changed

- **Each circuit is now a device under the panel, named by the circuit's name in the SPAN app**, and its entities are named by what they measure, such as Power;
  entity IDs do not change, and a name you never changed displays as before unless the move changed the entity's area or left it with an area of its own, as the
  repair lists.
- **A circuit's area moves to its device**, taken from its breaker switch, or on a circuit with no switch from its power sensor or else the first of its other
  entities that has an area, and the circuit's other entities then share it instead of keeping areas of their own.
- **A circuit whose breaker switch has no area keeps its entities' areas as they were**, so a room-wide turn-off still cannot reach its breaker.
- **An entity you renamed now shows its circuit's name in front of yours**, as in "Kitchen Outlets Fridge Power", and a name that already began with the
  circuit's name drops it so it does not show twice.
- **Templates that read an entity's device**, such as `device_name`, `device_id` or `device_entities`, now see the circuit's device rather than the panel.
- **In circuit-numbers mode, Recreate entity IDs now offers an ID built from the circuit's name**, matching its displayed name, while new entities still get
  circuit-number IDs.
- **The naming option now reads "Circuit names" or "Circuit numbers"**; the stored setting and every entity ID are unchanged.
- **The alert settings label notification targets as Home Assistant does**, so a notify entity you renamed shows its device's name in front.
- **Panels on spanos2 firmware, which publishes the older flat eBus schema, are no longer supported**; such a panel is refused with a Repair asking for a
  firmware update, and reconnects on its own once updated.

### Fixed

- **On panels other than MAIN 32, the Solar device and PV Power are created again wherever the panel publishes a PV power figure, 0 W included**, so solar the
  panel reports only there, such as solar DC-coupled into a battery, no longer shows as unavailable as it did on 2.2.0.
- **The panel view draws a tandem-quad across both of its spaces**, where it could draw it over one space and show the other as empty.
- **Current monitoring judges a tandem-quad against what its heavier leg can carry**, the two-pole breaker's rating plus the larger single-pole one, instead of
  all three ratings added together.
- **The dashboard colors and counts a circuit's utilization against that circuit's own monitoring thresholds**, so one set above 100% no longer shows as an
  alert below them.
- **Circuits that share a meter are treated as one group across the dashboard**: list rows and Favorites judge them against the group's capacity and draw every
  expanded circuit's chart, the side panel shows every breaker's rating and the group's capacity, and the Monitoring summary counts the group once.
- **Current charts draw their limit lines at the circuit's own monitoring thresholds**, with the axis fitted to the highest line and reading, instead of at 80%
  and 100% of the breaker rating.
- **Setup says when no TLS connection could be made on the HTTPS port entered** and asks for the port again, instead of reporting that the panel's certificate
  is not signed by the authority it published, and the certificate repair likewise says when none could be made on the panel's broker port.
- **A circuit whose relay is locked on no longer reports a shed priority or PCS participation**, which the panel publishes for it but never acts on, so a
  circuit that stays on in an outage no longer claims it turns off.
- **The solar and charger link sensors now go unavailable, and are named in the schema Repair, if the panel stops publishing their link status.**
- **The battery tile shows its power, charge and energy for users who are not administrators**, whose dashboard finds entities without the panel's layout and
  could not match the battery's readings.

## [2.2.0] - 11/2026

### Added

- **Remote current transformer (CT) support**: a remote CT the panel reads gets power, energy and current sensors and its own place outside the breaker grid,
  with no switch and no current monitoring, since it has no breaker.
- **Support for circuits that share a meter or relay**: each keeps its own entities and names the circuits it shares with in its attributes. The panel view
  draws the group as one slot, and current monitoring judges it once against the members' combined rating, with an override on any member applying to the group.
- **Support for an EV charger lock** where the panel lets the charger be locked, and for **busbar current, line frequency and upstream protection rating**
  sensors where the panel publishes them. On a panel with no main breaker, current monitoring judges the mains against the upstream protection rating.
- **On panels other than MAIN 32, a circuit with a solar role reads its power** and Net Energy as generation and displays as generation, and solar fed through
  one gets a Solar device even where the panel publishes no inverter. A panel with no solar circuit or inverter gets no Solar device.
- **On panels other than MAIN 32, the panel view draws the breaker positions the panel reports.**
- **A battery the panel declares gets its device and entities as soon as the panel declares it**, reading unknown until its first values arrive. 2.1.x created
  them only once its state of charge arrived, reloading the integration to do so.
- **Support for a battery wired to a breaker in the panel**: its BESS Connected sensor shows whether the panel can communicate with it, as it already did for a
  battery connected ahead of the panel.
- **Registration honors the panel's retry limits**, saying how long to wait instead of showing an unknown error, and setup asks only for the passphrase on
  panels that register by passphrase only.
- **Improved diagnostics that include the panel's device tree**, every device and property it publishes, with serial numbers, device ids and site details
  masked, so reporting a problem no longer needs a separate MQTT capture.

### Changed

- **New installs no longer create the Status Postal Code and Status Time Zone sensors, which say where the panel is installed**; existing ones stay and keep
  updating, and diagnostics redact both values.
- **Setup stops with a repair issue on a panel whose hardware version this release has not been validated with**; a MAIN 32 always proceeds.
- **The Who may operate the panel option now defaults to Administrators only on new installs**, where it defaulted to Any Home Assistant user; an existing
  install keeps the setting it had.

### Removed

- **The Unmapped Circuit Sensors option is removed, and the hidden Unmapped Tab sensors it created are deleted.** The panel publishes nothing for an empty
  breaker position, so those sensors always read 0 W and 0 Wh.

### Fixed

- **With Auto-Compensate Energy Dips on, an energy counter reading more than its breaker could ever have carried is never taken as the baseline**, so a later
  correction by the panel is no longer booked as a permanent offset that inflates that circuit's energy totals.
- **The panel view hides its current-monitoring summary while monitoring is off**, where it read "Monitoring · 0 circuits · 0 mains".
- **A circuit or main breaker with current monitoring turned off no longer shows the utilization and open alert window it had when monitoring stopped.**
- **DSM State, DSM Grid State and Current Run Config stay on-grid on a panel with no Microgrid Interconnect Device**, where they dropped to unknown for one
  update whenever Grid Power read within 1 W of zero, and an automation saw each return as the grid coming back
  ([span-panel-api#215](https://github.com/SpanPanel/span-panel-api/issues/215)).
- **Power sensors show unknown while the panel is offline, and Battery, PV, Grid and Site Power show unknown until the panel publishes them**, where they read 0
  W, which history and statistics could not tell from a real reading. The panel view shows any power, current or battery reading the panel has not reported as
  "--" and leaves it out of totals. An automation or template that relied on 0 needs to handle unknown.
- **The Get monitoring status action reports no current or utilization for a circuit or main breaker that has not been measured yet**, where it reported 0 A and
  0%.
- **Resolved an issue where, with more than one panel, a current-monitoring threshold set through an entity could apply to the wrong panel.**
- **Diagnostics redact the Wi-Fi network name.**
- **Resolved a performance issue where the integration used more of Home Assistant's processing time the more circuits and devices the panel had**, which on
  low-powered hardware used excessive CPU ([span-panel-api#223](https://github.com/SpanPanel/span-panel-api/issues/223)).
- **Resolved an issue where the EV charger charge-limit number offered values below the charger's minimum**, which the charger refuses; it now offers only the
  range the charger declares.

## [2.1.2] - 10/2026

### In short

- **Install 2.1.2 before your panel takes firmware r202639**, or the battery's Meter Power reads with its sign flipped, positive while charging.

The credential-rotation, GFE Override and DSM Grid State fixes below were reported and fixed by [@dcj](https://github.com/dcj) in
[#277](https://github.com/SpanPanel/span/pull/277), from issue [#276](https://github.com/SpanPanel/span/issues/276).

### Added

- **Support for SPAN panel firmware r202639**, whose changes are listed in SPAN's
  [API changelog](https://github.com/spanio/SPAN-API-Client-Docs/blob/main/CHANGELOG.md), including its reversed battery meter sign, a circuit for every
  inverter, SPAN Drive charge-current limits and a panel that asks setup to wait and try again.
- **Each additional solar inverter gets its own device and card tile**, with its vendor, product, nameplate capacity, readings and panel link, and the power and
  chart of the circuit that feeds it.
- **The card editor has a Solar section**, and its Battery section offers Meter Power and Nameplate Capacity.

### Changed

- **New installs no longer allow control without a logged-in user by default**, so automations cannot operate circuits until you turn on **Allow control without
  a logged-in user**; existing installs keep their current setting ([#274](https://github.com/SpanPanel/span/discussions/274)).
- **The Solar tile's headline and chart show the power of the circuit that feeds its inverter**, with your site's total PV power beneath it.

### Fixed

- **Home Assistant 2026.8 and 2026.9 device-lookup deprecation warnings are resolved**, and a card set up before 2026.8 finds its panel again with nothing to
  change.
- **Rotate panel credentials returns the new panel passphrase**, reconnects instead of asking to reauthenticate, says what happened when it fails, works on a
  panel that is not loaded, and runs overlapping requests one after the other.
- **GFE Override and DSM Grid State follow what the panel is acting on**: the button is available only while the battery's link is not OK, and DSM Grid State
  shows an active GFE override.
- **Energy dip compensation keeps Net Energy consistent with Produced and Consumed Energy** for solar circuits and the main meter, applies a change made while
  Home Assistant is starting, and is no longer turned on by saving General Options on an install that never enabled it.
- **A circuit the panel no longer lets you control loses its switch and priority select** instead of leaving them unavailable, gets them back with the same
  entity IDs if that changes, and the card shows its relay state rather than a dead toggle.
- **The card no longer draws an empty Microgrid Interconnect tile**, its editor lists every EV charger's entities, and a circuit feeding an EV charger keeps its
  chart history.
- **A broker reconnect no longer makes a solar circuit read as a load for a moment or reloads the integration.**

## [2.1.1] - 8/2026

### Added

- **Adopted entities can now be curated from the dashboard's new Adopted tab** — set a device class, a statistics class and whether the entity stays under
  Diagnostics, with the change applied on an automatic reload.

### Fixed

- **The startup warning that panel traffic is unencrypted is resolved** — a panel with a pinned certificate authority is now read over verified HTTPS, with
  repairs and a Reconfigure HTTPS-port option covering the rare setups where the certificate or the port needs attention (#264).

## [2.1.0] - 8/2026

### In short

- **Install this before SPAN pushes firmware `r202633`** — it replaces the panel's wire model, and 2.0.8 cannot read a panel that has taken it. Requires Home
  Assistant 2026.8.
- **The Microgrid Interconnect Device and the solar inverter become devices of their own**, carrying grid health and whether Grid Power is really measuring the
  grid.
- **EVSE Charge Current Limit** is the first control here that changes something on a SPAN Drive rather than on the panel.
- **The battery says when things run out** — Time to Priority Shed and Backup Time Remaining, beside its own power and link state.
- **Vendor extensions are adopted on a reload**, so a device type or reading nobody has modeled no longer waits for a release.
- **Your passphrase is no longer stored and the panel's certificate is pinned before credentials cross the network**, with control lockable or admin-only.
- **Nothing you have moves** — entity ids, unique ids and history survive the upgrade.

### You will need this release before SPAN updates your panel

SPAN firmware `r202633` retires the wire model every release up to 2.0.8 reads, and serves its replacement from the reboot onwards. **2.0.8 cannot read a panel
on `r202633`.**

### Requires Home Assistant 2026.8.0 or newer

This release requires Home Assistant 2026.8 to avoid a deprecated API — the old API stops working entirely in 2027.8.

**The transition is uneventful** — the integration boots with the right wire library based on which firmware it sees. Your devices and entities are intact.

### Added (subject to firmware support)

- **The panel's Microgrid Interconnect Device appears as its own device**, carrying **Grid State** — the health of the utility supply itself, which your panel
  never reported before.
- **Grid Power now reports whether it sits at the service entrance**, through an `at_service_entrance` attribute: false where a battery or another panel sits
  between the utility and your main lugs, which is when it and **Grid Power Flow** legitimately disagree.
- **The attribute is present only where your panel publishes the topology it is read from.**

- **The solar inverter gets a device of its own** rather than rendering as diagnostic sensors on the panel's card; the five PV entities keep the entity ids,
  unique ids and history they have today.
- **Assign the new Solar device to an area** — those five no longer inherit the panel's area, which quietly drops them from area-scoped dashboards, automations
  and voice commands until you do.
- New installations get `sensor.span_panel_solar_pv_vendor` and friends where existing ones keep `sensor.span_panel_pv_vendor`; both are correct.

- **EVSE Charge Current Limit** — a settable ceiling on each commissioned SPAN Drive.
- The maximum is the one your installer commissioned; the control is unavailable where the rating is not published.
- The control appears only where the panel says the limit can be changed and reports a change still in flight as a `charge_current_limit_target` attribute.

- **PV Panel Link and EVSE Panel Link** — the panel's own report of the link to your inverter and to each charger, which is the fact **BESS Connected** has
  always shown for the battery.
- **EVSE Panel Link is not EV Connected**: one is the panel reaching the charger at all, the other is the charger reporting a plugged-in vehicle, and they can
  disagree mid-session.

- **BESS Meter Power** — what the battery itself reports it is charging or discharging at, beside the panel's arbitrated **Battery Power**. Enabled by default.
- **BESS Communication State** — the battery's own `OK` / `DEGRADED` / `LOST` / `UNKNOWN` view of its link, which can differ from the panel's. Diagnostic, off
  by default.
- **Both battery power sensors read positive when discharging**, settled by measurement on a live panel — the same convention as PV Power producing and Grid
  Power Flow importing.

- **Time to Priority Shed and Backup Time Remaining** — how long before the panel starts shedding circuits and how long before the battery is spent. Enabled by
  default. Each forecast carries its full-charge equivalent and the panel's own `forecast_confidence` as attributes, rather than as two more near-constant
  entities.

- **Import Limit, Binding Constraint and PCS Active** — the current limit your panel enforces, which rule set it, and whether anything is being throttled right
  now. Filed under Diagnostics. Import Limit carries the arbitration as attributes.
- **Every circuit's power sensor gains `pcs_managed` and `pcs_priority`** where the circuit reports them — the shed order when an import limit binds, which is
  not the backup tier the existing `shed_priority` names.

- **Vendor extensions** — new device types and readings are picked up on a reload. They arrive disabled and filed as diagnostics. Nothing adopted enters
  long-term statistics, because `state_class` is not published on the wire.

- **Your panel's own card shows metadata** — manufacturer, model and hardware revision read from the enclosure once your panel publishes them.
- **Part Number** diagnostic sensor on every SPAN Drive, matching the one the battery already has. Off by default.
- **Circuit Priority's shed policy is readable**: `dsm_state` gains `shed_algorithm` and the two state-of-charge thresholds that decide when circuits shed and
  when they come back.
- **Grid-forming device name** as an attribute on the Grid Forming Entity sensor.
- **The diagnostics download includes your entity registry** — every entity this integration owns, its unique id, and what disabled it, which Home Assistant
  will not otherwise tell you.

### Changed (subject to firmware support)

- **`DSM Grid State` is now more trustworthy**, reading the islanding state the Microgrid Interconnect Device actually senses rather than inferring it from the
  battery and the dominant power source, and keeping its entity id and its history.
- **`Grid Islandable` keeps working across the upgrade** by reflecting whether a Microgrid Interconnect Device is present, so a panel without one reads `Off`
  rather than going unavailable.
- **Battery model may read differently after upgrading**, now showing the human-readable designation rather than the SKU, normalized in the library on both
  sides of the upgrade so it lands once at this release.
- **Five panel sensors are switched off for new installations** (#234) because of three SPAN-documented defects predating firmware r202633: **Feedthrough
  Produced Energy**, **Feedthrough Consumed Energy**, **Feedthrough Power**, and the two **Downstream** current sensors.
- **New entities are now announced in a notification** that splits what arrived into ready to use and switched off, and names each one.
- **The Wi-Fi network name moved to the Wi-Fi Link sensor** as a `wifi_ssid` attribute, absent rather than blank on a panel that publishes no SSID. It is no
  longer an attribute of the Software Version sensor, so a template reading `state_attr('sensor.span_panel_software_version', 'wifi_ssid')` should point at the
  Wi-Fi Link binary sensor instead.
- **A panel device you renamed yourself is offered ids carrying that name**, since Home Assistant composes from the name you gave the device ahead of the one
  this integration generated.
- **New installations provide uniform circuit energy sensor ids — `consumed_energy`, `produced_energy` and `net_energy`**, in line with the panel-level energy
  sensors.
- **A newly commissioned SPAN Drive's feed-circuit sensors are named for the charger** — `sensor.<charger>_power`, matching the charger's other sensors; the
  ones you already have keep their ids.

### Fixed

- **Energy dip compensation no longer books a dip that never happened** (#259), where a partial reading at startup looked like a counter reset and every restart
  added each circuit's whole lifetime counter to its offset.
- **A panel this integration can no longer reach makes its entities unavailable instead of reporting 0 W** — a certificate authority that changes mid-session
  used to leave every power sensor reading zero and every energy sensor frozen, indefinitely and indistinguishably from a panel drawing no power.
- **A panel that has moved to another address now says so in Repairs**, naming the addresses its certificate does carry so you can point the entry at one with
  Reconfigure, instead of retrying silently with every entity unavailable and one line a minute in the log.
- **An add-on restart no longer overwrites the address you configured** — a panel announced by an add-on keeps the host you gave it for as long as that host
  still answers, and only the add-on's own ports are taken as published.
- **Recreate entity IDs proposes the ids your panel would produce now** (#252), in your installation's naming style, leaving unique ids and statistics
  untouched.
- **The README described Battery Power's sign backwards**, since the sensor has always reported discharging as positive (#184) and only the documentation was
  ever wrong.
- **A breaker your panel refuses to operate now says so**, reporting the panel's own reason where you pressed it instead of a traceback in the log and a toggle
  that quietly springs back.
- **A control command that never reached your panel now says so**, reported where you issued it rather than only in the log and stating plainly that nothing was
  queued.

### Security

- **The panel's certificate authority is pinned before your passphrase is ever sent**, so the registration exchange that carries it — and everything after — no
  longer crosses your network in the clear.
- **A changed authority stops the integration and raises a repair** carrying both fingerprints, because a legitimate rotation and an impersonated panel look
  identical from here.
- **Four new options decide who may operate the panel**: administrators only, no commands without a logged-in user, an admin-only control lock, and a two-second
  relay debounce.
- **`Administrators only` does not cover an automation a non-admin triggered**, because Home Assistant gives an automation a fresh context with no user on it
  and there is then nothing to hold to the admin test; switch off **Allow control without a logged-in user** if you want those refused too.
- **Every control command is now recorded** in the logbook, on the event bus as `span_panel_control_command`, and at `INFO`, attributed to the automation that
  issued it rather than to nobody.
- **A new [Security](README.md#security) section in the README** covers what rotation costs and the deployment choices that actually bound the panel's exposure.

### Known limitations

- **A panel reachable only by a single-label name — one with no dot and no domain — cannot complete a pinned setup by that name**, because nothing registers a
  name that is not a fully qualified domain, so the certificate never comes to name it. Set that panel up by its IP address, or by the `.local` name shown in
  the mobile app.
- **A discovered address this entry's authority rejects is refused with a log warning and nothing else** — if the panel really has moved, use **Reconfigure** on
  the entry, which checks the new address against the standing pin before storing it. A panel whose certificate does not yet name where it now answers is moved
  by reconfiguring to a fully qualified domain name, which asks the panel to regenerate its certificate around it, or to the `.local` name its certificate
  already covers; a bare new IP address the certificate does not name is refused, because every connection after the flow would reject it too.

## [2.0.8] - 5/2026

### Fixed

- **Integration reconnects automatically after a panel firmware upgrade** — previously, if the panel renewed its security certificate (for example during a
  firmware update), the integration could get stuck offline and require a manual reload from the Devices & Services page. It now recovers on its own.
- **Non-default panel ports now connect correctly** — panels configured to use a port other than the default are reached on the right port at startup.

## [2.0.7] - 5/2026

### Fixed

- **Door sensor no longer shows "Unavailable" when the panel reports an unknown door state** — The underlying firmware reports the door state as `UNKNOWN`
  rather than `OPEN` or `CLOSED` on boot. The door sensor now correctly shows "Unknown" state instead of becoming unavailable. The same fix applies to the
  grid-islandable and BESS connected binary sensors.

- **Energy statistics no longer spike when the panel reconnects quickly after an integration reload** — If the panel came back online within ~1 second of a
  reload (e.g. a brief network blip or panel restart), the dip compensation offset could fail to apply before the first coordinator update fired, causing HA
  statistics to record the raw panel counter as a fresh counter-reset value and permanently inflate cumulative energy totals. The offset is now restored before
  the coordinator listener is registered.

- **Favorites view no longer goes blank** after returning to Home Assistant from a backgrounded browser tab.
- **Circuit names display fully on narrow displays** — the row folds to a second line when the name would otherwise truncate.
- **Favoriting an EVSE now shows it as a device card** instead of a circuit row, matching the By Panel view.

### Changed

- **Dashboard now ships its own frontend components** so it no longer breaks when Home Assistant migrates its internal UI library (per
  [Frontend Component Updates 2026.4](https://developers.home-assistant.io/blog/2026/03/25/frontend-component-updates-2026.4)). No visual change; bundle grows
  ~500 KB.

## [2.0.6] - 4/2026

### Added

- **By Activity and By Area views** — Two new circuit views available in both the integration panel and the Lovelace card (span-card 0.9.2):
  - By Activity: circuits sorted by power consumption with expandable graphs and search filtering
  - By Area: circuits grouped by Home Assistant area with live area registry updates
  - Shared tab bar across panel and card with configurable text/icon style
- **Cross-panel Favorites view** (span-card 0.9.4) — A synthetic "Favorites" entry in the dashboard panel dropdown aggregates favorited circuits and sub-devices
  (BESS, EVSE) across every configured SPAN panel into a single workspace. Heart toggles in the Graph Settings and per-circuit / per-sub-device side panels
  persist favorites and the view to the integration storage so the Favorites view is reconstituted on restart. See the Favorites explanation in the frontend
  dashboard link via the README.md.

### Fixed

- **Dashboard goes blank after idle** — Panel and card migrated to LitElement and refresh after losing focus (span-card 0.9.1)
- **Dashboard graph fidelity** — Circuit charts now use step interpolation instead of linear, eliminating misleading diagonal ramps between data points.
  Continuous signals (PV solar output, BESS SoC/SoE) retain linear interpolation to faithfully represent their gradual behavior.
- **Panel status showing "Connected" while the panel is offline** — the panel status sensor now reflects the true connection state and updates within a second
  of the panel going offline or coming back online (including the bump to span-panel-api v2.6.2)

## [2.0.5] - 4/2026

### Added

- **Current monitoring and dashboard** — Real-time monitoring of circuit and mains current draw, managed from a new sidebar panel with Panel, Monitoring, and
  Settings tabs.
  - Configurable spike and continuous overload thresholds (percentage of breaker rating, window duration, cooldown)
  - Per-circuit and per-mains-leg threshold overrides with reset-to-global
  - Notification targets and device trackers
  - Persistent HA notifications and event bus alerts
  - Customizable notification title and message templates with placeholder substitution
  - Breaker grid view with live utilization indicators, shedding icons, and per-circuit side panel

- **Frontend i18n** — Dashboard panel and card editor translated into English, Spanish, French, Japanese, and Portuguese.

- **Local brand images** — Icon and logo assets are now shipped inside the integration (`brand/` directory) instead of relying on the Home Assistant brands CDN.
  Requires Home Assistant 2026.3 or later.

### Changed

- **Services use entity IDs** — Monitoring services accept entity IDs instead of internal circuit UUIDs, matching HA conventions.
- **`span-panel-api` updated to 2.5.1** — Improved HTTP connection handling and performance.
- **`span-card`** no longer needs to be loaded through a custom HACS repository; it is loaded by the integration and can be embedded into dashboards. If using
  the `span-card` separately from the built-in dashboard, remove the custom resource.

### Fixed

- **Circuit switch toggle bounce** — Toggling a breaker switch no longer bounces (changes → reverts → settles).

- **Breaker rating and nameplate capacity sensors** — Corrected device classes on breaker ratings (main and per-circuit) and BESS/PV nameplate capacity sensors.
  These are static configuration values that rarely change, so they are now disabled by default in new installs to reduce recorder writes. The data is still
  available via the panel topology service; enable the sensors from entity settings if you need them in dashboards or automations.

## [2.0.4] - 3/2026

### Added

- **Grid Power sensor** — New `Grid Power`. Previously only `Current Power` (upstream lugs measurement) was available; the new sensor surfaces the panel's own
  grid power accounting alongside Battery Power, PV Power, and Site Power. Without BESS `Grid Power` is the same as `Current Power`. Note that if your panel has
  an integrated BESS and the BESS loses communication with the panel the Grid Power sensor is not accurate. In such a case HA would need a current clamp
  upstream of the BESS to accurately reflect whether the Grid is up.
- **FQDN registration support** — Config flow detects FQDN-based connections and registers the domain with the panel for TLS certificate SAN inclusion. Blocked
  by an upstream API permission issue ([SPAN-API-Client-Docs#10](https://github.com/spanio/SPAN-API-Client-Docs/issues/10)); the integration falls back to
  IP-based connections until resolved.

### Changed

- **Simulation moved to dedicated add-on** — Panel cloning and simulation are no longer part of the integration's options flow. A new `export_circuit_manifest`
  service provides panel parameters to the standalone SPAN Panel Simulator add-on, which now supports upgrade modeling
  (evaluate firmware or integration upgrades in a sandbox before applying them to your real panel) and panel clone (replicate your panel's circuit layout for
  testing).

### Fixed

- **MQTT broker connection** — The eBus broker connection now uses the panel host from zeroconf discovery or user configuration instead of the panel-advertised
  `.local` address, which may not resolve in all HA environments (#193).

- **PV nameplate capacity unit** — Corrected the PV nameplate capacity sensor unit to watts.

- **Recorder database growth** — Energy sensors still expose grace-period and dip-compensation diagnostics, plus circuit `tabs` and `voltage`, on the entity,
  but those attributes are no longer written to the recorder, which greatly reduces churn in the `state_attributes` table (#197).

## [2.0.3] - 3/2026

### Fixed

- **Force dependency re-resolution** — Version bump to ensure HACS re-installs `span-panel-api` for users who had the earlier 2.0.2 release. Users upgrading HA
  without re-downloading the integration could be left with a stale library missing required imports. (#191)

## [2.0.2] - 3/2026

### Fixed

- **Panel size always available** — `panel_size` is now sourced from the Homie schema by the underlying `span-panel-api` Previously some users could see fewer
  unmapped sensors when trailing breaker positions were empty. Topology service reflects panel size.
- **Battery power sign inverted** — Battery power sensor now uses the correct sign convention. Previously, charging was reported as positive and discharging as
  negative, which caused HA energy cards to show the battery discharging when it was actually charging. The panel reports power from its own perspective; the
  sensor now negates the value to match HA conventions (positive = discharging), consistent with how PV power is already handled. (#184)
- **Idle circuits showing -0W** — Power sensors that negate values (PV circuits, battery, PV power) could produce IEEE 754 negative zero (`-0.0`) when the
  circuit was idle, causing HA to display `-0W` instead of `0W`. All negation sites now normalize zero to positive. (#185)
- **Net energy inconsistent with dip-compensated consumed/produced** — When energy dip compensation was enabled, consumed and produced sensors applied an offset
  but net energy computed from raw snapshot values, causing a visible mismatch. Net energy now reads dip offsets from its sibling sensors so the displayed value
  always equals compensated consumed minus compensated produced.

## [2.0.1] - 3/2026

**This is the release that moved the integration to the SPAN official eBus API**, which every release since reads and every panel now runs. The prerequisites
below applied while panels were still being updated to `spanos2/r202603/05`; they are recorded here for history.

### Breaking Changes

- Required firmware `spanos2/r202603/05` or later (the eBus MQTT API)
- You had to already be on v1.3.0 or later of the SpanPanel/span integration to upgrade
- After upgrading, you must re-authenticate using your **panel passphrase** (found in the SPAN mobile app under On-premise settings) or **proof of proximity**
  (open and close the panel door 3 times). See the [README](README.md) for details.
- If you were running a beta or RC, ensure you reload the integration after upgrade
- `Cellular` binary sensor removed — replaced by `Vendor Cloud` sensor
- `DSM Grid State` deprecated — still available, but users should rely on `DSM State` as `DSM Grid State` may be removed in a future version since it is an
  alias for `DSM State`
- **Sensor state values are now lowercase** — The following sensors now report lowercase state values with translated display names. Automations or scripts that
  compare against the old uppercase values must be updated:
  - `DSM State`: `DSM_ON_GRID` → `dsm_on_grid`, `DSM_OFF_GRID` → `dsm_off_grid`
  - `DSM Grid State`: same as DSM State (deprecated alias)
  - `Current Run Config`: `PANEL_ON_GRID` → `panel_on_grid`, `PANEL_OFF_GRID` → `panel_off_grid`
  - `Main Relay State`: `CLOSED` → `closed`, `OPEN` → `open`

  The UI displays localized names (e.g., `dsm_on_grid` displays as "On Grid"). Automations use the lowercase values shown above. This change was made to support
  translations in enumerations.

### New Features

- **EVSE (SPAN Drive) Support**: Each commissioned EV charger appears as a sub-device (e.g., "Main House SPAN Drive (Garage)")
- **BESS sub-device**: Battery entities live on a dedicated BESS sub-device
- **Energy Dip Compensation**: Automatically compensates when the panel reports lower energy readings for `TOTAL_INCREASING` sensors, maintaining a cumulative
  offset to prevent negative spikes in the energy dashboard. Enabled by default for new installs; existing installs can enable via General Options. Includes
  diagnostic attributes (`energy_offset`, `last_dip_delta`) and persistent notifications.
- Real-time MQTT push via eBus broker — no more polling intervals
- **Grid Forming Entity (GFE) sensor** — shows the panel's current grid-forming power source (GRID, BATTERY, PV, GENERATOR, NONE, UNKNOWN). Identifies which
  source provides the frequency and voltage reference.
- **GFE Override button** — publishes a temporary `GRID` override when the battery system (BESS) loses communication and the GFE value becomes stale. The BESS
  automatically reclaims control when communication is restored. See [Grid Forming Entity](entities.md#grid-forming-entity) for details
- `Site Power` sensor (grid + PV + battery from power-flows node)
- **Panel diagnostic sensors**: L1/L2 Voltage, Upstream/Downstream L1/L2 Current, Main Breaker Rating — promoted from attributes to dedicated diagnostic
  entities
- **Circuit Current and Breaker Rating sensors**: promoted from circuit power sensor attributes to dedicated per-circuit entities (conditionally created when
  the panel reports the data)
- **PV metadata sensors**: PV Vendor, PV Product, Nameplate Capacity — on the main panel device (conditionally created when PV is commissioned)
- **Grid Islandable binary sensor**: indicates whether the panel can island from the grid (conditionally created)
- `PV Power` sensor with inverter metadata attributes (vendor, product, nameplate capacity)
- **Reconfigure flow** — update the panel host/IP address without removing and re-adding the integration.
- Circuit Shed Priority select now works — controls off-grid shedding (NEVER / SOC_THRESHOLD / OFF_GRID)
- Panel size and Wi-Fi SSID as software version attributes

### Removed

- Post-install entity naming pattern switching — the naming pattern is now set once during initial setup. The `EntityIdMigrationManager` and all associated
  migration machinery have been removed
- `cleanup_energy_spikes` and `undo_stats_adjustments` services — energy dip compensation handles counter dips automatically. For existing historical spikes,
  use Developer Tools > Statistics to adjust individual entries

### Developer / Card Support

- **WebSocket Topology API**: New `span_panel/panel_topology` WebSocket command that returns the full physical layout of a panel in a single call — circuits
  with breaker slot positions, entity IDs grouped by role, and sub-devices (BESS, EVSE) with their entities. See [WebSocket API Reference](websocket-api.md) for
  schema and examples

### Improvements

- `DSM State` — multi-signal heuristic deriving grid connectivity from battery grid-state, dominant power source, upstream lugs power, and power-flows grid
- `Current Run Config` — full tri-state derivation (PANEL_ON_GRID / PANEL_OFF_GRID / PANEL_BACKUP)
- Configurable snapshot update interval (0–15s, default 1s) reduces CPU on low-power hardware

## [1.3.1] - 2026-01-19

### 🐛 Bug Fixes

- **Fix reload loop when circuit name is None (#162)**: Fixed infinite reload loop that caused entity flickering when the SPAN panel API returns None for
  circuit names. Uses sentinel value to distinguish between "never synced" and "circuit name is None" states. When circuit name is None, entity name is set to
  None allowing HA to use default naming behavior. Thanks to @NickBorgers for reporting and correctly analyzing a solution. @cayossarian.

- **Fix spike cleanup service not finding legacy sensor names (#160)**: The `cleanup_energy_spikes` service now correctly finds sensors regardless of naming
  pattern (friendly names, circuit numbers, or legacy names without `span_panel_` prefix). Also adds optional `main_meter_entity_id` parameter allowing users to
  manually specify the spike detection sensor when auto-detection of main meter fails or that sensor has been renamed. Thanks to @mepoland for reporting.
  @cayossarian.

### 🔧 Improvements

- **Respect user-customized entity names**: When a user has customized an entity's friendly name in Home Assistant, the integration skips name sync for that
  entity. @cayossarian

## [1.3.0] - 2025-12-31

### 🔄 Changed

- **Bump span-panel-api to v1.1.14**: Recognize panel Keep-Alive at 5 sec, handle httpx.RemoteProtocolError defensively. Thanks to
  @NickBorgersOnLowSecurityNode.

## [1.2.9] - 2025-12-25

### ✨ New Features

- **Energy Spike Cleanup Service**: New `span_panel.cleanup_energy_spikes` service to detect and remove negative energy spikes from Home Assistant statistics
  caused by panel firmware updates. Includes dry-run mode for safe preview before deletion.
- **Firmware Reset Detection (Beta)**: Monitors the main meter energy sensor for errant decreases (negative energy deltas over time). Sends a persistent
  notification when detected, guiding users to adjust statistics if desired.

### 🔄 Changed

- **Removed Decreasing Energy Protection**: Reverted the TOTAL_INCREASING validation that was ignoring decreasing energy values that were thought to occur
  during a limited number of updates but turned out to be permanent under-reporting of SPAN cloud data that manifested during firmware updates. The bug is on
  the SPAN side and can result in spikes in energy dashboards after firmware updates. See the Trouble-Shooting section of the README.md for more information.

### 📝 Notes

- A future release may implement local energy calculation from power values to eliminate both the freezing issue and negative spikes.

## [1.2.8] - 2025-12-10

### 🔧 Technical Improvements

- **Fix total increasing sensors** against receiving data that is less than previously reported
- **Fix feedthrough sensor types** now set to TOTAL instead of TOTAL_INCREASING

## [1.2.7] - 2025-11-29

### 🔧 Technical Improvements

- **Offline Listener Fix**: Fixed simulation listener to prevent being called when not in simulation mode
- **Grace Period Restoration**: Fixed grace period algorithm to properly restore previous good values from Home Assistant statistics on restart, ensuring energy
  sensors report accurately after system restarts
- **CI/CD Dependencies**: Updated GitHub Actions checkout action to version 6

## [1.2.6] - 2025-09-XX

### 🔧 Technical Improvements

- **Panel Level Net Energy**: Add net energy sensors for main meter and feed-through (consumed - produced)
- **Net Energy Config Options**: Added separate config options to enable/disable panel, circuit, leg-based net energy. Disabling circuit net energy can help
  resource constrained installations since the sensors are not created or updated
- **Circuit Naming Logic**: Fixed logic for circuit-naming patterns to ensure proper entity ID generation and panel prefixes (fresh installs only)
- **Entity ID naming Choices**: Restored the ability to change entity ID naming patterns in live panels (circuit tab-based sensors only, not panel)
- **Panel Friendly Name Sync**: Fixed regression in panel circuit name synchronization. A new install will sync all friendly names once on the first refresh and
  anytime a user changes a name in the SPAN mobile app.
- **API Optimization**: Removed unnecessary signal updates to improve performance and reduce overhead
- **API Dependencies**: Updated span-panel-api OpenAPI package to version 1.1.13 to remove the cache
- **Resolve Cache Config Entry Defect**: Fixed an issue where a 1.2.5 config entry could attempt to set up a cache window in the underlying OpenAPI library that
  was invalid

## [1.2.5] - 2025-09-XX

### 🔧 Technical Improvements

- **Circuit Based Naming**: Circuit based entity_id naming was not using both tabs in the name. Existing entity IDs are unchanged except for fresh installs.
- **Switches and Selects Naming**: were creating proper IDs but not looking up migration names in 1.2.4

## [1.2.4] - 2025-09-XX

### 🔧 Technical Improvements

- **Performance**: Revert to native sensors (non-synthetic) to avoid calculation engine for simple math. Features like net energy, OpenAPI, simulation are still
  present. We may reintroduce the synthetic engine later in a modified form to allow users to add attributes, etc.
- **Fix sensor circuit-based naming**: For new installations with circuit naming provide consistent behavior where all circuits, other than panel have circuit
  names related to the tab (120V) or tabs (240V). We do not modify entity IDs, so if an installation had faulty names from a previous release those must be
  renamed manually
- **Fix Faulty Legacy Single Panel Config**: Provided a repair for a pre-1.0.4 upgraded release where the config entry was missing the device unique ID (serial
  number), causing the new migration for normalized unique keys to fail. This repair only works for single panel installs because we derive the serial number
  from the entities and if more than one serial number is found we cannot determine which config the serial number would match.
- **Fixed Unmapped Tab Behavior for Offline Panel**: Unmapped tab sensors reported erroneous values when the panel was offline

## [1.2.3] - 2025-08-XX Rescinded for performance regression

## [1.2.2] - 2025-06-XX

### Major Upgrade

**Before upgrading to version 1.2.3, please backup your Home Assistant configuration and database.** This version introduces some architectural changes. While
we've implemented migration logic to preserve your existing entities and automations, it's always recommended to have a backup before major upgrades.

### 🚀 Features

- **Grace Period Algorithm**: Developed by @sargonas, keeps statistics from reporting wild spikes and gaps during intermittent outages by providing the previous
  known good value for a grace period
- **Voltage and Amperage Attributes**: Added attributes for voltage and amperage to each power sensor for threshold automations
- **Panel Tabs Attributes**: Added attribute to each sensor to see the specific panel tabs (spaces) associated with sensor
- **Unmapped Tab Sensors**: Added hidden circuits for tabs that are not part of a circuit reported directly by the panel. The user may make these tab sensors
  visible.
- **Panel Offline Sensor**: Added a sensor that indicates whether the panel is offline (cannot return data to the integration)
- **State Visibility**: Attributes show you the formula used in the sensor calculation for grace periods and net energy
- **Net Energy Sensors**: New net energy sensors calculate `consumed energy - produced energy` for circuits, panels, and tab-based solar installations,
  providing real-time net energy consumption/generation data
- **Panel Simulation**: You can clone your own panel or set up a simulation for energy usage based on predefined patterns. You can also take the panel offline
  to see how the grace periods for energy respond. We may extend this feature in order to allow modeling of energy usage or integration with other sensors or
  utilities.

### OpenAPI Support

- **OpenAPI Specification**: Integration now uses the OpenAPI specification provided by the SPAN panel for reliable foundation
- **Future Interface Changes**: Provides reliable foundation for future interface changes

### Simulation Support

- **Virtual Panel Templates**: Support for adding configuration entries for virtual panels based on templates that produce typical power and energy
- **Import/Export Profiles**: You can import or export the simulation profile and even clone your existing panel

### Network Configuration

- **Configurable Timeouts and Retries**: Connection options for different network environments
  - **Timeout Settings**: Customize connection and request timeouts for slower networks
  - **Retry Configuration**: Configure automatic retry attempts for transient network issues
- **SSL/TLS Support**: Added SSL support for remote panel access scenarios
  - **Local Access**: Standard HTTP connection for panels on local network
  - **Remote Access**: HTTPS support for accessing panels through secure proxies

### Circuit Management

- **Circuit Name Sync**: Automatic friendly name updates when circuits are renamed in the SPAN panel
- **Custom Name Preservation**: Custom entity friendly names in Home Assistant are preserved and won't be overwritten during sync
- **Re-enable Sync**: Clear custom name in Home Assistant to re-enable sync for customized entities

### Entity Naming Patterns

- **Configurable Entity Naming**: Provides configurable entity naming patterns upon initial setup
- **Friendly Names Pattern**: Entity IDs use descriptive circuit names (e.g., `sensor.span_panel_kitchen_outlets_power`)
- **Circuit Numbers Pattern**: Entity IDs use stable circuit numbers (e.g., `sensor.span_panel_circuit_15_power`)
- **Pattern Selection**: Choose between friendly names (recommended for new installations) or circuit numbers (stable entity IDs)

### 🔧 Technical Improvements

#### Migration Support

- **Legacy Support**: Pre-1.0.4 installations can only migrate forward to friendly names with device prefixes

### ⚠️ Breaking Changes

- **Major Architectural Changes**: Version 1.2.3 introduces significant architectural changes
- **Backup Required**: Users must backup Home Assistant configuration and database before upgrading
- **Migration Required**: Existing installations require migration to new schema

### 📝 Documentation

- **Simulation Guide**: Documentation for building custom simulation profiles
- **Troubleshooting Section**: Enhanced troubleshooting information

### 🔄 HACS Upgrade Process

This integration should handle migrating your entities seamlessly. Any entity IDs or names should be retained. We do migrate all the unique keys by properly
renaming these in the entity registry so the user should not see any difference.

- **Backup Instructions**: Check backup requirements before upgrade
- **Automation Verification**: Check automations for correct entity ID references

### 👥 Acknowledgments

- **@cayossarian**: Developed the synthetic engine, OpenAPI package, simulator
- **@sargonas**: Researched and developed the grace period algorithm that keeps statistics from reporting wild spikes and gaps during intermittent outages

---

## [1.1.0] - Previous Version

### 🚀 Features

- Basic SPAN Panel integration
- Circuit monitoring and control
- Power and energy sensors
- Panel status monitoring

### 🔧 Technical

- Initial integration release
- Basic API communication
- Entity creation and management

---

## [1.0.4] - Legacy Version

### 🔧 Technical

- Legacy entity naming support
- Device prefix requirements for friendly names
- Pre-migration schema support
