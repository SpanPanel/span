"""A false zero followed by a counter a little short of where it was is not a reset.

A panel restarting its metering can publish one snapshot of zeros and then
resume from totals it saved a few minutes earlier. The counter therefore comes
back, but not all the way: short of its baseline by what the circuit used since
the save. That is neither of the shapes `process_energy_dip` first knew. It is
not a return, because it misses the baseline by more than the threshold, and
reading the climb from zero as a fresh counter's progress books the circuit's
whole lifetime total as a permanent offset.

What tells it apart is the size of the climb. A breaker bounds what its circuit
can pass between two readings, so a climb beyond that was never consumption: the
low reading was false, and only the shortfall against the baseline is a dip.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Final
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import SpanPanelSnapshot

from custom_components.span_panel.const import DOMAIN, ENABLE_ENERGY_DIP_COMPENSATION
from custom_components.span_panel.coordinator import SpanPanelCoordinator
from custom_components.span_panel.counter_plausibility import possible_climb_wh
from custom_components.span_panel.energy_dip import (
    PROOF_WINDOW,
    DipEvent,
    PendingDip,
    process_energy_dip,
)
from custom_components.span_panel.grace_period import SpanEnergyExtraStoredData
from custom_components.span_panel.package_ratings import mains_rated_power_w
from custom_components.span_panel.sensor_circuit import SpanCircuitEnergySensor
from custom_components.span_panel.sensor_definitions import CIRCUIT_SENSORS, PANEL_ENERGY_SENSORS
from custom_components.span_panel.sensor_panel import SpanPanelEnergySensor

from .factories import SpanCircuitSnapshotFactory, SpanPanelSnapshotFactory
from .test_net_energy_fanout import LOAD, _built, _reading, _snapshot

BASELINE: Final = 500_000.0
"""An illustrative lifetime counter."""

REWIND: Final = 1.9
"""How far short of the baseline the counter resumes: more than the dip threshold."""

INTERVAL: Final = timedelta(seconds=15)
"""The gap between two readings."""

ONCE_SETTLED: Final = PROOF_WINDOW + timedelta(minutes=1)
"""Long enough after a fall that nothing can undo its dip."""

CIRCUIT: Final = "c-1"


def _wh[T](expected: T) -> T:
    """Compare to a thousandth of a Wh: the default is relative, half a Wh on a lifetime counter."""
    return pytest.approx(expected, abs=0.001)


type EnergySensor = SpanCircuitEnergySensor | SpanPanelEnergySensor


class Counter:
    """One real energy sensor, fed its meter's readings as the panel publishes them."""

    def __init__(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        *,
        main: bool = False,
        breaker_a: float | None = 15.0,
        mains_a: int | None = 200,
        outside: bool = False,
    ) -> None:
        """Build a circuit's Consumed Energy, or the main meter's, behind the ratings given."""
        self._hass = hass
        self._freezer = freezer
        self._main = main
        self._breaker_a = breaker_a
        self._mains_a = mains_a
        self._outside = outside
        self.coordinator = MagicMock()
        self.coordinator.hass = hass
        self.coordinator.panel_offline = False
        self.coordinator.config_entry.options = {ENABLE_ENERGY_DIP_COMPENSATION: True}
        self.coordinator.config_entry.data = {}
        self.sensor = self._build()

    def _build(self) -> EnergySensor:
        self._publish(BASELINE)
        snapshot = self.coordinator.data
        sensor: EnergySensor
        if self._main:
            panel = next(d for d in PANEL_ENERGY_SENSORS if d.key == "mainMeterEnergyConsumedWh")
            sensor = SpanPanelEnergySensor(self.coordinator, panel, snapshot)
        else:
            consumed = next(d for d in CIRCUIT_SENSORS if d.key == "circuit_energy_consumed")
            sensor = SpanCircuitEnergySensor(self.coordinator, consumed, snapshot, CIRCUIT)
        sensor.entity_id = "sensor.test_energy"
        return sensor

    def _publish(self, reading: float) -> None:
        circuit = replace(
            SpanCircuitSnapshotFactory.create(
                circuit_id=CIRCUIT,
                tabs=[1],
                breaker_rating_a=self._breaker_a,
                consumed_energy_wh=reading,
            ),
            measures_outside_panel=self._outside,
        )
        self.coordinator.data = SpanPanelSnapshotFactory.create(
            circuits={CIRCUIT: circuit},
            main_breaker_rating_a=self._mains_a,
            main_meter_energy_consumed_wh=reading,
        )

    def read(self, *readings: float, every: timedelta = INTERVAL) -> list[float]:
        """Feed readings `every` apart, returning what the sensor showed for each."""
        shown: list[float] = []
        for reading in readings:
            self._freezer.tick(every)
            self._publish(reading)
            self.sensor._update_native_value()
            value = self.sensor.native_value
            assert isinstance(value, float)
            shown.append(value)
        return shown

    def rate(self, breaker_a: float | None) -> None:
        """Publish this breaker rating for the circuit from the next reading on."""
        self._breaker_a = breaker_a

    def attach(self, coordinator: SpanPanelCoordinator) -> None:
        """Feed the sensor through a real coordinator from here on."""
        self.coordinator = coordinator
        self.sensor.coordinator = coordinator

    def restart(self) -> None:
        """Store the sensor's record and restore it into a new sensor, as Home Assistant does."""
        stored = SpanEnergyExtraStoredData.from_dict(self.sensor.extra_restore_state_data.as_dict())
        assert stored is not None
        self.sensor = self._build()
        self.sensor._restore_dip_state(stored)

    @property
    def reported(self) -> list[tuple[float, float]]:
        """The (dip, cumulative offset) of each dip reported to the user."""
        return [call.args[1:] for call in self.coordinator.report_energy_dip.call_args_list]


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the real coordinator's fallback poll, which it schedules on every pushed update."""
    return True


@pytest.fixture(params=[False, True], ids=["circuit", "main-meter"])
def counter(
    request: pytest.FixtureRequest, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> Counter:
    """Build a rated counter that has read its baseline."""
    built = Counter(hass, freezer, main=request.param)
    built.read(BASELINE)
    return built


def test_a_counter_back_just_short_of_its_baseline_keeps_only_the_shortfall(
    counter: Counter,
) -> None:
    shown = counter.read(0.0, BASELINE - REWIND)

    assert shown == _wh([BASELINE, BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)


def test_only_the_shortfall_is_reported_once_it_settles(counter: Counter) -> None:
    back = BASELINE - REWIND

    counter.read(0.0, back, back + 0.3, back + 0.4, back + 0.6, back + 0.8)
    assert counter.reported == []

    shown = counter.read(back + 0.9, every=ONCE_SETTLED)

    assert shown == _wh([BASELINE + 0.9])
    assert counter.reported == [_wh((REWIND, REWIND))]


def test_the_last_dip_shown_is_the_shortfall(counter: Counter) -> None:
    counter.read(0.0, BASELINE - REWIND)

    attributes = counter.sensor.extra_state_attributes
    assert attributes is not None
    assert attributes["last_dip_delta"] == _wh(REWIND)


def test_a_false_low_reading_that_crept_up_first_is_still_found_out(counter: Counter) -> None:
    """Two stale samples corroborate the dip before the true reading disproves it."""
    shown = counter.read(0.0, 2.0, BASELINE - REWIND)

    assert shown[-1] == _wh(BASELINE)
    assert counter.sensor.energy_offset == _wh(REWIND)


def test_a_shortfall_found_after_a_restart_is_judged_the_same(counter: Counter) -> None:
    counter.read(0.0)
    counter.restart()

    shown = counter.read(BASELINE - REWIND)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)


def test_an_offset_from_an_earlier_reset_is_kept(counter: Counter) -> None:
    """A reset that settled long ago is no part of this dip."""
    counter.read(0.0, 1.0, 2.0, 3.0, 4.0)
    assert counter.sensor.energy_offset == _wh(BASELINE)
    counter.read(9000.0, every=timedelta(hours=10))

    shown = counter.read(0.0, 9000.0 - REWIND)

    assert shown == _wh([BASELINE + 9000.0] * 2)
    assert counter.sensor.energy_offset == _wh(BASELINE + REWIND)


def test_a_genuine_reset_is_still_compensated(counter: Counter) -> None:
    shown = counter.read(0.0, 1.0, 2.0, 3.0, 4.0)
    assert shown[-1] == _wh(BASELINE + 4.0)
    assert counter.reported == []

    shown = counter.read(5.0, every=ONCE_SETTLED)

    assert shown == _wh([BASELINE + 5.0])
    assert counter.reported == [_wh((BASELINE, BASELINE))]


def test_a_large_climb_the_breaker_had_time_for_is_still_a_reset(counter: Counter) -> None:
    """A kilowatt-hour over an outage is consumption, so the reset it climbed from stands."""
    counter.read(0.0)

    shown = counter.read(1000.0, every=timedelta(hours=2))

    assert shown == _wh([BASELINE + 1000.0])
    assert counter.sensor.energy_offset == _wh(BASELINE)


def test_a_step_after_unchanged_readings_is_timed_from_when_the_counter_last_moved(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Any message from the panel re-reads every counter, so most readings repeat the last one.

    The energy in a step was used since the counter last moved, not since the
    last repeat: here 1800 W for ten minutes after a genuine reset.
    """
    counter = Counter(hass, freezer)
    counter.read(BASELINE)
    counter.read(*[0.0] * 120, every=timedelta(seconds=5))

    shown = counter.read(300.0, every=timedelta(seconds=5))

    assert shown == _wh([BASELINE + 300.0])


def _panel(reading: float) -> SpanPanelSnapshot:
    """Build a panel whose load circuit, on a 15 A breaker, has consumed `reading`."""
    snapshot = _snapshot(pv=(0.0, 0.0), load=(3.0, reading), main=(0.0, 0.0), feed=(0.0, 0.0))
    load = replace(snapshot.circuits[LOAD], breaker_rating_a=15.0)
    return replace(snapshot, circuits={**snapshot.circuits, LOAD: load})


async def test_a_reset_before_a_broker_outage_keeps_what_was_used_during_it(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A reconnect re-reads the snapshot from before the outage, which is no new reading."""
    coordinator, energy = await _built(hass)
    consumed = f"{LOAD}:circuit_energy_consumed"
    coordinator.async_set_updated_data(_panel(BASELINE))
    freezer.tick(INTERVAL)
    coordinator.async_set_updated_data(_panel(0.0))

    coordinator._on_connection_change(False)
    freezer.tick(timedelta(hours=2))
    coordinator._on_connection_change(True)
    freezer.tick(INTERVAL)
    coordinator.async_set_updated_data(_panel(1000.0))

    assert _reading(energy, consumed) == _wh(BASELINE + 1000.0)


async def test_net_stays_on_its_siblings_when_a_dip_is_re_measured(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator, energy = await _built(hass)

    for reading in (BASELINE, 0.0, BASELINE - REWIND):
        freezer.tick(INTERVAL)
        coordinator.async_set_updated_data(_panel(reading))

    assert energy[f"{LOAD}:circuit_energy_consumed"].energy_offset == _wh(REWIND)
    assert _reading(energy, f"{LOAD}:circuit_energy_net") == _wh(BASELINE - 3.0)


def test_a_false_low_reading_that_crept_up_and_returned_in_full_leaves_nothing(
    counter: Counter,
) -> None:
    """The impossible climb finds no shortfall to keep."""
    shown = counter.read(0.0, 2.0, BASELINE + 1.0, BASELINE + 2.0, BASELINE + 3.0, BASELINE + 4.0)

    assert shown[2:] == _wh([BASELINE + 1.0, BASELINE + 2.0, BASELINE + 3.0, BASELINE + 4.0])
    assert counter.sensor.energy_offset == _wh(0.0)
    assert counter.reported == []


def test_a_false_zero_in_a_real_rewinds_window_is_the_one_re_measured(counter: Counter) -> None:
    """Both dips are open and the counter is short of both baselines.

    The zero belongs to the newer dip, so that one becomes its shortfall. The
    older one keeps ageing, and is still reported when it settles.
    """
    rewound = BASELINE - 700.0
    counter.read(rewound, rewound + 1.0, rewound + 2.0, 0.0)

    shown = counter.read(rewound + 2.0 - 50.0)

    assert shown == _wh([BASELINE + 2.0])
    assert counter.sensor.energy_offset == _wh(750.0)

    counter.read(rewound + 2.0 - 49.0, every=ONCE_SETTLED)

    assert counter.reported == [_wh((700.0, 750.0))]


@pytest.mark.parametrize("gap", [timedelta(seconds=n) for n in (1, 15, 120, 7200)], ids=str)
def test_a_full_breaker_package_stays_within_its_first_breakers_bound(gap: timedelta) -> None:
    """A 15/50/50/15 package published as one 15 A two-pole circuit can draw 65 A on each leg."""
    sampled_over = gap + timedelta(seconds=20)
    drawn = 65.0 * 240.0 * (sampled_over / timedelta(hours=1))

    assert drawn <= possible_climb_wh(15.0 * 240.0, gap)


def test_a_reading_taken_up_to_a_minute_late_stays_within_the_bound() -> None:
    """A minute's use at the full rating, in a reading that arrives right after the last."""
    assert possible_climb_wh(3600.0, timedelta(0)) >= 60.0


def test_a_clock_set_back_still_bounds_the_climb(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """No bound would book a false zero's lifetime total, so the gap counts as nothing instead."""
    counter = Counter(hass, freezer)
    counter.read(BASELINE, 0.0)

    shown = counter.read(BASELINE - REWIND, every=timedelta(hours=-1))

    assert shown == _wh([BASELINE])
    assert possible_climb_wh(3600.0, timedelta(hours=-1)) == possible_climb_wh(3600.0, timedelta(0))


def test_the_mains_pass_their_rating_on_both_legs() -> None:
    snapshot = SpanPanelSnapshotFactory.create(main_breaker_rating_a=200)

    assert mains_rated_power_w(snapshot) == 200.0 * 240.0


def test_a_second_fall_among_the_false_readings_leaves_only_the_shortfall(
    counter: Counter,
) -> None:
    """The last climb passes the second fall's baseline and goes on, impossibly, to just short of the first's."""
    shown = counter.read(0.0, 5.0, 2.0, BASELINE - REWIND)

    assert shown[-1] == _wh(BASELINE)
    assert counter.sensor.energy_offset == _wh(REWIND)


def test_a_false_zero_after_a_real_rewind_does_not_reopen_the_rewind(counter: Counter) -> None:
    """The climb back from the zero disproves the zero, not the rewind corroborated before it."""
    rewound = BASELINE - 700.0
    counter.read(rewound, rewound + 1.0)

    shown = counter.read(0.0, rewound + 2.0, rewound + 3.0)

    assert shown[-1] == _wh(BASELINE + 3.0)
    assert counter.sensor.energy_offset == _wh(700.0)

    counter.read(rewound + 4.0, every=ONCE_SETTLED)

    assert counter.reported == [_wh((700.0, 700.0))]


def test_a_circuit_with_no_rating_of_its_own_is_bounded_by_the_mains(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """MAIN 32 publishes no rating value for its solar circuit."""
    solar = Counter(hass, freezer, breaker_a=None)
    solar.read(BASELINE, 0.0, BASELINE - REWIND)

    assert solar.sensor.energy_offset == _wh(REWIND)


# ---------------------------------------------------------------------------
# A false low reading that corroborates itself and outlasts three readings
# ---------------------------------------------------------------------------

STEP: Final = timedelta(seconds=5)
"""The default snapshot interval, at which three readings pass in seconds."""

COUNTING_UP: Final = [0.0, 0.1, 0.1, 0.2, 0.2, 0.3, 0.3, 0.4]
"""A counter started from zero at 40 W, before the panel loads the totals it saved."""


def test_a_false_low_that_counted_up_is_re_measured_when_the_counter_resumes(
    counter: Counter,
) -> None:
    counter.read(*COUNTING_UP, every=STEP)

    shown = counter.read(BASELINE - REWIND, every=STEP)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)


def test_a_false_low_that_counted_up_leaves_nothing_when_the_counter_returns_in_full(
    counter: Counter,
) -> None:
    counter.read(*COUNTING_UP, every=STEP)

    shown = counter.read(BASELINE + 1.0, every=STEP)
    counter.read(BASELINE + 2.0, every=ONCE_SETTLED)

    assert shown == _wh([BASELINE + 1.0])
    assert counter.sensor.energy_offset == _wh(0.0)
    assert counter.reported == []


def test_only_the_shortfall_is_reported_when_a_false_low_counted_up(counter: Counter) -> None:
    """The false total is never reported, because the dip is still open to proof."""
    back = BASELINE - REWIND
    counter.read(*COUNTING_UP, back, back + 0.1, back + 0.2, back + 0.3, every=STEP)
    assert counter.reported == []

    counter.read(back + 0.4, every=ONCE_SETTLED)

    assert counter.reported == [_wh((REWIND, REWIND))]


def test_the_proof_window_runs_from_the_latest_fall(counter: Counter) -> None:
    """A small rewind on an idle circuit is still unsettled a day later, when a false low comes."""
    counter.read(BASELINE - 50.0)
    counter.read(0.0, every=timedelta(days=1))
    counter.read(*COUNTING_UP[1:], every=STEP)

    shown = counter.read(BASELINE - 50.0, every=STEP)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(50.0)


def test_a_low_that_lasts_past_the_proof_window_is_believed(counter: Counter) -> None:
    """Once a reading after it is still low, the next is too late to disprove anything."""
    counter.read(*COUNTING_UP, every=STEP)
    counter.read(0.5, every=ONCE_SETTLED)

    shown = counter.read(BASELINE - REWIND, every=STEP)

    assert shown == _wh([2 * BASELINE - REWIND])
    assert counter.reported == [_wh((BASELINE, BASELINE))]


def test_the_first_reading_after_an_outage_can_still_disprove_a_low(counter: Counter) -> None:
    """Nothing was read in between, and the bound already allows for the whole outage."""
    counter.read(*COUNTING_UP, every=STEP)

    shown = counter.read(BASELINE - REWIND, every=ONCE_SETTLED)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)


@pytest.mark.parametrize("before", [2, 3, 4, len(COUNTING_UP)])
async def test_a_reconnect_does_not_use_up_the_first_reading_after_an_outage(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, before: int
) -> None:
    """Both connection edges have every sensor read the snapshot from before the outage again."""
    counter = Counter(hass, freezer)
    entry = MockConfigEntry(domain=DOMAIN, options={ENABLE_ENERGY_DIP_COMPENSATION: True})
    entry.add_to_hass(hass)
    client = MagicMock(stop_streaming=AsyncMock(), close=AsyncMock())
    coordinator = SpanPanelCoordinator(hass, client, entry)
    counter.attach(coordinator)
    coordinator.async_add_listener(counter.sensor._update_native_value)
    counter.read(BASELINE, *COUNTING_UP[:before], every=STEP)

    coordinator._on_connection_change(False)
    freezer.tick(ONCE_SETTLED)
    coordinator._on_connection_change(True)
    shown = counter.read(BASELINE - REWIND, every=STEP)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)
    await coordinator.async_shutdown()


def test_a_circuits_own_rating_outlives_a_reading_without_it(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The mains would allow a climb the circuit's breaker does not."""
    counter = Counter(hass, freezer)
    counter.read(3000.0, 0.0)
    counter.rate(None)

    shown = counter.read(2900.0)

    assert shown == _wh([3000.0])


def test_a_rating_missing_from_one_reading_does_not_settle_a_low(
    counter: Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter.read(*COUNTING_UP, every=STEP)
    with monkeypatch.context() as unrated:
        unrated.setattr(type(counter.sensor), "_rated_power_w", lambda _self: None)
        counter.read(0.5, every=STEP)

    shown = counter.read(BASELINE - REWIND, every=STEP)

    assert shown == _wh([BASELINE])
    assert counter.reported == []


def test_an_older_reset_is_still_reported_after_a_newer_low_is_re_measured(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Both were past their retraction window, so the climb judged them together."""
    counter = Counter(hass, freezer)
    used = 400.0
    counter.read(BASELINE, *COUNTING_UP, every=STEP)
    counter.read(used, every=timedelta(minutes=5))
    counter.read(*COUNTING_UP, used - REWIND, every=STEP)
    assert counter.reported == []

    counter.read(used - REWIND + 0.1, every=ONCE_SETTLED)

    assert counter.reported == [_wh((BASELINE, BASELINE + REWIND))]


def test_a_dip_that_settles_as_the_counter_falls_again_is_still_reported(
    counter: Counter,
) -> None:
    counter.read(*COUNTING_UP, 5.0, every=STEP)

    counter.read(0.0, every=ONCE_SETTLED)

    assert counter.reported == [_wh((BASELINE, BASELINE + 5.0))]


def test_a_re_measured_shortfall_gets_its_own_ten_minutes(counter: Counter) -> None:
    short = BASELINE - 5000.0
    counter.read(*COUNTING_UP, every=STEP)
    counter.read(short, every=PROOF_WINDOW - timedelta(minutes=1))
    counter.read(short + 0.1, short + 0.2, short + 0.3, short + 0.4, every=STEP)

    counter.read(short + 0.5, every=timedelta(minutes=2))
    assert counter.reported == []

    counter.read(short + 0.6, every=ONCE_SETTLED)
    assert counter.reported == [_wh((5000.0, 5000.0))]


def test_a_repeated_reading_settles_nothing(counter: Counter) -> None:
    """It is no evidence, so an idle circuit's reset is reported once its counter moves."""
    counter.read(*COUNTING_UP, every=STEP)

    counter.read(COUNTING_UP[-1], every=ONCE_SETTLED)
    assert counter.reported == []

    counter.read(COUNTING_UP[-1] + 0.1, every=STEP)
    assert counter.reported == [_wh((BASELINE, BASELINE))]


@pytest.mark.parametrize(
    ("reading", "event"), [(1.0, DipEvent.BOOKED), (450.0, DipEvent.REMEASURED)]
)
def test_a_dip_stored_without_its_time_settles_whatever_else_the_reading_does(
    reading: float, event: DipEvent
) -> None:
    """An earlier release stored no time, so once its window closes nothing holds it open."""
    older = PendingDip(baseline=BASELINE, delta=BASELINE, confirmed_ticks_left=1)
    newer = PendingDip(baseline=500.0, delta=490.0)

    outcome = process_energy_dip(reading, 10.0, BASELINE + 490.0, newer, older, 100.0)

    assert outcome.event is event
    assert outcome.settled == BASELINE


def test_the_proof_window_runs_on_across_a_restart(counter: Counter) -> None:
    counter.read(*COUNTING_UP, every=STEP)
    counter.restart()

    counter.read(0.5, every=ONCE_SETTLED)

    assert counter.reported == [_wh((BASELINE, BASELINE))]


@pytest.mark.parametrize("before", [1, 2, len(COUNTING_UP)], ids=["booked", "believed", "past"])
def test_a_counted_up_false_low_is_re_measured_after_a_restart(
    counter: Counter, before: int
) -> None:
    """Wherever the restart falls, the dip is as old after it as it was before."""
    counter.read(*COUNTING_UP[:before], every=STEP)
    counter.restart()
    counter.read(*COUNTING_UP[before:], every=STEP)

    shown = counter.read(BASELINE - REWIND, every=STEP)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)


@pytest.mark.parametrize(
    "lows",
    [
        [*COUNTING_UP, 5.0, 6.0, *COUNTING_UP],
        [0.0, 5.0, 2.0, 3.0],
        [0.0, 2.0, 2.0, 2.0, 0.0],
    ],
    ids=["both-counted-up", "both-corroborated", "second-not-corroborated"],
)
def test_two_falls_before_the_counter_resumes_are_undone_together(
    counter: Counter, lows: list[float]
) -> None:
    """The panel starts from zero twice before it loads its totals."""
    counter.read(*lows, every=STEP)

    shown = counter.read(BASELINE - REWIND, every=STEP)

    assert shown == _wh([BASELINE])
    assert counter.sensor.energy_offset == _wh(REWIND)


@pytest.mark.parametrize("lows", [[0.0, 0.1], COUNTING_UP], ids=["corroborated", "counted-up"])
@pytest.mark.parametrize(("short", "kept"), [(REWIND, REWIND), (-1.0, 0.0)], ids=["short", "full"])
def test_a_genuine_reset_stands_when_a_later_false_low_is_undone(
    counter: Counter, lows: list[float], short: float, kept: float
) -> None:
    """The counter resumes where the false low began, far below what the reset began from."""
    counter.read(*COUNTING_UP, every=STEP)
    counter.read(9000.0, every=timedelta(hours=10))
    counter.read(*lows, every=STEP)

    shown = counter.read(9000.0 - short, every=STEP)

    assert shown == _wh([BASELINE + 9000.0 - short + kept])
    assert counter.sensor.energy_offset == _wh(BASELINE + kept)


@pytest.mark.parametrize(
    "lows",
    [[0.0, 0.1], [50.0, 51.0], COUNTING_UP],
    ids=["false-zero", "stale-burst", "counted-up"],
)
def test_a_false_low_minutes_after_a_genuine_reset_is_undone_on_its_own(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, lows: list[float]
) -> None:
    """Both dips are open at once, and the counter returns only to the newer one's baseline."""
    counter = Counter(hass, freezer)
    used = 400.0
    counter.read(BASELINE, *COUNTING_UP, every=STEP)
    counter.read(used, every=timedelta(minutes=5))

    shown = counter.read(*lows, used + 0.5, every=STEP)

    assert shown[-1] == _wh(BASELINE + used + 0.5)
    assert counter.sensor.energy_offset == _wh(BASELINE)


def test_a_reset_that_settles_as_a_later_false_low_is_undone_is_still_reported(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    counter = Counter(hass, freezer)
    used = 1000.0
    counter.read(BASELINE, *COUNTING_UP, every=STEP)
    counter.read(used, every=timedelta(minutes=8))
    counter.read(0.0, every=timedelta(seconds=75))
    assert counter.reported == []

    shown = counter.read(used - REWIND, every=timedelta(seconds=20))

    assert shown == _wh([BASELINE + used])
    assert counter.reported == [_wh((BASELINE, BASELINE + REWIND))]


def test_a_dip_settles_when_the_clock_is_set_back_past_it(counter: Counter) -> None:
    """Its age is not known then, so it is not held open on the strength of it."""
    counter.read(*COUNTING_UP, every=STEP)
    assert counter.reported == []

    counter.read(0.5, every=timedelta(hours=-1))

    assert counter.reported == [_wh((BASELINE, BASELINE))]


def _after_an_old_reset(counter: Counter) -> float:
    """Reset the counter for good, use 400 kWh over the months after, and return its reading."""
    used = 400_000.0
    counter.read(BASELINE, *COUNTING_UP, every=STEP)
    assert counter.read(used, every=timedelta(days=200)) == _wh([BASELINE + used])
    return used


@pytest.mark.parametrize(
    "clock", [timedelta(seconds=5), timedelta(hours=-1)], ids=["lost-the-outage", "set-back"]
)
def test_an_old_reset_stands_when_the_clock_understates_the_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, clock: timedelta
) -> None:
    """Real use then looks like an impossible climb, with nothing low before it to disprove."""
    counter = Counter(hass, freezer)
    used = _after_an_old_reset(counter)

    shown = counter.read(used + 1000.0, every=clock)

    assert shown == _wh([BASELINE + used + 1000.0])


def test_an_old_reset_stands_when_an_outage_ends_in_a_false_zero(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """What was used during the outage arrives seconds after the zero."""
    counter = Counter(hass, freezer)
    used = _after_an_old_reset(counter)
    counter.read(0.0, every=timedelta(hours=2))

    shown = counter.read(used + 1000.0, every=STEP)

    assert shown == _wh([BASELINE + used + 1000.0])


def test_a_reset_the_counter_has_since_outgrown_is_final(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Past its old total by its own use, the counter has nowhere left to return to."""
    counter = Counter(hass, freezer)
    counter.read(50.0, *COUNTING_UP, 20.0, 60.0)
    assert counter.reported == [_wh((50.0, 50.0))]

    shown = counter.read(9000.0)

    assert shown == _wh([9050.0])
    assert counter.sensor.energy_offset == _wh(50.0)


@pytest.mark.parametrize(
    ("mains_a", "outside"), [(None, False), (200, True)], ids=["no-ratings", "outside-the-panel"]
)
def test_a_counter_with_no_rating_behind_it_is_judged_as_before(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, mains_a: int | None, outside: bool
) -> None:
    """Nothing bounds its climb, so any progress from the low reading is still a reset's.

    The mains do not bound a meter outside the panel, which they do not feed.
    """
    unrated = Counter(hass, freezer, breaker_a=None, mains_a=mains_a, outside=outside)
    unrated.read(BASELINE, 0.0, BASELINE - REWIND)

    assert unrated.sensor.energy_offset == _wh(BASELINE)
