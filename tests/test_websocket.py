"""Tests for the span_panel/panel_topology WebSocket command."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Final
from unittest.mock import MagicMock

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import FieldMetadata, SpanCircuitSnapshot, SpanPanelSnapshot

from custom_components.span_panel import SpanPanelRuntimeData, websocket
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.control_gate import ControlMode, ControlPolicy
from custom_components.span_panel.curation import CurationOverlay
from custom_components.span_panel.package_rating_manager import PackageRatingManager
from custom_components.span_panel.package_ratings import MonitoringRating
from custom_components.span_panel.websocket import (
    _build_circuit_entity_map,
    _classify_sensor_role,
    _classify_sub_device,
    _offered_roles,
    async_register_commands,
    handle_panel_topology,
)

from .factories import (
    SpanBatterySnapshotFactory,
    SpanCircuitSnapshotFactory,
    SpanEvseSnapshotFactory,
    SpanPanelSnapshotFactory,
    bess_binding_for,
    pv_binding_for,
)
from .helpers import (
    PANEL_NAME,
    count_panel_describes_breakers,
    register_circuit_device,
    register_panel_device,
    unwrap_websocket_command,
)

_handle_panel_topology_inner = unwrap_websocket_command(handle_panel_topology)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_connection() -> MagicMock:
    """Create a mock WebSocket connection."""
    connection = MagicMock()
    connection.send_result = MagicMock()
    connection.send_error = MagicMock()
    return connection


def _make_coordinator(snapshot):
    """Create a mock coordinator wrapping a snapshot."""
    coordinator = MagicMock()
    coordinator.data = snapshot
    # No circuit has a copied package: each reports the rating its panel published.
    coordinator.package_rating_manager.resolve.side_effect = _panel_rating
    return coordinator


def _panel_rating(circuit_id, snapshot):
    """Resolve a circuit to the rating its panel published, as a manager holding no package does."""
    circuit = snapshot.circuits.get(circuit_id)
    rating = circuit.breaker_rating_a if circuit else None
    return MonitoringRating(rating, rating, False, None, None)


_MAIN_BREAKER_DECLARED: Final = {
    "panel.main_breaker_rating_a": FieldMetadata(unit="A", datatype="integer")
}


def _tandem_and_package_panel(*, publishes_shared_meters: bool | None) -> SpanPanelSnapshot:
    """Return a panel with a tandem in one space, a package across two and a plain breaker, all rated.

    `publishes_shared_meters` None is a MAIN 32's shape, which declares no
    shared meters; True is a panel that describes its multi-load breakers.
    """
    circuits = (
        SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_tandem", name="Synthetic Tandem", tabs=[31], breaker_rating_a=20
        ),
        SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_package", name="Synthetic Package", tabs=[18, 20], breaker_rating_a=20
        ),
        SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_plain", name="Synthetic Plain", tabs=[5], breaker_rating_a=15
        ),
    )
    snapshot = SpanPanelSnapshotFactory.create(
        serial_number="sp3-forms-001",
        circuits={circuit.circuit_id: circuit for circuit in circuits},
        main_breaker_rating_a=100,
    )
    return replace(snapshot, publishes_shared_meters=publishes_shared_meters)


async def _topology_circuits(
    hass: HomeAssistant, snapshot: SpanPanelSnapshot, copies: Mapping[str, list[int]]
) -> dict[str, dict[str, object]]:
    """Answer the topology for a panel whose real `PackageRatingManager` holds `copies`."""
    return await _ask_topology(hass, await _panel_holding(hass, snapshot, copies))


async def _panel_holding(
    hass: HomeAssistant, snapshot: SpanPanelSnapshot, copies: Mapping[str, list[int]]
) -> str:
    """Load a panel whose real `PackageRatingManager` holds `copies`, and return its device's registry ID."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, entry_id="span_entry", unique_id=snapshot.serial_number
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    manager = PackageRatingManager(hass, entry)
    await manager.async_load()
    manager.begin(snapshot, _MAIN_BREAKER_DECLARED)
    for circuit_id, ratings in copies.items():
        manager.set_package_ratings(circuit_id, snapshot, ratings)
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.package_rating_manager = manager
    panel_device_id = register_panel_device(hass, entry, snapshot.serial_number)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=panel_device_id,
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )
    return panel_device_id


async def _topology_result(hass: HomeAssistant, device_id: str) -> dict[str, object]:
    """Answer the topology for the panel whose device registry ID is `device_id`, and return it."""
    connection = _make_mock_connection()

    await _handle_panel_topology_inner(
        hass, connection, {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}
    )

    connection.send_error.assert_not_called()
    result: object = connection.send_result.call_args.args[1]
    assert isinstance(result, dict)
    return result


async def _ask_topology(hass: HomeAssistant, device_id: str) -> dict[str, dict[str, object]]:
    """Answer the topology for the panel whose device registry ID is `device_id`, and return its circuits."""
    circuits = (await _topology_result(hass, device_id))["circuits"]
    assert isinstance(circuits, dict)
    return circuits


def _register_sub_device(
    hass: HomeAssistant,
    config_entry_id: str,
    identifier: str,
    name: str,
    via_device_id: str,
) -> dr.DeviceEntry:
    """Register a sub-device linked to a parent panel."""
    device_registry = dr.async_get(hass)
    dev = device_registry.async_get_or_create(
        config_entry_id=config_entry_id,
        identifiers={(DOMAIN, identifier)},
        name=name,
    )
    device_registry.async_update_device(dev.id, via_device_id=via_device_id)
    updated = device_registry.async_get(dev.id)
    assert updated is not None
    return updated


def _register_entity(
    hass: HomeAssistant,
    config_entry_id: str,
    device_id: str,
    domain: str,
    unique_id: str,
    entity_id: str,
    original_name: str | None = None,
) -> er.RegistryEntry:
    """Register an entity in the entity registry."""
    config_entry = hass.config_entries.async_get_entry(config_entry_id)
    entity_registry = er.async_get(hass)
    return entity_registry.async_get_or_create(
        domain,
        DOMAIN,
        unique_id,
        config_entry=config_entry,
        device_id=device_id,
        original_name=original_name,
        suggested_object_id=entity_id.split(".", 1)[1]
        if "." in entity_id
        else entity_id,
    )


# ---------------------------------------------------------------------------
# Unit tests for helper functions
# ---------------------------------------------------------------------------


class TestClassifySensorRole:
    """Tests for _classify_sensor_role."""

    def test_power(self):
        """Recognize circuit power sensor suffixes."""
        assert _classify_sensor_role("span_panel_kitchen_power") == "power"

    def test_produced_energy(self):
        """Recognize produced energy sensor suffixes."""
        assert (
            _classify_sensor_role("span_panel_kitchen_energy_produced")
            == "produced_energy"
        )

    def test_consumed_energy(self):
        """Recognize consumed energy sensor suffixes."""
        assert (
            _classify_sensor_role("span_panel_kitchen_energy_consumed")
            == "consumed_energy"
        )

    def test_net_energy(self):
        """Recognize net energy sensor suffixes."""
        assert _classify_sensor_role("span_panel_kitchen_energy_net") == "net_energy"

    def test_current(self):
        """Recognize circuit current sensor suffixes."""
        assert _classify_sensor_role("span_panel_kitchen_current") == "current"

    def test_breaker_rating(self):
        """Recognize breaker rating sensor suffixes."""
        assert (
            _classify_sensor_role("span_panel_kitchen_breaker_rating")
            == "breaker_rating"
        )

    def test_unrecognized(self):
        """Return None for unsupported sensor suffixes."""
        assert _classify_sensor_role("span_panel_kitchen_somethingElse") is None

    def test_empty_string(self):
        """Return None for empty unique ids."""
        assert _classify_sensor_role("") is None


class TestClassifySubDevice:
    """Tests for _classify_sub_device."""

    def test_bess(self):
        """Classify battery sub-devices from their identifiers."""
        device = MagicMock()
        device.identifiers = {(DOMAIN, "sp3-242424-001_bess")}
        assert _classify_sub_device(device, "sp3-242424-001") == "bess"

    def test_evse(self):
        """Classify EVSE sub-devices from their identifiers."""
        device = MagicMock()
        device.identifiers = {(DOMAIN, "sp3-242424-001_evse_0")}
        assert _classify_sub_device(device, "sp3-242424-001") == "evse"

    def test_pv(self):
        """Classify the solar inverter sub-device from its identifier."""
        device = MagicMock()
        device.identifiers = {(DOMAIN, "sp3-242424-001_pv")}
        assert _classify_sub_device(device, "sp3-242424-001") == "pv"

    def test_unknown(self):
        """Treat the panel device itself as an unknown sub-device type."""
        device = MagicMock()
        device.identifiers = {(DOMAIN, "sp3-242424-001")}
        assert _classify_sub_device(device, "sp3-242424-001") == "unknown"


class TestBuildCircuitEntityMap:
    """Tests for _build_circuit_entity_map."""

    def _make_entity(
        self, domain: str, unique_id: str | None, entity_id: str
    ) -> MagicMock:
        ent = MagicMock()
        ent.domain = domain
        ent.unique_id = unique_id
        ent.entity_id = entity_id
        return ent

    def test_skips_none_unique_id(self):
        """Skip entities whose unique_id is None."""
        entities = [
            self._make_entity("sensor", None, "sensor.orphan"),
        ]
        result = _build_circuit_entity_map({"circuit1"}, entities)
        assert result == {}

    def test_no_substring_collision(self):
        """Circuit id '1' must not match unique_id containing '15'."""
        entities = [
            self._make_entity("sensor", "panel_15_power", "sensor.circuit15_power"),
        ]
        result = _build_circuit_entity_map({"1"}, entities)
        assert "1" not in result

    def test_maps_power_sensor(self):
        """Map a circuit power sensor onto its circuit entry."""
        entities = [
            self._make_entity("sensor", "panel_circuit1_power", "sensor.kitchen_power"),
        ]
        result = _build_circuit_entity_map({"circuit1"}, entities)
        assert result["circuit1"]["power"] == "sensor.kitchen_power"

    def test_maps_switch_and_select(self):
        """Map switch and select entities onto the same circuit entry."""
        entities = [
            self._make_entity(
                "switch", "panel_circuit1_relay", "switch.kitchen_breaker"
            ),
            self._make_entity(
                "select", "panel_circuit1_priority", "select.kitchen_priority"
            ),
        ]
        result = _build_circuit_entity_map({"circuit1"}, entities)
        assert result["circuit1"]["switch"] == "switch.kitchen_breaker"
        assert result["circuit1"]["select"] == "select.kitchen_priority"

    def test_ignores_non_matching_entities(self):
        """Ignore entities that do not match the requested circuit ids."""
        entities = [
            self._make_entity(
                "sensor", "panel_circuit2_instantPowerW", "sensor.bedroom_power"
            ),
        ]
        result = _build_circuit_entity_map({"circuit1"}, entities)
        assert "circuit1" not in result

    def test_multiple_circuits(self):
        """Map entities for multiple circuits independently."""
        entities = [
            self._make_entity("sensor", "panel_c1_power", "sensor.c1_power"),
            self._make_entity("sensor", "panel_c2_power", "sensor.c2_power"),
        ]
        result = _build_circuit_entity_map({"c1", "c2"}, entities)
        assert result["c1"]["power"] == "sensor.c1_power"
        assert result["c2"]["power"] == "sensor.c2_power"

    def test_empty_entities(self):
        """Return an empty mapping when no entities are present."""
        result = _build_circuit_entity_map({"circuit1"}, [])
        assert result == {}

    def test_sensor_with_unknown_suffix_skipped(self):
        """Skip sensors whose suffix does not map to a supported role."""
        entities = [
            self._make_entity(
                "sensor", "panel_circuit1_unknownSuffix", "sensor.kitchen_unknown"
            ),
        ]
        result = _build_circuit_entity_map({"circuit1"}, entities)
        assert result.get("circuit1", {}) == {}

    def test_all_sensor_roles(self):
        """Map every supported circuit sensor role into the topology payload."""
        entities = [
            self._make_entity("sensor", "panel_c1_power", "sensor.c1_power"),
            self._make_entity(
                "sensor", "panel_c1_energy_produced", "sensor.c1_produced"
            ),
            self._make_entity(
                "sensor", "panel_c1_energy_consumed", "sensor.c1_consumed"
            ),
            self._make_entity("sensor", "panel_c1_energy_net", "sensor.c1_net"),
            self._make_entity("sensor", "panel_c1_current", "sensor.c1_current"),
            self._make_entity("sensor", "panel_c1_breaker_rating", "sensor.c1_breaker"),
        ]
        result = _build_circuit_entity_map({"c1"}, entities)
        assert len(result["c1"]) == 6

    @pytest.mark.parametrize("ids", [["b-7", "sub-b-7"], ["sub-b-7", "b-7"]])
    def test_a_hyphen_suffix_id_keeps_its_own_entities(self, ids: list[str]) -> None:
        """`b-7` is not found inside `sub-b-7`, whichever of the two is tried first."""
        entities = [
            self._make_entity("sensor", "span_nt-0000-test1_sub-b-7_power", "sensor.sub_power"),
            self._make_entity("switch", "span_nt-0000-test1_relay_sub-b-7", "switch.sub"),
            self._make_entity("sensor", "span_nt-0000-test1_b-7_power", "sensor.b_power"),
        ]
        result = _build_circuit_entity_map(ids, entities)
        assert result == {
            "sub-b-7": {"power": "sensor.sub_power", "switch": "switch.sub"},
            "b-7": {"power": "sensor.b_power"},
        }


# ---------------------------------------------------------------------------
# Integration tests for handle_panel_topology
# ---------------------------------------------------------------------------


class TestHandlePanelTopology:
    """Tests for the panel_topology WebSocket command handler."""

    @pytest.mark.asyncio
    async def test_device_not_found(self, hass: HomeAssistant):
        """Error when device_id doesn't exist."""
        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": "nonexistent"}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_called_once_with(
            1, "device_not_found", "Device not found"
        )

    @pytest.mark.asyncio
    async def test_non_span_device(self, hass: HomeAssistant):
        """Error when device exists but isn't a SPAN panel."""
        entry = MockConfigEntry(domain="other_domain", data={}, entry_id="other_entry")
        entry.add_to_hass(hass)

        device_registry = dr.async_get(hass)
        device = device_registry.async_get_or_create(
            config_entry_id="other_entry",
            identifiers={("other_domain", "other_serial")},
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device.id}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_called_once_with(
            1, "not_span_panel", "Device is not a SPAN Panel device"
        )

    @pytest.mark.asyncio
    async def test_a_span_identifier_another_entry_owns(self, hass: HomeAssistant):
        """Refused as `not_span_panel`, exactly as the adopted commands refuse it.

        A device belongs to the one entry that owns it, and that entry's domain is
        what makes it a SPAN panel or not -- an identifier in SPAN's domain on a
        device another entry owns does not. Both commands resolve the panel through
        one function, so they refuse it with one code.
        """
        other = MockConfigEntry(domain="other_domain", data={}, entry_id="other_entry")
        other.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id="other_entry",
            identifiers={(DOMAIN, "sp3-242424-001")},
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device.id}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_called_once_with(
            1, "not_span_panel", "Device is not a SPAN Panel device"
        )

    @pytest.mark.asyncio
    async def test_sub_device_id_rejected(self, hass: HomeAssistant):
        """Error when device_id is a sub-device, not the panel."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-subdev-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        snapshot = SpanPanelSnapshotFactory.create()
        panel_device_id = register_panel_device(hass, entry, "sp3-subdev-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=panel_device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        bess_device = _register_sub_device(
            hass,
            "span_entry",
            "sp3-subdev-001_bess",
            "SPAN Panel Battery",
            panel_device_id,
        )

        connection = _make_mock_connection()
        msg = {
            "id": 1,
            "type": "span_panel/panel_topology",
            "device_id": bess_device.id,
        }

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_called_once_with(
            1,
            "not_panel_device",
            "Use the SPAN panel device registry ID, not a sub-device.",
        )

    @pytest.mark.asyncio
    async def test_entry_not_loaded(self, hass: HomeAssistant):
        """Error when config entry exists but is not loaded."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-242424-001",
        )
        entry.add_to_hass(hass)
        # State defaults to NOT_LOADED

        device_id = register_panel_device(hass, entry, "sp3-242424-001")

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_called_once_with(
            1, "not_loaded", "SPAN Panel integration is not loaded"
        )

    @pytest.mark.asyncio
    async def test_successful_topology_basic(self, hass: HomeAssistant):
        """Successful topology with basic circuits."""
        kitchen = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_kitchen",
            name="Kitchen",
            tabs=[5, 6],
            relay_state="CLOSED",
            is_user_controllable=True,
            breaker_rating_a=30,
        )
        bedroom = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_bedroom",
            name="Bedroom",
            tabs=[15],
            relay_state="CLOSED",
            is_user_controllable=True,
            breaker_rating_a=15,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-test-001",
            firmware_version="spanos3/r202639/03",
            circuits={"uuid_kitchen": kitchen, "uuid_bedroom": bedroom},
            panel_size=32,
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-test-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        device_id = register_panel_device(hass, entry, "sp3-test-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        # Register a power sensor for the kitchen circuit.
        _register_entity(
            hass,
            "span_entry",
            device_id,
            "sensor",
            "span_panel_uuid_kitchen_power",
            "sensor.span_panel_kitchen_power",
            original_name="Kitchen Power",
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_not_called()
        connection.send_result.assert_called_once()

        result = connection.send_result.call_args[0][1]

        assert result["serial"] == "sp3-test-001"
        assert result["firmware"] == "spanos3/r202639/03"
        assert result["panel_size"] == 32
        assert result["device_name"] == "SPAN Panel"
        # The panel's current device and its entry, which a consumer reads from
        # here rather than looking the id it holds up in the device list.
        assert result["panel_device_id"] == device_id
        assert result["config_entry_id"] == "span_entry"

        # Kitchen circuit (240V).
        kitchen_data = result["circuits"]["uuid_kitchen"]
        assert kitchen_data["tabs"] == [5, 6]
        assert kitchen_data["name"] == "Kitchen"
        assert kitchen_data["voltage"] == 240
        assert kitchen_data["relay_state"] == "CLOSED"
        assert kitchen_data["breaker_rating_a"] == 30
        assert kitchen_data["entities"]["power"] == "sensor.span_panel_kitchen_power"

        # Bedroom circuit (120V).
        bedroom_data = result["circuits"]["uuid_bedroom"]
        assert bedroom_data["tabs"] == [15]
        assert bedroom_data["voltage"] == 120
        assert bedroom_data["entities"] == {}

    @pytest.mark.asyncio
    async def test_sub_devices_included(self, hass: HomeAssistant):
        """BESS and EVSE sub-devices appear in the topology."""
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-sub-001",
            battery=SpanBatterySnapshotFactory.create(soe_percentage=85.0),
            evse={"evse-0": SpanEvseSnapshotFactory.create()},
        )

        entry = MockConfigEntry(
            domain=DOMAIN, data={}, entry_id="span_entry", unique_id="sp3-sub-001"
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        panel_device_id = register_panel_device(hass, entry, "sp3-sub-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=panel_device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        bess_device = _register_sub_device(
            hass,
            "span_entry",
            "sp3-sub-001_bess",
            "SPAN Panel Battery",
            panel_device_id,
        )
        evse_device = _register_sub_device(
            hass,
            "span_entry",
            "sp3-sub-001_evse_0",
            "SPAN Panel SPAN Drive",
            panel_device_id,
        )

        # Register an entity on the BESS device.
        _register_entity(
            hass,
            "span_entry",
            bess_device.id,
            "sensor",
            "sp3-sub-001_bess_battery_level",
            "sensor.span_panel_battery_level",
            original_name="Battery Level",
        )

        connection = _make_mock_connection()
        msg = {
            "id": 1,
            "type": "span_panel/panel_topology",
            "device_id": panel_device_id,
        }

        await _handle_panel_topology_inner(hass, connection, msg)

        result = connection.send_result.call_args[0][1]

        assert bess_device.id in result["sub_devices"]
        assert result["sub_devices"][bess_device.id]["type"] == "bess"
        assert result["sub_devices"][bess_device.id]["name"] == "SPAN Panel Battery"

        assert evse_device.id in result["sub_devices"]
        assert result["sub_devices"][evse_device.id]["type"] == "evse"

        # BESS entity should appear.
        bess_entities = result["sub_devices"][bess_device.id]["entities"]
        assert "sensor.span_panel_battery_level" in bess_entities

    @pytest.mark.parametrize(
        ("name_by_user", "expected"),
        [(None, PANEL_NAME), ("Garage Panel", "Garage Panel"), ("   ", PANEL_NAME)],
        ids=["not_renamed", "renamed", "renamed_to_spaces"],
    )
    async def test_topology_names_the_panel_as_home_assistant_does(
        self, hass: HomeAssistant, name_by_user: str | None, expected: str
    ) -> None:
        """`device_name` is the name the user gave the panel's device, else the integration's.

        A rename in Home Assistant is stored in `name_by_user` and leaves `name`
        as the integration registered it. The card titles itself from
        `device_name`, so reading `name` alone kept the default title after a
        rename, and two panels the user had told apart showed the same one. A
        name of spaces alone names nothing, so the integration's is used.
        """
        snapshot = SpanPanelSnapshotFactory.create(serial_number="sp3-242424-001")
        panel_device_id = await _panel_holding(hass, snapshot, {})
        dr.async_get(hass).async_update_device(panel_device_id, name_by_user=name_by_user)

        result = await _topology_result(hass, panel_device_id)

        assert result["device_name"] == expected

    @pytest.mark.parametrize(
        ("name_by_user", "expected"),
        [
            (None, "SPAN Panel Battery"),
            ("Backup Battery", "Backup Battery"),
            ("   ", "SPAN Panel Battery"),
        ],
        ids=["not_renamed", "renamed", "renamed_to_spaces"],
    )
    async def test_topology_names_each_sub_device_as_home_assistant_does(
        self, hass: HomeAssistant, name_by_user: str | None, expected: str
    ) -> None:
        """A sub-device's record carries the name the user gave its device, else the integration's.

        The card names each sub-device's tile from its record, so a rename in
        Home Assistant reaches the tile the way it reaches the device list. A
        name of spaces alone names nothing, so the integration's is used.
        """
        serial = "sp3-242424-001"
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number=serial,
            battery=SpanBatterySnapshotFactory.create(soe_percentage=85.0),
        )
        panel_device_id = await _panel_holding(hass, snapshot, {})
        battery = _register_sub_device(
            hass, "span_entry", f"{serial}_bess", "SPAN Panel Battery", panel_device_id
        )
        dr.async_get(hass).async_update_device(battery.id, name_by_user=name_by_user)

        sub_devices = (await _topology_result(hass, panel_device_id))["sub_devices"]

        assert isinstance(sub_devices, dict)
        assert sub_devices[battery.id]["name"] == expected

    @pytest.mark.asyncio
    async def test_evse_feed_circuit_entities_found(self, hass: HomeAssistant):
        """EVSE feed circuit sensor entities are found even though they live on the EVSE device."""
        evse_circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_evse_feed",
            name="Garage",
            tabs=[30, 32],
            device_type="evse",
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-evse-001",
            circuits={"uuid_evse_feed": evse_circuit},
            evse={
                "evse-0": SpanEvseSnapshotFactory.create(
                    feed_circuit_id="uuid_evse_feed"
                )
            },
        )

        entry = MockConfigEntry(
            domain=DOMAIN, data={}, entry_id="span_entry", unique_id="sp3-evse-001"
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        panel_device_id = register_panel_device(hass, entry, "sp3-evse-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=panel_device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        evse_device = _register_sub_device(
            hass,
            "span_entry",
            "sp3-evse-001_evse_0",
            "SPAN Drive",
            panel_device_id,
        )

        # Power sensor lives on the EVSE device, not the panel device.
        _register_entity(
            hass,
            "span_entry",
            evse_device.id,
            "sensor",
            "span_panel_uuid_evse_feed_power",
            "sensor.span_panel_garage_power",
        )

        connection = _make_mock_connection()
        msg = {
            "id": 1,
            "type": "span_panel/panel_topology",
            "device_id": panel_device_id,
        }

        await _handle_panel_topology_inner(hass, connection, msg)

        result = connection.send_result.call_args[0][1]
        circuit_data = result["circuits"]["uuid_evse_feed"]
        assert circuit_data["device_type"] == "evse"
        assert circuit_data["entities"]["power"] == "sensor.span_panel_garage_power"

    @pytest.mark.asyncio
    async def test_topology_includes_always_on_and_priority(self, hass: HomeAssistant):
        """Topology response includes always_on and priority for each circuit."""
        router = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_router",
            name="Internet Router",
            tabs=[23],
            relay_state="CLOSED",
            is_user_controllable=False,
            always_on=True,
            priority="NEVER",
            breaker_rating_a=15,
        )
        hvac = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_hvac",
            name="HVAC",
            tabs=[7, 8],
            relay_state="CLOSED",
            is_user_controllable=True,
            always_on=False,
            priority="SOC_THRESHOLD",
            breaker_rating_a=30,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-prio-001",
            circuits={"uuid_router": router, "uuid_hvac": hvac},
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-prio-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        device_id = register_panel_device(hass, entry, "sp3-prio-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        result = connection.send_result.call_args[0][1]

        # Always-on circuit (system-configured, not user-controllable)
        router_data = result["circuits"]["uuid_router"]
        assert router_data["always_on"] is True
        assert router_data["priority"] == "NEVER"

        # User-controllable circuit with SoC threshold
        hvac_data = result["circuits"]["uuid_hvac"]
        assert hvac_data["always_on"] is False
        assert hvac_data["priority"] == "SOC_THRESHOLD"

    @pytest.mark.asyncio
    async def test_topology_circuit_record_carries_the_documented_keys(self, hass: HomeAssistant):
        """The circuit record's key set is a contract, so pin it.

        A consumer rendering from this payload -- the card -- decides what to
        show from these keys, and it lives in another repository that no test
        here can reach. Adding or removing a key silently changes what it
        renders, so the set is asserted exactly rather than by presence: a
        deliberate change updates this list, an accidental one fails.
        """
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_kitchen",
            name="Kitchen",
            tabs=[3],
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-contract-001",
            circuits={"uuid_kitchen": circuit},
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-contract-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        device_id = register_panel_device(hass, entry, "sp3-contract-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        result = connection.send_result.call_args[0][1]

        assert set(result["circuits"]["uuid_kitchen"]) == {
            "device_id",
            "tabs",
            "name",
            "outside_panel",
            "is_generation",
            "shared_meter_group",
            "shared_relay_group",
            "voltage",
            "tags",
            "locations",
            "dedicated",
            "poles",
            "connection_point",
            "device_type",
            "relay_state",
            "relay_state_target",
            "is_user_controllable",
            "breaker_rating_a",
            "monitoring_rating_a",
            "monitoring_rating_user_set",
            "package_ratings_a",
            "package_ratings_form",
            "package_ratings_state",
            "always_on",
            "priority",
            "priority_target",
            "is_never_backup",
            "entities",
        }

    async def test_topology_circuit_records_carry_the_device_id(self, hass: HomeAssistant) -> None:
        """Each circuit record names the circuit's own device, by its registry ID.

        The card reads a circuit's name and area from the device its entities
        sit on, and takes the device from here rather than working it out from
        an identifier. A circuit with no device of its own, as before its first
        entity is added, carries null.
        """
        serial = "sp3-242424-001"
        kitchen = SpanCircuitSnapshotFactory.create(
            circuit_id="circuit-7", name="Kitchen Outlets", tabs=[7]
        )
        garage = SpanCircuitSnapshotFactory.create(circuit_id="circuit-9", name="Garage", tabs=[9])
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number=serial,
            circuits={circuit.circuit_id: circuit for circuit in (kitchen, garage)},
        )
        panel_device_id = await _panel_holding(hass, snapshot, {})
        entry = hass.config_entries.async_get_entry("span_entry")
        assert entry is not None
        kitchen_device = register_circuit_device(
            hass, entry, serial, kitchen, panel_device_id=panel_device_id
        )

        circuits = await _ask_topology(hass, panel_device_id)

        assert circuits["circuit-7"]["device_id"] == kitchen_device.id
        assert circuits["circuit-9"]["device_id"] is None

    @pytest.mark.asyncio
    async def test_topology_keeps_the_panel_breaker_rating_beside_what_the_package_gives(
        self, hass: HomeAssistant
    ):
        """`breaker_rating_a` is the panel's; what monitoring judges against, and the copied package, ride beside it."""
        kitchen = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_kitchen", name="Kitchen", tabs=[5], breaker_rating_a=20
        )
        bedroom = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_bedroom", name="Bedroom", tabs=[15], breaker_rating_a=15
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-test-001",
            circuits={"uuid_kitchen": kitchen, "uuid_bedroom": bedroom},
        )
        coordinator = _make_coordinator(snapshot)

        def resolve(circuit_id, snap):
            if circuit_id == "uuid_kitchen":
                return MonitoringRating(50.0, 20.0, True, (20, 30), "applies")
            return _panel_rating(circuit_id, snap)

        coordinator.package_rating_manager.resolve.side_effect = resolve
        entry = MockConfigEntry(
            domain=DOMAIN, data={}, entry_id="span_entry", unique_id="sp3-test-001"
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        device_id = register_panel_device(hass, entry, "sp3-test-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=coordinator,
            panel_device_id=device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )
        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        circuits = connection.send_result.call_args[0][1]["circuits"]
        kitchen_data = circuits["uuid_kitchen"]
        assert kitchen_data["breaker_rating_a"] == 20
        assert kitchen_data["monitoring_rating_a"] == 50.0
        assert kitchen_data["monitoring_rating_user_set"] is True
        assert kitchen_data["package_ratings_a"] == [20, 30]
        bedroom_data = circuits["uuid_bedroom"]
        assert bedroom_data["breaker_rating_a"] == 15
        assert bedroom_data["monitoring_rating_a"] == 15
        assert bedroom_data["monitoring_rating_user_set"] is False
        assert bedroom_data["package_ratings_a"] is None
        for row in (kitchen_data, bedroom_data):
            assert "panel_breaker_rating_a" not in row
            assert "breaker_rating_user_set" not in row

    @pytest.mark.asyncio
    async def test_topology_says_which_form_each_copy_takes_and_what_it_is(
        self, hass: HomeAssistant
    ) -> None:
        """On a panel that does not name its shared meters, each rated circuit says the form its copy takes.

        A 20-20 tandem copied for its one space applies. A 20-30 package across
        two spaces is kept on averaged legs, judged against the panel's 20 A. A
        circuit with no copy still says its form, so the card can draw the field,
        and has no state.
        """
        snapshot = _tandem_and_package_panel(publishes_shared_meters=None)
        circuits = await _topology_circuits(
            hass, snapshot, {"uuid_tandem": [20, 20], "uuid_package": [20, 30]}
        )

        assert {
            circuit_id: (row["package_ratings_form"], row["package_ratings_state"])
            for circuit_id, row in circuits.items()
        } == {
            "uuid_tandem": ("one_space", "applies"),
            "uuid_package": ("two_spaces", "averaged_legs"),
            "uuid_plain": ("one_space", None),
        }
        assert circuits["uuid_tandem"]["monitoring_rating_a"] == 40.0
        assert circuits["uuid_package"]["monitoring_rating_a"] == 20.0
        assert circuits["uuid_package"]["monitoring_rating_user_set"] is False
        assert circuits["uuid_package"]["package_ratings_a"] == [20, 30]

    @pytest.mark.asyncio
    async def test_topology_offers_no_form_on_a_panel_that_describes_its_breakers(
        self, hass: HomeAssistant
    ) -> None:
        """The same circuits on a panel that names its shared meters take no copy, so neither field is set."""
        snapshot = _tandem_and_package_panel(publishes_shared_meters=True)
        circuits = await _topology_circuits(hass, snapshot, {})

        for circuit_id, row in circuits.items():
            assert row["package_ratings_form"] is None, circuit_id
            assert row["package_ratings_state"] is None, circuit_id

    @pytest.mark.asyncio
    async def test_topology_asks_once_whether_the_panel_describes_its_breakers(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One answer serves every circuit's form and the panel's offer, however many circuits it has."""
        snapshot = _tandem_and_package_panel(publishes_shared_meters=None)
        device_id = await _panel_holding(hass, snapshot, {})
        asked = count_panel_describes_breakers(monkeypatch, websocket)

        circuits = await _ask_topology(hass, device_id)

        assert len(circuits) == 3
        assert len(asked) == 1
        assert asked[0] is snapshot

    @pytest.mark.asyncio
    async def test_topology_reports_priority_settability_apart_from_the_relay(
        self, hass: HomeAssistant
    ):
        """`is_never_backup` is carried, and is independent of the relay flag.

        The two are separate commissioning flags: a never-backup circuit has a
        working relay and a priority the panel pins, and a relay-locked circuit
        may have a priority it will happily accept. No entity is created for a
        circuit whose priority is pinned, so this record is the only thing that
        can tell a consumer the difference between a pinned priority and an
        absent one.
        """
        pinned_priority = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_pinned",
            name="Well Pump",
            tabs=[11],
            is_user_controllable=True,
            is_never_backup=True,
            priority="OFF_GRID",
        )
        locked_relay = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_locked",
            name="Networking",
            tabs=[13],
            is_user_controllable=False,
            is_never_backup=False,
            priority="NEVER",
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="sp3-backup-001",
            circuits={"uuid_pinned": pinned_priority, "uuid_locked": locked_relay},
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-backup-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        device_id = register_panel_device(hass, entry, "sp3-backup-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        circuits = connection.send_result.call_args[0][1]["circuits"]

        pinned = circuits["uuid_pinned"]
        assert pinned["is_never_backup"] is True
        assert pinned["is_user_controllable"] is True
        assert pinned["priority"] == "OFF_GRID"

        locked = circuits["uuid_locked"]
        assert locked["is_never_backup"] is False
        assert locked["is_user_controllable"] is False

    @pytest.mark.asyncio
    async def test_topology_includes_panel_status_entity(self, hass: HomeAssistant):
        """panel_status binary sensor entity_id is included in the topology panel_entities map."""
        snapshot = SpanPanelSnapshotFactory.create(serial_number="sp3-242424-001")

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-242424-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        panel_device_id = register_panel_device(hass, entry, "sp3-242424-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=panel_device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        _register_entity(
            hass,
            "span_entry",
            panel_device_id,
            "binary_sensor",
            "span_sp3-242424-001_panel_status",
            "binary_sensor.span_panel_test_panel_status",
        )

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": panel_device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_not_called()
        connection.send_result.assert_called_once()

        result = connection.send_result.call_args[0][1]
        assert result["panel_entities"]["panel_status"] == "binary_sensor.span_panel_test_panel_status"

    @pytest.mark.asyncio
    async def test_topology_omits_panel_status_when_entity_missing(self, hass: HomeAssistant):
        """panel_status is absent from the topology map when no binary_sensor entity exists."""
        snapshot = SpanPanelSnapshotFactory.create(serial_number="sp3-242424-001")

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={},
            entry_id="span_entry",
            unique_id="sp3-242424-001",
        )
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        panel_device_id = register_panel_device(hass, entry, "sp3-242424-001")
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(snapshot),
            panel_device_id=panel_device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(snapshot),
            bess_binding=bess_binding_for(snapshot),
            setup_snapshot=snapshot,
        )

        # Intentionally do NOT register a binary_sensor.*_panel_status entity

        connection = _make_mock_connection()
        msg = {"id": 1, "type": "span_panel/panel_topology", "device_id": panel_device_id}

        await _handle_panel_topology_inner(hass, connection, msg)

        connection.send_error.assert_not_called()
        connection.send_result.assert_called_once()

        result = connection.send_result.call_args[0][1]
        assert "panel_status" not in result["panel_entities"]

    @pytest.mark.asyncio
    async def test_registration(self, hass: HomeAssistant):
        """WebSocket commands can be registered without error."""
        async_register_commands(hass)


# ---------------------------------------------------------------------------
# Controls are offered only while the integration provides them (spec §4.3)
# ---------------------------------------------------------------------------

ROLES = {"power": "sensor.kitchen_power", "switch": "switch.kitchen_breaker", "select": "select.kitchen_priority"}


class TestOfferedControls:
    """`switch` and `select` appear only while the circuit qualifies and the mode is not Nobody."""

    @pytest.mark.parametrize("mode", list(ControlMode))
    @pytest.mark.parametrize(
        ("circuit_kwargs", "switch", "select"),
        [
            ({"is_user_controllable": True}, True, True),
            ({"is_user_controllable": True, "is_never_backup": True}, True, False),
            ({"is_user_controllable": False, "is_never_backup": True, "priority": "NEVER"}, False, False),
            ({"is_user_controllable": True, "device_type": "pv"}, True, True),
            ({"is_user_controllable": True, "device_type": "evse"}, True, True),
            ({"is_user_controllable": False, "device_type": "evse"}, False, False),
        ],
        ids=["controllable", "never-backup", "locked", "pv", "evse", "locked-evse"],
    )
    def test_offered_roles(self, mode: ControlMode, circuit_kwargs: dict[str, object], switch: bool, select: bool) -> None:
        circuit = SpanCircuitSnapshotFactory.create(**circuit_kwargs)

        offered = _offered_roles(ROLES, circuit, mode)

        expected = {"power": ROLES["power"]}
        if mode is not ControlMode.DISABLED and switch:
            expected["switch"] = ROLES["switch"]
        if mode is not ControlMode.DISABLED and select:
            expected["select"] = ROLES["select"]
        assert offered == expected

    async def _circuit_entities(
        self,
        hass: HomeAssistant,
        *,
        setup: SpanCircuitSnapshot,
        live: SpanCircuitSnapshot,
        mode: ControlMode = ControlMode.ALL_USERS,
    ) -> dict[str, object]:
        """The topology's record for one circuit with a registered power sensor, switch and select."""
        serial = "sp3-offered-001"
        setup_snapshot = SpanPanelSnapshotFactory.create(serial_number=serial, circuits={"uuid_kitchen": setup})
        live_snapshot = SpanPanelSnapshotFactory.create(serial_number=serial, circuits={"uuid_kitchen": live})
        entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="span_entry", unique_id=serial)
        entry.add_to_hass(hass)
        entry.mock_state(hass, ConfigEntryState.LOADED)
        device_id = register_panel_device(hass, entry, serial)
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=_make_coordinator(live_snapshot),
            panel_device_id=device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(setup_snapshot),
            bess_binding=bess_binding_for(setup_snapshot),
            setup_snapshot=setup_snapshot,
            control_policy=replace(ControlPolicy.default(), mode=mode),
        )
        for domain, unique_id, entity_id in (
            ("sensor", f"span_{serial}_uuid_kitchen_power", "sensor.kitchen_power"),
            ("switch", f"span_{serial}_relay_uuid_kitchen", "switch.kitchen_breaker"),
            ("select", f"span_{serial}_select_uuid_kitchen", "select.kitchen_priority"),
        ):
            _register_entity(hass, "span_entry", device_id, domain, unique_id, entity_id)
        connection = _make_mock_connection()
        await _handle_panel_topology_inner(
            hass, connection, {"id": 1, "type": "span_panel/panel_topology", "device_id": device_id}
        )
        connection.send_error.assert_not_called()
        record = connection.send_result.call_args[0][1]["circuits"]["uuid_kitchen"]
        assert isinstance(record, dict)
        return record

    async def test_a_qualifying_circuit_keeps_both_roles(self, hass: HomeAssistant) -> None:
        kitchen = SpanCircuitSnapshotFactory.create(circuit_id="uuid_kitchen", name="Kitchen")
        record = await self._circuit_entities(hass, setup=kitchen, live=kitchen)
        assert set(record["entities"]) == {"power", "switch", "select"}

    async def test_an_orphans_roles_are_absent(self, hass: HomeAssistant) -> None:
        locked = SpanCircuitSnapshotFactory.create(
            circuit_id="uuid_kitchen", name="Kitchen", is_user_controllable=False, is_never_backup=True, priority="NEVER"
        )
        record = await self._circuit_entities(hass, setup=locked, live=locked)
        assert set(record["entities"]) == {"power"}

    async def test_the_live_snapshot_withdraws_a_role_before_the_reload(self, hass: HomeAssistant) -> None:
        kitchen = SpanCircuitSnapshotFactory.create(circuit_id="uuid_kitchen", name="Kitchen")
        locked = replace(kitchen, is_user_controllable=False, is_never_backup=True, priority="NEVER")
        record = await self._circuit_entities(hass, setup=kitchen, live=locked)
        assert set(record["entities"]) == {"power"}

    async def test_nobody_offers_no_control_and_keeps_the_panels_truth(self, hass: HomeAssistant) -> None:
        kitchen = SpanCircuitSnapshotFactory.create(circuit_id="uuid_kitchen", name="Kitchen")
        record = await self._circuit_entities(hass, setup=kitchen, live=kitchen, mode=ControlMode.DISABLED)
        assert set(record["entities"]) == {"power"}
        assert record["is_user_controllable"] is True
