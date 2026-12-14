"""Carry a panel's circuits across a firmware update that gives them new device ids.

`device_id_migration` says which new id each old one pairs with. This module
re-keys, once, everything this integration keys by a circuit's id, so an
install keeps every entity, device and setting it had, with no visible step:

1. **Devices**, in place: each circuit's own child device; on a panel with
   several inverters, each inverter's card a circuit feeds; and each battery's
   own card a circuit feeds, where no serial names the battery. The registry
   id, name, area and the rest of the user's customisations stay.
2. **Entities**, in place: every unique id built for the old id, built again for
   the new one with the same builder (`id_builder.circuit_entity_unique_ids`,
   `pv_binding.inverter_card_unique_ids`, `bess_binding.own_card_unique_ids`,
   `extension.extension_unique_id_prefix`), never parsed. The `entity_id`,
   history, statistics and customisations stay.
3. **Stores and notices**: each module that owns a circuit-keyed store re-keys
   it, by its own shape, before anything loads it.

**Names are kept, but where one is built from the raw id.** A circuit's
device and entities are named from what the panel publishes for it -- its
name, or its breaker positions -- and a remote CT's by `outside_meter_label`,
from the trait instance both its ids end in, in either mode; none of that
changes with the id. `helpers.construct_circuit_identifier_from_tabs` names a
circuit with no breaker positions `Circuit {circuit id}`, and from the first
setup on the new ids that is the new id. No capture reaches it. Three names
can:

- the device of a hosted circuit whose declared spaces carry no value, where
  the panel gives it no name and it is not a solar circuit
  (`helpers.circuit_device_name`), and with it its entities' names;
- the card of an inverter fed by a hosted circuit with no breaker positions,
  unless the install names circuits by name and the panel names that one
  (`helpers.resolve_pv_display_suffix`); an inverter a remote CT feeds is
  named by the remote CT's label;
- in circuit-numbers mode, the identifier a hosted circuit with no tabs names
  its entities by, whether the panel names it or not.

A hosted circuit's label (`helpers.construct_circuit_label`) follows the id
the same way, as does that of a circuit that has left the snapshot. Two
things keep it: the package-ratings store saves it as each package's label,
rewritten from the circuit at every reconcile, and as the label of each
removal it lists; and the recorder keeps the `meter_shared_with` and
`relay_shared_with` attributes it fills, in the history of the sensor or
switch that carries them.

**Run at every setup** (`async_setup_entry`), after the first refresh and the
hardware verdict and before anything loads, reconciles or registers circuit
state. It acts only where the registry or a store of this entry still holds an
old id, so a setup that migrated part of a panel finishes the job at the next,
which the coordinator's guard asks for as soon as the missing circuits arrive
(`holds_old_ids`).

**What a setup costs.** On a panel whose ids are opaque nothing pairs, and it
returns after the pairing. On a panel on the new ids the pairing is never
empty, so every setup looks again, and writes only what is still left to move:

- the registries: each pair's circuit device, inverter card and battery card
  are looked up by identifier, every unique id built for its old id is looked up, and this
  entry's entity rows are scanned once for extension prefixes;
- the stores: each circuit-keyed store is read from disk, and saved only when
  a value in it moved; the settings file is read under its lock;
- the notices' live view and the issue registry are checked in memory.

On a migrated install that is reads and nothing else: no registry entry,
store or notice is written.

Not a config-entry version step: that runs before setup, with no snapshot. No
version changes, because what this leaves is exactly what a release without it
builds on the new firmware.

**An earlier release running across the change** registered a second entity
for each circuit and new devices under the new ids. Those give way to the
originals, which hold the history: the newer devices' entities and the devices
are removed, each breaker switch with the area notice raised about it, then the
originals re-keyed. For a stored value the rule is the other way round
(`device_id_migration.rekeyed`).

**Split from `device_id_migration` on purpose.** This module imports every
store's owner, `extension` and `conversion_repairs` among them, and those import
the coordinator, directly or through the platforms, and the coordinator asks
`device_id_migration` on every snapshot. Merged,
the two would be an import cycle, so the pairing stays in that leaf and only
the re-keying lives here.

**Tombstones are not re-keyed.** Home Assistant offers no public way to, so a
control the panel withdrew before the change, or an entity or device the user
deleted, returns under its new id without its old customisations.

**A battery's own card whose key moved** is re-keyed here too, with the same
builders, by `async_rekey_battery_cards`: a battery is keyed by its serial,
which a late serial or a replaced battery changes under the same device id,
and `bess_binding` says which cards moved. **So is a charger's card**, by
`async_rekey_charger_cards`: a charger is keyed by its serial, else its device
id, and `charger_cards` says which moved between the two. Unlike the circuit
migration, nothing gives way there: a card whose target is already held moves
nothing, as the solar migration moves nothing onto a circuit whose sensors
exist, and setup goes on.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
from typing import Final

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from span_panel_api import SpanPanelSnapshot

from . import (
    additions,
    bess_binding,
    charger_cards,
    conversion_repairs,
    curation,
    current_monitor,
    extension,
    frontend,
    graph_horizon,
    package_rating_manager,
    pv_binding,
)
from .const import DOMAIN
from .device_id_migration import HoldsOldIds, pair_device_ids, warn_of_trait_conflict
from .entity_resolver import entity_id_in_entry
from .helpers import circuit_device_name
from .id_builder import build_circuit_device_identifier, circuit_entity_unique_ids
from .runtime import SpanPanelConfigEntry
from .util import (
    bess_unit_device_identifier,
    circuit_device,
    device_display_name,
    evse_device_identifier,
    pv_inverter_device_identifier,
)

_LOGGER = logging.getLogger(__name__)

type _UniqueIdFamily = Callable[[str, str], Mapping[tuple[str, str], str]]
"""Every unique id one key's entities can carry, by domain and description key, built from the panel serial and the key."""

_CIRCUIT_KEYED_FAMILIES: Final[tuple[_UniqueIdFamily, ...]] = (
    circuit_entity_unique_ids,
    pv_binding.inverter_card_unique_ids,
    bess_binding.own_card_unique_ids,
)
"""Whose key can be a circuit's id: a circuit's own entities, and those of an inverter's or a battery's card a circuit feeds."""


@dataclass(frozen=True, slots=True)
class _CardKind:
    """A sub-device card keyed by its device's key, and everything built from that key."""

    noun: str
    """What the card is of, for the log: "battery", "charger"."""

    identifier: Callable[[str, str], str]
    """The card's device identifier, from the panel serial and the key."""

    families: tuple[_UniqueIdFamily, ...]
    """Every unique id its entities can carry, from the panel serial and the key."""

    extension_kinds: tuple[str, ...]
    """The extension subject kinds scoped by the key (`extension.rekeyed_scopes`)."""


_BATTERY_CARD: Final = _CardKind(
    "battery",
    bess_unit_device_identifier,
    (bess_binding.own_card_unique_ids,),
    extension.BATTERY_KINDS,
)
"""A battery's own card, keyed by the battery's key."""

_CHARGER_CARD: Final = _CardKind(
    "charger",
    evse_device_identifier,
    (charger_cards.charger_card_unique_ids,),
    extension.EVSE_KINDS,
)
"""A charger's card, keyed by the charger's key."""


@dataclass(frozen=True, slots=True)
class _Moved:
    """What the device step did: how many devices moved, and what gave way."""

    moved: int
    devices_removed: int
    entities_removed: int
    """The entities of the devices that gave way, removed with them."""


@dataclass(frozen=True, slots=True)
class _Rekeyed:
    """What the entity step did: how many rows it re-keyed, and how many gave way."""

    moved: int
    gave_way: int


@dataclass(frozen=True, slots=True)
class _UniqueIds:
    """Every unique id an old circuit id's entities can be under, and the one built for its new id.

    Built from the pairs alone, with the builders the platforms create with,
    so it answers the same whatever the registry holds now: the closed
    families key by key, and an extension, whose key set is open, by its
    builder's scope prefix.
    """

    built: tuple[tuple[str, str, str], ...]
    """`(domain, old unique id, new unique id)` for every key of the closed families."""

    prefixes: Mapping[str, str]
    """Each extension scope prefix built for an old id, to the one built for its new id."""

    renamed: Mapping[str, str]
    """`built`'s old unique ids to their new ones."""

    @classmethod
    def of(
        cls,
        serial: str,
        mapping: Mapping[str, str],
        families: tuple[_UniqueIdFamily, ...] = _CIRCUIT_KEYED_FAMILIES,
        kinds: tuple[str, ...] = extension.CIRCUIT_KEYED_KINDS,
    ) -> _UniqueIds:
        """Build both answers for each pair of `mapping`, over `families` and the extension scopes of `kinds`.

        By default for circuit ids; a battery's own card passes its own family
        and `extension.BATTERY_KINDS`.
        """
        built: list[tuple[str, str, str]] = []
        for old_id, new_id in mapping.items():
            for builders in families:
                old_ids, new_ids = builders(serial, old_id), builders(serial, new_id)
                built.extend(
                    (domain, old_unique_id, new_ids[domain, key])
                    for (domain, key), old_unique_id in old_ids.items()
                )
        prefixes = {
            extension.extension_unique_id_prefix(serial, old_scope): (
                extension.extension_unique_id_prefix(serial, new_scope)
            )
            for old_scope, new_scope in extension.rekeyed_scopes(mapping, kinds).items()
        }
        renamed = {old_unique_id: new_unique_id for _, old_unique_id, new_unique_id in built}
        return cls(tuple(built), prefixes, renamed)

    def new_unique_id(self, unique_id: str) -> str | None:
        """Return the unique id built for the new id of whatever `unique_id` was built for, or None."""
        renamed = self.renamed.get(unique_id)
        if renamed is not None:
            return renamed
        for old_prefix, new_prefix in self.prefixes.items():
            if unique_id.startswith(old_prefix):
                return new_prefix + unique_id[len(old_prefix) :]
        return None

    def in_entry(
        self, entity_registry: er.EntityRegistry, entry_id: str
    ) -> list[tuple[str, str, str]]:
        """`(domain, old unique id, new unique id)` for every built pair and every entry row under an old prefix."""
        pairs = list(self.built)
        for row in er.async_entries_for_config_entry(entity_registry, entry_id):
            for old_prefix, new_prefix in self.prefixes.items():
                if row.unique_id.startswith(old_prefix):
                    pairs.append(
                        (row.domain, row.unique_id, new_prefix + row.unique_id[len(old_prefix) :])
                    )
        return pairs


async def async_migrate_device_ids(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, snapshot: SpanPanelSnapshot
) -> None:
    """Re-key everything this entry holds under a circuit's old id to its new one.

    `snapshot` is the setup's, from the first refresh. Devices go before
    entities, so a newer device's rows are gone when the originals take their
    ids; the stores follow, each re-keyed on disk before its owner loads it.
    One INFO line reports the counts when anything moved. A pairing two new
    ids refuse is warned of here, once a setup, and nothing moves.
    """
    pairing = pair_device_ids(snapshot)
    if pairing.conflict is not None:
        warn_of_trait_conflict(pairing.conflict)
    mapping = pairing.previous
    if not mapping:
        return
    serial = snapshot.serial_number
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    unique_ids = _UniqueIds.of(serial, mapping)

    _warn_on_renamed_pairs(device_registry, entry.entry_id, snapshot, mapping)
    devices = _rekey_devices(
        hass, device_registry, entity_registry, entry.entry_id, serial, mapping
    )
    entities = _rekey_entities(hass, entity_registry, entry.entry_id, unique_ids)

    stored = 0
    stored += await package_rating_manager.async_rekey_circuit_ids(hass, entry, mapping)
    stored += await current_monitor.async_rekey_circuit_ids(hass, entry, mapping)
    stored += await graph_horizon.async_rekey_circuit_ids(hass, entry, mapping)
    stored += await pv_binding.async_rekey_circuit_ids(hass, entry, mapping)
    stored += await curation.async_rekey_scopes(hass, entry, extension.rekeyed_scopes(mapping))
    panel = device_registry.async_get_device_by_identifier((DOMAIN, serial), entry.entry_id)
    if panel is not None:
        stored += await frontend.async_rekey_favorite_circuits(hass, panel.id, mapping)
    stored += await additions.async_rekey_unique_ids(hass, entry, unique_ids.new_unique_id)
    stored += extension.async_rekey_overflow_notice(hass, entry, mapping)
    issues = conversion_repairs.async_rekey_circuit_ids(hass, entry, serial, mapping)

    if devices.moved or entities.moved or stored or issues:
        _LOGGER.info(
            "%s: carried its circuits over to their new device ids: %d entities, %d devices, "
            "%d stored values and %d notices re-keyed; %d entities and %d devices an earlier "
            "release added under the new ids removed",
            entry.title,
            entities.moved,
            devices.moved,
            stored,
            issues,
            devices.entities_removed + entities.gave_way,
            devices.devices_removed,
        )


def holds_old_ids(
    hass: HomeAssistant, entry_id: str, serial: str, mapping: Mapping[str, str]
) -> bool:
    """Whether this entry still holds a row or a device under an old id of `mapping`.

    What the migration would move for those pairs in the registries: a
    circuit's own device, the card of an inverter or a battery it feeds, or any
    row whose
    unique id is built for the old id. A row counts wherever it sits, so an
    install from before circuit devices, whose rows are on the panel's
    device, counts too. Built with the migration's own look-ups, never by
    reading an id.

    Asked by the coordinator's guard (`device_id_migration.DeviceIdGuard`)
    when circuits a session was set up without arrive under new ids, bound to
    the entry by its setup (`entry_holds_old_ids`); a yes rebuilds the entry,
    whose setup migrates them.
    """
    device_registry = dr.async_get(hass)
    if any(
        circuit_device(device_registry, serial, old_id, config_entry_id=entry_id) is not None
        or any(
            _fed_card(device_registry, entry_id, identifier) is not None
            for identifier in _fed_card_identifiers(serial, old_id)
        )
        for old_id in mapping
    ):
        return True
    entity_registry = er.async_get(hass)
    return any(
        entity_id_in_entry(entity_registry, entry_id, domain, old_unique_id) is not None
        for domain, old_unique_id, _ in _UniqueIds.of(serial, mapping).in_entry(
            entity_registry, entry_id
        )
    )


def entry_holds_old_ids(hass: HomeAssistant, entry_id: str, serial: str) -> HoldsOldIds:
    """Return `holds_old_ids` bound to one entry, for the coordinator's guard.

    A closure rather than `functools.partial`, whose call takes any arguments,
    so the type checker holds what the guard calls to `HoldsOldIds`: one map
    of old ids to new ones, answering a boolean.
    """

    def holds(mapping: Mapping[str, str]) -> bool:
        return holds_old_ids(hass, entry_id, serial, mapping)

    return holds


def _warn_on_renamed_pairs(
    device_registry: dr.DeviceRegistry,
    entry_id: str,
    snapshot: SpanPanelSnapshot,
    mapping: Mapping[str, str],
) -> None:
    """Log each pair whose circuit device is named otherwise than its new circuit, as a support aid.

    Nothing gates on it: the pairing is the panel's trait instance, which a
    recommissioned panel reuses for another circuit, as it would on any
    firmware. The device's registry `name` is the panel's name for the circuit
    when it was last set up, never the user's own (`name_by_user`).

    Only a new circuit the panel names is compared. Names can lag the new
    tree: a rebuild the guard asks for can set up before they arrive, and the
    client waits for them only so long. A circuit without one would be
    compared by the placeholder it is given, its breaker positions, which
    says nothing about whether it is the same circuit.
    """
    serial = snapshot.serial_number
    for old_id, new_id in mapping.items():
        circuit = snapshot.circuits[new_id]
        if not circuit.name:
            continue
        device = circuit_device(device_registry, serial, old_id, config_entry_id=entry_id)
        if device is None or device.name is None:
            continue
        current = circuit_device_name(circuit, new_id)
        if device.name != current:
            _LOGGER.warning(
                "Circuit %s (%s) is carried over to %s, which the panel now names %s: the panel "
                "pairs them as the same circuit. If it is a different circuit, its entities "
                "and settings now describe it",
                old_id,
                device.name,
                new_id,
                current,
            )


def _rekey_devices(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    entry_id: str,
    serial: str,
    mapping: Mapping[str, str],
) -> _Moved:
    """Re-key each circuit's own device and each inverter or battery card a circuit feeds, in place.

    Where a device already holds the new identifier and the original exists
    too, the newer one gives way: its entities and then the device are
    removed. Where only the newer one exists -- an install from before circuit
    devices that ran an earlier release across the change -- it is kept, and
    the conversion moves the re-keyed entities onto it.
    """
    moved = 0
    devices_removed = 0
    entities_removed = 0
    for old_id, new_id in mapping.items():
        new_identifier = build_circuit_device_identifier(serial, new_id)
        circuit = circuit_device(device_registry, serial, old_id, config_entry_id=entry_id)
        if circuit is not None:
            newer_circuit = circuit_device(
                device_registry, serial, new_id, config_entry_id=entry_id
            )
            if newer_circuit is not None:
                entities_removed += _remove_device(
                    hass, device_registry, entity_registry, entry_id, newer_circuit.id
                )
                devices_removed += 1
            device_registry.async_update_child_device(
                circuit.id, new_identifiers={(DOMAIN, new_identifier)}
            )
            moved += 1

        for old_identifier, new_card_identifier in zip(
            _fed_card_identifiers(serial, old_id),
            _fed_card_identifiers(serial, new_id),
            strict=True,
        ):
            card = _fed_card(device_registry, entry_id, old_identifier)
            if card is None:
                continue
            newer_card = _fed_card(device_registry, entry_id, new_card_identifier)
            if newer_card is not None:
                entities_removed += _remove_device(
                    hass, device_registry, entity_registry, entry_id, newer_card.id
                )
                devices_removed += 1
            device_registry.async_update_device(
                card.id, new_identifiers={(DOMAIN, new_card_identifier)}
            )
            moved += 1
    return _Moved(moved, devices_removed, entities_removed)


def _fed_card_identifiers(serial: str, circuit_id: str) -> tuple[str, str]:
    """Return the identifiers of the cards keyed by the circuit feeding them: an inverter's, then a battery's.

    Each is the card of a device the circuit feeds where the library keys that
    device by its circuit: an inverter on a panel with several, and a battery
    the battery card does not read and no serial names. Built by each card's
    one builder, for the old id and for the new one alike.
    """
    return (
        pv_inverter_device_identifier(serial, circuit_id),
        bess_unit_device_identifier(serial, circuit_id),
    )


def _fed_card(
    device_registry: dr.DeviceRegistry, entry_id: str, identifier: str
) -> dr.DeviceEntry | None:
    """Return this entry's card registered under `identifier`, or None."""
    return device_registry.async_get_device_by_identifier((DOMAIN, identifier), entry_id)


def _remove_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    entry_id: str,
    device_id: str,
) -> int:
    """Remove a device that gives way, its entities first; returns how many entities went.

    Its entities that have no original to take their ids come back at the
    platform add, on the re-keyed device, and Home Assistant restores their
    entity ids from the tombstones this leaves.
    """
    removed = 0
    for row in er.async_entries_for_device(
        entity_registry, device_id, include_disabled_entities=True
    ):
        if row.config_entry_id == entry_id:
            _give_way(hass, entity_registry, entry_id, row)
            removed += 1
    device_registry.async_remove_device(device_id)
    return removed


def _give_way(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, entry_id: str, row: er.RegistryEntry
) -> None:
    """Remove a row an earlier release added under a new id, and the notice raised about it.

    A breaker switch's area notice is keyed by the switch's unique id and
    describes that switch, so it gives way with the row: with the row gone, it
    describes nothing. Deleted in the same step, so no setup can stop between
    the two and leave it for the next, which would find no row to tell it by.
    """
    entity_registry.async_remove(row.entity_id)
    if row.domain == Platform.SWITCH:
        conversion_repairs.async_forget_breaker_switch(hass, entry_id, row.unique_id)


def _rekey_entities(
    hass: HomeAssistant, entity_registry: er.EntityRegistry, entry_id: str, unique_ids: _UniqueIds
) -> _Rekeyed:
    """Re-key every entity row built for an old circuit id to the unique id built for its new one.

    A row already registered under the new id gives way: it was added by an
    earlier release after the change, and the original holds the history.
    """
    moved = 0
    gave_way = 0
    for domain, old_unique_id, new_unique_id in unique_ids.in_entry(entity_registry, entry_id):
        original = entity_id_in_entry(entity_registry, entry_id, domain, old_unique_id)
        if original is None:
            continue
        newer = entity_id_in_entry(entity_registry, entry_id, domain, new_unique_id)
        newer_row = entity_registry.async_get(newer) if newer is not None else None
        if newer_row is not None:
            _give_way(hass, entity_registry, entry_id, newer_row)
            gave_way += 1
        holder = entity_registry.async_get_entity_id(domain, DOMAIN, new_unique_id)
        if holder is not None:
            # Another entry's row. Keyed by the panel serial, so a second entry
            # for the same panel would have to exist; left as it is.
            _LOGGER.warning(
                "Not re-keying %s: its new unique id %s is held by %s of another entry",
                original,
                new_unique_id,
                holder,
            )
            continue
        entity_registry.async_update_entity(original, new_unique_id=new_unique_id)
        moved += 1
    return _Rekeyed(moved, gave_way)


@dataclass(frozen=True, slots=True)
class _CardMove:
    """What re-keying one card keyed by its device's key would move, and what already holds a target."""

    card: dr.DeviceEntry | None
    """The card under its old key, where this entry registers one."""

    new_identifier: str
    rows: tuple[tuple[str, str], ...]
    """`(entity id, new unique id)` for every row of this entry built for the old key."""

    holders: tuple[str, ...]
    """A device's name or an entity id for each target already held: the card moves nothing while any is."""

    @classmethod
    def of(
        cls,
        kind: _CardKind,
        device_registry: dr.DeviceRegistry,
        entity_registry: er.EntityRegistry,
        entry_id: str,
        serial: str,
        old_key: str,
        new_key: str,
    ) -> _CardMove:
        """Read what the move from `old_key` to `new_key` would touch, as the registries stand now.

        Only what exists under the old key is moved, so a card the device-id
        migration already re-keyed, or one whose owner removed it, moves
        nothing and holds nothing up. A target counts as held by this entry's
        device under the new identifier, and by a row under a new unique id in
        any entry.
        """
        new_identifier = kind.identifier(serial, new_key)
        card = _fed_card(device_registry, entry_id, kind.identifier(serial, old_key))
        holders: list[str] = []
        if card is not None:
            holder = _fed_card(device_registry, entry_id, new_identifier)
            if holder is not None:
                holders.append(device_display_name(holder) or holder.id)
        rows: list[tuple[str, str]] = []
        unique_ids = _UniqueIds.of(serial, {old_key: new_key}, kind.families, kind.extension_kinds)
        for domain, old_unique_id, new_unique_id in unique_ids.in_entry(entity_registry, entry_id):
            entity_id = entity_id_in_entry(entity_registry, entry_id, domain, old_unique_id)
            if entity_id is None:
                continue
            held_by = entity_registry.async_get_entity_id(domain, DOMAIN, new_unique_id)
            if held_by is not None:
                holders.append(held_by)
            rows.append((entity_id, new_unique_id))
        return cls(card, new_identifier, tuple(rows), tuple(holders))

    def apply(self, device_registry: dr.DeviceRegistry, entity_registry: er.EntityRegistry) -> None:
        """Re-key the card's identifier and every row in place: registry id, entity ids, history and settings stay."""
        if self.card is not None:
            device_registry.async_update_device(
                self.card.id, new_identifiers={(DOMAIN, self.new_identifier)}
            )
        for entity_id, new_unique_id in self.rows:
            entity_registry.async_update_entity(entity_id, new_unique_id=new_unique_id)


async def async_rekey_battery_cards(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, serial: str, moves: Mapping[str, str]
) -> None:
    """Re-key each battery's own card whose battery's key moved, `{old key: new key}`, in place.

    `bess_binding.own_card_moves` says which, at setup, before the platforms
    build the cards and before the curation store is loaded. See
    `_async_rekey_cards` for what moves and what holds a move up.
    """
    await _async_rekey_cards(hass, entry, serial, moves, _BATTERY_CARD)


async def async_rekey_charger_cards(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, serial: str, moves: Mapping[str, str]
) -> None:
    """Re-key each charger's card whose charger's key moved, `{old key: new key}`, in place.

    `charger_cards.charger_card_moves` says which, at setup, before the
    platforms build the cards and before the curation store is loaded. See
    `_async_rekey_cards` for what moves and what holds a move up.
    """
    await _async_rekey_cards(hass, entry, serial, moves, _CHARGER_CARD)


async def _async_rekey_cards(
    hass: HomeAssistant,
    entry: SpanPanelConfigEntry,
    serial: str,
    moves: Mapping[str, str],
    kind: _CardKind,
) -> None:
    """Re-key each card of `kind` whose device's key moved, `{old key: new key}`, in place.

    For each card, as the device-id migration re-keys a circuit-keyed one: its
    device identifier (`kind.identifier`), every unique id built for the old
    key (`kind.families`) and every extension row under its scope
    (`extension.rekeyed_scopes` with `kind.extension_kinds`); then, for the
    cards that moved, the curation records, the announced entities and the
    overflow notice's record. The device's registry id, the entity ids and
    their history stay.

    **Nothing moves onto a target already held.** Where this entry has a
    device under the new identifier, or any entry a row under a new unique id,
    that card moves nothing and a warning names what holds it; setup goes on,
    and the platforms build the device's card under its new key. A card whose
    target another card of the batch still holds waits for that one to move,
    so keys that move along a chain all move, and two cards whose keys swap
    keep theirs.
    """
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    pending = dict(sorted(moves.items()))
    moved: dict[str, str] = {}
    cards = 0
    rows = 0
    progressed = True
    while pending and progressed:
        progressed = False
        for old_key, new_key in list(pending.items()):
            move = _CardMove.of(
                kind, device_registry, entity_registry, entry.entry_id, serial, old_key, new_key
            )
            if move.holders:
                continue
            move.apply(device_registry, entity_registry)
            if move.card is not None:
                cards += 1
            rows += len(move.rows)
            moved[old_key] = new_key
            del pending[old_key]
            progressed = True

    for old_key, new_key in pending.items():
        move = _CardMove.of(
            kind, device_registry, entity_registry, entry.entry_id, serial, old_key, new_key
        )
        _LOGGER.warning(
            "%s: a %s's key changed, and its card %s is not re-keyed: %s already holds what "
            "it would take. The %s's entities are built on a card under its new key",
            entry.title,
            kind.noun,
            move.card.name if move.card is not None else "(none)",
            ", ".join(move.holders),
            kind.noun,
        )

    if not moved:
        return
    stored = await curation.async_rekey_scopes(
        hass, entry, extension.rekeyed_scopes(moved, kind.extension_kinds)
    )
    unique_ids = _UniqueIds.of(serial, moved, kind.families, kind.extension_kinds)
    stored += await additions.async_rekey_unique_ids(hass, entry, unique_ids.new_unique_id)
    stored += extension.async_rekey_overflow_notice(hass, entry, moved, kind.extension_kinds)
    if cards or rows or stored:
        _LOGGER.info(
            "%s: re-keyed %d %s cards whose %s's key changed: %d entities and %d stored values",
            entry.title,
            cards,
            kind.noun,
            kind.noun,
            rows,
            stored,
        )


def battery_card_rekeyer(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, serial: str
) -> bess_binding.RekeyOwnCards:
    """Return `async_rekey_battery_cards` bound to one entry, for `bess_binding.async_resolve_bess_binding`.

    A closure, as `entry_holds_old_ids` is, so the type checker holds the call
    to `bess_binding.RekeyOwnCards`.
    """

    async def rekey(moves: Mapping[str, str]) -> None:
        await async_rekey_battery_cards(hass, entry, serial, moves)

    return rekey


def charger_card_rekeyer(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, serial: str
) -> charger_cards.RekeyChargerCards:
    """Return `async_rekey_charger_cards` bound to one entry, for `charger_cards.async_resolve_charger_cards`."""

    async def rekey(moves: Mapping[str, str]) -> None:
        await async_rekey_charger_cards(hass, entry, serial, moves)

    return rekey
