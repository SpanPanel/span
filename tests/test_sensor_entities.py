"""Direct tests for Span Panel sensor entity classes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_HOST, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
import pytest
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import SpanPanelSnapshot, SpanPVSnapshot

from custom_components.span_panel import SpanPanelRuntimeData
from custom_components.span_panel.const import (
    ENABLE_ENERGY_DIP_COMPENSATION,
    USE_CIRCUIT_NUMBERS,
)
from custom_components.span_panel.curation import CurationOverlay
from custom_components.span_panel.energy_orientation import (
    CircuitMeter,
    EnergyBinding,
    EnergyCounter,
    EnergyMeter,
    EnergyRole,
    PanelMeter,
)
from custom_components.span_panel.options import ENERGY_REPORTING_GRACE_PERIOD, option_bool
from custom_components.span_panel.sensor_base import (
    SpanEnergyExtraStoredData,
    SpanEnergySensorBase,
    _parse_numeric_state,
)
from custom_components.span_panel.sensor_circuit import (
    SpanCircuitEnergySensor,
    SpanCircuitPowerSensor,
    _resolve_circuit_identifier,
)
from custom_components.span_panel.sensor_definitions import (
    BATTERY_POWER_SENSOR,
    BATTERY_SENSOR,
    BESS_METADATA_SENSORS,
    CIRCUIT_BREAKER_RATING_SENSOR,
    CIRCUIT_CURRENT_SENSOR,
    CIRCUIT_SENSORS,
    CURRENT_POWER_SENSOR,
    EVSE_SENSORS,
    FEEDTHROUGH_POWER_SENSOR,
    GRID_POWER_FLOW_SENSOR,
    PANEL_DATA_STATUS_SENSORS,
    PANEL_ENERGY_SENSORS,
    PV_METADATA_SENSORS,
    PV_POWER_SENSOR,
    SITE_POWER_SENSOR,
    STATUS_SENSORS,
    SpanPanelCircuitsSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
)
from custom_components.span_panel.sensor_evse import SpanEvseSensor
from custom_components.span_panel.sensor_panel import (
    SpanBessMetadataSensor,
    SpanPanelBattery,
    SpanPanelCurrentPowerSensor,
    SpanPanelEnergySensor,
    SpanPanelFeedthroughPowerSensor,
    SpanPanelPanelStatus,
    SpanPanelPowerSensor,
    SpanPanelStatus,
    SpanPVMetadataSensor,
)

from .adapter_fixtures import schema_one_snapshot, schema_one_tree
from .captures_replay import snapshot as replayed_snapshot
from .factories import (
    SpanBatterySnapshotFactory,
    SpanCircuitSnapshotFactory,
    SpanEvseSnapshotFactory,
    SpanPanelSnapshotFactory,
    bess_binding_for,
    pv_binding_for,
)
from .helpers import register_panel_device

pytestmark = pytest.mark.usefixtures("sensor_registry_lookup")


def _make_coordinator(hass: HomeAssistant, snapshot, *, options: dict | None = None) -> MagicMock:
    """Create a coordinator-like mock for direct sensor tests."""
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.hass = hass
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    entry = MockConfigEntry(
        domain="span_panel",
        data={CONF_HOST: "192.168.1.50"},
        options=options or {},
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
    coordinator.request_reload = MagicMock()
    coordinator.register_energy_sensor = MagicMock()
    coordinator.dip_offset = MagicMock(return_value=0.0)
    return coordinator


def test_panel_power_sensor_extra_state_attributes_include_amperage(hass: HomeAssistant) -> None:
    """Panel power sensors should expose 240V and derived amperage."""
    snapshot = SpanPanelSnapshotFactory.create(instant_grid_power_w=480.0)
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)

    sensor._update_native_value()

    assert sensor.native_value == 480.0
    assert sensor.extra_state_attributes == {
        "voltage": 240,
        "amperage": 2.0,
        "at_service_entrance": True,
    }


def test_panel_power_sensor_reports_no_amperage_when_value_not_numeric(hass: HomeAssistant) -> None:
    """A power that is unknown has no amperage either, rather than a 0 A nobody measured."""
    snapshot = SpanPanelSnapshotFactory.create(instant_grid_power_w=480.0)
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)

    sensor._attr_native_value = STATE_UNKNOWN

    assert sensor.extra_state_attributes == {
        "voltage": 240,
        "amperage": None,
        "at_service_entrance": True,
    }


def test_grid_power_says_when_the_lugs_are_not_the_utility_connection(hass: HomeAssistant) -> None:
    """The attribute exists for the case where the two grid figures disagree.

    A BESS ahead of the main lugs, or a panel fed by another panel, leaves this
    sensor metering that panel's own feed while `power_flow_grid` stays
    site-level. Both readings are right and they stop being the same number, and
    without this the user cannot tell that from a fault.
    """
    snapshot = SpanPanelSnapshotFactory.create(
        instant_grid_power_w=480.0, lugs_at_service_entrance=False
    )
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    sensor._update_native_value()

    assert sensor.extra_state_attributes["at_service_entrance"] is False
    # The label is conditional; the measurement is not.
    assert sensor.native_value == 480.0


def test_each_feed_attribute_is_on_the_one_sensor_it_qualifies(hass: HomeAssistant) -> None:
    """Six sensors share the power class and each feed attribute qualifies one of them.

    Feedthrough, battery and PV are what they say they are wherever the panel
    sits, so an attribute qualifying the grid label would be noise on them --
    and worse, would read as qualifying *their* value. The feedthrough's role
    likewise says nothing about any other meter.
    """
    snapshot = replace(
        SpanPanelSnapshotFactory.create(
            instant_grid_power_w=480.0,
            feedthrough_power_w=120.0,
            power_flow_battery=-500.0,
            lugs_at_service_entrance=False,
        ),
        lugs_fed_by_device_type="bess",
        feedthrough_feeds_role="LOADS",
        service_rating_a=200,
    )
    coordinator = _make_coordinator(hass, snapshot)

    current = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    feedthrough = SpanPanelFeedthroughPowerSensor(coordinator, FEEDTHROUGH_POWER_SENSOR, snapshot)
    battery = SpanPanelPowerSensor(coordinator, BATTERY_POWER_SENSOR, snapshot)

    assert current.extra_state_attributes["at_service_entrance"] is False
    assert current.extra_state_attributes["fed_by_device_type"] == "bess"
    assert current.extra_state_attributes["service_rating"] == 200
    assert "feeds_role" not in current.extra_state_attributes
    assert feedthrough.extra_state_attributes["feeds_role"] == "LOADS"
    for sensor in (feedthrough, battery):
        assert "at_service_entrance" not in sensor.extra_state_attributes
        assert "fed_by_device_type" not in sensor.extra_state_attributes
        assert "service_rating" not in sensor.extra_state_attributes
    assert "feeds_role" not in battery.extra_state_attributes


def test_the_topology_attribute_reports_what_the_parent_child_panel_published(
    hass: HomeAssistant,
) -> None:
    """schema_1 resolves the field, so the attribute is a reading and is published.

    The reference capture's upstream lugs carry `connection/fed-by-device-id =
    bess`: a real panel with a battery ahead of the main lugs, which is the
    topology the attribute exists to report.
    """
    snapshot = schema_one_snapshot()
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    sensor._update_native_value()

    assert sensor.extra_state_attributes["at_service_entrance"] is False


def test_the_topology_attribute_still_says_true_when_true_is_a_reading(hass: HomeAssistant) -> None:
    """Omission must turn on where the value came from, never on what it is.

    Republishing the capture with the upstream lugs' `fed-by-device-id` empty
    makes a panel that *is* at the service entrance, and schema_1 reads True off
    it. Suppressing True as "probably a default" would lose that.
    """
    tree = schema_one_tree()
    tree["lugs-upstream"]["connection/fed-by-device-id"] = ""
    snapshot = schema_one_snapshot(tree)
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    sensor._update_native_value()

    assert sensor.extra_state_attributes["at_service_entrance"] is True


def test_the_empty_feed_is_still_a_reading_when_the_broker_replays_it(hass: HomeAssistant) -> None:
    """The same empty value, delivered message by message as the broker replays it.

    On that path a zero-length payload is a clear, which the library reads as
    unpublished and the attribute would then omit. A tree holds the decoded
    value, so `captures_replay` replays `""` as Homie 5's empty value, one
    `0x00`, and the panel reads as at the service entrance exactly as it does
    built straight from the mapper above.
    """
    tree = schema_one_tree()
    tree["lugs-upstream"]["connection/fed-by-device-id"] = ""
    snapshot = replayed_snapshot(tree)
    assert snapshot.lugs_at_service_entrance is True
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    sensor._update_native_value()

    assert sensor.extra_state_attributes["at_service_entrance"] is True


def test_the_topology_attribute_is_omitted_while_the_lugs_have_not_said(
    hass: HomeAssistant,
) -> None:
    """Declared and not yet published, the feed may still name a device.

    schema_1 reads that as None rather than either answer, and the attribute
    is omitted, as it is wherever the value is not a reading.
    """
    tree = schema_one_tree()
    del tree["lugs-upstream"]["connection/fed-by-device-id"]
    snapshot = schema_one_snapshot(tree)
    assert snapshot.lugs_at_service_entrance is None
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    sensor._update_native_value()

    assert "at_service_entrance" not in (sensor.extra_state_attributes or {})


def test_the_topology_attribute_does_not_ask_which_adapter_produced_it(hass: HomeAssistant) -> None:
    """The snapshot's answer is the reading, whichever schema generation supplied it.

    A gate that also named the running adapter's key would silence the
    attribute on a later generation that answers the same question. The
    lugs' `None` is the one value that says the question is unanswered.
    """
    snapshot = schema_one_snapshot()
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.client.schema_major = "schema_2"
    sensor = SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot)
    sensor._update_native_value()

    assert sensor.extra_state_attributes["at_service_entrance"] is False


def test_a_panel_sensor_with_a_translation_key_falls_back_to_the_neutral_label(
    hass: HomeAssistant,
) -> None:
    """One shared answer replaces the per-class fallbacks, and it is name-only.

    `_generate_panel_name` returns the description's own label and nothing else;
    the per-class fallbacks that used to answer here ("Battery", "Status", ...)
    are gone. A description that declares a `translation_key` declares no name,
    so the shared answer can only offer the neutral word -- which is why the
    constructor does not ask it for those at all (`sensor_base.py`: `_attr_name`
    is set only `if not ... translation_key`) and their real label reaches the UI
    from `translations/en.json`. This case pins what the layer says when asked,
    not what such a sensor displays.
    """
    battery = SpanBatterySnapshotFactory.create(soe_percentage=77.0)
    snapshot = SpanPanelSnapshotFactory.create(
        battery=battery,
        pv=SpanPVSnapshot(vendor_name="SolarEdge"),
    )
    coordinator = _make_coordinator(hass, snapshot)

    status_desc = next(desc for desc in STATUS_SENSORS if desc.key == "software_version")
    assert not isinstance(status_desc.name, str), (
        "this case is only interesting for a description that declares no name"
    )

    status_sensor = SpanPanelStatus(coordinator, status_desc, snapshot)
    assert status_sensor._generate_panel_name(snapshot, status_desc) == "Sensor"


def test_a_panel_sensor_with_a_name_shows_it(hass: HomeAssistant) -> None:
    """The other half of the same answer, with the label spelled on the description."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    unnamed = next(desc for desc in PANEL_DATA_STATUS_SENSORS if desc.key == "main_relay_state")
    described = replace(unnamed, name="Main Relay")

    sensor = SpanPanelPanelStatus(coordinator, described, snapshot)
    assert sensor._generate_panel_name(snapshot, described) == "Main Relay"


def test_panel_metadata_sensors_return_expected_data_sources(hass: HomeAssistant) -> None:
    """BESS and PV metadata sensors should read their expected snapshots."""
    battery = SpanBatterySnapshotFactory.create(vendor_name="Tesla")
    pv_snapshot = SpanPVSnapshot(vendor_name="SolarEdge")
    snapshot = SpanPanelSnapshotFactory.create(battery=battery, pv=pv_snapshot)
    coordinator = _make_coordinator(hass, snapshot)

    bess_sensor = SpanBessMetadataSensor(
        coordinator,
        BESS_METADATA_SENSORS[0],
        snapshot,
        {"identifiers": {("span_panel", "bess")}},
        bess_binding_for(snapshot),
    )
    pv_sensor = SpanPVMetadataSensor(
        coordinator,
        PV_METADATA_SENSORS[0],
        snapshot,
        {"identifiers": {("span_panel", "pv")}},
        pv_binding_for(snapshot),
    )

    assert bess_sensor.get_data_source(snapshot) is battery
    assert pv_sensor.get_data_source(snapshot) is pv_snapshot


def test_panel_energy_sensor_extra_attributes_include_voltage_and_grace(
    hass: HomeAssistant,
) -> None:
    """Panel energy sensors should merge the offline grace-period attributes with voltage."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._last_valid_state = 1250.0
    sensor._last_valid_changed = datetime.now(tz=UTC) - timedelta(minutes=1)

    attrs = sensor.extra_state_attributes
    assert attrs is not None
    assert attrs["voltage"] == 240
    assert attrs["last_valid_state"] == "1250.0"
    assert "grace_period_remaining" in attrs


def test_panel_battery_sensor_uses_battery_snapshot(hass: HomeAssistant) -> None:
    """Battery sensors should read from the nested battery snapshot."""
    battery = SpanBatterySnapshotFactory.create(soe_percentage=77.0)
    snapshot = SpanPanelSnapshotFactory.create(battery=battery)
    coordinator = _make_coordinator(hass, snapshot)

    sensor = SpanPanelBattery(coordinator, BATTERY_SENSOR, snapshot, bess_binding_for(snapshot))

    assert sensor.get_data_source(snapshot) is battery


def test_bess_metadata_sensor_uses_device_override(hass: HomeAssistant) -> None:
    """BESS metadata sensors should preserve the provided sub-device info."""
    snapshot = SpanPanelSnapshotFactory.create(
        battery=SpanBatterySnapshotFactory.create(vendor_name="Tesla")
    )
    coordinator = _make_coordinator(hass, snapshot)
    device_info = {"identifiers": {("span_panel", "sp3-242424-001_bess")}}

    sensor = SpanBessMetadataSensor(
        coordinator, BESS_METADATA_SENSORS[0], snapshot, device_info, bess_binding_for(snapshot)
    )

    assert sensor.device_info == device_info


def test_circuit_power_sensor_extra_attributes_include_circuit_metadata(
    hass: HomeAssistant,
) -> None:
    """Circuit power/current sensors should expose circuit attributes.

    A circuit whose relay the panel can open, which is the only kind that carries
    a shed priority; a locked one is `test_locked_relay_policies`.
    """
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1",
        name="Kitchen",
        tabs=[5, 6],
        always_on=False,
        relay_state="CLOSED",
        relay_requester="USER",
        priority="SOC_THRESHOLD",
        is_sheddable=True,
        current_a=12.5,
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    assert sensor.extra_state_attributes == {
        "tabs": "tabs [5:6]",
        "voltage": 240,
        "always_on": False,
        "relay_state": "CLOSED",
        "relay_requester": "USER",
        "shed_priority": "SOC_THRESHOLD",
        "is_sheddable": True,
        "poles": 2,
    }


def test_circuit_power_sensor_names_an_unnamed_circuit_after_its_tab(hass: HomeAssistant) -> None:
    """An unnamed circuit in friendly-name mode falls back to its breaker position.

    Its device is named by it, and the entity carries its label alone.
    Answering `None` here let Home Assistant name every unnamed circuit on the
    panel alike, and the id followed: they collided and were disambiguated with
    `_2`, `_3`, ... in whatever order they happened to be added.
    """
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name=None, tabs=[7])
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot, options={"use_circuit_numbers": False})

    sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_BREAKER_RATING_SENSOR, snapshot, "c1")

    assert sensor.name == "Breaker Rating"
    assert sensor.device_info is not None
    assert sensor.device_info.name == "Circuit 7"
    assert sensor.suggested_object_id == "breaker rating"


def test_unnamed_circuit_fallback_uses_solar_and_evse_labels() -> None:
    """Unnamed PV and EVSE circuits' sensor ids were built from special fallback labels."""
    solar_circuit = SpanCircuitSnapshotFactory.create(circuit_id="pv1", name="", device_type="pv")
    evse_circuit = SpanCircuitSnapshotFactory.create(circuit_id="ev1", name="", device_type="evse")
    names_mode = {USE_CIRCUIT_NUMBERS: False}

    assert _resolve_circuit_identifier(solar_circuit, "pv1", names_mode) == "Solar"
    assert _resolve_circuit_identifier(evse_circuit, "ev1", names_mode) == "EV Charger"


def test_circuit_power_sensor_subdevice_uses_short_name(hass: HomeAssistant) -> None:
    """EVSE sub-device circuit sensors should omit circuit prefix in the name."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Garage")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    sensor = SpanCircuitPowerSensor(
        coordinator,
        CIRCUIT_CURRENT_SENSOR,
        snapshot,
        "c1",
        device_info_override={"identifiers": {("span_panel", "evse")}},
    )

    assert sensor._generate_panel_name(snapshot, sensor.entity_description) == "Current"


@pytest.mark.parametrize(
    ("sensor_class", "description"),
    [
        (SpanCircuitPowerSensor, CIRCUIT_CURRENT_SENSOR),
        (
            SpanCircuitEnergySensor,
            next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_energy_consumed"),
        ),
    ],
    ids=["power", "energy"],
)
def test_a_circuit_sensor_needs_its_circuit_in_the_snapshot_it_is_built_from(
    hass: HomeAssistant,
    sensor_class: type[SpanCircuitPowerSensor] | type[SpanCircuitEnergySensor],
    description: SpanPanelCircuitsSensorEntityDescription,
) -> None:
    """The circuit names the device the sensor goes on, so there is no sensor without it.

    Setup builds circuit sensors from the circuits of the snapshot it is handed,
    as the switch and the select are built, so this is a programming error and
    not a state a panel can put the integration in.
    """
    snapshot = SpanPanelSnapshotFactory.create(circuits={})
    coordinator = _make_coordinator(hass, snapshot)

    with pytest.raises(KeyError, match="Circuit missing_circuit not found"):
        sensor_class(coordinator, description, snapshot, "missing_circuit")


def test_circuit_power_sensor_get_data_source_raises_for_missing_circuit(
    hass: HomeAssistant,
) -> None:
    """Missing circuit data should raise a clear KeyError."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    with pytest.raises(KeyError, match="Circuit c1 not found"):
        sensor.get_data_source(SpanPanelSnapshotFactory.create(circuits={}))


def test_circuit_energy_sensor_registers_consumed_sensor_on_add(hass: HomeAssistant) -> None:
    """Consumed/produced energy sensors should register with the coordinator."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_energy_consumed")

    sensor = SpanCircuitEnergySensor(coordinator, description, snapshot, "c1")

    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.kitchen_consumed_energy"

    with patch(
        "homeassistant.helpers.restore_state.async_get",
        return_value=MagicMock(async_restore_entity_added=MagicMock(return_value=None)),
    ):
        asyncio.run(sensor.async_added_to_hass())

    coordinator.register_energy_sensor.assert_called_once_with(
        CircuitMeter("c1"), EnergyCounter.CONSUMED, sensor
    )


def _offsets(meter: EnergyMeter, *, produced: float, consumed: float) -> Callable[[EnergyMeter, EnergyCounter], float]:
    """`coordinator.dip_offset` for one meter, keyed by counter, never by call order.

    Asking for any other meter raises, so a sensor that reads the wrong meter fails.
    """
    table = {(meter, EnergyCounter.PRODUCED): produced, (meter, EnergyCounter.CONSUMED): consumed}
    return lambda asked_meter, counter: table[(asked_meter, counter)]


def _circuit_description(key: str) -> SpanPanelCircuitsSensorEntityDescription:
    return next(desc for desc in CIRCUIT_SENSORS if desc.key == key)


def _panel_description(key: str) -> SpanPanelDataSensorEntityDescription:
    return next(desc for desc in PANEL_ENERGY_SENSORS if desc.key == key)


def _added(sensor: SpanCircuitEnergySensor | SpanPanelEnergySensor) -> None:
    """Run `async_added_to_hass` with nothing restored, as the registration tests here do."""
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    sensor.async_get_last_state = AsyncMock(return_value=None)
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.under_test"
    with patch(
        "homeassistant.helpers.restore_state.async_get",
        return_value=MagicMock(async_restore_entity_added=MagicMock(return_value=None)),
    ):
        asyncio.run(sensor.async_added_to_hass())


@pytest.mark.parametrize("device_type", ["pv", "circuit"])
@pytest.mark.parametrize(
    ("produced_offset", "consumed_offset"),
    [(950.0, 0.0), (0.0, 36.0), (950.0, 36.0), (36.0, 950.0)],
    ids=["produced-only", "consumed-only", "produced-larger", "consumed-larger"],
)
def test_circuit_net_is_compensated_credit_minus_compensated_debit(
    hass: HomeAssistant, device_type: str, produced_offset: float, consumed_offset: float
) -> None:
    raw_produced, raw_consumed = 50.0, 4.0
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1",
        name="Garage",
        produced_energy_wh=raw_produced,
        consumed_energy_wh=raw_consumed,
        device_type=device_type,
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offsets(
        CircuitMeter("c1"), produced=produced_offset, consumed=consumed_offset
    )
    sensor = SpanCircuitEnergySensor(coordinator, _circuit_description("circuit_energy_net"), snapshot, "c1")

    sensor._handle_online_state()

    produced = raw_produced + produced_offset
    consumed = raw_consumed + consumed_offset
    expected = produced - consumed if device_type == "pv" else consumed - produced
    assert sensor.native_value == pytest.approx(expected)


def test_a_circuit_retyped_to_pv_flips_its_value_and_its_adjustment_together(
    hass: HomeAssistant,
) -> None:
    load = SpanCircuitSnapshotFactory.create(
        circuit_id="c1", name="Inverter 2", produced_energy_wh=50.0, consumed_energy_wh=4.0
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": load})
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offsets(CircuitMeter("c1"), produced=950.0, consumed=36.0)
    sensor = SpanCircuitEnergySensor(coordinator, _circuit_description("circuit_energy_net"), snapshot, "c1")

    sensor._handle_online_state()
    assert sensor.native_value == pytest.approx(40.0 - 1000.0)

    coordinator.data = SpanPanelSnapshotFactory.create(circuits={"c1": replace(load, device_type="pv")})
    sensor._handle_online_state()
    assert sensor.native_value == pytest.approx(1000.0 - 40.0)


def test_net_stays_unknown_while_a_counter_is_unreported(hass: HomeAssistant) -> None:
    """Review Focus 2: an offset on one counter never stands in for the missing other."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1", name="Solar", produced_energy_wh=None, consumed_energy_wh=4.0, device_type="pv"
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offsets(CircuitMeter("c1"), produced=950.0, consumed=0.0)
    sensor = SpanCircuitEnergySensor(coordinator, _circuit_description("circuit_energy_net"), snapshot, "c1")

    sensor._handle_online_state()

    assert sensor.native_value is None


def test_offline_grace_holds_the_compensated_net(hass: HomeAssistant) -> None:
    """Review Focus 3: the offline path neither re-reads nor re-applies the adjustment."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1", name="Solar", produced_energy_wh=50.0, consumed_energy_wh=4.0, device_type="pv"
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offsets(CircuitMeter("c1"), produced=950.0, consumed=36.0)
    sensor = SpanCircuitEnergySensor(coordinator, _circuit_description("circuit_energy_net"), snapshot, "c1")
    sensor._update_native_value()
    assert sensor.native_value == pytest.approx(1000.0 - 40.0)
    reads = coordinator.dip_offset.call_count

    coordinator.panel_offline = True
    sensor._update_native_value()

    assert sensor.native_value == pytest.approx(1000.0 - 40.0)
    assert coordinator.dip_offset.call_count == reads


def test_a_net_sensor_never_registers_as_an_offset_source(hass: HomeAssistant) -> None:
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanCircuitEnergySensor(coordinator, _circuit_description("circuit_energy_net"), snapshot, "c1")

    _added(sensor)

    coordinator.register_energy_sensor.assert_not_called()


@pytest.mark.parametrize(
    ("key", "meter", "counter"),
    [
        ("mainMeterEnergyProducedWh", PanelMeter.MAIN_METER, EnergyCounter.PRODUCED),
        ("mainMeterEnergyConsumedWh", PanelMeter.MAIN_METER, EnergyCounter.CONSUMED),
        ("feedthroughEnergyProducedWh", PanelMeter.FEEDTHROUGH, EnergyCounter.PRODUCED),
        ("feedthroughEnergyConsumedWh", PanelMeter.FEEDTHROUGH, EnergyCounter.CONSUMED),
    ],
)
def test_panel_counters_register_under_their_meter(
    hass: HomeAssistant, key: str, meter: PanelMeter, counter: EnergyCounter
) -> None:
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    sensor = SpanPanelEnergySensor(coordinator, _panel_description(key), snapshot)

    _added(sensor)

    coordinator.register_energy_sensor.assert_called_once_with(meter, counter, sensor)


def test_main_meter_net_is_compensated_consumed_minus_compensated_produced(
    hass: HomeAssistant,
) -> None:
    snapshot = SpanPanelSnapshotFactory.create(
        main_meter_energy_consumed_wh=100.0, main_meter_energy_produced_wh=10.0
    )
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offsets(PanelMeter.MAIN_METER, produced=290.0, consumed=2400.0)
    sensor = SpanPanelEnergySensor(coordinator, _panel_description("mainMeterNetEnergyWh"), snapshot)

    sensor._handle_online_state()

    assert sensor.native_value == pytest.approx((100.0 + 2400.0) - (10.0 + 290.0))


# ---------------------------------------------------------------------------
# Every Net's adjustment is oriented as its value is
# ---------------------------------------------------------------------------

# Asymmetric on purpose: an adjustment oriented against its value lands on a
# different number from the value of the compensated counters.
RAW: Final = {EnergyCounter.CONSUMED: 30.0, EnergyCounter.PRODUCED: 1000.0}
OFFSET: Final = {EnergyCounter.CONSUMED: 7.0, EnergyCounter.PRODUCED: 50.0}
COMPENSATED: Final = {counter: RAW[counter] + OFFSET[counter] for counter in EnergyCounter}

PANEL_COUNTER_FIELDS: Final = {
    PanelMeter.MAIN_METER: {
        EnergyCounter.CONSUMED: "main_meter_energy_consumed_wh",
        EnergyCounter.PRODUCED: "main_meter_energy_produced_wh",
    },
    PanelMeter.FEEDTHROUGH: {
        EnergyCounter.CONSUMED: "feedthrough_energy_consumed_wh",
        EnergyCounter.PRODUCED: "feedthrough_energy_produced_wh",
    },
}


def _offset_of(meter: EnergyMeter) -> Callable[[EnergyMeter, EnergyCounter], float]:
    return _offsets(
        meter,
        produced=OFFSET[EnergyCounter.PRODUCED],
        consumed=OFFSET[EnergyCounter.CONSUMED],
    )


@pytest.mark.parametrize("device_type", ["pv", "circuit", "evse"])
def test_a_circuit_nets_adjustment_is_oriented_as_its_value(
    hass: HomeAssistant, device_type: str
) -> None:
    """Net under offsets is the value function of the compensated counters, never the other sign."""
    description = _circuit_description("circuit_energy_net")
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1",
        device_type=device_type,
        consumed_energy_wh=RAW[EnergyCounter.CONSUMED],
        produced_energy_wh=RAW[EnergyCounter.PRODUCED],
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offset_of(CircuitMeter("c1"))
    sensor = SpanCircuitEnergySensor(coordinator, description, snapshot, "c1")

    sensor._handle_online_state()

    compensated = replace(
        circuit,
        consumed_energy_wh=COMPENSATED[EnergyCounter.CONSUMED],
        produced_energy_wh=COMPENSATED[EnergyCounter.PRODUCED],
    )
    assert sensor.native_value == pytest.approx(description.value_fn(compensated))


@pytest.mark.parametrize(
    "description",
    [d for d in PANEL_ENERGY_SENSORS if d.energy_role is EnergyRole.NET],
    ids=lambda d: d.key,
)
def test_a_panel_nets_adjustment_is_oriented_as_its_value(
    hass: HomeAssistant,
    description: SpanPanelDataSensorEntityDescription,
) -> None:
    """Main Meter Net and Feed Through Net, through the same path a circuit's Net takes."""
    assert description.panel_meter is not None
    fields = PANEL_COUNTER_FIELDS[description.panel_meter]
    snapshot = replace(
        SpanPanelSnapshotFactory.create(),
        **{fields[counter]: RAW[counter] for counter in EnergyCounter},
    )
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offset_of(description.panel_meter)
    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._handle_online_state()

    compensated = replace(snapshot, **{fields[counter]: COMPENSATED[counter] for counter in EnergyCounter})
    assert sensor.native_value == pytest.approx(description.value_fn(compensated))


# ---------------------------------------------------------------------------
# The binding is made exactly once
# ---------------------------------------------------------------------------


def test_an_energy_sensor_that_never_binds_its_energy_fails_at_construction(
    hass: HomeAssistant,
) -> None:
    class _Forgetful(SpanPanelEnergySensor):
        def __init__(
            self,
            data_coordinator: MagicMock,
            description: SpanPanelDataSensorEntityDescription,
            snapshot: SpanPanelSnapshot,
        ) -> None:
            SpanEnergySensorBase.__init__(self, data_coordinator, description, snapshot)

    snapshot = SpanPanelSnapshotFactory.create()

    with pytest.raises(TypeError, match="_bind_energy"):
        _Forgetful(
            _make_coordinator(hass, snapshot), _panel_description("mainMeterNetEnergyWh"), snapshot
        )


def test_an_energy_sensor_cannot_be_bound_twice(hass: HomeAssistant) -> None:
    snapshot = SpanPanelSnapshotFactory.create()
    sensor = SpanPanelEnergySensor(
        _make_coordinator(hass, snapshot), _panel_description("mainMeterEnergyConsumedWh"), snapshot
    )

    with pytest.raises(RuntimeError, match="twice"):
        sensor._bind_energy(EnergyBinding(meter=None, role=None, net=None))


def test_feed_through_net_reads_its_own_meter_and_equals_the_raw_difference(
    hass: HomeAssistant,
) -> None:
    snapshot = SpanPanelSnapshotFactory.create(
        feedthrough_energy_consumed_wh=5.0, feedthrough_energy_produced_wh=1.0
    )
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.dip_offset.side_effect = _offsets(PanelMeter.FEEDTHROUGH, produced=0.0, consumed=0.0)
    sensor = SpanPanelEnergySensor(coordinator, _panel_description("feedthroughNetEnergyWh"), snapshot)

    sensor._handle_online_state()

    assert sensor.native_value == pytest.approx(4.0)


def test_circuit_energy_sensor_subdevice_uses_description_only(hass: HomeAssistant) -> None:
    """EVSE sub-device energy sensors should use the description name directly."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Garage")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_energy_consumed")

    sensor = SpanCircuitEnergySensor(
        coordinator,
        description,
        snapshot,
        "c1",
        device_info_override={"identifiers": {("span_panel", "evse")}},
    )

    assert sensor._generate_panel_name(snapshot, sensor.entity_description) == "Consumed Energy"


def test_circuit_energy_sensor_extra_attributes_only_include_base_when_circuit_missing(
    hass: HomeAssistant,
) -> None:
    """Missing circuit data should still return the offline grace-period attributes, without tabs."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_energy_consumed")

    sensor = SpanCircuitEnergySensor(coordinator, description, snapshot, "c1")
    coordinator.data = SpanPanelSnapshotFactory.create(circuits={})

    sensor._last_valid_state = 12.0
    sensor._last_valid_changed = datetime.now(tz=UTC) - timedelta(minutes=1)

    attrs = sensor.extra_state_attributes
    assert attrs is not None
    assert attrs["last_valid_state"] == "12.0"
    assert "tabs" not in attrs
    assert "voltage" not in attrs


def test_parse_numeric_state_ignores_unknown_state() -> None:
    """Non-numeric restore states should not seed grace tracking."""
    restored = State("sensor.span_energy", STATE_UNKNOWN)

    assert _parse_numeric_state(restored) == (None, None)


def test_parse_numeric_state_returns_numeric_value_and_timestamp() -> None:
    """Numeric restore states should be parsed to float and naive datetime."""
    restored = State("sensor.span_energy", "42.5")

    value, changed = _parse_numeric_state(restored)

    assert value == 42.5
    assert changed is not None
    assert changed.tzinfo is UTC


def test_parse_numeric_state_ignores_non_numeric_value() -> None:
    """Non-numeric restore states should not seed grace tracking."""
    restored = State("sensor.span_energy", "not-a-number")

    assert _parse_numeric_state(restored) == (None, None)


_PANEL_LEVEL_POWER_SENSORS: Final[
    tuple[tuple[type[SpanPanelPowerSensor], SpanPanelDataSensorEntityDescription], ...]
] = (
    (SpanPanelCurrentPowerSensor, CURRENT_POWER_SENSOR),
    (SpanPanelFeedthroughPowerSensor, FEEDTHROUGH_POWER_SENSOR),
    (SpanPanelPowerSensor, BATTERY_POWER_SENSOR),
    (SpanPanelPowerSensor, PV_POWER_SENSOR),
    (SpanPanelPowerSensor, GRID_POWER_FLOW_SENSOR),
    (SpanPanelPowerSensor, SITE_POWER_SENSOR),
)
"""Each panel-level power sensor with the class production builds it with."""


@pytest.mark.parametrize(
    ("sensor_class", "description"),
    _PANEL_LEVEL_POWER_SENSORS,
    ids=[description.key for _, description in _PANEL_LEVEL_POWER_SENSORS],
)
def test_panel_power_sensor_reads_unknown_while_panel_offline(
    hass: HomeAssistant,
    sensor_class: type[SpanPanelPowerSensor],
    description: SpanPanelDataSensorEntityDescription,
) -> None:
    """An offline panel's power is unknown, never a 0 W nobody measured.

    The sensor stays available, as every sensor does through an outage, so it
    renders as unknown; its amperage, derived from the power, goes with it.
    """
    snapshot = SpanPanelSnapshotFactory.create(
        instant_grid_power_w=250.0,
        feedthrough_power_w=40.0,
        power_flow_battery=-500.0,
        power_flow_pv=-1500.0,
        power_flow_grid=300.0,
        power_flow_site=1300.0,
    )
    coordinator = _make_coordinator(hass, snapshot)
    sensor = sensor_class(coordinator, description, snapshot)
    sensor._update_native_value()
    assert isinstance(sensor.native_value, float)

    coordinator.panel_offline = True
    sensor._update_native_value()

    assert sensor.available is True
    assert sensor.native_value is None
    attributes = sensor.extra_state_attributes
    assert attributes is not None
    assert attributes["amperage"] is None


def test_circuit_power_reads_unknown_offline_and_recovers_when_the_panel_returns(
    hass: HomeAssistant,
) -> None:
    """The offline unknown lasts only as long as the outage."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1", name="Kitchen", instant_power_w=1200.0
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_power")
    sensor = SpanCircuitPowerSensor(coordinator, description, snapshot, "c1")

    sensor._update_native_value()
    assert sensor.native_value == 1200.0

    coordinator.panel_offline = True
    sensor._update_native_value()

    assert sensor.available is True
    assert sensor.native_value is None

    returned = SpanCircuitSnapshotFactory.create(
        circuit_id="c1", name="Kitchen", instant_power_w=900.0
    )
    coordinator.data = SpanPanelSnapshotFactory.create(circuits={"c1": returned})
    coordinator.panel_offline = False
    sensor._update_native_value()

    assert sensor.native_value == 900.0


def test_panel_status_sensor_reports_unknown_when_offline(hass: HomeAssistant) -> None:
    """Enum-like sensors should report unknown when offline."""
    snapshot = SpanPanelSnapshotFactory.create(main_relay_state="CLOSED")
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(desc for desc in PANEL_DATA_STATUS_SENSORS if desc.key == "main_relay_state")

    sensor = SpanPanelPowerSensor(coordinator, description, snapshot)

    sensor._update_native_value()

    assert sensor.native_value == STATE_UNKNOWN


def test_panel_data_sensor_missing_value_function_reports_unknown(hass: HomeAssistant) -> None:
    """Sensors without a value function should fall back to unknown."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    description = SpanPanelDataSensorEntityDescription(
        key="missing_value",
        value_fn=None,
        device_class=SensorDeviceClass.ENUM,
        translation_key="missing_value",
        options=["unknown"],
        entity_category=None,
    )

    sensor = SpanPanelPowerSensor(coordinator, description, snapshot)

    sensor._handle_online_state()

    assert sensor.native_value == STATE_UNKNOWN


def test_panel_data_sensor_adds_enum_option_for_new_value(hass: HomeAssistant) -> None:
    """Enum sensors should normalize and append unseen options."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    description = SpanPanelDataSensorEntityDescription(
        key="dynamic_enum",
        value_fn=lambda _: "NEW_STATE",
        device_class=SensorDeviceClass.ENUM,
        translation_key="dynamic_enum",
        options=["unknown"],
        entity_category=None,
    )

    sensor = SpanPanelPowerSensor(coordinator, description, snapshot)

    sensor._handle_online_state()

    assert sensor.native_value == "new_state"
    assert "new_state" in sensor.options


def test_panel_data_sensor_initializes_missing_enum_options(hass: HomeAssistant) -> None:
    """Enum sensors should initialize the options list when it is missing."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    description = SpanPanelDataSensorEntityDescription(
        key="dynamic_enum_missing_options",
        value_fn=lambda _: "BRAND_NEW",
        device_class=SensorDeviceClass.ENUM,
        translation_key="dynamic_enum_missing_options",
        options=None,
        entity_category=None,
    )

    sensor = SpanPanelPowerSensor(coordinator, description, snapshot)

    sensor._handle_online_state()

    assert sensor.native_value == "brand_new"
    assert sensor.options == ["brand_new"]


def test_energy_extra_stored_data_invalid_input_returns_none() -> None:
    """Malformed extra restore data should be ignored."""
    assert SpanEnergyExtraStoredData.from_dict("invalid") is None


def test_energy_sensor_coerces_invalid_grace_period_value(hass: HomeAssistant) -> None:
    """Grace period options should be normalized to a safe integer."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(
        hass, snapshot, options={"energy_reporting_grace_period": "abc"}
    )
    coordinator.panel_offline = True
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._last_valid_state = 1250.0
    sensor._last_valid_changed = datetime.now(tz=UTC) - timedelta(minutes=1)
    sensor._grace_period_minutes = "abc"

    attrs = sensor.extra_state_attributes
    assert attrs is not None
    assert attrs["grace_period_remaining"] == "13"


def test_energy_sensor_offline_without_last_valid_state_reports_none(hass: HomeAssistant) -> None:
    """Energy sensors without restored state should become unknown when offline."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._update_native_value()

    assert sensor.native_value is None
    assert sensor.native_value != STATE_UNAVAILABLE


def test_circuit_power_sensor_logs_debug_info_for_instant_power(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Circuit sensors should emit debug info when power data is available."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1",
        name="Kitchen",
        instant_power_w=150.0,
    )
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    sensor.id = "c1"
    caplog.set_level("DEBUG")

    sensor._handle_online_state()

    assert "CIRCUIT_POWER_DEBUG: Circuit c1" in caplog.text


def test_evse_sensor_uses_evse_subdevice_info_and_name(hass: HomeAssistant) -> None:
    """EVSE sensors should attach to the EVSE sub-device and keep static names."""
    evse = SpanEvseSnapshotFactory.create(node_id="evse-0", feed_circuit_id="c1")
    snapshot = SpanPanelSnapshotFactory.create(
        circuits={"c1": SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Garage")},
        evse={"evse-0": evse},
    )
    coordinator = _make_coordinator(hass, snapshot, options={"use_circuit_numbers": False})
    entry = MockConfigEntry(
        domain="span_panel",
        data={CONF_HOST: "192.168.1.50", "device_name": "Main House"},
        options={"use_circuit_numbers": False},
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
    description = next(desc for desc in EVSE_SENSORS if desc.key == "evse_status")

    sensor = SpanEvseSensor(coordinator, description, snapshot, "evse-0")

    assert sensor.entity_description.translation_key == "evse_status"
    assert sensor.unique_id.endswith("_evse_evse-0_evse_status")
    assert sensor.device_info.name == "Main House SPAN Drive (Garage)"
    assert sensor.get_data_source(snapshot) is evse


def test_evse_sensor_returns_empty_snapshot_when_missing_mid_session(hass: HomeAssistant) -> None:
    """EVSE sensors should tolerate missing EVSE data after creation."""
    snapshot = SpanPanelSnapshotFactory.create(evse={"evse-0": SpanEvseSnapshotFactory.create()})
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in EVSE_SENSORS if desc.key == "evse_status")

    sensor = SpanEvseSensor(coordinator, description, snapshot, "evse-0")

    missing_snapshot = SpanPanelSnapshotFactory.create(evse={})
    data_source = sensor.get_data_source(missing_snapshot)

    assert data_source.node_id == ""
    assert data_source.feed_circuit_id == ""


def test_existing_circuit_entity_uses_panel_name_on_init(hass: HomeAssistant) -> None:
    """Existing registry entities should initialize with panel-sync naming."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        registry = MagicMock()
        registry.async_get_entity_id.return_value = "sensor.kitchen_current"
        mock_async_get.return_value = registry

        sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    assert sensor._attr_name == "Current"
    assert sensor._previous_circuit_name == "Kitchen"


def test_circuit_sensor_first_update_requests_reload_for_name_sync(hass: HomeAssistant) -> None:
    """First coordinator update should request a reload for dynamic name sync."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        registry = MagicMock()
        registry.async_get_entity_id.return_value = None
        registry.async_get.return_value = None
        mock_async_get.return_value = registry

        sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.kitchen_current"
    sensor.async_write_ha_state = MagicMock()

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        runtime_registry = MagicMock()
        runtime_registry.async_get.return_value = None
        mock_async_get.return_value = runtime_registry
        sensor._handle_coordinator_update()

    coordinator.request_reload.assert_called_once()
    assert sensor._previous_circuit_name == "Kitchen"


def test_a_user_named_circuit_sensor_still_reloads_on_a_name_change(hass: HomeAssistant) -> None:
    """A name the user gave the sensor does not hold its circuit's device on the old name.

    The circuit's name lives on its device, which only the reload renames.
    """
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        init_registry = MagicMock()
        init_registry.async_get_entity_id.return_value = "sensor.kitchen_current"
        mock_async_get.return_value = init_registry

        sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    updated_circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Renamed Kitchen")
    coordinator.data = SpanPanelSnapshotFactory.create(circuits={"c1": updated_circuit})
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.kitchen_current"
    sensor.async_write_ha_state = MagicMock()

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        runtime_registry = MagicMock()
        runtime_registry.async_get.return_value = MagicMock(name="Custom Kitchen Current")
        mock_async_get.return_value = runtime_registry
        sensor._handle_coordinator_update()

    coordinator.request_reload.assert_called_once()
    runtime_registry.async_update_entity.assert_not_called()
    assert sensor._previous_circuit_name == "Renamed Kitchen"


def test_sensor_online_state_handles_lookup_error_as_unknown(hass: HomeAssistant) -> None:
    """Lookup errors from the value function path should fall back to unknown."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    description = SpanPanelDataSensorEntityDescription(
        key="lookup_error",
        value_fn=lambda data: data.missing_attribute,
        device_class=SensorDeviceClass.ENUM,
        translation_key="lookup_error",
        options=["unknown"],
        entity_category=None,
    )

    sensor = SpanPanelPowerSensor(coordinator, description, snapshot)

    sensor._handle_online_state()

    assert sensor.native_value == STATE_UNKNOWN


def test_sensor_online_state_handles_unexpected_exception_as_unknown(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected value function errors should log a warning and fall back."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot)
    description = SpanPanelDataSensorEntityDescription(
        key="boom",
        value_fn=lambda _: (_ for _ in ()).throw(RuntimeError("boom")),
        device_class=SensorDeviceClass.ENUM,
        translation_key="boom",
        options=["unknown"],
        entity_category=None,
    )

    sensor = SpanPanelPowerSensor(coordinator, description, snapshot)

    caplog.set_level("WARNING")
    sensor._handle_online_state()

    assert sensor.native_value == STATE_UNKNOWN
    assert "Value function failed" in caplog.text


def test_energy_sensor_restores_extra_data_on_add(hass: HomeAssistant) -> None:
    """Energy sensors should restore grace-period and dip state from extra data."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(
        hass,
        snapshot,
        options={
            ENABLE_ENERGY_DIP_COMPENSATION: True,
            ENERGY_REPORTING_GRACE_PERIOD: 15,
        },
    )
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.main_meter_energy_consumed"
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=MagicMock(
            as_dict=MagicMock(
                return_value={
                    "last_valid_state": 33.0,
                    "last_valid_changed": "2024-01-01T12:00:00",
                    "energy_offset": 5.0,
                    "last_panel_reading": 120.0,
                    "last_dip_delta": 2.5,
                }
            )
        )
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)

    with patch(
        "homeassistant.helpers.restore_state.async_get",
        return_value=MagicMock(async_restore_entity_added=MagicMock(return_value=None)),
    ):
        asyncio.run(sensor.async_added_to_hass())

    assert sensor._last_valid_state == 33.0
    assert sensor._restored_from_storage is True
    assert sensor.energy_offset == 5.0
    assert sensor._last_panel_reading == 120.0
    assert sensor._last_dip_delta == 2.5


def test_dip_offset_applied_before_coordinator_listener_fires(hass: HomeAssistant) -> None:
    """Dip offset must be set before the coordinator listener is registered.

    If an MQTT push arrives right when the listener is registered inside
    super().async_added_to_hass(), async_update_listeners() calls the callback
    synchronously.  The offset must already be in place at that moment or
    _process_raw_value() will apply offset=0 and report the bare panel counter.

    This test captures the value of _energy_offset at the exact instant
    async_add_listener is called and asserts it equals the stored offset, not 0.
    With the original ordering (restore AFTER super) the captured value was 0.0.
    """
    stored_offset = 139355.1

    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=753930.6)
    coordinator = _make_coordinator(
        hass,
        snapshot,
        options={
            ENABLE_ENERGY_DIP_COMPENSATION: True,
            ENERGY_REPORTING_GRACE_PERIOD: 15,
        },
    )
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )
    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.main_meter_energy_consumed"
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=MagicMock(
            as_dict=MagicMock(
                return_value={
                    "last_valid_state": 893285.7,
                    "last_valid_changed": "2026-05-11T17:31:46+00:00",
                    "energy_offset": stored_offset,
                    "last_panel_reading": 753930.6,
                    "last_dip_delta": 65711.9,
                }
            )
        )
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)

    # Capture the entity's _energy_offset at the moment the listener is
    # registered (inside super().async_added_to_hass()).  With the fix, this
    # must already equal the stored offset; before the fix it was 0.0.
    offset_at_registration: list[float] = []

    def capture_offset_on_register(update_callback, context=None):
        offset_at_registration.append(sensor._energy_offset)
        return MagicMock()

    coordinator.async_add_listener = MagicMock(side_effect=capture_offset_on_register)

    with patch(
        "homeassistant.helpers.restore_state.async_get",
        return_value=MagicMock(async_restore_entity_added=MagicMock(return_value=None)),
    ):
        asyncio.run(sensor.async_added_to_hass())

    assert offset_at_registration, "async_add_listener was never called"
    assert offset_at_registration[0] == stored_offset, (
        f"_energy_offset at listener registration was {offset_at_registration[0]}, "
        f"expected {stored_offset} — dip offset not restored before super() call"
    )


def test_energy_sensor_restores_invalid_timestamp_logs_warning(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Invalid restored timestamps should be ignored with a warning."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.main_meter_energy_consumed"
    sensor.async_get_last_extra_data = AsyncMock(
        return_value=MagicMock(
            as_dict=MagicMock(
                return_value={
                    "last_valid_state": 33.0,
                    "last_valid_changed": "not-a-date",
                }
            )
        )
    )
    sensor.async_get_last_state = AsyncMock(return_value=None)

    caplog.set_level("WARNING")

    with patch(
        "homeassistant.helpers.restore_state.async_get",
        return_value=MagicMock(async_restore_entity_added=MagicMock(return_value=None)),
    ):
        asyncio.run(sensor.async_added_to_hass())

    assert sensor._last_valid_state == 33.0
    assert sensor._last_valid_changed is None
    assert "Failed to parse restored last_valid_changed" in caplog.text


def test_energy_sensor_initializes_grace_period_from_last_state(hass: HomeAssistant) -> None:
    """Energy sensors should seed grace tracking from the last HA state."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    restored_changed = datetime(2024, 1, 2, 3, 4, 5)
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.main_meter_energy_consumed"
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    sensor.async_get_last_state = AsyncMock(
        return_value=State(
            "sensor.main_meter_energy_consumed", "18.5", last_changed=restored_changed
        )
    )

    with patch(
        "homeassistant.helpers.restore_state.async_get",
        return_value=MagicMock(async_restore_entity_added=MagicMock(return_value=None)),
    ):
        asyncio.run(sensor.async_added_to_hass())

    assert sensor._last_valid_state == 18.5
    assert sensor._last_valid_changed == restored_changed.replace(tzinfo=UTC)
    assert sensor._restored_from_storage is True


def test_energy_sensor_extra_restore_state_data_includes_offsets(hass: HomeAssistant) -> None:
    """Restore payload should include tracked grace and dip data."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot, options={ENABLE_ENERGY_DIP_COMPENSATION: True})
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._attr_native_value = 44.0
    sensor._last_valid_state = 40.0
    sensor._last_valid_changed = datetime(2024, 1, 1, 12, 0, 0)
    sensor._energy_offset = 3.0
    sensor._last_panel_reading = 44.0
    sensor._last_dip_delta = 1.5

    data = sensor.extra_restore_state_data.as_dict()

    assert data["native_value"] == 44.0
    assert data["last_valid_state"] == 40.0
    assert data["energy_offset"] == 3.0
    assert data["last_panel_reading"] == 44.0
    assert data["last_dip_delta"] == 1.5


def test_energy_sensor_offline_seeds_last_valid_from_current_native_value(
    hass: HomeAssistant,
) -> None:
    """Offline grace handling should seed tracking from a restored native value."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._attr_native_value = 22.0

    sensor._handle_offline_grace_period()

    assert sensor.native_value == 22.0
    assert sensor._last_valid_state == 22.0
    assert sensor._last_valid_changed is not None


def test_energy_sensor_negative_grace_period_is_coerced_to_zero(hass: HomeAssistant) -> None:
    """Negative grace periods should be normalized to zero."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._last_valid_state = 22.0
    sensor._last_valid_changed = datetime.now(tz=UTC) - timedelta(minutes=1)
    sensor._grace_period_minutes = -5

    attrs = sensor.extra_state_attributes

    assert attrs is not None
    assert "grace_period_remaining" not in attrs
    assert sensor._grace_period_minutes == 0


def test_energy_sensor_extra_attributes_mark_using_grace_period_when_offline(
    hass: HomeAssistant,
) -> None:
    """Grace-period attributes should expose when offline state is being used."""
    snapshot = SpanPanelSnapshotFactory.create(main_meter_energy_consumed_wh=1250.0)
    coordinator = _make_coordinator(hass, snapshot)
    coordinator.panel_offline = True
    description = next(
        desc for desc in PANEL_ENERGY_SENSORS if desc.key == "mainMeterEnergyConsumedWh"
    )

    sensor = SpanPanelEnergySensor(coordinator, description, snapshot)

    sensor._last_valid_state = 22.0
    sensor._last_valid_changed = datetime.now(tz=UTC) - timedelta(minutes=1)

    attrs = sensor.extra_state_attributes

    assert attrs is not None
    assert attrs["using_grace_period"] == "True"


def test_energy_sensor_first_update_requests_reload_for_name_sync(hass: HomeAssistant) -> None:
    """Energy sensors should request reload on the first synced panel name."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_energy_consumed")

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        registry = MagicMock()
        registry.async_get_entity_id.return_value = None
        registry.async_get.return_value = None
        mock_async_get.return_value = registry
        sensor = SpanCircuitEnergySensor(coordinator, description, snapshot, "c1")

    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.kitchen_consumed_energy"
    sensor.async_write_ha_state = MagicMock()

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        runtime_registry = MagicMock()
        runtime_registry.async_get.return_value = None
        mock_async_get.return_value = runtime_registry
        sensor._handle_coordinator_update()

    coordinator.request_reload.assert_called_once()
    assert sensor._previous_circuit_name == "Kitchen"


def test_energy_sensor_name_change_requests_reload(hass: HomeAssistant) -> None:
    """Energy sensors should request reload when the panel circuit name changes."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen")
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot)
    description = next(desc for desc in CIRCUIT_SENSORS if desc.key == "circuit_energy_consumed")

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        init_registry = MagicMock()
        init_registry.async_get_entity_id.return_value = "sensor.kitchen_consumed_energy"
        mock_async_get.return_value = init_registry
        sensor = SpanCircuitEnergySensor(coordinator, description, snapshot, "c1")

    updated_circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Renamed Kitchen")
    coordinator.data = SpanPanelSnapshotFactory.create(circuits={"c1": updated_circuit})
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.kitchen_consumed_energy"
    sensor.async_write_ha_state = MagicMock()

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        runtime_registry = MagicMock()
        runtime_registry.async_get.return_value = None
        mock_async_get.return_value = runtime_registry
        sensor._handle_coordinator_update()

    coordinator.request_reload.assert_called_once()
    assert sensor._previous_circuit_name == "Renamed Kitchen"


def test_circuit_sensor_takes_the_panel_name_in_circuit_numbers_mode(hass: HomeAssistant) -> None:
    """The device's name follows the panel; the entity_id does not follow the name."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen", tabs=[5])
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot, options={USE_CIRCUIT_NUMBERS: True})

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        registry = MagicMock()
        registry.async_get_entity_id.return_value = "sensor.circuit_5_current"
        entity_entry = MagicMock()
        entity_entry.name = None
        registry.async_get.return_value = entity_entry
        mock_async_get.return_value = registry

        sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    assert sensor._attr_name == "Current"
    assert sensor.device_info is not None
    assert sensor.device_info.name == "Kitchen"
    assert sensor.suggested_object_id == "current"
    assert sensor.entity_id is None  # Core assigns it when the platform adds the entity
    assert sensor._previous_circuit_name == "Kitchen"


def test_circuit_sensor_name_change_requests_reload_in_circuit_numbers_mode(
    hass: HomeAssistant,
) -> None:
    """A renamed circuit reloads, which is what rebuilds original_name."""
    circuit = SpanCircuitSnapshotFactory.create(circuit_id="c1", name="Kitchen", tabs=[5])
    snapshot = SpanPanelSnapshotFactory.create(circuits={"c1": circuit})
    coordinator = _make_coordinator(hass, snapshot, options={USE_CIRCUIT_NUMBERS: True})

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        init_registry = MagicMock()
        init_registry.async_get_entity_id.return_value = "sensor.circuit_5_current"
        entity_entry = MagicMock()
        entity_entry.name = None
        init_registry.async_get.return_value = entity_entry
        mock_async_get.return_value = init_registry

        sensor = SpanCircuitPowerSensor(coordinator, CIRCUIT_CURRENT_SENSOR, snapshot, "c1")

    # Simulate coordinator update with a name change
    updated_circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="c1", name="Renamed Kitchen", tabs=[5]
    )
    coordinator.data = SpanPanelSnapshotFactory.create(circuits={"c1": updated_circuit})
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.circuit_5_current"
    sensor.async_write_ha_state = MagicMock()

    with patch("custom_components.span_panel.sensor_base.er.async_get") as mock_async_get:
        runtime_registry = MagicMock()
        runtime_entry = MagicMock()
        # Released at construction, so nothing occupies the field any more.
        runtime_entry.name = None
        runtime_registry.async_get.return_value = runtime_entry
        mock_async_get.return_value = runtime_registry
        sensor._handle_coordinator_update()

    coordinator.request_reload.assert_called_once()
    runtime_registry.async_update_entity.assert_not_called()
    assert sensor._previous_circuit_name == "Renamed Kitchen"


# ---------------------------------------------------------------------------
# The compensation option is read as a bool, never as whatever was stored
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("stored", "expected"), [(True, True), (False, False), (None, False), ("false", False), (1, False)])
def test_option_bool_reads_only_a_bool(stored: object, expected: bool) -> None:
    assert option_bool(stored, False) is expected


def test_a_non_bool_compensation_option_compensates_nothing(hass: HomeAssistant) -> None:
    """A truthy string is not "on": the sensor and its Net would otherwise disagree with the option."""
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(
        hass, snapshot, options={ENABLE_ENERGY_DIP_COMPENSATION: "false"}
    )

    sensor = SpanPanelEnergySensor(coordinator, _panel_description("mainMeterEnergyConsumedWh"), snapshot)

    assert sensor._dip_compensation_enabled is False


def test_the_compensation_option_is_reread_as_a_bool_on_each_update(hass: HomeAssistant) -> None:
    snapshot = SpanPanelSnapshotFactory.create()
    coordinator = _make_coordinator(hass, snapshot, options={ENABLE_ENERGY_DIP_COMPENSATION: True})
    sensor = SpanPanelEnergySensor(coordinator, _panel_description("mainMeterEnergyConsumedWh"), snapshot)
    assert sensor._dip_compensation_enabled is True

    coordinator.config_entry = MockConfigEntry(
        domain="span_panel", options={ENABLE_ENERGY_DIP_COMPENSATION: "false"}
    )
    with patch.object(sensor, "async_write_ha_state"):
        sensor._handle_coordinator_update()

    assert sensor._dip_compensation_enabled is False
