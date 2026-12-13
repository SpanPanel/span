"""A unit's power read from the circuit that feeds it, on the unit's own card.

PV Power on the Solar card and Battery Power on the battery card read the
circuit that feeds the unit the card describes, where the card's binding names
one (`pv_binding.solar_card_feed`, `bess_binding.battery_card_feed`), and the
panel's power flow otherwise (`SpanPanelPowerSensor`). A further inverter's card
gains PV Power where a circuit feeds it, and a further battery's card Battery
Power where a circuit feeds it and it has no meter of its own, or the row is
already registered (`bess_binding.own_card_feed`).

The circuit is chosen once per setup. Its reading passes the gate the
circuit's own Power passes (`circuit.instant_power_w`), and is shown as the
unit delivers it (`sensor_definitions._delivered`): positive while an inverter
produces or a battery discharges. A circuit the snapshot does not carry leaves
the sensor unavailable; a circuit that publishes no reading leaves it unknown,
as the circuit's own Power reads. Neither is ever 0.
"""

from __future__ import annotations

from abc import ABC

from homeassistant.helpers.device_registry import DeviceInfo
from span_panel_api import SpanCircuitSnapshot, SpanPanelSnapshot

from .coordinator import SpanPanelCoordinator
from .helpers import (
    build_bess_unit_unique_id_for_entry,
    build_pv_inverter_unique_id_for_entry,
    construct_synthetic_unique_id_for_entry,
    get_panel_entity_suffix,
)
from .sensor_base import SpanSensorBase
from .sensor_definitions import SpanPanelCircuitsSensorEntityDescription
from .sensor_panel import (
    PANEL_POWER_SENSOR_UNRECORDED_ATTRIBUTES,
    PowerAttributes,
    power_attributes,
)


class SpanFeedPowerSensor(
    SpanSensorBase[SpanPanelCircuitsSensorEntityDescription, SpanCircuitSnapshot], ABC
):
    """A unit's power, read from the circuit that feeds it, on the unit's card.

    Subclasses differ only in the unique id: the Solar and battery cards keep
    the panel-scoped one their row has always had, and a further unit's card
    builds its own from the unit's key.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | PANEL_POWER_SENSOR_UNRECORDED_ATTRIBUTES
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelCircuitsSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        feed_circuit_id: str,
        device_info: DeviceInfo,
    ) -> None:
        """Initialize the sensor reading `feed_circuit_id` on the card `device_info` describes."""
        self._feed_circuit_id = feed_circuit_id
        super().__init__(data_coordinator, description, snapshot)
        self._attr_device_info = device_info

    def _data_source_present(self, snapshot: SpanPanelSnapshot) -> bool:
        """Whether the snapshot carries the feeding circuit: without it there is nothing to read."""
        return self._feed_circuit_id in snapshot.circuits

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanCircuitSnapshot:
        """Get the feeding circuit's snapshot."""
        return snapshot.circuits[self._feed_circuit_id]

    @property
    def extra_state_attributes(self) -> PowerAttributes:
        """Return the voltage and the amperage the reading implies, as the panel's power sensors do."""
        return power_attributes(self.native_value)


class SpanCardFeedPowerSensor(SpanFeedPowerSensor):
    """PV Power on the Solar card or Battery Power on the battery card, read from the unit's feeding circuit.

    The unique id is the panel-scoped one the row has had since it was built
    from the power flow (`SpanPanelPowerSensor`), so the row keeps its entity
    id and history whichever it reads.
    """

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelCircuitsSensorEntityDescription,
    ) -> str:
        """Generate the panel-scoped unique ID the power-flow reading of this row has."""
        return construct_synthetic_unique_id_for_entry(
            self.coordinator, snapshot, get_panel_entity_suffix(description.key), self._device_name
        )


class SpanPVInverterPowerSensor(SpanFeedPowerSensor):
    """PV Power on a further inverter's own card, read from the circuit that feeds it."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelCircuitsSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        inverter_key: str,
        device_info: DeviceInfo,
        feed_circuit_id: str,
    ) -> None:
        """Initialize the sensor on inverter `inverter_key`'s card."""
        # Before the base initializer, which builds the unique id from it.
        self._inverter_key = inverter_key
        super().__init__(data_coordinator, description, snapshot, feed_circuit_id, device_info)

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelCircuitsSensorEntityDescription,
    ) -> str:
        """Generate unique ID from the inverter's key, as its card's other sensors do."""
        return build_pv_inverter_unique_id_for_entry(
            self.coordinator, snapshot, self._inverter_key, description.key, self._device_name
        )


class SpanBessUnitPowerSensor(SpanFeedPowerSensor):
    """Battery Power on a further battery's own card, read from the circuit that feeds it."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelCircuitsSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        battery_key: str,
        device_info: DeviceInfo,
        feed_circuit_id: str,
    ) -> None:
        """Initialize the sensor on battery `battery_key`'s card."""
        # Before the base initializer, which builds the unique id from it.
        self._battery_key = battery_key
        super().__init__(data_coordinator, description, snapshot, feed_circuit_id, device_info)

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelCircuitsSensorEntityDescription,
    ) -> str:
        """Generate unique ID from the battery's key, as its card's other sensors do."""
        return build_bess_unit_unique_id_for_entry(
            self.coordinator, snapshot, self._battery_key, description.key, self._device_name
        )
