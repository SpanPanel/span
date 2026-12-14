"""A circuit's published facts reach its sensors and the topology, and its voltage follows its poles.

A circuit publishes what kinds of load it serves (`info/tags`), where in the
home they are (`info/locations`), whether it serves a single load
(`info/dedicated`), how many poles its breaker has (`breaker/poles`) and
whether the enclosure hosts it or only measures it
(`connection/connection-point`). Each is an attribute of the circuit's power
sensor where the panel publishes it and absent where it does not, never an
empty list or `False` standing in for a fact the panel never stated; the
topology carries all five on every circuit, `null` where unpublished.

The voltage attribute falls back from the declared nominal voltage to the pole
count, which is what its docstring always said, rather than to the number of
spaces. On every capture the two counts agree, so no voltage attribute moves;
the first test holds every circuit of every capture to that.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.typing import WebSocketGenerator
from span_panel_api import SpanCircuitSnapshot

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.helpers import construct_voltage_attribute
from custom_components.span_panel.id_builder import build_circuit_unique_id

from .captures_replay import CAPTURES, Capture, snapshot
from .factories import SpanCircuitSnapshotFactory
from .replayed_panel import install_replay
from .test_expected_entities import _topology

FACTS: Final = ("tags", "locations", "dedicated", "poles", "connection_point")
"""The circuit facts, by the name each carries as an attribute and in the topology."""

CAPTURE_IDS: Final = [captured.name for captured in CAPTURES]


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


def _by_space_count(circuit: SpanCircuitSnapshot) -> float | None:
    """Return what the voltage attribute answered before it read the pole count.

    The declared nominal voltage, else 120 for a circuit in one space, 240 for
    one in two, and None otherwise.
    """
    if circuit.nominal_voltage_v is not None:
        return circuit.nominal_voltage_v
    if not circuit.tabs:
        return None
    return {1: 120, 2: 240}.get(len(circuit.tabs))


def _presented(value: object) -> object:
    """Return a fact as an attribute or the topology presents it: a tuple as a list, else as it is."""
    return list(value) if isinstance(value, tuple) else value


@pytest.mark.parametrize("captured", CAPTURES, ids=CAPTURE_IDS)
def test_the_voltage_attribute_is_unchanged_on_every_capture(captured: Capture) -> None:
    circuits = snapshot(captured.tree()).circuits
    assert circuits

    for circuit_id, circuit in circuits.items():
        assert construct_voltage_attribute(circuit) == _by_space_count(circuit), circuit_id


@pytest.mark.parametrize(("poles", "volts"), [(1, 120), (2, 240), (3, None), (None, None)])
def test_without_a_nominal_voltage_the_poles_decide(poles: int | None, volts: int | None) -> None:
    """One space throughout, so a rule that counted spaces would answer 120 every time."""
    circuit = replace(SpanCircuitSnapshotFactory.create(tabs=[5]), poles=poles)

    assert circuit.nominal_voltage_v is None
    assert construct_voltage_attribute(circuit) == volts


def test_the_captures_hold_every_fact_both_published_and_unpublished() -> None:
    """Without both on some capture, the two attribute tests below would hold vacuously."""
    circuits = [
        circuit for captured in CAPTURES for circuit in snapshot(captured.tree()).circuits.values()
    ]

    for fact in FACTS:
        values = [getattr(circuit, fact) for circuit in circuits]
        assert any(value is not None for value in values), fact
        assert any(value is None for value in values), fact
    # A published `False` is a fact of its own, and has to read as one.
    assert any(circuit.dedicated is False for circuit in circuits)
    assert {circuit.connection_point for circuit in circuits} >= {"BRANCH", "MONITORED"}


async def _power_sensor_attributes(
    hass: HomeAssistant, captured: Capture
) -> list[tuple[str, SpanCircuitSnapshot, dict[str, object]]]:
    """Install the capture; answer each circuit with its power sensor's state attributes."""
    tree = captured.tree()
    replayed = snapshot(tree)
    entry = await install_replay(hass, tree, captured.name)
    registry = er.async_get(hass)
    found: list[tuple[str, SpanCircuitSnapshot, dict[str, object]]] = []
    for circuit_id, circuit in replayed.circuits.items():
        unique_id = build_circuit_unique_id(str(entry.unique_id), circuit_id, "instantPowerW")
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        assert entity_id is not None, circuit_id
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        found.append((circuit_id, circuit, dict(state.attributes)))
    assert found
    return found


@pytest.mark.parametrize("captured", CAPTURES, ids=CAPTURE_IDS)
async def test_circuit_sensors_carry_each_published_circuit_fact(
    hass: HomeAssistant, captured: Capture
) -> None:
    for circuit_id, circuit, attributes in await _power_sensor_attributes(hass, captured):
        for fact in FACTS:
            value = getattr(circuit, fact)
            if value is not None:
                assert attributes[fact] == _presented(value), (circuit_id, fact)


@pytest.mark.parametrize("captured", CAPTURES, ids=CAPTURE_IDS)
async def test_an_unpublished_circuit_fact_is_omitted_not_empty(
    hass: HomeAssistant, captured: Capture
) -> None:
    for circuit_id, circuit, attributes in await _power_sensor_attributes(hass, captured):
        for fact in FACTS:
            if getattr(circuit, fact) is None:
                assert fact not in attributes, (circuit_id, fact, attributes.get(fact))


@pytest.mark.parametrize("captured", CAPTURES, ids=CAPTURE_IDS)
async def test_the_topology_carries_each_circuit_fact_or_null(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, captured: Capture
) -> None:
    tree = captured.tree()
    replayed = snapshot(tree)
    entry = await install_replay(hass, tree, captured.name)
    topology = await _topology(hass, hass_ws_client, entry)
    assert isinstance(topology, dict)
    records = topology["circuits"]
    assert isinstance(records, dict) and records

    for circuit_id, record in records.items():
        circuit = replayed.circuits[circuit_id]
        for fact in FACTS:
            assert fact in record, (circuit_id, fact)
            assert record[fact] == _presented(getattr(circuit, fact)), (circuit_id, fact)
