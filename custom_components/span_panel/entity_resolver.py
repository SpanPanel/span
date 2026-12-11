"""Entity resolver functions for Span Panel integration.

This module contains functions that depend on the coordinator or the config
entry to resolve unique IDs. These are the "entry-aware" wrappers around the
pure ID builders in id_builder.py. Entity ids are not built here: an entity's
id is composed by Home Assistant from the base `naming.py` supplies.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er
from span_panel_api import SpanEvseSnapshot, SpanPanelSnapshot

from .const import DOMAIN
from .device_id_migration import current_circuit_id
from .id_builder import (
    build_bess_unique_id,
    build_bess_unit_unique_id,
    build_binary_sensor_unique_id,
    build_circuit_unique_id,
    build_evse_unique_id,
    build_mid_unique_id,
    build_panel_unique_id,
    build_pv_inverter_unique_id,
    build_select_unique_id,
    build_switch_unique_id,
    construct_synthetic_unique_id,
    match_circuit_id,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import SpanPanelCoordinator


def entity_id_in_entry(
    registry: er.EntityRegistry, entry_id: str, domain: str, unique_id: str
) -> str | None:
    """Return the entity id `unique_id` is registered under in this entry, or None.

    The registry keys an entity on its platform and unique id, not on its entry,
    so another config entry of this integration can hold the same unique id. What
    that entry holds says nothing about this one.
    """
    entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
    entry = registry.async_get(entity_id) if entity_id is not None else None
    return entity_id if entry is not None and entry.config_entry_id == entry_id else None


def resolve_circuit_id(
    hass: HomeAssistant,
    entity_or_id: str,
    snapshot: SpanPanelSnapshot,
    *,
    service: str,
    also: Collection[str] = (),
) -> str:
    """Resolve one of this integration's entities, or a raw circuit id, to a circuit id.

    The circuit is the one of the snapshot's circuits, or of `also`, that the
    entity's unique_id names; an id is opaque, so it is found among them rather
    than by its shape. Only this integration's entities are read: another
    integration's unique_id could hold a segment equal to a short opaque id.
    Anything else is taken to be a circuit id already, which keeps a call that
    names the id itself working -- and one that names it by the id it had
    before a firmware update gave it a new one reaches it under its new id,
    with a WARNING naming `service` (`device_id_migration.current_circuit_id`).
    """
    entry = er.async_get(hass).async_get(entity_or_id)
    if entry is not None and entry.platform == DOMAIN and entry.unique_id:
        circuit_id = match_circuit_id(entry.unique_id, {*snapshot.circuits, *also})
        if circuit_id is not None:
            return circuit_id
    return current_circuit_id(snapshot, entity_or_id, service=service, takes_entity=True)


def resolve_evse_display_suffix(
    evse: SpanEvseSnapshot,
    snapshot: SpanPanelSnapshot,
    use_circuit_numbers: bool,
) -> str | None:
    """Resolve the display suffix for an EVSE device name.

    Friendly names mode: returns the fed circuit's panel name (e.g., "Garage").
    Circuit numbers mode: returns the EVSE serial number (e.g., "SN-EVSE-001").
    Returns None when no meaningful suffix is available (prevents empty parens).
    """
    if use_circuit_numbers:
        serial: str | None = evse.serial_number
        return serial
    fed_circuit = snapshot.circuits.get(evse.feed_circuit_id)
    if fed_circuit and fed_circuit.name:
        name: str = fed_circuit.name
        return name
    return None


def _get_device_identifier_for_unique_ids(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    device_name: str | None = None,
) -> str:
    """Return the panel serial used as the device segment in unique_ids."""
    serial: str = snapshot.serial_number
    return serial


def construct_panel_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build panel unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_panel_unique_id(identifier, description_key)


def construct_circuit_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    circuit_id: str,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build circuit unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_circuit_unique_id(identifier, circuit_id, description_key)


def build_switch_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    circuit_id: str,
    device_name: str | None = None,
) -> str:
    """Build switch unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_switch_unique_id(identifier, circuit_id)


def build_select_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    select_id: str,
    device_name: str | None = None,
) -> str:
    """Build select unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_select_unique_id(identifier, select_id)


def build_binary_sensor_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build binary_sensor unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_binary_sensor_unique_id(identifier, description_key)


def construct_synthetic_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    sensor_name: str,
    device_name: str | None = None,
) -> str:
    """Build synthetic sensor unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return construct_synthetic_unique_id(identifier, sensor_name)


def build_evse_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    evse_id: str,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build EVSE unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_evse_unique_id(identifier, evse_id, description_key)


def build_pv_inverter_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    inverter_key: str,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build one inverter's unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_pv_inverter_unique_id(identifier, inverter_key, description_key)


def build_bess_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build BESS unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_bess_unique_id(identifier, description_key)


def build_bess_unit_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    key: str,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build the unique_id of an entity on battery `key`'s own card, using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_bess_unit_unique_id(identifier, key, description_key)


def build_mid_unique_id_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    description_key: str,
    device_name: str | None = None,
) -> str:
    """Build MID unique_id using the panel serial from the snapshot."""
    identifier = _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
    return build_mid_unique_id(identifier, description_key)


def get_device_identifier_for_entry(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    device_name: str | None = None,
) -> str:
    """Public helper to get the per-entry device identifier used in unique_ids and storage."""
    return _get_device_identifier_for_unique_ids(coordinator, snapshot, device_name)
