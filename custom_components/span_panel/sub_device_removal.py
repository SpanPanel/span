"""Whether the owner may delete a sub-device's card, and making a deletion that is allowed last.

A card is deleted from Home Assistant's device page, which asks
`async_remove_config_entry_device` first. Two rules decide, for every card a
panel's sub-device has:

1. **A card whose unit the panel still publishes stays.** The next setup would
   build it again, entities and all, so the deletion would not last; it is
   refused, as a live circuit's device already is. The unit is what the card
   reads: the battery card's bound battery, or the batteries together while
   it is unbound (`battery_card_reads_a_battery`); the Solar card's bound
   source, or the panel's solar together, its `power-flows/pv` reading
   included, while it is unbound (`solar_card_reads_a_source`); a battery's,
   an inverter's or a charger's own unit; the microgrid interconnect; or an
   adopted device. The same test builds each card, so a card is refused
   while the next setup would build it, but for two cases that last only
   until a bound inverter's feeds record arrives. While it is pending, the
   Solar card is not built and may be deleted, and the reload the record's
   arrival brings builds it again. And an inverter published under its device
   id is withheld meanwhile: a card already registered under that key is
   refused, though a setup after its deletion would not build it while the
   record is still pending.
2. **A card whose unit has gone may be deleted, and stays deleted.** Whatever
   record would build it again is dropped first: a battery's or a charger's
   own card is dropped from the record that re-keys it when its key moves.
   The battery card, the Solar card, the microgrid interconnect, an inverter
   and an adopted device are built only from what the panel publishes, so
   nothing records them.

Deleting the battery card or the Solar card takes its Battery Power or PV
Power with it, so only a bound card can go, once its unit has; the site's
flows stay on the panel's device as Battery Power Flow and PV Power Flow.

No other unit is linked to a deleted card: a unit published beside it keeps
its own card, entity ids and history. A unit that returns after its card was
deleted is a new card by the rules that place it, and Home Assistant brings
back a deleted card's device and entity ids where the identifiers it is built
under return.

The curation and the announcement records are keyed by wire path and unique
id, and neither builds a device; they stay, so a card that returns under the
same identifiers keeps its curation and is not announced again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .adoption import published_adopted_identifiers
from .bess_binding import (
    async_forget_own_card,
    async_load_own_cards,
    battery_card_reads_a_battery,
    own_card_battery,
)
from .charger_cards import async_forget_card, async_load_cards, card_charger
from .const import DOMAIN
from .helpers import has_mid
from .pv_binding import solar_card_reads_a_source
from .util import (
    EMPTY_BATTERY,
    EMPTY_EVSE,
    battery_key_of_device_identifier,
    bess_device_identifier,
    charger_key_of_device_identifier,
    mid_device_identifier,
    pv_device_ref,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .runtime import SpanPanelConfigEntry, SpanPanelRuntimeData


async def async_allow_sub_device_removal(
    hass: HomeAssistant,
    entry: SpanPanelConfigEntry,
    runtime: SpanPanelRuntimeData,
    identifiers: set[tuple[str, str]],
) -> bool:
    """Return whether the card registered under `identifiers` may be deleted, dropping what would build it again.

    Judged against what the panel publishes now (`coordinator.data`), so a
    unit that left during this session is gone. A device none of whose
    identifiers names one of this panel's cards is allowed, as before: nothing
    here builds it.
    """
    snapshot = runtime.coordinator.data
    serial = snapshot.serial_number
    for domain, identifier in identifiers:
        if domain != DOMAIN:
            continue
        if identifier == bess_device_identifier(serial):
            return not battery_card_reads_a_battery(runtime.bess_binding, snapshot)
        battery_key = battery_key_of_device_identifier(serial, identifier)
        if battery_key is not None:
            own_cards = await async_load_own_cards(hass, entry)
            if own_card_battery(snapshot, battery_key, own_cards) is not EMPTY_BATTERY:
                return False
            await async_forget_own_card(hass, entry, battery_key)
            return True
        if identifier == mid_device_identifier(serial):
            return not has_mid(snapshot)
        charger_key = charger_key_of_device_identifier(serial, identifier)
        if charger_key is not None:
            cards = await async_load_cards(hass, entry)
            if card_charger(snapshot, charger_key, cards) is not EMPTY_EVSE:
                return False
            await async_forget_card(hass, entry, charger_key)
            return True
        pv = pv_device_ref(identifier, serial)
        if pv is not None and pv.inverter_key is not None:
            return pv.inverter_key not in snapshot.pv_inverters
        if pv is not None:
            return not solar_card_reads_a_source(runtime.pv_binding, snapshot)
        if identifier in published_adopted_identifiers(snapshot):
            return False
    return True
