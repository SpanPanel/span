"""A battery or solar device carries a Units sensor where the connection naming its unit declares a count.

The panel states how many physical units stand behind a battery or an
inverter on the one connection that names it, a circuit's or the lugs',
as `connection/count`. The library reads that count onto the unit's record
(`unit_count`), and says whether the connection declares one at all
(`unit_count_declared`). The sensor is created from the declaration, never
from the value: a count declared and not published reads unknown, never 0,
and a unit no counting connection names has no sensor.

Each card reads the unit its other entities read: the battery card and the
Solar card the unit their binding names, every other battery's and
inverter's card its own. A card reading its units together has no count to
show: the library sums no counts across connections.

The scenarios run the integration's real setup over replayed captures. The
units, counts and serial the derived trees add are synthetic. The unique ids
are literals, for the reason `test_pv_inverters` gives: they record what an
installation carries.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import json
from typing import Final

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest

from custom_components.span_panel import pv_binding
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.id_builder import (
    build_bess_unique_id,
    build_bess_unit_unique_id,
    build_panel_unique_id,
    build_pv_inverter_unique_id,
)
from custom_components.span_panel.util import (
    bess_device_identifier,
    bess_unit_device_identifier,
    pv_device_identifier,
    pv_inverter_device_identifier,
)

from .captures_replay import (
    BESS_TYPE,
    RetainedTree,
    capture,
    devices_of_type,
    panel_device_id,
    snapshot as snapshot_of,
    with_second_battery,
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

BATTERY_UNITS: Final = "unit_count"
"""The description key on a battery's card, whose unique-id builders carry the battery scope."""

PV_UNITS: Final = "pv_unit_count"
"""The description key on a solar card, prefixed as the PV metadata keys are: the Solar card's ids are panel-scoped."""

PV_TYPE: Final = "energy.ebus.device.pv"

SECOND_SERIAL: Final = "aa000000000003zz"
"""A synthetic serial for a second battery."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def battery_units(panel: Panel) -> str:
    return build_bess_unique_id(panel.serial, BATTERY_UNITS)


def solar_units(panel: Panel) -> str:
    return build_panel_unique_id(panel.serial, PV_UNITS)


def registered(hass: HomeAssistant, unique_id: str) -> er.RegistryEntry | None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    return None if entity_id is None else registry.async_get(entity_id)


def device_of(hass: HomeAssistant, panel: Panel, identifier: str) -> dr.DeviceEntry:
    found = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, identifier), panel.entry.entry_id
    )
    assert found is not None, f"no device {identifier}"
    return found


def enabled(hass: HomeAssistant, panel: Panel, unique_id: str) -> str:
    """Have the sensor enabled before the next setup, as a user who turned it on has it; return its entity id."""
    registry = er.async_get(hass)
    entity = registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=panel.entry)
    if entity.disabled_by is not None:
        registry.async_update_entity(entity.entity_id, disabled_by=None)
    return entity.entity_id


def state_of(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state.state


def assert_a_units_sensor(
    hass: HomeAssistant, panel: Panel, unique_id: str, card_identifier: str
) -> None:
    """Assert the sensor is registered on the card, diagnostic, unitless and off by default."""
    entity = registered(hass, unique_id)
    assert entity is not None, f"no Units sensor {unique_id}"
    assert entity.device_id == device_of(hass, panel, card_identifier).id
    assert entity.translation_key == "unit_count"
    assert entity.original_name == "Units"
    assert entity.entity_category is EntityCategory.DIAGNOSTIC
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entity.unit_of_measurement is None
    assert entity.original_device_class is None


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


def feeding(
    tree: RetainedTree, circuit_id: str, device_id: str, device_type: str, count: str | None
) -> RetainedTree:
    """`tree` with `circuit_id` feeding `device_id`, publishing `count` on its connection where one is given.

    Through the `connection/feeds-device-*` and `connection/count` properties
    every hosted circuit of these captures already declares.
    """
    parsed: dict[str, object] = json.loads(tree[circuit_id]["$description"])
    properties = _connection_properties(parsed)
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


# ---------------------------------------------------------------------------
# The battery card
# ---------------------------------------------------------------------------


async def test_a_battery_whose_connection_declares_count_has_a_disabled_units_sensor(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The lugs naming the battery declare a count, so the battery card carries Units, off by default."""
    tree = capture(DECLARED).tree()
    panel = panels(tree)

    await panel.set_up(tree)

    assert_a_units_sensor(hass, panel, battery_units(panel), bess_device_identifier(panel.serial))


async def test_units_reads_the_declared_count(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Enabled, it reads the count the panel publishes on the connection naming the battery."""
    tree = capture(COUNTED).tree()
    panel = panels(tree)
    entity_id = enabled(
        hass, panel, build_bess_unique_id(snapshot_of(tree).serial_number, BATTERY_UNITS)
    )

    await panel.set_up(tree)

    assert state_of(hass, entity_id) == "2.0"


async def test_units_reads_unknown_when_declared_but_unvalued(
    hass: HomeAssistant, panels: Callable[..., Panel], caplog: pytest.LogCaptureFixture
) -> None:
    """A count declared and never published reads unknown, never 0, on the battery and the Solar card alike."""
    tree = capture(DECLARED).tree()
    panel = panels(tree)
    serial = snapshot_of(tree).serial_number
    battery = enabled(hass, panel, build_bess_unique_id(serial, BATTERY_UNITS))
    solar = enabled(hass, panel, build_panel_unique_id(serial, PV_UNITS))

    await panel.set_up(tree)

    assert state_of(hass, battery) == "unknown"
    assert state_of(hass, solar) == "unknown"
    assert "non-numeric value" not in caplog.text, "unknown was written as a string Core rejects"


@pytest.mark.parametrize(
    "tree",
    [
        pytest.param(lambda: capture(UNNAMED).tree(), id="no-connection-names-the-unit"),
        pytest.param(
            lambda: without_count_declarations(capture(DECLARED).tree()),
            id="the-connection-declares-no-count",
        ),
    ],
)
async def test_no_units_sensor_without_a_declaring_connection(
    hass: HomeAssistant, panels: Callable[..., Panel], tree: Callable[[], RetainedTree]
) -> None:
    """No count declared for the unit, no sensor: neither on the battery card nor on the Solar card."""
    built = tree()
    replayed = snapshot_of(built)
    assert replayed.battery.present and replayed.pv_inverters, (
        "the tree has a battery and an inverter"
    )
    assert replayed.battery.unit_count_declared is not True
    assert all(
        inverter.unit_count_declared is not True for inverter in replayed.pv_inverters.values()
    )
    panel = panels(built)

    await panel.set_up(built)

    assert registered(hass, battery_units(panel)) is None
    assert registered(hass, solar_units(panel)) is None
    device_of(hass, panel, bess_device_identifier(panel.serial))
    device_of(hass, panel, pv_device_identifier(panel.serial))


# ---------------------------------------------------------------------------
# The Solar card
# ---------------------------------------------------------------------------


async def test_the_solar_card_has_units_where_its_inverter_circuit_declares_count(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The circuit feeding the inverter the Solar card reads declares a count, so the card carries Units."""
    tree = capture(DECLARED).tree()
    panel = panels(tree)

    await panel.set_up(tree)

    assert panel.runtime.pv_binding.mode == "inverter"
    assert_a_units_sensor(hass, panel, solar_units(panel), pv_device_identifier(panel.serial))


def test_the_pv_card_entities_are_unchanged() -> None:
    """What decides that an inverter already holds a card of its own is what it was before the Units sensor."""
    assert pv_binding._CARD_ENTITIES == (
        ("sensor", "pv_vendor"),
        ("sensor", "pv_product"),
        ("sensor", "pv_nameplate_capacity"),
        ("binary_sensor", "pv_panel_link"),
    )


# ---------------------------------------------------------------------------
# A battery's and an inverter's own card
# ---------------------------------------------------------------------------


async def test_a_second_batterys_own_card_reads_its_own_count(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A second battery, fed by a circuit counting 3 units, shows 3 on its own card; the battery card keeps its own.

    The panel first served one battery, so the battery card is bound to it,
    and its Units still reads that battery's declared, unpublished count.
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
    own = enabled(
        hass, panel, build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, BATTERY_UNITS)
    )
    legacy = enabled(hass, panel, battery_units(panel))

    await panel.restart_on(two)

    entity = registered(hass, build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, BATTERY_UNITS))
    assert entity is not None
    assert (
        entity.device_id
        == device_of(hass, panel, bess_unit_device_identifier(panel.serial, SECOND_SERIAL)).id
    )
    assert entity.translation_key == "unit_count"
    assert entity.entity_category is EntityCategory.DIAGNOSTIC
    assert state_of(hass, own) == "3.0"
    assert state_of(hass, legacy) == "unknown"


async def test_an_own_battery_card_without_a_counting_connection_has_no_units(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A second battery no connection names gets its card and no Units sensor."""
    one = capture(DECLARED).tree()
    second = f"{panel_device_id(one)}-{SECOND_SERIAL}"
    two = with_second_battery(one, device_id=second, serial=SECOND_SERIAL)
    panel = panels(one)
    await panel.set_up(one)

    await panel.restart_on(two)

    device_of(hass, panel, bess_unit_device_identifier(panel.serial, SECOND_SERIAL))
    assert (
        registered(hass, build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, BATTERY_UNITS))
        is None
    )
    assert registered(hass, battery_units(panel)) is not None


async def test_each_inverter_card_reads_its_own_count_and_the_solar_card_none(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Two inverters, each fed by a circuit declaring a count: each card shows its own.

    The first setup sees both at once, so the Solar card reads them together
    and has no count to show: no Units there. One circuit publishes 4, the
    other none, which reads unknown.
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
    serial = snapshot_of(fed).serial_number
    counted = enabled(hass, panel, build_pv_inverter_unique_id(serial, first_circuit, PV_UNITS))
    unvalued = enabled(hass, panel, build_pv_inverter_unique_id(serial, second_circuit, PV_UNITS))

    await panel.set_up(fed)

    assert panel.runtime.pv_binding.mode == "unbound"
    for circuit_id in (first_circuit, second_circuit):
        entity = registered(hass, build_pv_inverter_unique_id(serial, circuit_id, PV_UNITS))
        assert entity is not None
        assert (
            entity.device_id
            == device_of(hass, panel, pv_inverter_device_identifier(panel.serial, circuit_id)).id
        )
        assert entity.translation_key == "unit_count"
    assert state_of(hass, counted) == "4.0"
    assert state_of(hass, unvalued) == "unknown"
    assert registered(hass, solar_units(panel)) is None


async def test_an_inverter_card_without_a_counting_connection_has_no_units(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The capture as published: two inverters no circuit feeds, each with a card and no Units sensor."""
    tree = capture(UPSTREAM_PV).tree()
    panel = panels(tree)

    await panel.set_up(tree)

    keys = set(panel.snapshot.pv_inverters)
    assert len(keys) == 2
    for key in keys:
        device_of(hass, panel, pv_inverter_device_identifier(panel.serial, key))
        assert registered(hass, build_pv_inverter_unique_id(panel.serial, key, PV_UNITS)) is None
    assert registered(hass, solar_units(panel)) is None


async def test_the_migration_builds_every_id_an_inverter_card_carries(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """`inverter_card_unique_ids` is every id an inverter's own card carries, its Units included.

    The set the device-id migration re-keys an inverter's card by. A Units
    sensor left out of it would stay under its circuit's old id while a new
    one is created under the new id. Disabled entities count: the Units sensor
    is off by default and still registered.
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
    panel = panels(fed)

    await panel.set_up(fed)

    registry = er.async_get(hass)
    for key in (first_circuit, second_circuit):
        card = device_of(hass, panel, pv_inverter_device_identifier(panel.serial, key))
        on_card = {
            entity.unique_id: entity.domain
            for entity in er.async_entries_for_device(registry, card.id, True)
        }
        built = pv_binding.inverter_card_unique_ids(panel.serial, key)
        assert set(on_card) == set(built.values())
        assert {
            (on_card[unique_id], description_key)
            for (_d, description_key), unique_id in built.items()
        } == set(built)
