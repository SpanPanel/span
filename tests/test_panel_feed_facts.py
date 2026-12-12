"""What the panel says about its feed reaches the panel's sensors, and monitoring keeps its limit.

The upstream lugs declare the utility service rating (`connection/service-rating`)
and the class of the device feeding them (`connection/fed-by-device-type`); the
downstream lugs declare what the feedthrough feeds (`connection/feeds-role`);
the enclosure declares its data model version (`info/data-model-version`).

Each is an attribute of a sensor that already exists, omitted where the panel
has not published it: `service_rating` and `fed_by_device_type` on the grid
power sensor (Current Power) beside `at_service_entrance`, `feeds_role` on the
feedthrough power sensor, and `data_model_version` on the software version
sensor beside `panel_size`. There is no Service Rating sensor. The service
rating is a value, so the attribute follows it in place with no reload, and an
unknown rating is omitted rather than shown as 0.

Two ratings must stay apart. The mains limit current monitoring judges the
mains against, `package_ratings.mains_limit_a`, is the main breaker, else the
protection ahead of the upstream lugs. The utility service rating,
`snapshot.service_rating_a`, is a fact about the installation and never stands
in for either, so the monitor's limit is the same on every capture whether or
not the panel publishes a service rating.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from span_panel_api import SpanPanelSnapshot

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.id_builder import build_panel_unique_id
from custom_components.span_panel.package_ratings import mains_limit_a
from custom_components.span_panel.sensor_definitions import STATUS_SENSORS
from custom_components.span_panel.sensor_panel import SpanPanelStatus

from .captures_replay import (
    CAPTURES,
    Capture,
    RetainedTree,
    description,
    devices_of_type,
    snapshot,
    without_topics,
)
from .factories import SpanPanelSnapshotFactory
from .helpers import coordinator_stand_in
from .replayed_panel import Panel, install_replay, replayed_panels

LUGS_TYPE: Final = "energy.ebus.device.lugs"
SERVICE_RATING: Final = "service_rating"
"""The attribute's name on Current Power, and the key and translation key the removed sensor had."""
GRID_POWER: Final = "instantGridPowerW"
FEEDTHROUGH_POWER: Final = "feedthroughPowerW"
SOFTWARE_VERSION: Final = "software_version"

MAINS_LIMIT_A: Final = {
    "main32_r202633": 200.0,
    "main32_r202639": 200.0,
    "main32_r202639-upstream-pv": 200.0,
    "main32_r202645": 200.0,
    "main32_r202645-cascade": 200.0,
    "r202639-a": 125.0,
    "r202639-b": 100.0,
    "r202639-c": 90.0,
    "r202639-d": 80.0,
    "r202639-e": 200.0,
    "r202639-f": 200.0,
    "r202645-a": 125.0,
    "r202645-c": 70.0,
    "r202645-e": 200.0,
    "r202645-g": 50.0,
}
"""The rating each capture's mains are judged against: its main breaker, else its upstream protection.

Written out rather than computed, so a change to how the limit is chosen cannot
move the expectation with it.
"""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def _lugs(tree: RetainedTree, direction: str) -> str | None:
    """Return the id of the lugs device facing this way, or None where the panel has none."""
    found = [
        device
        for device in devices_of_type(tree, LUGS_TYPE)
        if tree[device].get("info/direction") == direction
    ]
    assert len(found) <= 1, (direction, found)
    return found[0] if found else None


def _mapping(value: object) -> Mapping[str, object]:
    """Return `value` as a string-keyed mapping, or an empty one.

    Every level of a Homie `$description` is optional and parsed JSON is
    `object`, so each level is narrowed here rather than at each read, which
    keeps `Any` out of the reads below.
    """
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items()}


def _declares_service_rating(tree: RetainedTree) -> bool:
    """Whether the upstream lugs' `$description` declares `connection/service-rating`."""
    upstream = _lugs(tree, "UPSTREAM")
    if upstream is None:
        return False
    nodes = _mapping(description(tree, upstream).get("nodes"))
    properties = _mapping(_mapping(nodes.get("connection")).get("properties"))
    return "service-rating" in properties


DECLARING: Final = [c for c in CAPTURES if _declares_service_rating(c.tree())]
NOT_DECLARING: Final = [c for c in CAPTURES if not _declares_service_rating(c.tree())]


def _entity_id(hass: HomeAssistant, serial: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, build_panel_unique_id(serial, key)
    )


async def _attributes(hass: HomeAssistant, captured: Capture, key: str) -> dict[str, object]:
    """Install the capture; answer the state attributes of the panel sensor with this key."""
    tree = captured.tree()
    entry = await install_replay(hass, tree, captured.name)
    entity_id = _entity_id(hass, str(entry.unique_id), key)
    assert entity_id is not None, key
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return dict(state.attributes)


def test_the_captures_hold_each_fact_both_published_and_unpublished() -> None:
    """Without both on some capture, the tests below would hold vacuously."""
    assert DECLARING
    assert NOT_DECLARING
    replayed = [snapshot(captured.tree()) for captured in CAPTURES]
    for field in ("feedthrough_feeds_role", "lugs_fed_by_device_type", "service_rating_a"):
        values = [getattr(panel, field) for panel in replayed]
        assert any(value is not None for value in values), field
        assert any(value is None for value in values), field
    assert all(panel.data_model_version is not None for panel in replayed)
    # A feedthrough surveyed as unused is a published answer, and its sensor stays.
    assert any(panel.feedthrough_feeds_role == "UNUSED" for panel in replayed)


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_the_grid_power_sensor_carries_the_service_rating_where_published(
    hass: HomeAssistant, captured: Capture
) -> None:
    rating = snapshot(captured.tree()).service_rating_a

    attributes = await _attributes(hass, captured, GRID_POWER)

    if rating is None:
        assert SERVICE_RATING not in attributes
    else:
        assert attributes[SERVICE_RATING] == rating


async def test_a_declared_service_rating_not_yet_published_is_omitted(
    hass: HomeAssistant,
) -> None:
    """A declared rating whose value has not arrived is unknown, so the attribute is absent, never 0."""
    captured = DECLARING[0]
    tree = captured.tree()
    upstream = _lugs(tree, "UPSTREAM")
    assert upstream is not None
    unpublished = without_topics(tree, upstream, "connection/service-rating")
    assert snapshot(unpublished).service_rating_a is None
    entry = await install_replay(hass, unpublished, captured.name)
    entity_id = _entity_id(hass, str(entry.unique_id), GRID_POWER)
    assert entity_id is not None

    state = hass.states.get(entity_id)

    assert state is not None
    assert SERVICE_RATING not in state.attributes


def _rating(tree: RetainedTree, published: str | None) -> RetainedTree:
    """`tree` with its upstream lugs publishing `published` as their service rating, or none where it is `None`.

    A value only: the lugs already declare `connection/service-rating`, so the
    structure is unchanged.
    """
    upstream = _lugs(tree, "UPSTREAM")
    assert upstream is not None
    if published is None:
        return without_topics(tree, upstream, "connection/service-rating")
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    result[upstream]["connection/service-rating"] = published
    return result


async def test_the_service_rating_follows_the_panel_in_place(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Changed, withdrawn and published again: the attribute follows each push, and nothing reloads."""
    tree = DECLARING[0].tree()
    published = snapshot(tree).service_rating_a
    assert published is not None and published != 150
    panel = panels(tree)
    await panel.set_up(tree)
    clients = len(panel.clients)
    entity_id = panel.entity_id("sensor", build_panel_unique_id(panel.serial, GRID_POWER))

    def shown() -> object:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        return state.attributes.get(SERVICE_RATING, "omitted")

    assert shown() == published

    await panel.push(_rating(tree, "150"))
    assert shown() == 150

    await panel.push(_rating(tree, None))
    assert shown() == "omitted"

    await panel.push(_rating(tree, "150"))
    assert shown() == 150

    assert len(panel.clients) == clients, "a rating is a value: no push reloads"


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_no_panel_has_a_service_rating_sensor(hass: HomeAssistant, captured: Capture) -> None:
    """Declared or not, published or not, the rating is an attribute and never an entity of its own."""
    entry = await install_replay(hass, captured.tree(), captured.name)

    assert _entity_id(hass, str(entry.unique_id), SERVICE_RATING) is None
    assert not [
        registered.entity_id
        for registered in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if registered.translation_key == SERVICE_RATING
    ]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_the_feedthrough_power_sensor_carries_feeds_role_where_published(
    hass: HomeAssistant, captured: Capture
) -> None:
    role = snapshot(captured.tree()).feedthrough_feeds_role

    attributes = await _attributes(hass, captured, FEEDTHROUGH_POWER)

    if role is None:
        assert "feeds_role" not in attributes
    else:
        assert attributes["feeds_role"] == role


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_the_grid_power_sensor_carries_fed_by_device_type_where_published(
    hass: HomeAssistant, captured: Capture
) -> None:
    fed_by = snapshot(captured.tree()).lugs_fed_by_device_type

    attributes = await _attributes(hass, captured, GRID_POWER)

    if fed_by is None:
        assert "fed_by_device_type" not in attributes
    else:
        assert attributes["fed_by_device_type"] == fed_by


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_the_software_version_sensor_carries_the_data_model_version(
    hass: HomeAssistant, captured: Capture
) -> None:
    replayed = snapshot(captured.tree())

    attributes = await _attributes(hass, captured, SOFTWARE_VERSION)

    assert attributes["data_model_version"] == replayed.data_model_version
    assert attributes["panel_size"] == replayed.panel_size


def test_an_unpublished_data_model_version_is_omitted(hass: HomeAssistant) -> None:
    """No capture leaves it unpublished, so the omission is held on a built snapshot."""
    published: SpanPanelSnapshot = replace(
        SpanPanelSnapshotFactory.create(), data_model_version="1.0"
    )
    unpublished = replace(published, data_model_version=None)
    (software_version,) = STATUS_SENSORS

    def attributes(panel: SpanPanelSnapshot) -> dict[str, object]:
        coordinator, _ = coordinator_stand_in(hass, panel)
        sensor = SpanPanelStatus(coordinator, software_version, panel)
        return dict(sensor.extra_state_attributes or {})

    assert attributes(published)["data_model_version"] == "1.0"
    assert "data_model_version" not in attributes(unpublished)
    assert "panel_size" in attributes(unpublished)


def test_every_capture_has_its_mains_limit_on_record() -> None:
    assert set(MAINS_LIMIT_A) == {captured.name for captured in CAPTURES}


def test_the_service_rating_differs_from_the_mains_limit_somewhere() -> None:
    """Where the two agree on every capture, wiring one into the other would pass unseen."""
    assert any(
        snapshot(captured.tree()).service_rating_a not in (None, MAINS_LIMIT_A[captured.name])
        for captured in CAPTURES
    )


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
def test_monitoring_still_judges_the_mains_against_the_breaker_or_upstream_protection(
    captured: Capture,
) -> None:
    """No third fallback: the utility service rating never becomes the monitor's limit."""
    assert mains_limit_a(snapshot(captured.tree())) == MAINS_LIMIT_A[captured.name]
