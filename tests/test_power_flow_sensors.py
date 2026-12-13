"""PV Power Flow and Battery Power Flow: the site's totals, on the panel's device.

The panel's `power-flows/pv` and `power-flows/battery` are the site's solar and
battery flows. PV Power and Battery Power are the Solar and Battery cards'
readings; these two read the flows themselves, under keys of their own, on the
panel's device, built while the panel has solar (`has_pv`) or a battery
(`has_bess`). The card's topology points the header's Solar stat and each
tile's site total at them.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.helpers import has_bess, has_pv
from custom_components.span_panel.id_builder import build_panel_unique_id
from custom_components.span_panel.sensor_definitions import (
    BATTERY_POWER_FLOW_SENSOR,
    PV_POWER_FLOW_SENSOR,
)

from .captures_replay import CAPTURES, Capture, snapshot
from .replayed_panel import PANEL_NAME, install_replay

FIXTURES: Final = Path(__file__).parent / "fixtures"
EXPECTED_ENTITIES: Final = FIXTURES / "expected_entities"
TOPOLOGY: Final = FIXTURES / "topology"

FLOWS: Final = {
    "pv_power": PV_POWER_FLOW_SENSOR.key,
    "battery_power": BATTERY_POWER_FLOW_SENSOR.key,
}
"""The topology's `panel_entities` role, by the description key of the panel sensor it names."""

ENTITY_IDS: Final = {
    PV_POWER_FLOW_SENSOR.key: "sensor.span_panel_pv_power_flow",
    BATTERY_POWER_FLOW_SENSOR.key: "sensor.span_panel_battery_power_flow",
}
"""What each composes on a panel named `PANEL_NAME`: its label after the panel's name."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a replayed setup."""
    return True


def _object(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return {str(key): item for key, item in value.items()}


def _load(path: Path) -> dict[str, object]:
    return _object(json.loads(path.read_text(encoding="utf-8")))


def _stems() -> list[str]:
    return sorted(path.stem for path in TOPOLOGY.glob("*.json"))


def _expected_state(value: float | None) -> str:
    """Return the state a power-flow sensor writes for a flow: negated, `unknown` where it is unset, never 0."""
    if value is None:
        return "unknown"
    return str(-value or 0.0)


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_each_flow_is_on_the_panel_s_device_while_its_kind_is_published(
    hass: HomeAssistant, captured: Capture
) -> None:
    """T5: built under `has_pv` / `has_bess`, on the panel's device, reading the negated flow."""
    tree = captured.tree()
    replayed = snapshot(tree)
    entry = await install_replay(hass, tree, captured.name)
    registry = er.async_get(hass)

    for key, present, value in (
        (PV_POWER_FLOW_SENSOR.key, has_pv(replayed), replayed.power_flow_pv),
        (BATTERY_POWER_FLOW_SENSOR.key, has_bess(replayed), replayed.power_flow_battery),
    ):
        unique_id = build_panel_unique_id(replayed.serial_number, key)
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        assert (entity_id is not None) is present, key
        if entity_id is None:
            continue
        row = registry.async_get(entity_id)
        assert row is not None
        assert row.device_id == entry.runtime_data.panel_device_id
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == _expected_state(value), key


def test_some_capture_has_each_flow_and_one_lacks_it() -> None:
    """The property above would pass vacuously if every capture, or none, had solar and a battery."""
    snapshots = [snapshot(captured.tree()) for captured in CAPTURES]
    assert {has_pv(s) for s in snapshots} == {True, False}
    assert {has_bess(s) for s in snapshots} == {True, False}
    assert any(s.power_flow_pv not in (None, 0.0) for s in snapshots)
    assert any(s.power_flow_battery not in (None, 0.0) for s in snapshots)


@pytest.mark.parametrize("stem", _stems())
def test_the_topology_names_the_panel_s_flows(stem: str) -> None:
    """T8: `panel_entities` and both `site_power_entity_id`s name PV Power Flow and Battery Power Flow."""
    topology = _load(TOPOLOGY / f"{stem}.json")
    entities = _object(_load(EXPECTED_ENTITIES / f"{stem}.json")["entities"])
    serial = str(topology["serial"])
    by_key = {
        key: _object(entities[uid])["entity_id"]
        for key in FLOWS.values()
        if (uid := build_panel_unique_id(serial, key)) in entities
    }

    panel_entities = _object(topology["panel_entities"])
    assert {role: panel_entities.get(role) for role in FLOWS} == {
        role: by_key.get(key) for role, key in FLOWS.items()
    }

    for sub_device in _object(topology["sub_devices"]).values():
        blocks: Mapping[str, object] = _object(sub_device)
        for block, key in (
            ("solar", PV_POWER_FLOW_SENSOR.key),
            ("battery", BATTERY_POWER_FLOW_SENSOR.key),
        ):
            if block in blocks:
                site = _object(blocks[block]).get("site_power_entity_id")
                if site is not None:
                    assert site == by_key[key], (stem, block)


def test_some_topology_names_both_site_totals() -> None:
    """The checks above would pass vacuously if no fixture carried a battery and a solar block."""
    names: set[str] = set()
    for stem in _stems():
        for sub_device in _object(_load(TOPOLOGY / f"{stem}.json")["sub_devices"]).values():
            names |= {block for block in ("solar", "battery") if block in _object(sub_device)}
    assert names == {"solar", "battery"}


@pytest.mark.parametrize("stem", sorted(path.stem for path in EXPECTED_ENTITIES.glob("*.json")))
def test_no_new_entity_id_collides_on_any_fixture(stem: str) -> None:
    """T10, new installs: each flow composes its own entity id, taken by no other row of the fixture."""
    entities = _object(_load(EXPECTED_ENTITIES / f"{stem}.json")["entities"])
    holders: dict[str, list[str]] = {}
    for unique_id, row in entities.items():
        holders.setdefault(str(_object(row)["entity_id"]), []).append(unique_id)

    for key, entity_id in ENTITY_IDS.items():
        flows = [uid for uid in entities if uid.endswith(f"_{key}")]
        for unique_id in flows:
            assert _object(entities[unique_id])["entity_id"] == entity_id, (stem, unique_id)
        assert len(holders.get(entity_id, [])) == len(flows), (stem, holders.get(entity_id))


async def test_a_row_the_user_renamed_to_a_flow_s_id_keeps_it(hass: HomeAssistant) -> None:
    """T10, upgrades: a row already holding `sensor.span_panel_pv_power_flow` keeps it, and the new sensor takes another."""
    captured = next(c for c in CAPTURES if has_pv(snapshot(c.tree())))
    tree = captured.tree()
    replayed = snapshot(tree)
    registry = er.async_get(hass)
    taken = ENTITY_IDS[PV_POWER_FLOW_SENSOR.key]
    users = registry.async_get_or_create(
        "sensor", "template", "a-user-template", suggested_object_id=taken.split(".", 1)[1]
    )
    assert users.entity_id == taken, "the premise: the user's row holds the id first"

    await install_replay(hass, tree, captured.name)

    assert registry.async_get_entity_id("sensor", "template", "a-user-template") == taken
    flow = registry.async_get_entity_id(
        "sensor", DOMAIN, build_panel_unique_id(replayed.serial_number, PV_POWER_FLOW_SENSOR.key)
    )
    assert flow is not None and flow != taken
    assert PANEL_NAME == "Span Panel", "the premise: the ids above compose from this name"
