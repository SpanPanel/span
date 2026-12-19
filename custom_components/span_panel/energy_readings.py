"""Whether a snapshot's energy counters are loaded, so the panel can be called online.

A panel restarting its metering can publish before it has loaded the totals it
saved, and then every reading in that snapshot is wrong, not only its counters:
the voltages read zero and the breakers read open. A lifetime counter that has
counted does not go back to zero, so a zero gives such a snapshot away. The
coordinator refuses it whole and reports the panel offline, and the energy
sensors hold their values through their grace period as for any outage.

With every circuit at zero the panel has no energy data at all, and is offline
for as long as that lasts. With only some counters at zero the panel is
metering, and those are given `LOADING_TIME` to follow; after it they are taken
as cleared, so that one dead counter cannot keep the panel offline for good.

A counter that drops to anything but zero is each sensor's dip compensation's
to handle.

A leaf: it imports only the standard library, `span_panel_api` and other leaves.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Final

from span_panel_api import SpanPanelSnapshot

from .energy_orientation import CircuitMeter, EnergyCounter, EnergyMeter, PanelMeter

LOADING_TIME: Final = timedelta(minutes=1)
"""How long some counters may read zero, while others do not, before they are taken as cleared."""

type _CounterKey = tuple[EnergyMeter, EnergyCounter]


def _readings(snapshot: SpanPanelSnapshot) -> Iterator[tuple[_CounterKey, float]]:
    """Yield every lifetime counter the snapshot reports; the feed-through ones are derived."""
    for circuit_id, circuit in snapshot.circuits.items():
        meter = CircuitMeter(circuit_id)
        if circuit.consumed_energy_wh is not None:
            yield (meter, EnergyCounter.CONSUMED), circuit.consumed_energy_wh
        if circuit.produced_energy_wh is not None:
            yield (meter, EnergyCounter.PRODUCED), circuit.produced_energy_wh
    if snapshot.main_meter_energy_consumed_wh is not None:
        key = (PanelMeter.MAIN_METER, EnergyCounter.CONSUMED)
        yield key, snapshot.main_meter_energy_consumed_wh
    if snapshot.main_meter_energy_produced_wh is not None:
        key = (PanelMeter.MAIN_METER, EnergyCounter.PRODUCED)
        yield key, snapshot.main_meter_energy_produced_wh


class EnergyReadings:
    """Which of a panel's counters have counted, and whether a snapshot has lost them."""

    def __init__(self) -> None:
        """Start with no counter known to have counted."""
        self._counted: set[_CounterKey] = set()
        self._some_at_zero_since: float | None = None

    def mark_counted(self, meter: EnergyMeter, counter: EnergyCounter) -> None:
        """Record that a counter had counted before a restart."""
        self._counted.add((meter, counter))

    def are_loaded(self, snapshot: SpanPanelSnapshot, now: float) -> bool:
        """Judge a snapshot read at `now`, in monotonic seconds."""
        readings = dict(_readings(snapshot))
        lost = {key for key in self._counted if readings.get(key) == 0.0}
        if lost:
            if not any(
                reading
                for (meter, _), reading in readings.items()
                if isinstance(meter, CircuitMeter)
            ):
                self._some_at_zero_since = None
                return False
            if self._some_at_zero_since is None:
                self._some_at_zero_since = now
            if now - self._some_at_zero_since < LOADING_TIME.total_seconds():
                return False
        self._some_at_zero_since = None
        self._counted -= lost
        self._counted.update(key for key, reading in readings.items() if reading)
        return True
