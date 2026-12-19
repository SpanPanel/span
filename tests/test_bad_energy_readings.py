"""A panel that publishes bad energy readings is offline until they are good again.

A panel restarting its metering can publish one snapshot of zeros before it
loads the totals it saved: every counter, voltage and breaker in it is wrong.
None of it may reach an entity. Through the real coordinator and the sensors the
platform's own factories build, fed as the panel's stream feeds them.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Final

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from span_panel_api import SpanPanelSnapshot

from custom_components.span_panel.coordinator import SpanPanelCoordinator
from custom_components.span_panel.sensor_base import SpanEnergySensorBase

from .test_net_energy_fanout import (
    LOAD,
    _built,
    _entry,
    _nets,
    _reading,
    _set_up,
    _snapshot,
)

type Energy = dict[str, SpanEnergySensorBase[object, object]]

INTERVAL: Final = timedelta(seconds=10)
CONSUMED: Final = f"{LOAD}:circuit_energy_consumed"
TOTAL: Final = 500_000.0
"""The load circuit's illustrative lifetime counter."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the fallback poll the real coordinator schedules on every update."""
    return True


def _wh(expected: float) -> float:
    """Compare to a thousandth of a Wh: the default is relative, half a Wh on a lifetime counter."""
    return pytest.approx(expected, abs=0.001)


def _panel(load: float, *, solar: float = 9000.0, main: float = 800_000.0) -> SpanPanelSnapshot:
    return _snapshot(pv=(solar, 0.0), load=(0.0, load), main=(0.0, main), feed=(0.0, 0.0))


ZEROS: Final = _panel(0.0, solar=0.0)
"""Every circuit at zero; the main meter kept its total."""


class Panel:
    """A panel streaming snapshots ten seconds apart into a real coordinator."""

    def __init__(
        self, coordinator: SpanPanelCoordinator, energy: Energy, freezer: FrozenDateTimeFactory
    ) -> None:
        """Take the coordinator and the sensors listening to it."""
        self.coordinator = coordinator
        self.energy = energy
        self._freezer = freezer

    async def push(self, *snapshots: SpanPanelSnapshot) -> None:
        """Stream each snapshot in turn."""
        for snapshot in snapshots:
            self._freezer.tick(INTERVAL)
            await self.coordinator._on_snapshot_push(snapshot)

    async def push_for(self, duration: timedelta, snapshot: SpanPanelSnapshot) -> None:
        """Stream one snapshot over and over."""
        await self.push(*[snapshot] * (duration // INTERVAL))

    @property
    def offline(self) -> bool:
        """Whether the panel is reported offline."""
        return self.coordinator.panel_offline

    @property
    def consumed(self) -> float:
        """What the load circuit's Consumed Energy shows."""
        return _reading(self.energy, CONSUMED)


@pytest.fixture
async def panel(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> Panel:
    coordinator, energy = await _built(hass)
    built = Panel(coordinator, energy, freezer)
    await built.push(_panel(TOTAL))
    assert not built.offline
    return built


async def test_zeros_take_the_panel_offline_and_reach_no_entity(panel: Panel) -> None:
    nets = _nets(panel.energy)

    await panel.push(ZEROS)

    assert panel.offline
    assert panel.consumed == TOTAL
    assert _nets(panel.energy) == nets
    assert panel.coordinator.data.circuits[LOAD].consumed_energy_wh == TOTAL


async def test_zeros_keep_the_panel_offline_for_as_long_as_they_last(panel: Panel) -> None:
    await panel.push_for(timedelta(minutes=10), ZEROS)

    assert panel.offline
    assert panel.consumed == TOTAL


async def test_the_panel_is_back_at_once_when_its_counters_return(panel: Panel) -> None:
    await panel.push(ZEROS, _panel(TOTAL + 0.5))

    assert not panel.offline
    assert panel.consumed == TOTAL + 0.5
    assert panel.energy[CONSUMED].energy_offset == 0.0


async def test_any_circuit_counting_ends_the_wait_for_the_others(panel: Panel) -> None:
    """A cleared panel is back within the minute once it meters a circuit, new to counting or not."""
    cleared = replace(ZEROS.circuits[LOAD], produced_energy_wh=3.0)
    counting = replace(ZEROS, circuits={**ZEROS.circuits, LOAD: cleared})
    await panel.push_for(timedelta(minutes=5), ZEROS)
    assert panel.offline

    await panel.push(counting)
    await panel.push_for(timedelta(minutes=1), counting)

    assert not panel.offline


async def test_a_counter_that_resumes_short_is_back_at_once_and_compensated(panel: Panel) -> None:
    await panel.push(ZEROS, _panel(TOTAL - 1.9))

    assert not panel.offline
    assert panel.consumed == _wh(TOTAL)
    assert panel.energy[CONSUMED].energy_offset == _wh(1.9)


@pytest.mark.parametrize(
    "low", [_panel(TOTAL / 2), _panel(TOTAL, main=700_000.0)], ids=["circuit", "main-meter"]
)
async def test_a_drop_that_is_not_to_zero_keeps_the_panel_online(
    panel: Panel, low: SpanPanelSnapshot
) -> None:
    await panel.push(low)

    assert not panel.offline


@pytest.mark.parametrize(
    "some",
    [_panel(0.0), _panel(TOTAL, main=0.0)],
    ids=["one-circuit", "main-meter"],
)
async def test_some_counters_at_zero_are_given_a_minute(
    panel: Panel, some: SpanPanelSnapshot
) -> None:
    await panel.push(some)
    await panel.push_for(timedelta(seconds=50), some)
    assert panel.offline

    await panel.push(some)
    assert not panel.offline

    await panel.push_for(timedelta(minutes=5), some)
    assert not panel.offline


async def test_each_time_counters_go_to_zero_they_are_given_a_minute(panel: Panel) -> None:
    await panel.push(_panel(0.0))
    await panel.push_for(timedelta(minutes=2), _panel(TOTAL))

    await panel.push(_panel(0.0))

    assert panel.offline


async def test_a_circuit_still_loading_is_given_a_minute_after_the_others(panel: Panel) -> None:
    await panel.push_for(timedelta(minutes=5), ZEROS)

    await panel.push(_panel(0.0))

    assert panel.offline


async def test_a_missing_reading_is_not_a_zero(panel: Panel) -> None:
    snapshot = _panel(TOTAL)
    load = replace(snapshot.circuits[LOAD], consumed_energy_wh=None)
    missing = replace(snapshot, circuits={**snapshot.circuits, LOAD: load})

    await panel.push(missing)
    assert not panel.offline

    await panel.push(_panel(0.0))
    assert panel.offline


@pytest.mark.parametrize("compensate", [True, False], ids=["compensating", "not-compensating"])
async def test_zeros_met_by_a_starting_home_assistant_are_refused(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, compensate: bool
) -> None:
    """Setup accepts the first snapshot unjudged; what the sensors restore judges the next."""
    entry = _entry(hass, compensate=compensate)
    coordinator, energy, platform = await _set_up(hass, entry)
    await Panel(coordinator, energy, freezer).push(_panel(TOTAL))

    await platform.async_reset()
    coordinator, energy, _ = await _set_up(hass, entry)
    restarted = Panel(coordinator, energy, freezer)
    await restarted.push(ZEROS)

    assert restarted.offline
    assert restarted.consumed == TOTAL

    await restarted.push(_panel(TOTAL + 1.0))

    assert restarted.consumed == TOTAL + 1.0


async def test_a_cleared_counter_is_not_waited_for_again_after_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Its sensor shows the compensated total, which says nothing of the counter being at zero."""
    entry = _entry(hass)
    coordinator, energy, platform = await _set_up(hass, entry)
    before = Panel(coordinator, energy, freezer)
    await before.push(_panel(TOTAL))
    await before.push_for(timedelta(minutes=2), _panel(0.0))
    assert before.consumed == TOTAL

    await platform.async_reset()
    coordinator, energy, _ = await _set_up(hass, entry)
    restarted = Panel(coordinator, energy, freezer)
    await restarted.push(_panel(0.0))

    assert not restarted.offline


async def test_the_fallback_poll_refuses_zeros_too(
    panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def zeros() -> SpanPanelSnapshot:
        return ZEROS

    monkeypatch.setattr(panel.coordinator.client, "get_snapshot", zeros)

    await panel.coordinator.async_refresh()

    assert panel.offline
    assert panel.consumed == TOTAL
    assert panel.coordinator.data.circuits[LOAD].consumed_energy_wh == TOTAL


async def test_a_broker_reconnect_does_not_bring_back_a_panel_of_zeros(panel: Panel) -> None:
    await panel.push(ZEROS)

    panel.coordinator._on_connection_change(False)
    panel.coordinator._on_connection_change(True)

    assert panel.offline


async def test_a_new_panel_that_has_counted_nothing_is_online(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator, energy = await _built(hass)
    new = Panel(coordinator, energy, freezer)

    await new.push(ZEROS, ZEROS)

    assert not new.offline
