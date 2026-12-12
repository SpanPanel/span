"""A circuit feeding a charger or an inverter has the controls its panel declares, like any other.

`helpers.circuit_has_a_breaker_switch` and `circuit_has_a_priority_select`
decide by the panel's declaration: `switch/relay-controllable`, read as
`is_user_controllable`, and for the select `load-shed/priority` being settable,
read as `is_never_backup`. A circuit typed `evse` or `pv` used to be held back
unless it reported a position at a breaker of its own, which the panel's
current schema never publishes, so every charger feed circuit lost both
controls while declaring them. Every capture with a charger publishes its feed
circuit's relay as controllable and its priority as settable.

The coordinator's settability watch and `remove_withdrawn_controls` read the
same predicates, so a charger feed circuit whose controllability changes
mid-session is rebuilt like any other circuit: its controls appear, or go.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import logging
from typing import Final
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.entry_reloads import async_request_rebuild
from custom_components.span_panel.helpers import (
    circuit_has_a_breaker_switch,
    circuit_has_a_priority_select,
)
from custom_components.span_panel.id_builder import build_select_unique_id, build_switch_unique_id

from .captures_replay import RetainedTree, capture, snapshot
from .factories import SpanCircuitSnapshotFactory
from .replayed_panel import Panel, replayed_panels

CHARGER_CAPTURE: Final = "r202645-e"
"""A capture with one charger, whose feed circuit declares a controllable relay and a settable priority."""

RELAY_CONTROLLABLE: Final = "switch/relay-controllable"

SETTABILITY_CHANGED: Final = "Panel changed which controls it allows"
"""What the coordinator logs when its settability watch asks for a rebuild."""

FIRST_UPDATE: Final = "First update: syncing circuit device name"
"""What a new circuit control logs when it asks for the rebuild that settles its device's name."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture(autouse=True)
def integration_info(caplog: pytest.LogCaptureFixture) -> None:
    """Capture the integration's info lines, where each reload request says who asked."""
    caplog.set_level(logging.INFO, logger="custom_components.span_panel")


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


# ---------------------------------------------------------------------------
# The predicates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("device_type", ["evse", "pv"])
def test_a_controllable_der_circuit_has_a_switch_and_a_select(device_type: str) -> None:
    """Typed by what it feeds, with no position of its own: the declaration decides."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="feed", device_type=device_type, is_user_controllable=True, is_never_backup=False
    )

    assert circuit.relative_position != "DOWNSTREAM"
    assert circuit_has_a_breaker_switch(circuit) is True
    assert circuit_has_a_priority_select(circuit) is True


@pytest.mark.parametrize("device_type", ["evse", "pv"])
def test_a_locked_der_circuit_has_neither(device_type: str) -> None:
    """A relay the panel declares locked gives no switch, and no select either, whatever the circuit feeds."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="feed",
        device_type=device_type,
        is_user_controllable=False,
        is_never_backup=False,
    )

    assert circuit_has_a_breaker_switch(circuit) is False
    assert circuit_has_a_priority_select(circuit) is False


@pytest.mark.parametrize("device_type", ["evse", "pv"])
def test_a_never_backup_der_circuit_has_a_switch_and_no_select(device_type: str) -> None:
    """Priority settability is its own flag: a never-backup feed circuit keeps its switch and has no select."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="feed", device_type=device_type, is_user_controllable=True, is_never_backup=True
    )

    assert circuit_has_a_breaker_switch(circuit) is True
    assert circuit_has_a_priority_select(circuit) is False


# ---------------------------------------------------------------------------
# A charger feed circuit whose controllability changes mid-session
# ---------------------------------------------------------------------------


def _feed_circuit(tree: RetainedTree) -> str:
    """Return the circuit the capture's one charger is fed by."""
    (charger,) = snapshot(tree).evse.values()
    assert charger.feed_circuit_id, "the capture's charger names no feed circuit"
    return charger.feed_circuit_id


def _with_relay(tree: RetainedTree, circuit_id: str, *, controllable: bool) -> RetainedTree:
    """Return the tree with one circuit republishing its relay as controllable, or as locked."""
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    result[circuit_id][RELAY_CONTROLLABLE] = "true" if controllable else "false"
    return result


def _control_ids(panel: Panel, circuit_id: str) -> dict[str, str | None]:
    """Return the entity id each of the circuit's two controls is registered under, or None."""
    registry = er.async_get(panel.hass)
    return {
        "switch": registry.async_get_entity_id(
            "switch", DOMAIN, build_switch_unique_id(panel.serial, circuit_id)
        ),
        "select": registry.async_get_entity_id(
            "select", DOMAIN, build_select_unique_id(panel.serial, circuit_id)
        ),
    }


def _first_update_requests(caplog: pytest.LogCaptureFixture) -> dict[str, int]:
    """How many first-update rebuild requests each control platform logged."""
    return {
        domain: sum(
            record.name == f"custom_components.span_panel.{domain}"
            and FIRST_UPDATE in record.getMessage()
            for record in caplog.records
        )
        for domain in ("switch", "select")
    }


def _settability_reloads(caplog: pytest.LogCaptureFixture) -> int:
    """How many times the coordinator's settability watch asked for a rebuild."""
    return sum(SETTABILITY_CHANGED in record.getMessage() for record in caplog.records)


async def test_the_captured_charger_feed_circuit_has_both_controls_on_its_own_device(
    panels: Callable[..., Panel],
) -> None:
    """As captured: the panel declares both, so a fresh install has both, on the circuit's device."""
    tree = capture(CHARGER_CAPTURE).tree()
    feed = _feed_circuit(tree)
    assert tree[feed][RELAY_CONTROLLABLE] == "true"
    panel = panels(tree, monitored=False)

    await panel.set_up(tree)

    registry = er.async_get(panel.hass)
    device = panel.circuit_device(feed)
    for domain, entity_id in _control_ids(panel, feed).items():
        assert entity_id is not None, f"the charger feed circuit has no {domain}"
        row = registry.async_get(entity_id)
        assert row is not None and row.device_id == device.id, entity_id
        state = panel.hass.states.get(entity_id)
        assert state is not None and state.state != "unavailable", entity_id


async def test_a_charger_circuit_turning_controllable_asks_once_and_gains_its_controls_in_two_rebuilds(
    panels: Callable[..., Panel], caplog: pytest.LogCaptureFixture
) -> None:
    """The settability watch asks once, and gaining the controls costs that rebuild plus one more.

    The settability watch sees the new answer and asks for a rebuild once, and
    that rebuild creates both controls. Each new control then asks, on its first
    update, for the rebuild that settles its circuit's device name, as every new
    circuit control does; the two requests coalesce into one. A third push asks
    for nothing.
    """
    captured = capture(CHARGER_CAPTURE).tree()
    feed = _feed_circuit(captured)
    locked = _with_relay(captured, feed, controllable=False)
    controllable = _with_relay(captured, feed, controllable=True)
    panel = panels(locked, monitored=False)
    await panel.set_up(locked)
    assert _control_ids(panel, feed) == {"switch": None, "select": None}
    caplog.clear()

    with patch(
        "custom_components.span_panel.coordinator.async_request_rebuild",
        wraps=async_request_rebuild,
    ) as rebuilds:
        panel.tree = controllable
        for _ in range(3):
            await panel.push(controllable)

    assert _settability_reloads(caplog) == 1
    # The second is the one every new circuit control asks for on its first
    # update, to settle its circuit's device name; the third push asks for none.
    assert _first_update_requests(caplog) == {"switch": 1, "select": 1}
    assert rebuilds.call_count == 2
    assert panel.entry.state is ConfigEntryState.LOADED
    gained = _control_ids(panel, feed)
    assert None not in gained.values(), gained
    registry = er.async_get(panel.hass)
    device = panel.circuit_device(feed)
    for entity_id in gained.values():
        assert entity_id is not None
        row = registry.async_get(entity_id)
        assert row is not None and row.device_id == device.id, entity_id


async def test_a_charger_circuit_turning_locked_withdraws_its_controls(
    panels: Callable[..., Panel], caplog: pytest.LogCaptureFixture
) -> None:
    """The settability watch asks once, and the rebuild's `remove_withdrawn_controls` removes both."""
    captured = capture(CHARGER_CAPTURE).tree()
    feed = _feed_circuit(captured)
    locked = _with_relay(captured, feed, controllable=False)
    panel = panels(captured, monitored=False)
    await panel.set_up(captured)
    held = _control_ids(panel, feed)
    assert None not in held.values(), held
    caplog.clear()

    with patch(
        "custom_components.span_panel.coordinator.async_request_rebuild",
        wraps=async_request_rebuild,
    ) as rebuilds:
        panel.tree = locked
        for _ in range(3):
            await panel.push(locked)

    assert _settability_reloads(caplog) == 1
    assert rebuilds.call_count == 1
    assert panel.entry.state is ConfigEntryState.LOADED
    assert _control_ids(panel, feed) == {"switch": None, "select": None}
    registry = er.async_get(panel.hass)
    for domain, unique_id in (
        ("switch", build_switch_unique_id(panel.serial, feed)),
        ("select", build_select_unique_id(panel.serial, feed)),
    ):
        deleted = registry.deleted_entities[(domain, DOMAIN, unique_id)]
        assert deleted.config_entry_id == panel.entry.entry_id
        assert deleted.entity_id == held[domain]
