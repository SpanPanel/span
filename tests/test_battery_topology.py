"""The topology's `battery` block names the battery's own power, so the card's tile never picks it by name.

`power_entity_id` is the battery card's row that reads the battery alone
(`bess_binding.battery_card_power_unique_ids`), the first registered and
enabled of: Meter Power where the battery values its own meter; Battery Power
where the card reads the circuit that feeds the battery. Otherwise null,
because the card's only power row then reads the site's battery flow, which
`site_power_entity_id` already names, or because each row there is disabled.

The shape of every record a topology fixture carries is checked against the
TypedDicts the command builds it from, so a field added to one and not the
other fails here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import json
from pathlib import Path
from typing import Final, NotRequired, get_origin, get_type_hints

from annotationlib import Format
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.span_panel.battery_topology import BatteryTopology
from custom_components.span_panel.bess_binding import (
    battery_card_feed,
    battery_card_power_unique_ids,
)
from custom_components.span_panel.id_builder import build_bess_unique_id, build_panel_unique_id
from custom_components.span_panel.sensor_definitions import (
    BATTERY_POWER_FLOW_SENSOR,
    BATTERY_POWER_SENSOR,
    BESS_METER_POWER_SENSOR,
)
from custom_components.span_panel.solar_topology import SolarTopology
from custom_components.span_panel.websocket import SubDeviceRecord

from .captures_replay import BESS_TYPE, RetainedTree, capture, devices_of_type, snapshot
from .factories import bess_binding_for
from .replayed_panel import Panel, replayed_panels
from .test_bess_binding import one_battery

FIXTURES: Final = Path(__file__).parent / "fixtures"
TOPOLOGY: Final = FIXTURES / "topology"
EXPECTED_ENTITIES: Final = FIXTURES / "expected_entities"

FED_BATTERY: Final = "r202639-c"
"""A battery a circuit feeds, valuing its own meter."""

METER_TOPIC: Final = "meter/active-power"


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a replayed setup."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def _object(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return {str(key): item for key, item in value.items()}


def _load(path: Path) -> dict[str, object]:
    return _object(json.loads(path.read_text(encoding="utf-8")))


def _stems() -> list[str]:
    return sorted(path.stem for path in TOPOLOGY.glob("*.json"))


def _keys(typed: type) -> tuple[frozenset[str], frozenset[str]]:
    """Return a TypedDict's required and optional keys, read from its annotations.

    `__required_keys__` cannot be trusted under `from __future__ import
    annotations`, which leaves `NotRequired` a string the class never sees, so
    the hints are resolved and the qualifier read from them.
    """
    hints = get_type_hints(typed, include_extras=True, format=Format.FORWARDREF)
    optional = frozenset(key for key, hint in hints.items() if get_origin(hint) is NotRequired)
    return frozenset(hints) - optional, optional


def _assert_shape(record: Mapping[str, object], typed: type, where: str) -> None:
    required, optional = _keys(typed)
    assert required <= set(record), (where, sorted(required - set(record)))
    assert set(record) <= required | optional, (where, sorted(set(record) - required - optional))


def _without_battery_meter(tree: RetainedTree) -> RetainedTree:
    """Return the tree with its one battery's meter valuing no power."""
    result = {device: dict(topics) for device, topics in tree.items()}
    (battery,) = devices_of_type(tree, BESS_TYPE)
    result[battery].pop(METER_TOPIC)
    return result


async def _battery_block(
    hass: HomeAssistant, panel: Panel, hass_ws_client: WebSocketGenerator
) -> dict[str, object]:
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "span_panel/panel_topology", "device_id": panel.runtime.panel_device_id}
    )
    response = await client.receive_json()
    assert response["success"], response
    (block,) = (
        record["battery"]
        for record in response["result"]["sub_devices"].values()
        if "battery" in record
    )
    return _object(block)


# ---------- shape ----------


@pytest.mark.parametrize("stem", _stems())
def test_every_sub_device_record_has_the_shape_its_typed_dicts_declare(stem: str) -> None:
    for device_id, value in _object(_load(TOPOLOGY / f"{stem}.json")["sub_devices"]).items():
        record = _object(value)
        _assert_shape(record, SubDeviceRecord, f"{stem} {device_id}")
        if "solar" in record:
            _assert_shape(_object(record["solar"]), SolarTopology, f"{stem} {device_id} solar")
        if "battery" in record:
            _assert_shape(
                _object(record["battery"]), BatteryTopology, f"{stem} {device_id} battery"
            )


def test_the_battery_block_declares_its_own_power_and_the_site_s() -> None:
    assert _keys(BatteryTopology) == (
        frozenset({"power_entity_id", "site_power_entity_id"}),
        frozenset(),
    )


@pytest.mark.parametrize("stem", _stems())
def test_every_captured_battery_block_names_the_card_s_own_reading(stem: str) -> None:
    """On every capture, the first of `battery_card_power_unique_ids` the capture registers, by its entity id; every row there is enabled."""
    topology = _load(TOPOLOGY / f"{stem}.json")
    entities = _object(_load(EXPECTED_ENTITIES / f"{stem}.json")["entities"])
    serial = str(topology["serial"])
    candidates = (
        build_bess_unique_id(serial, BESS_METER_POWER_SENSOR.key),
        build_panel_unique_id(serial, BATTERY_POWER_SENSOR.key),
    )
    for value in _object(topology["sub_devices"]).values():
        record = _object(value)
        if "battery" not in record:
            continue
        power = _object(record["battery"])["power_entity_id"]
        if power is None:
            assert candidates[0] not in entities
            continue
        (unique_id,) = (
            uid for uid, entity in entities.items() if _object(entity)["entity_id"] == power
        )
        assert unique_id in candidates
        assert power != _object(record["battery"])["site_power_entity_id"]


def test_the_captures_cover_a_named_reading_and_none() -> None:
    """The property above would pass vacuously without a block of each kind; the feed case is derived below."""
    named: set[bool] = set()
    for stem in _stems():
        for value in _object(_load(TOPOLOGY / f"{stem}.json")["sub_devices"]).values():
            record = _object(value)
            if "battery" in record:
                named.add(_object(record["battery"])["power_entity_id"] is not None)
    assert named == {True, False}


# ---------- the three cases, live ----------


async def test_a_battery_valuing_its_own_meter_heads_with_meter_power(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    """Meter Power, even where a circuit feeds the battery and Battery Power reads that circuit too."""
    tree = capture(FED_BATTERY).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) is not None, "premise"

    block = await _battery_block(hass, panel, hass_ws_client)

    assert block == {
        "power_entity_id": panel.entity_id(
            "sensor", build_bess_unique_id(panel.serial, BESS_METER_POWER_SENSOR.key)
        ),
        "site_power_entity_id": panel.entity_id(
            "sensor", build_panel_unique_id(panel.serial, BATTERY_POWER_FLOW_SENSOR.key)
        ),
    }


async def test_a_fed_battery_with_no_meter_heads_with_battery_power(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    """Battery Power, which then reads the battery's feeding circuit."""
    tree = _without_battery_meter(capture(FED_BATTERY).tree())
    panel = panels(tree)
    await panel.set_up(tree)
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) is not None, "premise"
    assert panel.snapshot.battery.power_w is None, "premise"

    block = await _battery_block(hass, panel, hass_ws_client)

    assert block["power_entity_id"] == panel.entity_id(
        "sensor", build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key)
    )
    assert block["power_entity_id"] != block["site_power_entity_id"]


async def test_a_battery_with_neither_heads_with_nothing_of_its_own(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    """Null: Battery Power then reads the site's battery flow, the total the block names already."""
    tree = _without_battery_meter(one_battery())
    panel = panels(tree)
    await panel.set_up(tree)
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) is None, "premise"

    block = await _battery_block(hass, panel, hass_ws_client)

    assert block["power_entity_id"] is None
    assert block["site_power_entity_id"] is not None


async def _disable(hass: HomeAssistant, panel: Panel, *unique_ids: str) -> None:
    registry = er.async_get(hass)
    for unique_id in unique_ids:
        registry.async_update_entity(
            panel.entity_id("sensor", unique_id), disabled_by=er.RegistryEntryDisabler.USER
        )
    await hass.async_block_till_done()


async def test_a_disabled_meter_power_gives_way_to_a_fed_battery_power(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    """A disabled row has no state to head a tile with, so the next candidate is named: the Battery Power reading the battery's circuit."""
    tree = capture(FED_BATTERY).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    meter = build_bess_unique_id(panel.serial, BESS_METER_POWER_SENSOR.key)
    battery_power = build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key)
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) is not None, "premise"

    await _disable(hass, panel, meter)

    block = await _battery_block(hass, panel, hass_ws_client)
    assert block["power_entity_id"] == panel.entity_id("sensor", battery_power)


async def test_a_battery_whose_own_rows_are_all_disabled_heads_with_nothing_of_its_own(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    """A disabled fed Battery Power, alone or after a disabled Meter Power, leaves null: never a disabled row, never the site total."""
    metered = capture(FED_BATTERY).tree()
    unmetered = _without_battery_meter(metered)
    panel = panels(unmetered)
    await panel.set_up(unmetered)
    meter = build_bess_unique_id(panel.serial, BESS_METER_POWER_SENSOR.key)
    battery_power = build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key)

    await _disable(hass, panel, battery_power)
    alone = await _battery_block(hass, panel, hass_ws_client)

    await panel.restart_on(metered)
    await _disable(hass, panel, meter)
    both = await _battery_block(hass, panel, hass_ws_client)

    assert alone["power_entity_id"] is None
    assert both["power_entity_id"] is None
    assert both["site_power_entity_id"] is not None


def test_the_choice_reads_the_battery_the_card_reads() -> None:
    """Meter first, then the feed, then nothing: the same function the topology asks."""
    fed = snapshot(capture(FED_BATTERY).tree())
    unmetered = snapshot(_without_battery_meter(capture(FED_BATTERY).tree()))
    neither = snapshot(_without_battery_meter(one_battery()))
    serial = "nt-0000-synth"
    meter = build_bess_unique_id(serial, BESS_METER_POWER_SENSOR.key)
    battery_power = build_panel_unique_id(serial, BATTERY_POWER_SENSOR.key)
    assert battery_card_power_unique_ids(serial, bess_binding_for(fed), fed) == (
        meter,
        battery_power,
    )
    assert battery_card_power_unique_ids(serial, bess_binding_for(unmetered), unmetered) == (
        battery_power,
    )
    assert battery_card_power_unique_ids(serial, bess_binding_for(neither), neither) == ()
