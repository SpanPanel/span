"""What a breaker could have carried: over its life, and between two readings.

A breaker bounds what its circuit can pass: its rating at the circuit's nominal
voltage, every hour of a thirty-year life, is more energy than the circuit can
ever have metered. A counter above that is not energy; it is a counter the
panel has not got right yet. Dip compensation must never take such a reading
as its baseline, because the panel correcting it in place would then look like
a dip of that size and be booked as a permanent offset in long-term statistics.

The reading itself is still reported as published: only its use as a baseline
is refused. Counters with no rating behind them (the lugs, a meter outside the
panel, the panel's own meters) have no lifetime bound and are never judged by it.

The same rating bounds how far a counter can climb between two readings, which
tells a counter that reset and is counting up from one whose low reading was
false. See `possible_climb_wh`.

A leaf: it imports only the standard library and `span_panel_api`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Final, Literal

from span_panel_api import SpanCircuitSnapshot, SpanPanelSnapshot

LIFETIME_HOURS: Final = 24 * 365 * 30
"""Thirty years of continuous operation, the life the bound allows a circuit."""

LEG_VOLTAGE_V: Final = 120.0
"""The voltage of one leg, for a circuit that declares no nominal voltage of its own."""

CLIMB_OVERLOAD: Final = 5.0
"""How far past its published rating a meter may run between two readings.

MAIN 32 publishes a multi-load breaker as one circuit with its first breaker's
rating while the meter reads them all: a 15/50/50/15 package, published as 15 A,
can draw 65 A on each leg. A breaker also passes more than its rating for a while
before it trips.
"""

CLIMB_SAMPLE_LAG: Final = timedelta(seconds=60)
"""Time allowed beyond the gap between two readings.

A reading is timed when it arrives, and the panel may have taken it earlier.
Both allowances err towards a larger bound. One too large lets a false low
reading stand on a counter whose whole total is within it. One too small loses
what a circuit used after a real reset, and the reset's own offset too where
that use carried the counter back to its old total.
"""


def rated_power_w(circuit: SpanCircuitSnapshot) -> float | None:
    """Return the power the circuit's breaker is rated to pass, in W; None where unrated.

    The breaker rating at the circuit's declared nominal voltage, or at one
    leg's voltage per pole where it declares none. None without a rating, or
    without a voltage or a pole count to take one from.
    """
    rating = circuit.breaker_rating_a
    if rating is None or rating <= 0:
        return None
    voltage = circuit.nominal_voltage_v
    if voltage is None:
        if not circuit.tabs:
            return None
        voltage = LEG_VOLTAGE_V * len(circuit.tabs)
    return rating * voltage


def possible_climb_wh(rated_w: float, elapsed: timedelta) -> float:
    """Return the most energy a meter rated at `rated_w` can have passed in `elapsed`, in Wh.

    A clock set back between the readings counts as no time elapsed rather than
    as no bound: without one, a false zero would book the whole lifetime total.
    """
    allowed = max(elapsed, timedelta()) + CLIMB_SAMPLE_LAG
    return rated_w * CLIMB_OVERLOAD * (allowed / timedelta(hours=1))


def lifetime_bound_wh(circuit: SpanCircuitSnapshot) -> float | None:
    """Return the most energy the circuit's breaker can ever have passed, in Wh; None where unbounded.

    Its `rated_power_w` for `LIFETIME_HOURS`.
    """
    rated = rated_power_w(circuit)
    return None if rated is None else rated * LIFETIME_HOURS


def exceeds_lifetime_bound(circuit: SpanCircuitSnapshot, reading_wh: float) -> bool:
    """Whether one counter reading is beyond anything the circuit's breaker could have passed."""
    bound = lifetime_bound_wh(circuit)
    return bound is not None and reading_wh > bound


type Counter = Literal["consumed", "produced"]


@dataclass(frozen=True, slots=True)
class ImplausibleCounter:
    """One counter reading beyond its circuit's lifetime bound, for diagnostics."""

    circuit_id: str
    counter: Counter
    reading_wh: float
    bound_wh: float


def implausible_counters(snapshot: SpanPanelSnapshot) -> list[ImplausibleCounter]:
    """Every circuit counter in the snapshot that reads beyond its lifetime bound."""
    found: list[ImplausibleCounter] = []
    for circuit_id, circuit in snapshot.circuits.items():
        bound = lifetime_bound_wh(circuit)
        if bound is None:
            continue
        readings: tuple[tuple[Counter, float | None], ...] = (
            ("consumed", circuit.consumed_energy_wh),
            ("produced", circuit.produced_energy_wh),
        )
        found.extend(
            ImplausibleCounter(circuit_id, counter, reading, bound)
            for counter, reading in readings
            if reading is not None and reading > bound
        )
    return found
