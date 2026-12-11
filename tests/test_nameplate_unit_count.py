"""A battery's or an inverter's Nameplate Capacity carries the declared unit count as its `unit_count` attribute.

The panel states how many physical units stand behind a battery or an
inverter on the one connection that names it, a circuit's or the lugs', as
`connection/count`. The library reads that count onto the unit's record
(`unit_count`). The nameplate sensor reading that unit shows it as an
attribute, where it is valued: a count undeclared, declared and unpublished,
or read by no single connection is omitted, never 0 and never 1. A card
reading its units together has none, because the library sums no counts
across connections.

The attribute is a value, so it follows the count in place with no reload,
and it stays out of the recorder: a unit count changes only when units are
added or removed. There is no Units sensor.

The scenarios run the integration's real setup over replayed captures. The
counts, the second battery and its serial are synthetic. The unique ids are
literals, for the reason `test_pv_inverters` gives: they record what an
installation carries.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import json
from typing import Final

from homeassistant.components.recorder.db_schema import StateAttributes
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util.json import json_loads_object
import pytest

from custom_components.span_panel.id_builder import (
    build_bess_unique_id,
    build_bess_unit_unique_id,
    build_panel_unique_id,
    build_pv_inverter_unique_id,
)

from .captures_replay import (
    BESS_TYPE,
    CAPTURES,
    RetainedTree,
    capture,
    devices_of_type,
    panel_device_id,
    snapshot as snapshot_of,
    with_second_battery,
    without_topics,
)
from .replayed_panel import Panel, replayed_panels

DECLARED: Final = "main32_r202639"
"""Its battery, fed through the upstream lugs, and its inverter, fed by a circuit: both declare a count and publish none."""

COUNTED: Final = "r202645-g"
"""Publishes a count of 2 on the connection naming its battery."""

UNNAMED: Final = "main32_r202633"
"""No connection names its battery or its inverter, so neither has a count."""

UPSTREAM_PV: Final = "main32_r202639-upstream-pv"
"""Two inverters no circuit feeds, among circuits that each declare a count."""

UNIT_COUNT: Final = "unit_count"
"""The attribute's name."""

BATTERY_NAMEPLATE: Final = "nameplate_capacity"
"""The battery Nameplate Capacity's description key; the battery's unique-id builders carry its scope."""

PV_NAMEPLATE: Final = "pv_nameplate_capacity"
"""The PV Nameplate Capacity's description key, panel-scoped on the Solar card."""

PV_TYPE: Final = "energy.ebus.device.pv"

SECOND_SERIAL: Final = "aa000000000003zz"
"""A synthetic serial for a second battery."""

NAMING: Final = ("connection/feeds-device-id", "connection/fed-by-device-id")
"""The two values by which a circuit or the lugs name the unit their connection counts."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


# ---------------------------------------------------------------------------
# Trees
# ---------------------------------------------------------------------------


def _connection_properties(parsed: Mapping[str, object]) -> dict[str, object] | None:
    nodes = parsed.get("nodes")
    connection = nodes.get("connection") if isinstance(nodes, dict) else None
    properties = connection.get("properties") if isinstance(connection, dict) else None
    return properties if isinstance(properties, dict) else None


def without_count_declarations(tree: RetainedTree) -> RetainedTree:
    """`tree` with no connection declaring or publishing `connection/count`."""
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    for topics in result.values():
        parsed: dict[str, object] = json.loads(topics["$description"])
        properties = _connection_properties(parsed)
        if properties is not None and properties.pop("count", None) is not None:
            topics["$description"] = json.dumps(parsed)
        topics.pop("connection/count", None)
    return result


def counting(tree: RetainedTree, unit: str, count: str | None) -> RetainedTree:
    """`tree` with the one connection naming `unit` publishing `count`, or publishing none where it is `None`.

    A value only: the connection already declares `count`, so the structure is
    unchanged.
    """
    (naming,) = [
        device_id
        for device_id, topics in tree.items()
        if any(topics.get(topic) == unit for topic in NAMING)
    ]
    properties = _connection_properties(json.loads(tree[naming]["$description"]))
    assert properties is not None and "count" in properties, f"{naming} declares no count"
    result = {other: dict(topics) for other, topics in tree.items()}
    if count is None:
        result[naming].pop("connection/count", None)
    else:
        result[naming]["connection/count"] = count
    return result


def feeding(
    tree: RetainedTree, circuit_id: str, device_id: str, device_type: str, count: str | None
) -> RetainedTree:
    """`tree` with `circuit_id` feeding `device_id`, publishing `count` on its connection where one is given.

    Through the `connection/feeds-device-*` and `connection/count` properties
    every hosted circuit of these captures already declares.
    """
    properties = _connection_properties(json.loads(tree[circuit_id]["$description"]))
    assert properties is not None and "count" in properties, f"{circuit_id} declares no count"
    result = {other: dict(topics) for other, topics in tree.items()}
    result[circuit_id]["connection/feeds-device-id"] = device_id
    result[circuit_id]["connection/feeds-device-status"] = "OK"
    result[circuit_id]["connection/feeds-device-type"] = device_type
    if count is not None:
        result[circuit_id]["connection/count"] = count
    return result


def hosted_circuits_by_space(tree: RetainedTree) -> list[str]:
    replayed = snapshot_of(tree)
    return sorted(
        (cid for cid, circuit in replayed.circuits.items() if circuit.tabs),
        key=lambda cid: min(replayed.circuits[cid].tabs),
    )


def battery(tree: RetainedTree) -> str:
    """Return the capture's one battery's device id."""
    (device_id,) = devices_of_type(tree, BESS_TYPE)
    return device_id


def inverter(tree: RetainedTree) -> str:
    """Return the capture's one inverter's device id."""
    (device_id,) = devices_of_type(tree, PV_TYPE)
    return device_id


# ---------------------------------------------------------------------------
# Reading the installation
# ---------------------------------------------------------------------------


def state(hass: HomeAssistant, panel: Panel, unique_id: str) -> State:
    """Return the state of the sensor registered under `unique_id`."""
    found = hass.states.get(panel.entity_id("sensor", unique_id))
    assert found is not None, f"{unique_id} has no state"
    return found


def recorded(found: State) -> dict[str, object]:
    """Return the attributes the recorder stores for this state, by Core's own shredding."""
    event: Event[EventStateChangedData] = Event(
        EVENT_STATE_CHANGED,
        {"entity_id": found.entity_id, "old_state": None, "new_state": found},
    )
    return dict(json_loads_object(StateAttributes.shared_attrs_bytes_from_event(event, None)))


def assert_counts(hass: HomeAssistant, panel: Panel, unique_id: str, count: int) -> None:
    """Assert the sensor shows `count` as an int, and the recorder keeps it out of the row it stores."""
    found = state(hass, panel, unique_id)
    shown = found.attributes.get(UNIT_COUNT)
    assert shown == count and type(shown) is int, (unique_id, shown)
    assert found.state_info is not None
    assert UNIT_COUNT in found.state_info["unrecorded_attributes"]
    assert UNIT_COUNT not in recorded(found)


def assert_no_count(hass: HomeAssistant, panel: Panel, unique_id: str) -> None:
    """Assert the sensor exists and carries no count at all."""
    assert UNIT_COUNT not in state(hass, panel, unique_id).attributes, unique_id


def battery_nameplate(panel: Panel) -> str:
    return build_bess_unique_id(panel.serial, BATTERY_NAMEPLATE)


def solar_nameplate(panel: Panel) -> str:
    return build_panel_unique_id(panel.serial, PV_NAMEPLATE)


def units_entities(hass: HomeAssistant, panel: Panel) -> list[str]:
    """Every row of this entry that a Units sensor would have been."""
    return [
        entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), panel.entry.entry_id)
        if entity.translation_key == UNIT_COUNT or entity.unique_id.endswith(UNIT_COUNT)
    ]


# ---------------------------------------------------------------------------
# The battery card and the Solar card
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("name", "count"),
    [("r202645-g", 2), ("r202639-c", 1), ("r202639-d", 1), ("r202639-f", 1)],
)
async def test_the_battery_nameplate_carries_the_count_the_panel_publishes(
    hass: HomeAssistant, panels: Callable[..., Panel], name: str, count: int
) -> None:
    """Every capture that publishes a battery's count: the battery card's Nameplate Capacity shows it."""
    tree = capture(name).tree()
    panel = panels(tree)

    await panel.set_up(tree)

    assert_counts(hass, panel, battery_nameplate(panel), count)
    assert units_entities(hass, panel) == []


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_solar_nameplate_carries_its_inverters_count(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The circuit feeding the inverter the Solar card reads publishes 12: PV Nameplate Capacity shows it."""
    declared = capture(DECLARED).tree()
    tree = counting(declared, inverter(declared), "12")
    panel = panels(tree)

    await panel.set_up(tree)

    assert panel.runtime.pv_binding.mode == "inverter"
    assert_counts(hass, panel, solar_nameplate(panel), 12)
    assert_no_count(hass, panel, battery_nameplate(panel))
    assert units_entities(hass, panel) == []


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    "tree",
    [
        pytest.param(lambda: capture(DECLARED).tree(), id="declared-and-unpublished"),
        pytest.param(lambda: capture(UNNAMED).tree(), id="no-connection-names-the-unit"),
        pytest.param(
            lambda: without_count_declarations(capture(DECLARED).tree()),
            id="the-connection-declares-no-count",
        ),
    ],
)
async def test_no_count_without_a_published_one(
    hass: HomeAssistant, panels: Callable[..., Panel], tree: Callable[[], RetainedTree]
) -> None:
    """Unpublished, undeclared or unnamed: both nameplate sensors exist and carry no count, neither 0 nor 1."""
    built = tree()
    replayed = snapshot_of(built)
    assert replayed.battery.unit_count is None
    assert all(pv.unit_count is None for pv in replayed.pv_inverters.values())
    panel = panels(built)

    await panel.set_up(built)

    assert_no_count(hass, panel, battery_nameplate(panel))
    assert_no_count(hass, panel, solar_nameplate(panel))
    assert units_entities(hass, panel) == []


# ---------------------------------------------------------------------------
# A battery's and an inverter's own card
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_second_batterys_own_card_shows_its_own_count(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A second battery, fed by a circuit counting 3, shows 3 on its own card; the battery card keeps its own.

    The panel first served one battery, so the battery card is bound to it,
    and its count is declared and unpublished: none there.
    """
    one = capture(DECLARED).tree()
    second = f"{panel_device_id(one)}-{SECOND_SERIAL}"
    two = feeding(
        with_second_battery(one, device_id=second, serial=SECOND_SERIAL),
        hosted_circuits_by_space(one)[0],
        second,
        BESS_TYPE,
        "3",
    )
    assert snapshot_of(two).batteries[SECOND_SERIAL].unit_count == 3
    panel = panels(one)
    await panel.set_up(one)

    await panel.restart_on(two)

    assert_counts(
        hass, panel, build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, BATTERY_NAMEPLATE), 3
    )
    assert_no_count(hass, panel, battery_nameplate(panel))
    assert units_entities(hass, panel) == []


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_each_inverter_card_shows_its_own_count_and_the_solar_card_none(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Two inverters, each fed by a circuit declaring a count: one publishes 4, the other none.

    The first setup sees both at once, so the Solar card reads them together
    and has no count to show.
    """
    tree = capture(UPSTREAM_PV).tree()
    first_circuit, second_circuit = hosted_circuits_by_space(tree)[:2]
    first_pv, second_pv = devices_of_type(tree, PV_TYPE)
    fed = feeding(
        feeding(tree, first_circuit, first_pv, PV_TYPE, "4"),
        second_circuit,
        second_pv,
        PV_TYPE,
        None,
    )
    assert set(snapshot_of(fed).pv_inverters) == {first_circuit, second_circuit}
    panel = panels(fed)

    await panel.set_up(fed)

    assert panel.runtime.pv_binding.mode == "unbound"
    assert_counts(
        hass, panel, build_pv_inverter_unique_id(panel.serial, first_circuit, PV_NAMEPLATE), 4
    )
    assert_no_count(
        hass, panel, build_pv_inverter_unique_id(panel.serial, second_circuit, PV_NAMEPLATE)
    )
    assert_no_count(hass, panel, solar_nameplate(panel))
    assert units_entities(hass, panel) == []


# ---------------------------------------------------------------------------
# In place, with no reload
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_count_follows_the_panel_in_place(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Published, changed and withdrawn: the attribute follows each push, and nothing reloads.

    The fresh install's one reload is its first update's, which names the
    circuit devices after their circuits.
    """
    tree = capture(DECLARED).tree()
    unit = battery(tree)
    panel = panels(tree)
    await panel.set_up(tree)
    assert len(panel.clients) == 2
    nameplate = battery_nameplate(panel)
    assert_no_count(hass, panel, nameplate)

    await panel.push(counting(tree, unit, "2"))
    assert_counts(hass, panel, nameplate, 2)

    await panel.push(counting(tree, unit, "3"))
    assert_counts(hass, panel, nameplate, 3)

    await panel.push(counting(tree, unit, None))
    assert_no_count(hass, panel, nameplate)

    assert len(panel.clients) == 2, "a count is a value: no push reloads"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_connection_that_starts_naming_the_battery_shows_its_count_in_place(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The lugs publish a count from the start and name the battery later, by value: the count appears, no reload."""
    tree = capture(DECLARED).tree()
    unit = battery(tree)
    counted = counting(tree, unit, "2")
    (lugs,) = [
        device_id
        for device_id, topics in counted.items()
        if topics.get("connection/fed-by-device-id") == unit
    ]
    unnamed = without_topics(
        counted,
        lugs,
        "connection/fed-by-device-id",
        "connection/fed-by-device-status",
        "connection/fed-by-device-type",
    )
    assert snapshot_of(unnamed).structure_fingerprint == snapshot_of(counted).structure_fingerprint
    assert snapshot_of(unnamed).battery.unit_count is None
    panel = panels(unnamed)
    await panel.set_up(unnamed)
    assert len(panel.clients) == 2
    assert_no_count(hass, panel, battery_nameplate(panel))

    await panel.push(counted)

    assert_counts(hass, panel, battery_nameplate(panel), 2)
    assert len(panel.clients) == 2


async def test_a_single_battery_install_and_a_restart_reload_nothing_of_their_own(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """One battery whose count is published: the install's name-sync reload, then a restart, and no other."""
    tree = capture(COUNTED).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    assert len(panel.clients) == 2

    await panel.push(tree)
    assert len(panel.clients) == 2

    await panel.restart_on(tree)
    await panel.push(tree)
    assert len(panel.clients) == 3


# ---------------------------------------------------------------------------
# No Units sensor
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("name", [c.name for c in CAPTURES])
async def test_no_capture_has_a_units_sensor(
    hass: HomeAssistant, panels: Callable[..., Panel], name: str
) -> None:
    """Whatever the panel declares or publishes, no Units entity is registered."""
    tree = capture(name).tree()
    panel = panels(tree)

    await panel.set_up(tree)

    assert units_entities(hass, panel) == []
