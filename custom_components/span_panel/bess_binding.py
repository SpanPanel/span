"""Which battery the battery card's entities read: the one first seen, by its key.

Every install with a battery has its entities on the panel's `{serial}_bess`
card -- state of charge, the battery's metadata and telemetry, `bess_connected`
-- under panel-scoped unique ids. Before the library reported each battery,
they read `snapshot.battery`, which was the first battery in tree order. The
battery is recorded once, at the first setup that sees one, by its `batteries`
key and its device id, and those entities read it from then on (`source`).
Every other battery gets a card of its own (`has_own_card`, `own_battery_cards`).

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
key.

Where this differs from `pv_binding`: no refinement of an unbound record and
nothing withheld, and the record is not re-keyed by the device-id migration. A
battery publishes its serial on every panel seen, so its key is rarely a
circuit id that migration moves; a bound battery keyed by its circuit is found
by its device id, which the update leaves as it was, and the record follows it
to the new key (`_followed`), as it follows any battery whose key moved. A
battery's own card keyed by its circuit is re-keyed in place by the migration,
as an inverter's is (`own_card_unique_ids`).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Final, Literal, TypedDict

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store

from .const import BESS_CONNECTED_KEY, DOMAIN
from .helpers import resolve_battery_display_suffixes
from .id_builder import build_bess_unit_unique_id
from .sensor_definitions import (
    BESS_METADATA_SENSORS,
    BESS_TELEMETRY_SENSORS,
    BESS_UNIT_BATTERY_SENSOR,
    BESS_UNIT_COUNT_SENSOR,
)
from .util import EMPTY_BATTERY, bess_device_identifier, bess_unit_device_info

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from span_panel_api import SpanBatterySnapshot, SpanPanelSnapshot

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION: Final = 1

_CARD_ENTITIES: Final[tuple[tuple[str, str], ...]] = (
    ("sensor", BESS_UNIT_BATTERY_SENSOR.key),
    *(("sensor", description.key) for description in BESS_METADATA_SENSORS),
    *(("sensor", description.key) for description in BESS_TELEMETRY_SENSORS),
    ("sensor", BESS_UNIT_COUNT_SENSOR.key),
    ("binary_sensor", BESS_CONNECTED_KEY),
)
"""`(domain, description key)` of every entity a battery's own card can carry, its telemetry and units included."""


type BessBindingMode = Literal["battery", "unbound", "undecided"]
"""How a setup reads its batteries: bound to one, unbound, or not yet decided."""


class StoredBessBinding(TypedDict):
    """The one shape this module writes: the bound battery's key and device id, or both `None` for unbound."""

    battery_key: str | None
    device_id: str | None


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

    The one lookup for every card that reads one battery. The key decides
    while it still names that battery's device. Where the key now names
    another device -- the lower device id takes a serial two batteries share
    -- or no battery at all -- a serial arrived and moved it -- the battery
    whose device id matches is the one. Where none matches, the battery under
    the key is read: a serial outlives a change of device id.
    """
    keyed = snapshot.batteries.get(key)
    if keyed is not None and (device_id is None or keyed.device_id == device_id):
        return keyed
    if device_id is not None:
        for battery in snapshot.batteries.values():
            if battery.device_id == device_id:
                return battery
    return keyed if keyed is not None else EMPTY_BATTERY


@dataclass(frozen=True, slots=True)
class OwnBatteryCard:
    """A battery's own card, as the setup that builds it saw the battery."""

    key: str
    """The battery's `batteries` key at this setup, which the card's identifier and unique ids carry."""

    battery: SpanBatterySnapshot
    """The battery at this setup: what decides which of its entities are created."""

    device_info: DeviceInfo

    def read(self, snapshot: SpanPanelSnapshot) -> SpanBatterySnapshot:
        """Return what the card's entities read: this battery, followed by its device id where its key moved."""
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
    device id (`OwnBatteryCard.read`); the next setup builds the card under the
    new key, and the card under the old one stays registered, with entities
    nothing provides any more, until its owner removes it, as a departed
    inverter's card does.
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


def _record_of(battery: SpanBatterySnapshot) -> StoredBessBinding:
    return StoredBessBinding(battery_key=battery.node_id, device_id=battery.device_id)


def _followed(
    snapshot: SpanPanelSnapshot, record: StoredBessBinding, key: str
) -> StoredBessBinding:
    """Return the record moved to the bound battery's key where its key moved and its device id still matches."""
    device_id = record["device_id"]
    battery = battery_for(snapshot, key, device_id)
    if (
        device_id is not None
        and battery.device_id == device_id
        and battery.node_id is not None
        and battery.node_id != key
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


def store_for(hass: HomeAssistant, entry: ConfigEntry) -> Store[StoredBessBinding]:
    """Per entry. A `Store`, not config entry data: writing entry data during setup fires the update listener."""
    return Store(hass, _STORE_VERSION, f"{DOMAIN}.bess_binding.{entry.entry_id}")


def legacy_card_registered(hass: HomeAssistant, entry: ConfigEntry, panel_identifier: str) -> bool:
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
    hass: HomeAssistant, entry: ConfigEntry, snapshot: SpanPanelSnapshot
) -> BessBinding:
    """Resolve this setup's binding, writing the record at first sight or where the bound battery's key moved."""
    store = store_for(hass, entry)
    record = read_record(await store.async_load())
    binding, kept = resolve(
        snapshot,
        record,
        legacy_card_held=legacy_card_registered(hass, entry, snapshot.serial_number),
    )
    if kept is not None and kept != record:
        await store.async_save(kept)
        _LOGGER.info("Battery card's entities: %s", binding.mode)
    return binding


async def async_forget_bess_binding(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the record with the entry, as `pv_binding.async_forget_pv_binding` drops its own."""
    await store_for(hass, entry).async_remove()
