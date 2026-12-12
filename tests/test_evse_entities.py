"""Tests for EVSE (EV Charger) entity support.

Tests cover:
- EVSE sensor creation when snapshot has EVSE data
- No EVSE sensors created when snapshot.evse is empty
- Charger status enum values propagate correctly
- Advertised current sensor reads from snapshot
- Binary sensor "Charging" ON when status == CHARGING
- Binary sensor "EV Connected" ON for connected statuses
- EVSE device_info has correct via_device linking
- Capability detection includes "evse" when EVSE present
- Multiple EVSE devices create separate entity sets
"""

# ruff: noqa: D102

from __future__ import annotations

from dataclasses import replace

from homeassistant.helpers.typing import UNDEFINED

from custom_components.span_panel.binary_sensor import (
    _EV_CONNECTED_STATUSES,
    EVSE_BINARY_SENSORS,
)
from custom_components.span_panel.coordinator import SpanPanelCoordinator
from custom_components.span_panel.helpers import (
    build_evse_unique_id,
    detect_capabilities,
    has_evse,
    resolve_evse_display_suffix,
)
from custom_components.span_panel.sensor_definitions import EVSE_SENSORS
from custom_components.span_panel.util import evse_device_info

from .factories import (
    SpanCircuitSnapshotFactory,
    SpanEvseSnapshotFactory,
    SpanPanelSnapshotFactory,
)


class TestEvseDetection:
    """Test EVSE capability detection."""

    def test_has_evse_returns_true_when_evse_present(self):
        evse = SpanEvseSnapshotFactory.create()
        snapshot = SpanPanelSnapshotFactory.create(evse={"evse-0": evse})
        assert has_evse(snapshot) is True

    def test_has_evse_returns_false_when_empty(self):
        snapshot = SpanPanelSnapshotFactory.create()
        assert has_evse(snapshot) is False

    def test_capability_detection_includes_evse(self):
        evse = SpanEvseSnapshotFactory.create()
        snapshot = SpanPanelSnapshotFactory.create(evse={"evse-0": evse})
        caps = detect_capabilities(snapshot)
        assert "evse" in caps

    def test_capability_detection_includes_evse_via_circuit_device_type(self):
        circuit = SpanCircuitSnapshotFactory.create(circuit_id="ev1", name="EV Charger")
        # Use dataclasses.replace to set device_type since it's frozen
        circuit_with_evse = replace(circuit, device_type="evse")
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"ev1": circuit_with_evse},
        )
        caps = SpanPanelCoordinator._detect_capabilities(snapshot)
        assert "evse" in caps

    def test_capability_detection_excludes_evse_when_absent(self):
        snapshot = SpanPanelSnapshotFactory.create()
        caps = detect_capabilities(snapshot)
        assert "evse" not in caps


class TestEvseSensorDefinitions:
    """Test EVSE sensor definition structure."""

    def test_evse_sensors_count(self):
        assert len(EVSE_SENSORS) == 4

    def test_evse_status_sensor_is_enum(self):
        status_desc = next(d for d in EVSE_SENSORS if d.key == "evse_status")
        assert status_desc.device_class is not None
        assert status_desc.device_class.value == "enum"
        assert "charging" in (status_desc.options or [])

    def test_evse_lock_state_sensor_is_enum(self):
        lock_desc = next(d for d in EVSE_SENSORS if d.key == "evse_lock_state")
        assert lock_desc.device_class is not None
        assert lock_desc.device_class.value == "enum"
        assert "locked" in (lock_desc.options or [])

    def test_evse_advertised_current_is_measurement(self):
        current_desc = next(
            d for d in EVSE_SENSORS if d.key == "evse_advertised_current"
        )
        assert current_desc.native_unit_of_measurement == "A"
        assert current_desc.state_class is not None

    def test_evse_status_value_fn(self):
        evse = SpanEvseSnapshotFactory.create(status="CHARGING")
        status_desc = next(d for d in EVSE_SENSORS if d.key == "evse_status")
        assert status_desc.value_fn(evse) == "CHARGING"

    def test_evse_lock_state_value_fn(self):
        evse = SpanEvseSnapshotFactory.create(lock_state="LOCKED")
        lock_desc = next(d for d in EVSE_SENSORS if d.key == "evse_lock_state")
        assert lock_desc.value_fn(evse) == "LOCKED"

    def test_evse_advertised_current_value_fn(self):
        evse = SpanEvseSnapshotFactory.create(advertised_current_a=32.0)
        current_desc = next(
            d for d in EVSE_SENSORS if d.key == "evse_advertised_current"
        )
        assert current_desc.value_fn(evse) == 32.0

    def test_evse_advertised_current_none(self):
        evse = SpanEvseSnapshotFactory.create(advertised_current_a=None)
        current_desc = next(
            d for d in EVSE_SENSORS if d.key == "evse_advertised_current"
        )
        assert current_desc.value_fn(evse) is None


class TestEvseBinarySensorDefinitions:
    """Test EVSE binary sensor definition structure."""

    def test_evse_binary_sensors_count(self):
        assert len(EVSE_BINARY_SENSORS) == 2

    def test_charging_binary_sensor_on_when_charging(self):
        evse = SpanEvseSnapshotFactory.create(status="CHARGING")
        charging_desc = next(d for d in EVSE_BINARY_SENSORS if d.key == "evse_charging")
        assert charging_desc.value_fn(evse) is True

    def test_charging_binary_sensor_off_when_available(self):
        evse = SpanEvseSnapshotFactory.create(status="AVAILABLE")
        charging_desc = next(d for d in EVSE_BINARY_SENSORS if d.key == "evse_charging")
        assert charging_desc.value_fn(evse) is False

    def test_charging_binary_sensor_off_when_preparing(self):
        evse = SpanEvseSnapshotFactory.create(status="PREPARING")
        charging_desc = next(d for d in EVSE_BINARY_SENSORS if d.key == "evse_charging")
        assert charging_desc.value_fn(evse) is False

    def test_ev_connected_on_for_connected_statuses(self):
        connected_desc = next(
            d for d in EVSE_BINARY_SENSORS if d.key == "evse_ev_connected"
        )
        for status in _EV_CONNECTED_STATUSES:
            evse = SpanEvseSnapshotFactory.create(status=status)
            assert connected_desc.value_fn(evse) is True, (
                f"Expected True for status={status}"
            )

    def test_ev_connected_off_for_disconnected_statuses(self):
        connected_desc = next(
            d for d in EVSE_BINARY_SENSORS if d.key == "evse_ev_connected"
        )
        for status in ("AVAILABLE", "UNKNOWN", "FAULTED", "UNAVAILABLE", "RESERVED"):
            evse = SpanEvseSnapshotFactory.create(status=status)
            assert connected_desc.value_fn(evse) is False, (
                f"Expected False for status={status}"
            )


class TestEvseDeviceInfo:
    """Test EVSE DeviceInfo construction."""

    def test_evse_device_info_full_metadata(self):
        evse = SpanEvseSnapshotFactory.create(
            node_id="evse-0",
            vendor_name="SPAN",
            model="SPAN Drive",
            serial_number="SN123",
            software_version="2.0.0",
        )
        info = evse_device_info(
            "panel-serial",
            evse,
            "Main House",
            display_suffix="Garage",
            panel_device_id="panel-device-id",
        ).device_info(None)
        assert info.identifiers == {("span_panel", "panel-serial_evse_evse-0")}
        assert info.name == "Main House SPAN Drive (Garage)"
        assert info.manufacturer == "SPAN"
        assert info.model == "SPAN Drive"
        assert info.serial_number == "SN123"
        assert info.sw_version == "2.0.0"
        assert info.via_device_id == "panel-device-id"

    def test_evse_device_info_fallback_names(self):
        evse = SpanEvseSnapshotFactory.create(
            vendor_name=None,
            model=None,
        )
        card = evse_device_info(
            "panel-serial", evse, "Span Panel", display_suffix=None, panel_device_id="pd"
        )
        # A new card is created with the fallbacks, its name included.
        created = card.device_info(None)
        assert created.name == "Span Panel EV Charger"
        assert created.manufacturer == "SPAN"
        assert created.model == "SPAN Drive"
        # The name was built from a fallback for the unpublished model, so a card
        # that exists keeps the name it stores (`SubDeviceInfo.name_from_fallback`).
        assert card.name_from_fallback is True

    def test_evse_device_info_serial_suffix(self):
        evse = SpanEvseSnapshotFactory.create(
            model="SPAN Drive",
            serial_number="SN-EVSE-001",
        )
        info = evse_device_info(
            "panel-serial",
            evse,
            "Museum Garage",
            display_suffix="SN-EVSE-001",
            panel_device_id="pd",
        ).device_info(None)
        assert info.name == "Museum Garage SPAN Drive (SN-EVSE-001)"

    def test_evse_device_info_no_serial(self):
        evse = SpanEvseSnapshotFactory.create(serial_number=None)
        card = evse_device_info("panel-serial", evse, "Span Panel", panel_device_id="pd")
        assert card.device_info(None).serial_number is UNDEFINED


class TestEvseStatusOptions:
    """EVSE enums declare every state they can report.

    These asserted the opposite -- that both seeded with `["unknown"]` and nothing
    else -- pinning a bug rather than a contract. A sensor sitting at `charging` while
    declaring only `unknown` as possible is what Home Assistant renders as
    "Possible states: Unknown", and the runtime discovery meant to fill the gap could
    only ever list states the charger had already reached.

    The exhaustive comparison against the translations lives in
    `test_enum_sensor_options.py`; these keep the EVSE-specific expectations local.
    """

    def test_status_declares_the_full_charging_lifecycle(self):
        status_desc = next(d for d in EVSE_SENSORS if d.key == "evse_status")
        options = set(status_desc.options or [])

        assert {"available", "charging", "preparing", "finishing", "faulted"} <= options
        assert "unknown" in options

    def test_lock_state_declares_both_positions(self):
        lock_desc = next(d for d in EVSE_SENSORS if d.key == "evse_lock_state")

        assert set(lock_desc.options or []) == {"locked", "unlocked", "unknown"}


class TestEvseMultipleDevices:
    """Test multiple EVSE device handling."""

    def test_multiple_evse_in_snapshot(self):
        evse_a = SpanEvseSnapshotFactory.create(
            node_id="evse-0", status="CHARGING", feed_circuit_id="c1"
        )
        evse_b = SpanEvseSnapshotFactory.create(
            node_id="evse-1", status="AVAILABLE", feed_circuit_id="c2"
        )
        snapshot = SpanPanelSnapshotFactory.create(
            evse={"evse-0": evse_a, "evse-1": evse_b}
        )
        assert len(snapshot.evse) == 2
        assert snapshot.evse["evse-0"].status == "CHARGING"
        assert snapshot.evse["evse-1"].status == "AVAILABLE"

    def test_multiple_evse_device_infos_are_distinct(self):
        evse_a = SpanEvseSnapshotFactory.create(node_id="evse-0")
        evse_b = SpanEvseSnapshotFactory.create(node_id="evse-1")
        info_a = evse_device_info("panel", evse_a, "Span Panel", panel_device_id="pd")
        info_b = evse_device_info("panel", evse_b, "Span Panel", panel_device_id="pd")
        assert info_a.identifier != info_b.identifier


class TestEvseSnapshotFactory:
    """Test the EVSE snapshot factory itself."""

    def test_default_factory_values(self):
        evse = SpanEvseSnapshotFactory.create()
        assert evse.node_id == "evse-0"
        assert evse.status == "CHARGING"
        assert evse.lock_state == "LOCKED"
        assert evse.advertised_current_a == 32.0
        assert evse.vendor_name == "SPAN"
        assert evse.model == "SPAN Drive"

    def test_available_factory(self):
        evse = SpanEvseSnapshotFactory.create_available()
        assert evse.status == "AVAILABLE"
        assert evse.lock_state == "UNLOCKED"


class TestEvseDisplaySuffix:
    """Test resolve_evse_display_suffix helper."""

    def test_friendly_names_uses_circuit_name(self):
        circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Garage")
        evse = SpanEvseSnapshotFactory.create(feed_circuit_id="c1")
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"c1": circuit}, evse={"evse-0": evse}
        )
        result = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers=False)
        assert result == "Garage"

    def test_circuit_numbers_uses_serial(self):
        evse = SpanEvseSnapshotFactory.create(serial_number="SN-001")
        snapshot = SpanPanelSnapshotFactory.create(evse={"evse-0": evse})
        result = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers=True)
        assert result == "SN-001"

    def test_friendly_names_no_circuit_name_returns_none(self):
        circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="")
        evse = SpanEvseSnapshotFactory.create(feed_circuit_id="c1")
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"c1": circuit}, evse={"evse-0": evse}
        )
        result = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers=False)
        assert result is None

    def test_friendly_names_no_circuit_returns_none(self):
        evse = SpanEvseSnapshotFactory.create(feed_circuit_id="nonexistent")
        snapshot = SpanPanelSnapshotFactory.create(evse={"evse-0": evse})
        result = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers=False)
        assert result is None

    def test_circuit_numbers_no_serial_returns_none(self):
        evse = SpanEvseSnapshotFactory.create(serial_number=None)
        snapshot = SpanPanelSnapshotFactory.create(evse={"evse-0": evse})
        result = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers=True)
        assert result is None


class TestEvseUniqueIdHelpers:
    """Test EVSE unique ID helper functions."""

    def test_build_evse_unique_id(self):
        result = build_evse_unique_id("serial", "evse-0", "evse_status")
        assert result == "span_serial_evse_evse-0_evse_status"
