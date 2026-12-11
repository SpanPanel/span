"""A circuit's, the panel's and the controls' fixed attributes stay on the entity and out of the recorder.

A circuit power sensor's `relay_state` changes whenever the relay moves, and
each change writes a new `state_attributes` row holding every attribute the
recorder keeps. The circuit's tags, locations, dedication, poles, connection
point, tabs, voltage and protection functions change only when the circuit is
recommissioned or the panel rewired, so they are excluded from that row and
stay on the entity for the UI. The panel's own fixed facts -- `voltage` on every
panel power sensor, `at_service_entrance`, `fed_by_device_type` and
`service_rating` on Current Power, `feeds_role` on Feed Through Power,
`data_model_version` and `panel_size` on Software Version -- are excluded the
same way, and so are `tabs` and `voltage` on the circuit Breaker switches and
Circuit Priority selects. What changes at runtime -- `amperage` with every reading,
`relay_state`, `grid_forming_device` -- is still recorded.

Read through Core's own mechanism, on an installation of a replayed panel: the
exclusion set an entity hands the state machine (`State.state_info`), and the
attributes the recorder stores from a `state_changed` event
(`StateAttributes.shared_attrs_bytes_from_event`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from homeassistant.components.recorder.const import ALL_DOMAIN_EXCLUDE_ATTRS
from homeassistant.components.recorder.db_schema import StateAttributes
from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.util.json import json_loads_object
import pytest

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.select import SpanPanelCircuitsSelect
from custom_components.span_panel.sensor_base import SpanEnergySensorBase
from custom_components.span_panel.sensor_circuit import (
    SpanCircuitEnergySensor,
    SpanCircuitPowerSensor,
)
from custom_components.span_panel.sensor_panel import (
    SpanBessMetadataSensor,
    SpanBessUnitSensor,
    SpanPanelCurrentPowerSensor,
    SpanPanelFeedthroughPowerSensor,
    SpanPanelPanelStatus,
    SpanPanelPowerSensor,
    SpanPanelStatus,
    SpanPVInverterSensor,
    SpanPVMetadataSensor,
)
from custom_components.span_panel.switch import SpanPanelCircuitsSwitch

from .captures_replay import RetainedTree, capture, devices_of_type, with_connection_point
from .replayed_panel import install_replay

CAPTURE: Final = "r202639-f"
"""The capture publishing every attribute below but a circuit's connection point, which is added."""

CIRCUIT_TYPE: Final = "energy.ebus.device.circuit"
MID_TYPE: Final = "energy.ebus.device.mid"
BESS_TYPE: Final = "energy.ebus.device.bess"
MID_GRID_FORMING_ENTITY: Final = "grid/grid-forming-entity"

SENSOR_COMPONENT: Final = SensorEntity._entity_component_unrecorded_attributes
"""What Core's sensor component keeps out of the recorder for every sensor (`options`)."""

CIRCUIT_POWER_FIXED: Final = frozenset(
    {
        "tags",
        "locations",
        "dedicated",
        "poles",
        "connection_point",
        "tabs",
        "voltage",
        "protection_functions",
    }
)
PANEL_POWER_FIXED: Final = frozenset({"voltage"})
"""Every panel power sensor's: Battery, PV, Grid and Site Power, and the two below."""
CURRENT_POWER_FIXED: Final = PANEL_POWER_FIXED | {
    "at_service_entrance",
    "fed_by_device_type",
    "service_rating",
}
FEEDTHROUGH_POWER_FIXED: Final = PANEL_POWER_FIXED | {"feeds_role"}
SOFTWARE_VERSION_FIXED: Final = frozenset({"data_model_version", "panel_size"})
BREAKER_SWITCH_FIXED: Final = frozenset({"tabs", "voltage"})
PRIORITY_SELECT_FIXED: Final = frozenset({"tabs", "voltage"})

ENERGY_UNRECORDED: Final = frozenset(
    {
        "energy_offset",
        "grace_period_remaining",
        "last_dip_delta",
        "last_valid_changed",
        "last_valid_state",
        "tabs",
        "using_grace_period",
        "voltage",
    }
)
"""The energy sensors' exclusions as they stood before this change, written out so it cannot move them."""

FIXED_BY_CLASS: Final[Mapping[type[Entity], frozenset[str]]] = {
    SpanCircuitPowerSensor: CIRCUIT_POWER_FIXED,
    SpanPanelPowerSensor: PANEL_POWER_FIXED,
    SpanPanelCurrentPowerSensor: CURRENT_POWER_FIXED,
    SpanPanelFeedthroughPowerSensor: FEEDTHROUGH_POWER_FIXED,
    SpanPanelStatus: SOFTWARE_VERSION_FIXED,
    SpanPanelCircuitsSwitch: BREAKER_SWITCH_FIXED,
    SpanPanelCircuitsSelect: PRIORITY_SELECT_FIXED,
}
"""The classes given exclusions here, each with the attributes it keeps out of the recorder."""

UNIT_COUNT_CLASSES: Final = (
    SpanBessMetadataSensor,
    SpanBessUnitSensor,
    SpanPVMetadataSensor,
    SpanPVInverterSensor,
)
"""The classes rendering the nameplate sensors, which keep `unit_count` out (`test_nameplate_unit_count`)."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


def _tree() -> RetainedTree:
    """Return the capture, its MID naming its battery as the grid former, each circuit declaring its connection point.

    The capture's MID says the grid forms, which publishes no `grid_forming_device`,
    and no r202639 circuit declares a connection point; both are added so one
    installation carries every attribute this file names.
    """
    tree = capture(CAPTURE).tree()
    (mid,) = devices_of_type(tree, MID_TYPE)
    (bess,) = devices_of_type(tree, BESS_TYPE)
    tree[mid][MID_GRID_FORMING_ENTITY] = bess
    return with_connection_point(tree, dict.fromkeys(devices_of_type(tree, CIRCUIT_TYPE), "BRANCH"))


async def _installed_entities(hass: HomeAssistant) -> dict[str, Entity]:
    """Install the panel and return every entity the integration added, by entity id."""
    await install_replay(hass, _tree(), CAPTURE)
    entities = {
        entity_id: entity
        for platform in async_get_platforms(hass, DOMAIN)
        for entity_id, entity in platform.entities.items()
    }
    assert entities
    return entities


def _state(hass: HomeAssistant, entity_id: str) -> State:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


def _recorded(state: State) -> dict[str, object]:
    """Return the attributes the recorder stores for this state, by Core's own shredding."""
    event: Event[EventStateChangedData] = Event(
        EVENT_STATE_CHANGED,
        {"entity_id": state.entity_id, "old_state": None, "new_state": state},
    )
    return dict(json_loads_object(StateAttributes.shared_attrs_bytes_from_event(event, None)))


def _expected_unrecorded(entity: Entity) -> frozenset[str]:
    """Return what this entity should keep out of the recorder: its component's set, and its class's."""
    expected = type(entity)._entity_component_unrecorded_attributes
    if isinstance(entity, SpanEnergySensorBase):
        expected |= ENERGY_UNRECORDED
    if isinstance(entity, UNIT_COUNT_CLASSES):
        expected |= {"unit_count"}
    return expected | FIXED_BY_CLASS.get(type(entity), frozenset())


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_each_entity_hands_core_exactly_its_exclusions(hass: HomeAssistant) -> None:
    """Every entity, not only the classes named here: an exclusion nobody listed is one too many.

    The energy sensors keep theirs, a power sensor beside Current Power and Feed
    Through Power excludes only `voltage` and nothing of theirs, a control's
    component set (the select's `options`) stays excluded, and the sensor
    component's own `options` stays excluded everywhere.
    """
    entities = await _installed_entities(hass)

    for entity_id, entity in entities.items():
        state_info = _state(hass, entity_id).state_info
        assert state_info is not None, entity_id
        assert state_info["unrecorded_attributes"] == _expected_unrecorded(entity), entity_id

    classes = {type(entity) for entity in entities.values()}
    assert set(FIXED_BY_CLASS) <= classes
    assert SpanCircuitEnergySensor in classes


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_fixed_attributes_stay_on_the_entity_and_out_of_the_recorded_row(
    hass: HomeAssistant,
) -> None:
    """Each fixed attribute is on the UI state and absent from what the recorder stores."""
    entities = await _installed_entities(hass)
    shown: dict[type[Entity], set[str]] = {cls: set() for cls in FIXED_BY_CLASS}

    for entity_id, entity in entities.items():
        fixed = FIXED_BY_CLASS.get(type(entity))
        if fixed is None:
            continue
        state = _state(hass, entity_id)
        recorded = _recorded(state)
        on_entity = fixed & state.attributes.keys()
        shown[type(entity)] |= on_entity
        assert not on_entity & recorded.keys(), (entity_id, on_entity & recorded.keys())
        # Everything else the entity shows is still recorded.
        kept = state.attributes.keys() - fixed - SENSOR_COMPONENT - ALL_DOMAIN_EXCLUDE_ATTRS
        assert kept <= recorded.keys(), (entity_id, kept - recorded.keys())

    assert shown == {cls: set(fixed) for cls, fixed in FIXED_BY_CLASS.items()}


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_relay_state_amperage_and_the_grid_forming_device_are_still_recorded(
    hass: HomeAssistant,
) -> None:
    """The attributes that change at runtime are the history worth keeping."""
    entities = await _installed_entities(hass)

    amperages = [
        (entity_id, _state(hass, entity_id))
        for entity_id, entity in entities.items()
        if isinstance(entity, SpanPanelPowerSensor)
    ]
    assert {type(entities[entity_id]) for entity_id, _ in amperages} == {
        SpanPanelPowerSensor,
        SpanPanelCurrentPowerSensor,
        SpanPanelFeedthroughPowerSensor,
    }
    for entity_id, state in amperages:
        assert "amperage" in state.attributes, entity_id
        assert _recorded(state)["amperage"] == state.attributes["amperage"], entity_id

    relays = [
        (entity_id, _state(hass, entity_id))
        for entity_id, entity in entities.items()
        if isinstance(entity, SpanCircuitPowerSensor)
        and "relay_state" in _state(hass, entity_id).attributes
    ]
    assert relays
    for entity_id, state in relays:
        assert _recorded(state)["relay_state"] == state.attributes["relay_state"], entity_id

    forming = [
        _state(hass, entity_id)
        for entity_id, entity in entities.items()
        if isinstance(entity, SpanPanelPanelStatus)
        and "grid_forming_device" in _state(hass, entity_id).attributes
    ]
    assert len(forming) == 1
    assert (
        _recorded(forming[0])["grid_forming_device"] == forming[0].attributes["grid_forming_device"]
    )


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_energy_sensors_still_keep_their_exclusions_out(hass: HomeAssistant) -> None:
    """A circuit energy sensor shows `tabs` and `voltage` and the recorder still drops them."""
    entities = await _installed_entities(hass)
    shown: set[str] = set()

    for entity_id, entity in entities.items():
        if not isinstance(entity, SpanEnergySensorBase):
            continue
        state = _state(hass, entity_id)
        on_entity = ENERGY_UNRECORDED & state.attributes.keys()
        shown |= on_entity
        assert not on_entity & _recorded(state).keys(), entity_id

    assert {"tabs", "voltage"} <= shown
