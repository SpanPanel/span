# Battery Power and PV Power on the panel's device

From 2.4.0, Battery Power and PV Power are on the panel's device in Home Assistant, beside Grid Power and Site Power. They are the panel's own measurements of
the battery and solar flows, and the panel reports them as its own. Earlier releases showed Battery Power on the **Battery** device and PV Power on the
**Solar** device. The first time 2.4.0 sets a panel up, it moves the two entities to the panel's device. This page describes what that move changes and what it
leaves alone.

## What stays the same

- **Entity IDs and unique IDs.** Each entity keeps its entity ID, unique ID, history and long-term statistics, so automations, scripts and dashboards that use
  entity IDs keep working.
- **Displayed names, in most installations.** Where you have not renamed the panel, the Battery or Solar device, or the entity, and the entity has no area of
  its own, each name shows as before, such as "Span Panel Battery Battery Power" and "Span Panel Solar PV Power".
- **Areas, in most installations.** An entity that had an area of its own keeps it. An entity that was in the Battery or Solar device's area stays in that area:
  where the panel's device is in a different area, the move gives the entity that area as its own. The one exception is below.

## What changes

- **The device.** `device_entities()` of the Battery or Solar device no longer lists Battery Power or PV Power, and `device_id()`, `device_name()` and
  `device_attr()` of either entity answer for the panel's device.
- **Automations built from a device.** A device trigger or condition set up through the Battery or Solar device for one of these entities keeps working while
  that device exists, and stops once the device is deleted. Re-create it on the panel's device.
- **Cards filtered by device.** A card or list filtered on the Battery or Solar device no longer shows these entities. Filter on the panel's device instead.
- **The SPAN Panel card.** The Battery tile shows the battery's own power, with the panel's Battery Power as a site total, as the Solar tile shows PV Power. A
  tile set to show Battery Power or PV Power among its entities no longer lists it there, because the entity is not on that device.
- **Deleting the Battery or Solar device.** A Battery device whose battery the panel no longer reports, or a Solar device whose inverter or solar circuit the
  panel no longer reports, can be deleted from its device page. Battery Power and PV Power stay on the panel's device.
- **An entity disabled with its device.** Where you disabled the Battery or Solar device, Battery Power or PV Power was disabled with it. On the panel's device
  Home Assistant enables it again, starts recording it, and reloads the integration about 30 seconds later. The notice lists it, and you can disable it again in
  its entity settings. An entity you disabled yourself stays disabled.
- **Solar reported only as a power flow.** Where the panel reports solar power without an inverter or a solar circuit, such as solar DC-coupled into a battery,
  there is no Solar device. PV Power on the panel's device reports that power. On an installation upgraded from an earlier release, the Solar device stays, with
  PV Vendor, PV Product and PV Nameplate Capacity unavailable, and can be deleted.

## Names and areas that change

An entity's displayed name puts its device's name in front of its own, unless the entity has an area of its own. The entity's `friendly_name` attribute always
puts the device's name in front. So where you renamed something, or the entity has an area of its own, a name can change:

| Your installation                                                               | What changes                                                                                                                                                                |
| ------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The entity has an area of its own                                               | Its `friendly_name` starts with the panel's name, such as "Span Panel Battery Power", where it started with the Battery device's. The displayed name stays "Battery Power". |
| The Battery or Solar device is in an area, and the panel's device is in another | The entity keeps that area as its own, so its displayed name drops the device's name, such as "Battery Battery Power". Its `friendly_name` stays as it was.                 |
| The Battery or Solar device is in no area, and the panel's device is in one     | The entity is in the panel's area.                                                                                                                                          |
| You gave the entity a name                                                      | The panel's name is in front of yours where the Battery or Solar device's name was.                                                                                         |
| You renamed the panel, or the Battery or Solar device                           | The panel's name is in front, such as "Main Panel Battery Battery Power".                                                                                                   |

The integration does not change a name you gave an entity, and does not change its entity ID. **Recreate entity IDs** offers an ID built from the name now
displayed, so it may offer a new one where the displayed name changed.

## The notice

After the move, a repair, **SPAN Panel Battery Power and PV Power moved to the panel**, lists the displayed names and areas that changed, and an entity enabled
again because it had been disabled with its device. It appears only where the move changed one of these, and it is informational: dismiss it once you have read
it.

## Going back to an earlier release

To go back, restore a backup taken before the upgrade.
