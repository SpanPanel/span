"""Keep a charger on one card when its key moves under its device id.

The library keys each charger in `snapshot.evse` by its serial where it
publishes one and by its wire device id otherwise, and a charger's card and
every entity on it are identified by that key (`util.evse_device_identifier`,
`id_builder.build_evse_unique_id`). So the key moves when a serial arrives after
a setup that read the charger without one, and moves back when a setup reads it
before the serial is replayed, and to another serial when another unit is put
in under the same device id. Left alone, each move built a second card under
the new key, with new entities whose entity ids took `_2`, and left the first
card and its history unavailable beside it.

This module records, per entry, the key each charger's card was built under,
by the charger's device id (`SpanEvseSnapshot.device_id`). The next setup finds
each recorded charger by its key, else by its device id (`util.charger_for`),
and where its key moved, re-keys the card
in place before the platforms build it (`charger_card_moves`, carried out by
`device_id_rekey.async_rekey_charger_cards`): its device, entity ids, history
and settings stay. In the running session the card's entities read the
charger the same way, so a serial arriving mid-session leaves them reading.

A charger replaced under the same device id is followed as a battery is: its
card and entity ids carry on, and the changed-serial rule (`card_identity`)
writes the new unit's identity onto the card. One under a new device id is
another charger, with a card of its own. A
departed charger's entry is kept, so a charger that returns finds its card,
until its owner deletes the card (`async_forget_card`).

**An install upgrading to this release** has no record yet. Where its charger
is now keyed by a serial and the entry already has a card under the charger's
device id, that card was built while the serial was late, and it is recorded
as built under the device id so it moves. The other direction cannot be
recognised without a record: a card built under a serial, read once without
it, still gets a second card at that first setup, after which the record
covers it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import logging
from typing import TYPE_CHECKING, Final, TypedDict

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from span_panel_api import SpanEvseSnapshot, SpanPanelSnapshot

from .const import (
    DOMAIN,
    EVSE_CHARGE_CURRENT_LIMIT_KEY,
    EVSE_CHARGING_KEY,
    EVSE_EV_CONNECTED_KEY,
    EVSE_LOCK_KEY,
    EVSE_PANEL_LINK_KEY,
)
from .id_builder import build_evse_unique_id
from .sensor_definitions import EVSE_SENSORS
from .util import EMPTY_EVSE, charger_for, evse_device_identifier

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .runtime import SpanPanelConfigEntry

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION: Final = 1

_CARD_ENTITIES: Final[tuple[tuple[str, str], ...]] = (
    *(("sensor", description.key) for description in EVSE_SENSORS),
    ("binary_sensor", EVSE_CHARGING_KEY),
    ("binary_sensor", EVSE_EV_CONNECTED_KEY),
    ("binary_sensor", EVSE_PANEL_LINK_KEY),
    ("lock", EVSE_LOCK_KEY),
    ("number", EVSE_CHARGE_CURRENT_LIMIT_KEY),
)
"""`(domain, description key)` of every entity a charger's card can carry under the charger's key.

The feed circuit's sensors, which the card also shows, are keyed by the
circuit and do not move with the charger.
"""


class StoredChargerCards(TypedDict):
    """The one shape this module writes."""

    cards: dict[str, str]
    """`{charger device id: key}`: the key each charger's card was built under, by the charger's device id."""


type RekeyChargerCards = Callable[[Mapping[str, str]], Awaitable[None]]
"""Re-keys each charger's card in place, `{old key: new key}`: `device_id_rekey.charger_card_rekeyer`."""


def charger_card_unique_ids(serial: str, key: str) -> dict[tuple[str, str], str]:
    """Return the unique id of every entity charger `key`'s card can carry, by domain and description key.

    Built with `build_evse_unique_id`, as every charger entity builds its own,
    over the closed set they are built from (`_CARD_ENTITIES`).
    """
    return {
        (domain, description_key): build_evse_unique_id(serial, key, description_key)
        for domain, description_key in _CARD_ENTITIES
    }


def read_cards(stored: object) -> dict[str, str]:
    """Return the recorded cards, or none where the file is absent or not what this module wrote.

    This runs inside `async_setup_entry`, where an exception would leave the
    entry in SETUP_ERROR; an unreadable record costs only the re-key of a card
    whose key moved.
    """
    if not isinstance(stored, dict):
        return {}
    cards: object = stored.get("cards")
    if not isinstance(cards, dict):
        return {}
    return {
        device_id: key
        for device_id, key in cards.items()
        if isinstance(device_id, str) and isinstance(key, str)
    }


def cards_with_upgrade_seed(
    snapshot: SpanPanelSnapshot,
    cards: Mapping[str, str],
    has_card: Callable[[str], bool],
) -> dict[str, str]:
    """Return `cards` with each unrecorded charger whose card was built under its device id recorded so.

    A charger keyed by a serial now, with no record, whose device id names a
    card the entry has (`has_card`, by identifier): that card was built by an
    earlier release while the serial was late. Nothing else is inferred.
    """
    seeded = dict(cards)
    for key, charger in snapshot.evse.items():
        device_id = charger.device_id
        if (
            device_id is not None
            and device_id not in seeded
            and key != device_id
            and has_card(evse_device_identifier(snapshot.serial_number, device_id))
        ):
            seeded[device_id] = device_id
    return seeded


def charger_card_moves(snapshot: SpanPanelSnapshot, cards: Mapping[str, str]) -> dict[str, str]:
    """Return `{old key: new key}` for each recorded card whose charger's key moved.

    The charger is the one `charger_for` finds, so a card moves only where
    the charger under its key or its device id is published under another
    key: a serial that arrived or was withheld, or a replacement under the
    same device id. A departed charger and an unchanged key move nothing.
    """
    moves: dict[str, str] = {}
    for device_id, key in cards.items():
        charger = charger_for(snapshot, key, device_id)
        if charger is not EMPTY_EVSE and charger.node_id != key:
            moves[key] = charger.node_id
    return moves


def cards_after(snapshot: SpanPanelSnapshot, cards: Mapping[str, str]) -> dict[str, str]:
    """Return the cards to record after this setup: those it builds, and those of departed chargers.

    Each charger in the snapshot by its device id and key, as the platforms
    build its card; a recorded charger no longer published keeps its entry,
    so its card is found when it returns.
    """
    built = {
        charger.device_id: key
        for key, charger in snapshot.evse.items()
        if charger.device_id is not None
    }
    departed = {
        device_id: key
        for device_id, key in cards.items()
        if device_id not in built and charger_for(snapshot, key, device_id) is EMPTY_EVSE
    }
    return {**departed, **built}


def card_charger(
    snapshot: SpanPanelSnapshot, key: str, cards: Mapping[str, str]
) -> SpanEvseSnapshot:
    """Return the charger the card built under `key` reads, by the device id recorded for it; `EMPTY_EVSE` if it is gone."""
    device_id = next((device for device, card in cards.items() if card == key), None)
    return charger_for(snapshot, key, device_id)


def store_for(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> Store[StoredChargerCards]:
    """Per entry. A `Store`, not config entry data: writing entry data during setup fires the update listener."""
    return Store(hass, _STORE_VERSION, f"{DOMAIN}.charger_cards.{entry.entry_id}")


async def async_resolve_charger_cards(
    hass: HomeAssistant,
    entry: SpanPanelConfigEntry,
    snapshot: SpanPanelSnapshot,
    rekey_cards: RekeyChargerCards,
) -> None:
    """Re-key each charger's card whose key moved, and record the cards this setup builds; before the platforms.

    The cards are re-keyed (`rekey_cards`) before the record is written,
    which then names the keys the platforms build them under. Written only
    where it changes.
    """
    store = store_for(hass, entry)
    stored = await store.async_load()
    recorded = read_cards(stored)
    registry = dr.async_get(hass)
    cards = cards_with_upgrade_seed(
        snapshot,
        recorded,
        lambda identifier: (
            registry.async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
            is not None
        ),
    )
    moves = charger_card_moves(snapshot, cards)
    if moves:
        await rekey_cards(moves)
    after = cards_after(snapshot, cards)
    if after != recorded:
        await store.async_save(StoredChargerCards(cards=after))


async def async_load_cards(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> dict[str, str]:
    """Return the recorded cards, as the last setup wrote them."""
    return read_cards(await store_for(hass, entry).async_load())


async def async_forget_card(hass: HomeAssistant, entry: SpanPanelConfigEntry, key: str) -> None:
    """Drop charger `key`'s card from the record, as its owner deleted it: no later setup re-keys it."""
    store = store_for(hass, entry)
    cards = read_cards(await store.async_load())
    kept = {device_id: card for device_id, card in cards.items() if card != key}
    if kept != cards:
        await store.async_save(StoredChargerCards(cards=kept))


async def async_forget_charger_cards(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> None:
    """Drop the record with the entry, as `bess_binding.async_forget_bess_binding` drops its own."""
    await store_for(hass, entry).async_remove()
