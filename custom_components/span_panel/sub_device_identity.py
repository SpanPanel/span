"""Keep each sub-device card's hardware identity in step with what the panel publishes.

A sub-device's manufacturer, model, serial number and hardware and software
versions reach the device registry when a platform adds one of its entities,
from the snapshot setup read. A value the panel publishes after that snapshot
stayed off the card until the next reload: a MID's `info/model` and
`info/serial-number` can land a few messages after the client's readiness gate
opens, and the card then showed "Unknown" and "Microgrid Interconnect Device"
until a reload happened to read them. This module follows each snapshot
instead, so a late value reaches the card in the running session.

What it writes is what setup writes, by the rule `card_identity` states for a
card the entry already has: a published value; nothing for an unpublished one
while the unit is the same; and, where a changed serial says the card now
describes another unit, every row of the new unit, clearing what it does not
publish. Beyond that rule:

- **Only a device this entry already has**, found by the identifier its card's
  builder in `util` registers it under, within this entry. It never creates or
  removes a device, so a sub-device still exists only where setup created it
  from what the panel declares, and it never writes a fallback.
- **Only the identity rows each card shows.** Never the identifiers, the name
  or `name_by_user`: the name is the integration's naming rules' and the
  user's, not the panel's.
- **Only when it differs** from what the registry stores, so an unchanged
  snapshot writes nothing and fires no registry event.

A charger's card is registered under the charger's key at setup, which the
library makes its serial, or its device id while it has published none. A key
that moves in the running session, as a serial arriving after setup moves it,
leaves the card reading its charger by device id (`util.charger_for`), so the
card keeps following it; the next setup re-keys the card to the new key
(`charger_cards`).
"""

from __future__ import annotations

from collections.abc import Iterator
import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import UNDEFINED, UndefinedType
from span_panel_api import SpanPanelSnapshot

from .bess_binding import battery_for
from .card_identity import (
    CardIdentity,
    battery_identity,
    evse_identity,
    mid_identity,
    pv_identity,
    rows_for_existing,
)
from .const import DOMAIN
from .runtime import SpanPanelConfigEntry, SpanPanelRuntimeData, loaded_runtime_data
from .util import (
    bess_device_identifier,
    bess_unit_device_identifier,
    charger_for,
    evse_device_identifier,
    mid_device_identifier,
    pv_device_identifier,
    pv_inverter_device_identifier,
)

_LOGGER = logging.getLogger(__name__)


def _cards(
    runtime: SpanPanelRuntimeData, snapshot: SpanPanelSnapshot
) -> Iterator[tuple[tuple[str, str], CardIdentity]]:
    """Yield each sub-device card setup can have built, by identifier, with what it reads now.

    Each card reads what its entities read: the battery card and the Solar
    card their binding's source, each battery's own card its battery by the
    key and device id it was built for at this setup (`battery_for`, as
    `OwnBatteryCard.read`), each charger its charger by the key and device id
    it was built for at this setup (`charger_for`, as its entities read it),
    the MID and each inverter with a card of its own as the snapshot carries
    them. A card setup did not build has no device, so the lookup that
    follows passes it by.
    """
    serial = snapshot.serial_number
    yield (
        (DOMAIN, bess_device_identifier(serial)),
        battery_identity(runtime.bess_binding.source(snapshot)),
    )
    for key, battery in runtime.setup_snapshot.batteries.items():
        if runtime.bess_binding.has_own_card(key):
            yield (
                (DOMAIN, bess_unit_device_identifier(serial, key)),
                battery_identity(battery_for(snapshot, key, battery.device_id)),
            )
    if snapshot.mid is not None:
        yield (DOMAIN, mid_device_identifier(serial)), mid_identity(snapshot.mid)
    for key, charger in runtime.setup_snapshot.evse.items():
        yield (
            (DOMAIN, evse_device_identifier(serial, key)),
            evse_identity(charger_for(snapshot, key, charger.device_id)),
        )
    yield (DOMAIN, pv_device_identifier(serial)), pv_identity(runtime.pv_binding.source(snapshot))
    for key, inverter in snapshot.pv_inverters.items():
        if runtime.pv_binding.has_own_card(key):
            yield (DOMAIN, pv_inverter_device_identifier(serial, key)), pv_identity(inverter)


def _changed(row: str | None | UndefinedType, stored: str | None) -> str | None | UndefinedType:
    """Return `row` where it would change what the registry stores, else UNDEFINED, so no call is made for nothing."""
    if row is UNDEFINED or row == stored:
        return UNDEFINED
    return row


@callback
def async_follow_sub_device_identity(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, snapshot: SpanPanelSnapshot
) -> None:
    """Write any identity row a sub-device card shows that `card_identity`'s rule says has changed.

    Nothing before the entry has its runtime data, which names the bindings
    each card reads through; the devices setup is about to register get this
    snapshot's values from their own `DeviceInfo`.
    """
    runtime = loaded_runtime_data(entry)
    if runtime is None:
        return
    registry = dr.async_get(hass)
    for identifier, now in _cards(runtime, snapshot):
        device = registry.async_get_device_by_identifier(identifier, entry.entry_id)
        if device is None:
            continue
        rows = rows_for_existing(now, device.serial_number)
        manufacturer = _changed(rows.manufacturer, device.manufacturer)
        model = _changed(rows.model, device.model)
        serial_number = _changed(rows.serial_number, device.serial_number)
        hw_version = _changed(rows.hw_version, device.hw_version)
        sw_version = _changed(rows.sw_version, device.sw_version)
        if all(
            value is UNDEFINED
            for value in (manufacturer, model, serial_number, hw_version, sw_version)
        ):
            continue
        _LOGGER.debug("Following the panel's published identity for device %s", identifier[1])
        registry.async_update_device(
            device.id,
            manufacturer=manufacturer,
            model=model,
            serial_number=serial_number,
            hw_version=hw_version,
            sw_version=sw_version,
        )
