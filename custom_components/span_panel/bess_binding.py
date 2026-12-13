"""Which battery the battery card's entities read: the one first seen, by its key.

Every install with a battery has its entities on the panel's `{serial}_bess`
card -- Battery Power, state of charge, the battery's metadata and telemetry,
`bess_connected` -- under panel-scoped unique ids. Battery Power reads the
circuit that feeds the bound battery where one does, and the panel's
`power-flows/battery` otherwise (`battery_card_feed`). Before the library reported
each battery, those that read a battery read `snapshot.battery`, which was the
first battery in tree order. The battery is
recorded once, at the first setup that sees one, by its `batteries` key and
its device id, and those entities read it from then on (`source`). Every other
battery gets a card of its own (`has_own_card`, `own_battery_cards`).

**The card is its battery's.** It is built only while the battery it reads is
published: the bound battery, or any battery while the record is unbound or
undecided (`battery_card_reads_a_battery`). The same test refuses its deletion
(`sub_device_removal`), so a card is refused while the next setup would build
it. The two exceptions, a pending Solar record and a withheld inverter key, are
the Solar card's and an inverter's, and end when the record arrives. A bound
battery that is replaced leaves the card unbuilt, its entities unavailable, for
its owner to delete. The record stays on the departed battery, so the new one
gets a card of its own, and the departed one, should it return, gets its card
back.

Where the first setup sees several batteries at once, the registry decides. A
battery card already registered is an install upgrading to this release: its
entities showed the first battery in tree order, `legacy_battery_key`, so the
record binds to that one and no value on the card changes. With no card yet,
nothing says which battery it meant: the record is unbound, and the card reads
`snapshot.battery`, the batteries together. An unbound record is never bound
later; the card it describes read the batteries together and no one battery
is what it showed.

**A key can move.** A battery's key is its serial, else the circuit feeding it,
else its device id, so a serial published after the library's grace moves the
key, and with it `legacy_battery_key`; a serial another battery already holds
moves a battery off it. A serial is a value, so no setup follows. The device id
recorded beside the key finds the battery in the running session
(`battery_for`), and the next setup rewrites the record to the battery's new
key. A device id can change too, where the panel renumbers its batteries; the
key finds the battery then, and the next setup rewrites the record to its new
device id, so a battery later given the old one never takes the card.

**Every other battery's own card follows its battery the same way.** The
card is built under the battery's key, so a key that moves -- a serial
published late, or a battery replaced by one with another serial under the
same panel-assigned device id -- would otherwise build a second card under the
new key, with new entity ids, and leave the old one with nothing behind it.
The store records each own card by its battery's device id (`own_cards`), at
the setup that builds it. The next setup finds each recorded battery as the
battery card finds its own (`battery_for`: by its key while a battery still
publishes it, so a panel that renumbers its batteries moves no card onto
another), and where its key moved, re-keys
the card in place before the platforms build it (`own_card_moves`, carried out
by `device_id_rekey.async_rekey_battery_cards`): its device, entity ids,
history and settings stay. A device id that changes under an unchanged key
only rewrites the record. A departed battery's entry is kept, so a battery
that returns under a new key still finds its card, until its owner deletes the
card (`async_forget_own_card`).

Where this differs from `pv_binding`: no refinement of an unbound record and
nothing withheld, and the record is not re-keyed by the device-id migration. A
battery publishes its serial on every panel seen, so its key is rarely a
circuit id that migration moves; a bound battery keyed by its circuit is found
by its device id, which the update leaves as it was, and the record follows it
to the new key (`_followed`), as it follows any battery whose key moved. A
battery's own card keyed by its circuit is re-keyed in place by the migration,
as an inverter's is (`own_card_unique_ids`), and then found under that key.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Final, Literal, TypedDict

from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store

from .const import BESS_CONNECTED_KEY, DOMAIN
from .entity_resolver import entity_id_in_entry
from .helpers import battery_has_own_meter, has_bess, resolve_battery_display_suffixes
from .id_builder import build_bess_unique_id, build_bess_unit_unique_id, build_panel_unique_id
from .sensor_definitions import (
    BATTERY_POWER_SENSOR,
    BESS_METADATA_SENSORS,
    BESS_METER_POWER_SENSOR,
    BESS_TELEMETRY_SENSORS,
    BESS_UNIT_BATTERY_SENSOR,
    BESS_UNIT_POWER_SENSOR,
)
from .util import EMPTY_BATTERY, SubDeviceInfo, bess_device_identifier, bess_unit_device_info

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from span_panel_api import SpanBatterySnapshot, SpanPanelSnapshot

    from .runtime import SpanPanelConfigEntry

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION: Final = 1

_CARD_ENTITIES: Final[tuple[tuple[str, str], ...]] = (
    ("sensor", BESS_UNIT_POWER_SENSOR.key),
    ("sensor", BESS_UNIT_BATTERY_SENSOR.key),
    *(("sensor", description.key) for description in BESS_METADATA_SENSORS),
    *(("sensor", description.key) for description in BESS_TELEMETRY_SENSORS),
    ("binary_sensor", BESS_CONNECTED_KEY),
)
"""`(domain, description key)` of every entity a battery's own card can carry, its telemetry included."""


type BessBindingMode = Literal["battery", "unbound", "undecided"]
"""How a setup reads its batteries: bound to one, unbound, or not yet decided."""


class StoredBessBinding(TypedDict):
    """The binding: the bound battery's key and device id, or both `None` for unbound."""

    battery_key: str | None
    device_id: str | None


class StoredBatteries(StoredBessBinding):
    """The one shape this module writes: the binding, and each battery's own card."""

    own_cards: dict[str, str]
    """`{battery device id: key}`: the key each own card was built under, by the device id of its battery."""


type RekeyOwnCards = Callable[[Mapping[str, str]], Awaitable[None]]
"""Re-keys each own card in place, `{old key: new key}`: `device_id_rekey.battery_card_rekeyer`."""


@dataclass(frozen=True, slots=True)
class BessBinding:
    """How this setup reads its batteries. Held in `runtime_data` and nowhere else."""

    mode: BessBindingMode
    bound_key: str | None
    """The `batteries` key of the battery the battery card's entities read."""

    bound_device_id: str | None
    """That battery's device id, which finds it while its key has moved."""

    def has_own_card(self, key: str) -> bool:
        """Whether battery `key` gets a card and entities of its own at this setup.

        Every battery but the bound one when bound; every battery when the card
        reads them together; none while nothing is decided.
        """
        if self.mode == "battery":
            return key != self.bound_key
        return self.mode == "unbound"

    def source(self, snapshot: SpanPanelSnapshot) -> SpanBatterySnapshot:
        """Return what the battery card's entities read: the bound battery, else `snapshot.battery`.

        The empty snapshot while the bound battery is not published, so each of
        those entities reads unknown, as a departed charger's do.
        """
        if self.bound_key is None:
            return snapshot.battery
        return battery_for(snapshot, self.bound_key, self.bound_device_id)


UNDECIDED_BESS_BINDING: Final = BessBinding("undecided", None, None)
"""What setup resolves while no battery has been seen: nothing bound, nothing written."""


def battery_for(
    snapshot: SpanPanelSnapshot, key: str, device_id: str | None
) -> SpanBatterySnapshot:
    """Return the battery a card reads, by the key and device id recorded for it; the empty snapshot if it is gone.

    The one lookup for every card that reads one battery, the battery card's
    and each own card's, in this order:

    1. The battery under the recorded device id, where it is still keyed by
       the recorded key or still publishes it as its serial: an unchanged
       key, or a serial two batteries share, which the lower device id took.
    2. Else the battery the recorded key names: a serial outlives a change of
       device id, so a panel that renumbers its batteries, and gives the old
       device id to another, leaves the card on its battery.
    3. Else the battery under the recorded device id: the key named no
       battery any more, because a serial arrived late and moved it, or
       another unit was put in under the same device id.
    4. Else none: the battery left.
    """
    at_device = (
        None
        if device_id is None
        else next(
            (battery for battery in snapshot.batteries.values() if battery.device_id == device_id),
            None,
        )
    )
    if at_device is not None and (
        at_device.node_id == key or (at_device.serial_number or "").strip() == key
    ):
        return at_device
    keyed = snapshot.batteries.get(key)
    if keyed is not None:
        return keyed
    return at_device if at_device is not None else EMPTY_BATTERY


@dataclass(frozen=True, slots=True)
class OwnBatteryCard:
    """A battery's own card, as the setup that builds it saw the battery."""

    key: str
    """The battery's `batteries` key at this setup, which the card's identifier and unique ids carry."""

    battery: SpanBatterySnapshot
    """The battery at this setup: what decides which of its entities are created."""

    sub_device_info: SubDeviceInfo
    """The card as this setup's snapshot describes it; each entity resolves it with `resolve_sub_device_info`."""

    def read(self, snapshot: SpanPanelSnapshot) -> SpanBatterySnapshot:
        """Return what the card's entities read: this battery, followed by its device id where its key moved.

        In the running session only: the next setup re-keys the card to the
        battery's new key (`own_card_moves`) and builds it there.
        """
        return battery_for(snapshot, self.key, self.battery.device_id)


def own_battery_cards(
    binding: BessBinding,
    snapshot: SpanPanelSnapshot,
    panel_name: str,
    *,
    use_circuit_numbers: bool,
    panel_device_id: str,
) -> list[OwnBatteryCard]:
    """Return the card of every battery the battery card does not read, as this setup builds it.

    One list for every platform, so the sensors and the link of a battery are
    built for the same batteries under the same card. A card is identified by
    the battery's key at this setup. A key that moves in the running session,
    as a serial published late moves it, leaves the card reading its battery by
    device id (`OwnBatteryCard.read`); the next setup re-keys the card to the
    new key before the platforms build it (`own_card_moves`), so it is the
    same device with the same entities.
    """
    suffixes = resolve_battery_display_suffixes(snapshot, use_circuit_numbers)
    return [
        OwnBatteryCard(
            key,
            battery,
            bess_unit_device_info(
                snapshot.serial_number,
                key,
                battery,
                panel_name,
                suffixes[key],
                panel_device_id=panel_device_id,
            ),
        )
        for key, battery in snapshot.batteries.items()
        if binding.has_own_card(key)
    ]


def own_card_unique_ids(serial: str, key: str) -> dict[tuple[str, str], str]:
    """Return the unique id of every entity battery `key`'s own card can carry, by domain and description key.

    Built with `build_bess_unit_unique_id`, as `SpanBessUnitSensor` and
    `SpanBessUnitBinarySensor` build theirs, over the closed set those two are
    built from (`_CARD_ENTITIES`), as `pv_binding.inverter_card_unique_ids` is
    for an inverter's card. Where `key` is the circuit that feeds the battery,
    the device-id migration asks this for the circuit's old id and its new one
    and pairs the answers key by key.
    """
    return {
        (domain, description_key): build_bess_unit_unique_id(serial, key, description_key)
        for domain, description_key in _CARD_ENTITIES
    }


def own_card_moves(
    snapshot: SpanPanelSnapshot, binding: BessBinding, own_cards: Mapping[str, str]
) -> dict[str, str]:
    """Return `{old key: new key}` for each recorded own card whose battery's key moved.

    Each record is the key a card was built under, by its battery's device id.
    The battery it names is found by `battery_for`, the lookup the battery card
    follows its own battery by: the battery under the device id while it still
    holds or publishes the key, else the battery the key names, else the
    battery under the device id. A card moves only where that battery's key
    is another one and the battery still has a card of its own at this setup:
    a serial published late, or another unit under the same device id. A key
    still published moves nothing, though the panel renumbered its batteries
    and gave the device id to another; nor does a departed battery, an
    unchanged key or a battery the battery card now reads.
    """
    moves: dict[str, str] = {}
    for device_id, key in own_cards.items():
        battery = battery_for(snapshot, key, device_id)
        new_key = battery.node_id
        if new_key is not None and new_key != key and binding.has_own_card(new_key):
            moves[key] = new_key
    return moves


def own_cards_after(
    snapshot: SpanPanelSnapshot, binding: BessBinding, own_cards: Mapping[str, str]
) -> dict[str, str]:
    """Return the own cards to record after this setup: those it builds, and those of departed batteries.

    Each battery with a card of its own at this setup, by its device id and
    key, as the platforms build it (`own_battery_cards`); so a device id that
    changed under an unchanged key replaces its old entry. A recorded battery
    no longer published keeps its entry, so its card is found when it returns,
    under a new key or not.
    """
    built = {
        battery.device_id: key
        for key, battery in snapshot.batteries.items()
        if battery.device_id is not None and binding.has_own_card(key)
    }
    departed = {
        device_id: key
        for device_id, key in own_cards.items()
        if device_id not in built and battery_for(snapshot, key, device_id) is EMPTY_BATTERY
    }
    return {**departed, **built}


def read_record(stored: object) -> StoredBessBinding | None:
    """Return the stored record, or `None` where the file is absent or not what this module wrote.

    This runs inside `async_setup_entry`, where an exception would leave the
    entry in SETUP_ERROR. An unreadable record is decided again from the
    current snapshot, as `pv_binding.read_record` does.
    """
    if not isinstance(stored, dict) or "battery_key" not in stored or "device_id" not in stored:
        return None
    battery_key: object = stored["battery_key"]
    device_id: object = stored["device_id"]
    if (battery_key is None or isinstance(battery_key, str)) and (
        device_id is None or isinstance(device_id, str)
    ):
        return StoredBessBinding(battery_key=battery_key, device_id=device_id)
    return None


def read_own_cards(stored: object) -> dict[str, str]:
    """Return the recorded own cards, or none where the file is absent or holds none this module wrote.

    Read apart from the binding, so an unreadable entry costs only the re-key
    of a card whose key moved, never the binding itself.
    """
    if not isinstance(stored, dict):
        return {}
    own_cards: object = stored.get("own_cards")
    if not isinstance(own_cards, dict):
        return {}
    return {
        device_id: key
        for device_id, key in own_cards.items()
        if isinstance(device_id, str) and isinstance(key, str)
    }


def _record_of(battery: SpanBatterySnapshot) -> StoredBessBinding:
    return StoredBessBinding(battery_key=battery.node_id, device_id=battery.device_id)


def _followed(
    snapshot: SpanPanelSnapshot, record: StoredBessBinding, key: str
) -> StoredBessBinding:
    """Return the record moved to the bound battery's current key and device id, where either changed.

    The battery is the one `battery_for` finds, so the record follows a key
    that moved under its device id and a device id the panel renumbered
    under its key, as `own_cards_after` follows each own card. A stale
    device id would otherwise let another battery, given that id later, take
    the card once the bound one departed. A departed battery, which the
    lookup finds as none, keeps its record.
    """
    battery = battery_for(snapshot, key, record["device_id"])
    if battery.node_id is not None and (
        battery.node_id != key or battery.device_id != record["device_id"]
    ):
        return _record_of(battery)
    return record


def resolve(
    snapshot: SpanPanelSnapshot,
    record: StoredBessBinding | None,
    *,
    legacy_card_held: bool,
) -> tuple[BessBinding, StoredBessBinding | None]:
    """Decide this setup's binding, and the record to keep.

    In order: a stored record wins, bound to its battery (followed to a moved
    key) or unbound; with no record and no battery, nothing is decided and
    nothing written; one battery is bound; several are bound to
    `legacy_battery_key` where the battery card is already registered
    (`legacy_card_held`), and unbound otherwise. Independent of the order
    `batteries` iterates in: the only positional read is of a map holding
    exactly one battery.
    """
    if record is None:
        batteries = snapshot.batteries
        if not batteries:
            return UNDECIDED_BESS_BINDING, None
        if len(batteries) == 1:
            record = _record_of(next(iter(batteries.values())))
        else:
            legacy_key = snapshot.legacy_battery_key
            legacy = (
                batteries.get(legacy_key) if legacy_card_held and legacy_key is not None else None
            )
            record = (
                _record_of(legacy)
                if legacy is not None
                else StoredBessBinding(battery_key=None, device_id=None)
            )
    key = record["battery_key"]
    if key is None:
        return BessBinding("unbound", None, None), record
    record = _followed(snapshot, record, key)
    return BessBinding("battery", record["battery_key"], record["device_id"]), record


def store_for(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> Store[StoredBatteries]:
    """Per entry. A `Store`, not config entry data: writing entry data during setup fires the update listener."""
    return Store(hass, _STORE_VERSION, f"{DOMAIN}.bess_binding.{entry.entry_id}")


def legacy_card_registered(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, panel_identifier: str
) -> bool:
    """Whether this entry already registers the panel's battery card, `{panel serial}_bess`.

    Scoped to the entry: another entry's card says nothing about this one.
    """
    registry = dr.async_get(hass)
    return (
        registry.async_get_device_by_identifier(
            (DOMAIN, bess_device_identifier(panel_identifier)), entry.entry_id
        )
        is not None
    )


async def async_resolve_bess_binding(
    hass: HomeAssistant,
    entry: SpanPanelConfigEntry,
    snapshot: SpanPanelSnapshot,
    rekey_own_cards: RekeyOwnCards,
) -> BessBinding:
    """Resolve this setup's binding, and re-key each own card whose battery's key moved; before the platforms.

    The record is written at first sight, where the bound battery's key
    moved, and where the own cards this setup builds differ from those
    recorded. The cards are re-keyed (`rekey_own_cards`) before the record
    is written, which then names the keys the platforms build them under.
    """
    store = store_for(hass, entry)
    stored = await store.async_load()
    record = read_record(stored)
    binding, kept = resolve(
        snapshot,
        record,
        legacy_card_held=legacy_card_registered(hass, entry, snapshot.serial_number),
    )
    if kept is None:
        return binding
    own_cards = read_own_cards(stored)
    moves = own_card_moves(snapshot, binding, own_cards)
    if moves:
        await rekey_own_cards(moves)
    after = _stored(kept, own_cards_after(snapshot, binding, own_cards))
    if after != stored:
        await store.async_save(after)
    if kept != record:
        _LOGGER.info("Battery card's entities: %s", binding.mode)
    return binding


def _stored(record: StoredBessBinding, own_cards: dict[str, str]) -> StoredBatteries:
    """Return what the store holds: the binding as recorded, and the own cards."""
    return StoredBatteries(
        battery_key=record["battery_key"], device_id=record["device_id"], own_cards=own_cards
    )


def battery_card_feed(binding: BessBinding, snapshot: SpanPanelSnapshot) -> str | None:
    """Return the circuit the battery card's Battery Power reads, or `None` for the panel's `power-flows/battery`.

    Bound, the circuit that feeds the bound battery, found as the card finds
    it (`battery_for`), where the panel says one does. Unbound, undecided, or
    bound to a battery no circuit feeds, the card reads the site's battery
    flow. Decided once per setup, from the setup's snapshot.
    """
    if binding.mode != "battery" or binding.bound_key is None:
        return None
    return battery_for(snapshot, binding.bound_key, binding.bound_device_id).feed_circuit_id


def own_card_feed(battery: SpanBatterySnapshot, *, power_row_held: bool) -> str | None:
    """Return the circuit a further battery's own Battery Power reads, or `None` where its card has none.

    Only a battery a circuit feeds. Where the battery has no meter of its own,
    always: its card has no other power row. Where its meter values its power,
    that reading is on its card already as Meter Power (`bess_meter_power`),
    reading alike, so a new row is not built beside it; but a Battery Power
    the registry already holds (`power_row_held`, `own_card_power_held`) stays
    built while the circuit feeds the battery. That is a battery whose meter
    was valued after the setup that built the row: the row a user has is
    neither taken away nor left registered and unavailable.
    """
    if battery.feed_circuit_id is None:
        return None
    if battery_has_own_meter(battery) and not power_row_held:
        return None
    return battery.feed_circuit_id


def own_card_power_held(registry: er.EntityRegistry, entry_id: str, serial: str, key: str) -> bool:
    """Whether this entry's registry holds Battery Power on battery `key`'s own card (`own_card_feed`)."""
    unique_id = build_bess_unit_unique_id(serial, key, BESS_UNIT_POWER_SENSOR.key)
    return entity_id_in_entry(registry, entry_id, "sensor", unique_id) is not None


def battery_card_power_unique_ids(
    serial: str, binding: BessBinding, snapshot: SpanPanelSnapshot
) -> tuple[str, ...]:
    """Return the unique ids of the battery card's rows that read its battery's own power, in the order the card prefers them.

    Meter Power where the battery the card reads values its own meter, which
    is what builds that row (`battery_has_own_meter`); then Battery Power
    where it reads the circuit that feeds that battery (`battery_card_feed`).
    Empty where neither: Battery Power then reads `power-flows/battery`, the
    site's total, and the card has no reading of the battery alone. Both where
    a metered battery is also fed, so the topology can take the second while
    the first is disabled. Asked of the snapshot the card was built from, as
    the rows themselves are chosen.
    """
    candidates: list[str] = []
    if battery_has_own_meter(binding.source(snapshot)):
        candidates.append(build_bess_unique_id(serial, BESS_METER_POWER_SENSOR.key))
    if battery_card_feed(binding, snapshot) is not None:
        candidates.append(build_panel_unique_id(serial, BATTERY_POWER_SENSOR.key))
    return tuple(candidates)


def battery_card_reads_a_battery(binding: BessBinding, snapshot: SpanPanelSnapshot) -> bool:
    """Whether the battery card's unit is published: what builds the card, and what refuses its deletion.

    Bound, the unit is the bound battery, found as the card finds it
    (`battery_for`). Unbound, or with nothing decided, it is the batteries
    together, so any battery the panel declares (`has_bess`). A card whose
    bound unit is gone is not built, as no battery's own card is, and can be
    deleted for good; the site's battery flow stays on the panel's device as
    Battery Power Flow.
    """
    if binding.mode == "battery" and binding.bound_key is not None:
        return (
            battery_for(snapshot, binding.bound_key, binding.bound_device_id) is not EMPTY_BATTERY
        )
    return has_bess(snapshot)


def own_card_battery(
    snapshot: SpanPanelSnapshot, key: str, own_cards: Mapping[str, str]
) -> SpanBatterySnapshot:
    """Return the battery the own card built under `key` reads, by the device id recorded for it; the empty snapshot if it is gone."""
    device_id = next((device for device, card in own_cards.items() if card == key), None)
    return battery_for(snapshot, key, device_id)


async def async_load_own_cards(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> dict[str, str]:
    """Return the recorded own cards, as the last setup wrote them."""
    return read_own_cards(await store_for(hass, entry).async_load())


async def async_forget_own_card(hass: HomeAssistant, entry: SpanPanelConfigEntry, key: str) -> None:
    """Drop battery `key`'s own card from the record, as its owner deleted it: no later setup re-keys it.

    Nothing is written where there is no binding to keep beside it: the next
    setup decides the binding again, and records the cards it builds.
    """
    store = store_for(hass, entry)
    stored = await store.async_load()
    record = read_record(stored)
    if record is None:
        return
    own_cards = read_own_cards(stored)
    kept = {device_id: card for device_id, card in own_cards.items() if card != key}
    if kept != own_cards:
        await store.async_save(_stored(record, kept))


async def async_forget_bess_binding(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> None:
    """Drop the record with the entry, as `pv_binding.async_forget_pv_binding` drops its own."""
    await store_for(hass, entry).async_remove()
