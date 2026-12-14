"""Tests for Span Panel binary sensor entities and setup."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from custom_components.span_panel import SpanPanelRuntimeData
from custom_components.span_panel.control_gate import ControlPolicy
from custom_components.span_panel.binary_sensor import (
    BESS_CONNECTED_SENSOR,
    BINARY_SENSORS,
    EVSE_BINARY_SENSORS,
    GRID_ISLANDABLE_SENSOR,
    SpanEvseBinarySensor,
    SpanPanelBinarySensor,
    async_setup_entry,
)
from custom_components.span_panel.const import (
    DOMAIN,
    PANEL_STATUS,
    SYSTEM_DOOR_STATE,
)
from custom_components.span_panel.curation import CurationOverlay
from homeassistant.core import HomeAssistant

from .adapter_fixtures import add_grid_forming_inverter, schema_one_snapshot, schema_one_tree
from .factories import (
    SpanBatterySnapshotFactory,
    SpanEvseSnapshotFactory,
    SpanPanelSnapshotFactory,
    bess_binding_for,
    pv_binding_for,
)
from .helpers import register_panel_device

from pytest_homeassistant.common import MockConfigEntry


def _make_coordinator(hass: HomeAssistant, snapshot) -> MagicMock:
    """Create a coordinator-like mock for binary sensor tests."""
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={},
        title="SPAN Panel",
        unique_id=snapshot.serial_number,
    )
    entry.add_to_hass(hass)
    coordinator.config_entry = entry
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


def test_panel_status_sensor_stays_available_when_panel_goes_offline(hass: HomeAssistant) -> None:
    """The panel status binary sensor stays available and flips off when offline."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in BINARY_SENSORS if desc.key == PANEL_STATUS)
    entity = SpanPanelBinarySensor(coordinator, description)
    entity.async_write_ha_state = MagicMock()

    coordinator.panel_offline = False
    entity._handle_coordinator_update()
    assert entity.available is True
    assert entity.is_on is True

    coordinator.panel_offline = True
    entity._handle_coordinator_update()
    assert entity.available is True
    assert entity.is_on is False


def test_hardware_status_sensor_shows_unknown_when_panel_offline(hass: HomeAssistant) -> None:
    """Door/ethernet/wifi sensors stay available but report unknown offline."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(desc for desc in BINARY_SENSORS if desc.key == SYSTEM_DOOR_STATE)
    entity = SpanPanelBinarySensor(coordinator, description)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.available is True
    assert entity.is_on is None


def test_evse_binary_sensor_reports_unknown_when_panel_offline(hass: HomeAssistant) -> None:
    """EVSE binary sensors should clear state when the panel is offline."""
    snapshot = SpanPanelSnapshotFactory.create(
        evse={"evse-0": SpanEvseSnapshotFactory.create(status="CHARGING")}
    )
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(
        desc for desc in EVSE_BINARY_SENSORS if desc.key == "evse_charging"
    )
    entity = SpanEvseBinarySensor(coordinator, description, "evse-0")
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.is_on is None


def test_grid_islandable_is_created_on_a_v1_panel_with_no_battery(hass: HomeAssistant) -> None:
    """No MID is the answer, not the absence of one.

    Observed on a live upgrade: this entity read `Off` on flat and went
    `Unavailable` the moment the panel took v1.0, on an install with no battery.
    Nothing about the site changed — v1.0 simply retired the property, and the
    gate admitted the entity only when the answer was going to be `True`.

    `devices/bess.md` makes the signal structural: "a MID `grid` child means
    premises-segment backup ... neither means no backup". So a panel without one
    does not island, and `False` is a reading rather than a default.
    """
    snapshot = SpanPanelSnapshotFactory.create(grid_islandable=None, mid=None)
    coordinator = _make_coordinator(hass, snapshot)
    entity = SpanPanelBinarySensor(coordinator, GRID_ISLANDABLE_SENSOR)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.is_on is False, "no MID means it cannot island, which is an answer"
    assert entity.available is True, "and the entity must exist to give it"


def test_grid_islandable_reads_the_inverter_when_the_panel_publishes_one(
    hass: HomeAssistant,
) -> None:
    """A BESS inverter's `grid-forming/capable` is the answer, and MID presence is not consulted.

    The capture declares a MID, so the structural fallback would say `True`;
    the inverter saying it cannot form a grid must win, because it is the panel
    answering the question rather than the integration inferring one.
    """
    tree = schema_one_tree()
    add_grid_forming_inverter(tree, capable=False)
    snapshot = schema_one_snapshot(tree)
    assert snapshot.mid is not None, "the fallback would answer True on this capture"
    coordinator = _make_coordinator(hass, snapshot)
    entity = SpanPanelBinarySensor(coordinator, GRID_ISLANDABLE_SENSOR)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.is_on is False, "the published value wins over the structural fallback"


def test_grid_islandable_sensor_uses_online_status_value(hass: HomeAssistant) -> None:
    """Non-status binary sensors should mirror their live boolean value when online."""
    snapshot = SpanPanelSnapshotFactory.create(grid_islandable=False)
    coordinator = _make_coordinator(hass, snapshot)
    entity = SpanPanelBinarySensor(coordinator, GRID_ISLANDABLE_SENSOR)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.is_on is False
    assert entity.available is True


def test_bess_connected_sensor_becomes_unavailable_when_panel_offline(hass: HomeAssistant) -> None:
    """Non-status binary sensors should become unavailable when the panel is offline."""
    snapshot = SpanPanelSnapshotFactory.create(
        battery=SpanBatterySnapshotFactory.create(soe_percentage=85.0, connected=True)
    )
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    entity = SpanPanelBinarySensor(coordinator, BESS_CONNECTED_SENSOR)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.available is False


def test_binary_sensor_with_none_value_shows_unknown_not_unavailable(hass: HomeAssistant) -> None:
    """Binary sensors should show unknown (not unavailable) when value_fn returns None."""
    snapshot = SpanPanelSnapshotFactory.create(
        battery=SpanBatterySnapshotFactory.create(soe_percentage=85.0, connected=None)
    )
    coordinator = _make_coordinator(hass, snapshot)
    entity = SpanPanelBinarySensor(coordinator, BESS_CONNECTED_SENSOR)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.is_on is None
    assert entity.available is True


def test_door_state_unknown_shows_unknown_not_unavailable(hass: HomeAssistant) -> None:
    """Door sensor with UNKNOWN state should show unknown, not unavailable.

    Firmware may report UNKNOWN when the door has not been operated recently.
    """
    snapshot = SpanPanelSnapshotFactory.create(door_state="UNKNOWN")
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in BINARY_SENSORS if desc.key == SYSTEM_DOOR_STATE)
    entity = SpanPanelBinarySensor(coordinator, description)
    entity.async_write_ha_state = MagicMock()

    entity._handle_coordinator_update()

    assert entity.is_on is None
    assert entity.available is True


def test_evse_binary_sensor_uses_empty_snapshot_when_missing_mid_session(
    hass: HomeAssistant,
) -> None:
    """EVSE binary sensors should tolerate the charger disappearing from coordinator data."""
    snapshot = SpanPanelSnapshotFactory.create(
        evse={"evse-0": SpanEvseSnapshotFactory.create(status="CHARGING")}
    )
    coordinator = _make_coordinator(hass, snapshot)
    description = next(
        desc for desc in EVSE_BINARY_SENSORS if desc.key == "evse_ev_connected"
    )
    entity = SpanEvseBinarySensor(coordinator, description, "evse-0")
    entity.async_write_ha_state = MagicMock()

    coordinator.data = SpanPanelSnapshotFactory.create(evse={})
    entity._handle_coordinator_update()

    assert entity.is_on is False


async def test_binary_sensor_async_setup_entry_adds_panel_bess_and_evse_entities(
    hass: HomeAssistant,
) -> None:
    """Platform setup should add the expected binary sensor set and refresh once."""
    snapshot = SpanPanelSnapshotFactory.create(
        grid_islandable=True,
        battery=SpanBatterySnapshotFactory.create(soe_percentage=85.0, connected=True),
        evse={"evse-0": SpanEvseSnapshotFactory.create()},
    )
    coordinator = _make_coordinator(hass, snapshot)
    config_entry = MockConfigEntry(domain=DOMAIN, data={}, title="SPAN Panel")
    config_entry.runtime_data = MagicMock(
        control_policy=ControlPolicy.default(),
        coordinator=coordinator,
        pv_binding=pv_binding_for(snapshot),
        setup_snapshot=snapshot,
    )
    async_add_entities = MagicMock()

    await async_setup_entry(hass, config_entry, async_add_entities)

    entities = async_add_entities.call_args.args[0]
    assert len(entities) == 8
