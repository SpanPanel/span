"""Circuit-level sensors for Span Panel integration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any, ClassVar, Final

from homeassistant.helpers.device_registry import DeviceInfo
from span_panel_api import SpanCircuitSnapshot, SpanPanelSnapshot

from .circuit_object_ids import CircuitIdBaseSource
from .const import USE_CIRCUIT_NUMBERS
from .coordinator import SpanPanelCoordinator
from .counter_plausibility import exceeds_lifetime_bound, rated_power_w
from .energy_orientation import CircuitMeter, EnergyBinding
from .helpers import (
    circuit_device_name,
    circuit_facts,
    circuit_has_a_relay,
    construct_circuit_identifier_from_tabs,
    construct_circuit_unique_id_for_entry,
    construct_shared_with_attributes,
    construct_tabs_attribute,
    construct_voltage_attribute,
    get_user_friendly_suffix,
)
from .package_ratings import mains_rated_power_w
from .sensor_base import SpanEnergySensorBase, SpanSensorBase
from .sensor_definitions import SpanPanelCircuitsSensorEntityDescription

# Keys from a circuit power sensor's extra_state_attributes that we omit from the
# recorder (SpanCircuitPowerSensor: the power, current and breaker-rating sensors).
# These change only when the circuit is recommissioned, the panel is rewired or its
# firmware is updated, while `relay_state` beside them changes whenever the relay
# moves, and each such change would otherwise copy them into a new attribute row.
# They stay on the live entity for the UI and automations.
_CIRCUIT_POWER_SENSOR_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "connection_point",
        "dedicated",
        "locations",
        "poles",
        "protection_functions",
        "tabs",
        "tags",
        "voltage",
    }
)


def _get_circuit_data_source(circuit_id: str, snapshot: SpanPanelSnapshot) -> SpanCircuitSnapshot:
    """Look up a circuit in the snapshot, raising KeyError if temporarily missing."""
    circuit = snapshot.circuits.get(circuit_id)
    if circuit is None:
        raise KeyError(f"Circuit {circuit_id} not found in panel data")
    return circuit


UNNAMED_CHARGER_CIRCUIT_IDENTIFIER: Final = "EV Charger"
"""The name the sensors of an unnamed charger circuit were built from, and no other entity's.

The one place a circuit's identifier in circuit-names mode is not the name of
its device, which `helpers.circuit_device_name` gives by the circuit's tabs.
It is kept so the ids those sensors have, `..._ev_charger_power`, are still
read for what they are. Such a circuit's breaker switch and priority select
were always built from its tabs.
"""


def _resolve_circuit_identifier(
    circuit: SpanCircuitSnapshot,
    circuit_id: str,
    options: Mapping[str, Any],
) -> str:
    """Resolve the identifier the naming flag gives a circuit: its name, or its tabs.

    The name a circuit entity's id was built from before the circuit had a
    device of its own, which the base reads an existing id back against
    (`naming.circuit_object_id_suffix`). It always answers: an unnamed circuit
    in friendly-name mode used to answer `None` and let Core compose from the
    description label alone, which gave every unnamed circuit on the panel the
    same `sensor.<panel>_power`, told apart with `_2`, `_3`, ... in whatever
    order they were added. The tab fallback named them after the breaker
    position they occupy instead.

    In circuit-names mode that name is the one the circuit's device has, so
    `helpers.circuit_device_name` answers: the circuit's name, "Solar" for an
    unnamed solar circuit, otherwise its tabs. The sensors of an unnamed
    charger circuit are the exception, built from "EV Charger"
    (`UNNAMED_CHARGER_CIRCUIT_IDENTIFIER`).

    A meter without a breaker space has neither a name nor a position, so it is
    named by `outside_meter_label` in both modes, which is its device's name
    too.
    """
    if circuit.measures_outside_panel:
        return circuit_device_name(circuit, circuit_id)

    if options.get(USE_CIRCUIT_NUMBERS, False):
        return construct_circuit_identifier_from_tabs(circuit.tabs, circuit_id)

    if not circuit.name and circuit.device_type == "evse":
        return UNNAMED_CHARGER_CIRCUIT_IDENTIFIER

    return circuit_device_name(circuit, circuit_id)


_API_KEY_MAP: Mapping[str, str] = MappingProxyType(
    {
        # Instantaneous readings.
        "circuit_power": "instantPowerW",
        "circuit_current": "current",
        "circuit_breaker_rating": "breaker_rating",
        # Totals, under the original API names migration normalized them from.
        "circuit_energy_produced": "producedEnergyWh",
        "circuit_energy_consumed": "consumedEnergyWh",
        "circuit_energy_net": "netEnergyWh",
    }
)
"""Catalog key to the wire key a circuit sensor's identity is built from.

Both the unique id and the entity-id suffix key on this rather than on the
circuit id, because the description handed to Core is rebuilt around the circuit
id and no longer remembers which sensor it is.

One table for both families, which are disjoint by construction: `sensor.py`
hands the first three keys only to `SpanCircuitPowerSensor` and the last three
only to `SpanCircuitEnergySensor`, so neither can shadow the other. It used to
be two class attributes of the same name, which is how they were mistaken for a
duplicate of each other.
"""


def circuit_sensor_api_key(description_key: str) -> str:
    """Return the wire key a circuit sensor's unique id is built from, by its catalog key.

    For whatever has to name a circuit sensor's unique id without the sensor
    itself, as the conversion to circuit devices does to recognise the rows an
    older release left on the panel's device. A key the table does not hold is
    its own wire key.
    """
    return _API_KEY_MAP.get(description_key, description_key)


class SpanCircuitSensorBase(
    SpanSensorBase[SpanPanelCircuitsSensorEntityDescription, SpanCircuitSnapshot]
):
    """What a circuit's power and energy sensors share: how they identify themselves.

    Both are handed a catalog description and a circuit id, rebuild the
    description around that id so the base class looks the reading up by it, and
    key their unique id and entity-id suffix on `_API_KEY_MAP`. Both live on the
    circuit's own device, or on a charger's for its feed circuit, and are named
    by their label alone. What genuinely differs stays on the two subclasses:
    the residual field paths and the state attributes.

    Cooperative `super()` throughout, because the energy sensor mixes this with
    `SpanEnergySensorBase`: the `__init__` below reaches the grace-period base on
    that class and `SpanSensorBase` directly on the power one.
    """

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelCircuitsSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        circuit_id: str,
        device_info_override: DeviceInfo | None = None,
    ) -> None:
        """Initialize a circuit sensor bound to one circuit.

        The circuit must be in `snapshot`, which its device is named from.
        `device_info_override` is the charger's device, for a charger's feed
        circuit; every other circuit sensor goes on its circuit's own device.
        """
        # Set before `super().__init__`, which calls the three methods below
        # while it composes the entity's identity.
        self.circuit_id = circuit_id
        self.original_key = description.key
        self._is_sub_device = device_info_override is not None
        circuit = _get_circuit_data_source(circuit_id, snapshot)

        # The key becomes the circuit id because the base class looks its data
        # up by it; `original_key` keeps what the catalog called this sensor.
        #
        # `replace` rather than the field-by-field copy this replaced: that copy
        # was restated in both classes and had already drifted -- the energy one
        # omitted `entity_category` -- and any field added to the description
        # later would have been dropped by both.
        super().__init__(data_coordinator, replace(description, key=circuit_id), snapshot)

        self._attr_device_info = (
            device_info_override
            if device_info_override is not None
            else self._build_circuit_device_info(data_coordinator, snapshot, circuit, circuit_id)
        )

    @property
    def _api_key(self) -> str:
        """The wire key this sensor's unique id and entity-id suffix are built from."""
        return circuit_sensor_api_key(self.original_key)

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelCircuitsSensorEntityDescription,
    ) -> str:
        """Generate unique ID for circuit sensors."""
        return construct_circuit_unique_id_for_entry(
            self.coordinator, snapshot, self.circuit_id, self._api_key
        )

    def _id_base_source(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelCircuitsSensorEntityDescription,
        unique_id: str,
    ) -> CircuitIdBaseSource | None:
        """Return what this sensor's id base on its circuit's device is worked out from.

        None on a charger's device, where the sensor composes from its label
        like the charger's own sensors.
        """
        if self._is_sub_device:
            return None
        circuit = _get_circuit_data_source(self.circuit_id, snapshot)
        return self._circuit_id_base_source(
            self.coordinator,
            snapshot,
            circuit,
            self.circuit_id,
            domain="sensor",
            unique_id=unique_id,
            id_identifier=self._id_identifier(circuit),
            suffix=get_user_friendly_suffix(self._api_key),
        )

    def _entity_id_at_creation(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelCircuitsSensorEntityDescription,
        unique_id: str,
    ) -> str | None:
        """Return the circuit-number id circuit-numbers mode creates this sensor with.

        None on a charger's device, in either mode: the id is the one Core
        would compose were the circuit's device named by its number, and this
        sensor is not on the circuit's device.
        """
        if self._is_sub_device:
            return None
        circuit = _get_circuit_data_source(self.circuit_id, snapshot)
        return self._circuit_number_entity_id(
            self.coordinator,
            snapshot,
            self.circuit_id,
            domain="sensor",
            unique_id=unique_id,
            id_identifier=self._id_identifier(circuit),
            suffix=get_user_friendly_suffix(self._api_key),
        )

    def _id_identifier(self, circuit: SpanCircuitSnapshot) -> str:
        """Return the identifier the naming flag resolves for this sensor's circuit."""
        return _resolve_circuit_identifier(
            circuit, self.circuit_id, self.coordinator.config_entry.options
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanCircuitSnapshot:
        """Get the circuit this sensor reads."""
        return _get_circuit_data_source(self.circuit_id, snapshot)


class SpanCircuitPowerSensor(SpanCircuitSensorBase):
    """Circuit power/current/breaker-rating sensor with extra state attributes."""

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanCircuitSensorBase._unrecorded_attributes | _CIRCUIT_POWER_SENSOR_UNRECORDED_ATTRIBUTES
    )

    # Beyond the value the description declares: `name` and `tabs` build the
    # entity's identity -- its device's name and its id base -- and `tabs`,
    # `relay_state`, `relay_requester` and `priority` are republished as state
    # attributes (`extra_state_attributes`), as is `poles`, which the `voltage`
    # attribute is also inferred from.
    _residual_field_paths: ClassVar[tuple[str, ...]] = (
        "circuit.name",
        "circuit.tabs",
        "circuit.relay_state",
        "circuit.relay_requester",
        "circuit.priority",
        "circuit.poles",
    )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes."""
        circuit = self.coordinator.data.circuits.get(self.circuit_id)
        if not circuit:
            return None

        attributes: dict[str, Any] = {}

        # Panel position (tabs)
        tabs_result = construct_tabs_attribute(circuit)
        if tabs_result is not None:
            attributes["tabs"] = tabs_result

        # Voltage: the declared nominal voltage, else inferred from the pole count
        voltage = construct_voltage_attribute(circuit)
        if voltage is not None:
            attributes["voltage"] = voltage

        # Load-shed and the PCS are policies that act on the circuit's relay, and
        # the eBus catalogs make each "meaningful only on a circuit that also
        # publishes a controllable `switch`". A locked relay still carries a
        # stored shed priority and a PCS participation on the wire, and the
        # panel acts on neither: SpanPanel/span#351 is five circuits
        # commissioned always on, one published `OFF_GRID`, and all five stayed
        # powered through an off-grid test. So neither policy is republished
        # where the relay cannot be moved.
        #
        # `is_user_controllable` is the field that answers that question: the
        # adapter reads it from `switch/relay-controllable`, and it is false
        # where no `switch` is declared at all. `circuit_has_a_breaker_switch` and
        # `circuit_has_a_priority_select` both withhold their control where it
        # is false, so no switch or select is ever offered on a circuit whose
        # policies are omitted here. The converse does not hold: the select is
        # also withheld from a never-backup circuit, which keeps these
        # attributes.
        # `always_on` is narrower -- a relay that exists and is locked -- and is
        # false for a circuit declaring no relay, where both policies are as
        # meaningless.
        # Read from the live snapshot on every update, so a circuit
        # re-commissioned in place gains or loses them with its relay.
        relay_policies_apply = circuit.is_user_controllable

        # A breaker's relay and shedding facts, where there is a relay to state
        # them about. A meter outside the panel has none, and nor does a hosted
        # circuit that declares no `switch`; either carries none of them rather
        # than the adapter's defaults -- not locked, state and requester
        # UNKNOWN, never shed -- which would read as a relay that is there and
        # has not reported.
        if not circuit.measures_outside_panel and circuit_has_a_relay(circuit):
            attributes["always_on"] = circuit.always_on
            attributes["relay_state"] = circuit.relay_state
            attributes["relay_requester"] = circuit.relay_requester
            if relay_policies_apply:
                attributes["shed_priority"] = circuit.priority
            attributes["is_sheddable"] = circuit.is_sheddable

        # This circuit's participation in the enclosure's Power Control System,
        # beside its load-shed participation above. Two policies on the same
        # relay, and the catalog keeps them apart because they answer different
        # questions — limit site import, versus preserve backup runtime — so the
        # attribute names do too: `pcs_priority` is an integer shed ordering
        # under an import limit, `shed_priority` the backup tier.
        #
        # Attributes rather than entities: a 40-space panel would otherwise gain
        # eighty entities carrying two facts that change only when somebody
        # reconfigures the panel.
        #
        # Omitted when the circuit publishes neither, which is any circuit
        # outside a PCS. Both properties are `MAY`, so absence is conformant
        # firmware; an attribute present and empty would read as a reading that
        # failed, and `False` / `0` would each be a claim the panel never made.
        # Omitted too where no controllable relay exists for the PCS to act on,
        # for the reason given with `relay_policies_apply`.
        if relay_policies_apply and circuit.pcs_managed is not None:
            attributes["pcs_managed"] = circuit.pcs_managed
        if relay_policies_apply and circuit.pcs_priority is not None:
            attributes["pcs_priority"] = circuit.pcs_priority

        # The protections the breaker provides, where it says: a breaker that
        # does not list them has not said it provides none.
        if circuit.protection_functions is not None:
            attributes["protection_functions"] = list(circuit.protection_functions)

        # What the circuit says about itself -- the kinds of load it serves,
        # where they are, whether it serves one load, its breaker's poles and
        # whether the enclosure hosts it or only measures it -- by the same
        # rule: a fact the circuit has not published is omitted, never shown as
        # an empty list or `False`, which would each be a claim it never made.
        attributes.update(
            (name, value) for name, value in circuit_facts(circuit).items() if value is not None
        )

        attributes.update(construct_shared_with_attributes(self.coordinator.data, circuit))
        return attributes


class SpanCircuitEnergySensor(
    SpanCircuitSensorBase,
    SpanEnergySensorBase[SpanPanelCircuitsSensorEntityDescription, SpanCircuitSnapshot],
):
    """Circuit energy sensor with grace period tracking."""

    # `name` and `tabs` build the entity's identity; `tabs` is also republished
    # as a state attribute, and `poles` is what the `voltage` attribute is
    # inferred from where the circuit declares no nominal voltage.
    _residual_field_paths: ClassVar[tuple[str, ...]] = (
        "circuit.name",
        "circuit.tabs",
        "circuit.poles",
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelCircuitsSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        circuit_id: str,
        device_info_override: DeviceInfo | None = None,
    ) -> None:
        """Initialize a circuit energy sensor, bound to its circuit's meter.

        Bound from the catalog description here rather than read off
        `entity_description` later, which `SensorEntity` annotates as the base
        description, as `SpanShedForecastSensor` explains.
        """
        # The last rating the panel gave this circuit's own breaker.
        self._breaker_rated_power_w: float | None = None
        self._bind_energy(
            EnergyBinding(
                meter=CircuitMeter(circuit_id),
                role=description.energy_role,
                net=description.net_energy,
            )
        )
        super().__init__(
            data_coordinator,
            description,
            snapshot,
            circuit_id,
            device_info_override=device_info_override,
        )

    def _reading_is_implausible(self, reading: float) -> bool:
        """Whether the reading is beyond anything this circuit's breaker could ever have passed."""
        circuit = self.coordinator.data.circuits.get(self.circuit_id)
        return circuit is not None and exceeds_lifetime_bound(circuit, reading)

    def _rated_power_w(self) -> float | None:
        """Return the power this circuit's breaker is rated to pass, in W; None where nothing bounds it.

        A circuit whose rating the panel gives no value for, as MAIN 32 does its
        solar, still cannot pass more than the mains. They do not bound a meter
        outside the panel. They do not stand in for a rating the panel gave
        before either: one missing from a single snapshot has not changed.
        """
        snapshot = self.coordinator.data
        circuit = snapshot.circuits.get(self.circuit_id)
        if circuit is None:
            return None
        rated = rated_power_w(circuit)
        if rated is not None:
            self._breaker_rated_power_w = rated
        if self._breaker_rated_power_w is None and not circuit.measures_outside_panel:
            return mains_rated_power_w(snapshot)
        return self._breaker_rated_power_w

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes including grace period and circuit info."""
        # Get base grace period attributes
        base_attributes = super().extra_state_attributes or {}
        attributes = dict(base_attributes)

        # Add circuit-specific attributes
        circuit = self.coordinator.data.circuits.get(self.circuit_id)
        if circuit:
            tabs = construct_tabs_attribute(circuit)
            if tabs is not None:
                attributes["tabs"] = tabs

            voltage = construct_voltage_attribute(circuit)
            if voltage is not None:
                attributes["voltage"] = voltage

        return attributes or None
