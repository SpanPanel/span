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
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
import pytest

from custom_components.span_panel.const import ENABLE_ENERGY_DIP_COMPENSATION
from custom_components.span_panel.grace_period import SpanEnergyExtraStoredData
from custom_components.span_panel.sensor_circuit import SpanCircuitEnergySensor
from custom_components.span_panel.sensor_definitions import CIRCUIT_SENSORS, PANEL_ENERGY_SENSORS
from custom_components.span_panel.sensor_panel import SpanPanelEnergySensor

from .factories import SpanCircuitSnapshotFactory, SpanPanelSnapshotFactory

BASELINE: Final = 500_000.0
"""An illustrative lifetime counter."""

REWIND: Final = 1.9
"""How far short of the baseline the counter resumes: more than the dip threshold."""

INTERVAL: Final = timedelta(seconds=15)
"""The gap between two readings."""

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

    shown = counter.read(0.0, back, back + 0.3, back + 0.4, back + 0.6, back + 0.8)

    assert shown[-1] == _wh(BASELINE + 0.8)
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
    assert counter.reported == [_wh((BASELINE, BASELINE))]


def test_a_large_climb_the_breaker_had_time_for_is_still_a_reset(counter: Counter) -> None:
    """A kilowatt-hour over an outage is consumption, so the reset it climbed from stands."""
    counter.read(0.0)

    shown = counter.read(1000.0, every=timedelta(hours=2))

    assert shown == _wh([BASELINE + 1000.0])
    assert counter.sensor.energy_offset == _wh(BASELINE)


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
    assert counter.reported == [_wh((700.0, 700.0))]


def test_a_circuit_with_no_rating_of_its_own_is_bounded_by_the_mains(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """MAIN 32 publishes no rating value for its solar circuit."""
    solar = Counter(hass, freezer, breaker_a=None)
    solar.read(BASELINE, 0.0, BASELINE - REWIND)

    assert solar.sensor.energy_offset == _wh(REWIND)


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
