"""Grace period calculation helpers and persistence for Span energy sensors."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import logging
from typing import Any, Self, TypedDict

from homeassistant.components.sensor import SensorExtraStoredData
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State

# Matches SensorEntity.native_value: the broadest concrete union that the
# HA sensor platform can hand us. We accept it verbatim so sensor_base can
# pass `self._attr_native_value` through without extra narrowing.
type NativeSensorValue = str | int | float | date | Decimal | None

_LOGGER = logging.getLogger(__name__)


def _parse_numeric_state(state: State | None) -> tuple[float | None, datetime | None]:
    """Extract a numeric value and naive timestamp from a restored HA state.

    Returns (None, None) when the state is unknown/unavailable or not numeric.
    """

    if state is None:
        return None, None

    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, None):
        return None, None

    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None, None

    # Ensure last_changed is a UTC-aware datetime to match our tracking
    last_changed: datetime | None = None
    if state.last_changed is not None:
        last_changed = (
            state.last_changed.replace(tzinfo=UTC)
            if state.last_changed.tzinfo is None
            else state.last_changed.astimezone(UTC)
        )
    return value, last_changed


class StoredDip(TypedDict):
    """One energy dip as it is stored."""

    baseline: float
    delta: float
    booked_at: str | None  # ISO format datetime string


@dataclass
class SpanEnergyExtraStoredData(SensorExtraStoredData):
    """Extra stored data for Span energy sensors with grace period tracking.

    This data is persisted across Home Assistant restarts to maintain
    grace period state for energy sensors, preventing statistics spikes
    when the panel is offline at startup.

    It extends the sensor platform's own stored data rather than
    `ExtraStoredData` directly, because that is what it is: `native_value` and
    `native_unit_of_measurement` were restated copies of
    `SensorExtraStoredData`'s two fields, which is what made
    `RestoreSensor.extra_restore_state_data` -- declared to return a
    `SensorExtraStoredData` -- need a `cast` to return one of these. Inheriting
    them says the relationship instead of asserting it.

    The stored keys are unchanged by that: every name written before is still
    written and read, so records written by earlier versions restore
    identically. See `as_dict` for why it does not delegate to the base.
    """

    last_valid_state: float | None
    last_valid_changed: str | None  # ISO format datetime string
    energy_offset: float | None = None
    last_panel_reading: float | None = None
    last_dip_delta: float | None = None
    # An unsettled dip, carried across restarts because a restart is exactly
    # when one is most likely to be outstanding: the reading that would settle
    # it is the one after the reading that booked it, and Home Assistant may
    # stop in between. Dropping it would silently confirm the offset by
    # forgetting it was ever provisional.
    pending_dip_baseline: float | None = None
    pending_dip_delta: float | None = None
    # A corroborated dip that has not settled yet, carried for the same reason
    # and with the readings left in its window, so a restart neither loses the
    # ability to retract it nor buys it more readings. Stored data written
    # before these existed has no such keys and restores them as None, which is
    # the state those records were in.
    confirmed_dip_baseline: float | None = None
    confirmed_dip_delta: float | None = None
    confirmed_dip_ticks_left: int | None = None
    # When each was booked, which bounds how long proof can still undo it. None
    # in a record written before they were stored, which is then not held open.
    pending_dip_booked_at: str | None = None  # ISO format datetime string
    confirmed_dip_booked_at: str | None = None  # ISO format datetime string
    # Corroborated dips past their retraction window but still open to proof,
    # oldest first. None in a record written before they were kept.
    disprovable_dips: list[StoredDip] | None = None
    # A reading beyond what the circuit's breaker could ever have passed, and
    # when it was first seen. Kept so the flag outlives a restart; records
    # written before it existed restore both as None, which is what they were.
    implausible_reading: float | None = None
    implausible_since: str | None = None  # ISO format datetime string
    # When the counter came to read `last_panel_reading`, which bounds how far
    # the next one can have climbed. None in a record written before it existed,
    # and so unbounded.
    last_panel_reading_at: str | None = None  # ISO format datetime string

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the extra data.

        Every key is written here, the two inherited ones included, rather than
        starting from `super().as_dict()`. The base encodes a `date`, `datetime`
        or `Decimal` native value as a tagged dict that its own `from_dict`
        decodes again, and `from_dict` below does not decode -- it reads each
        key back as it was written. Since `extra_restore_state_data` coerces
        this sensor's value to `float | None` before it ever gets here, writing
        the value plainly keeps the pair symmetric instead of adding a decoder
        for a shape these sensors cannot produce.
        """
        return {
            "native_value": self.native_value,
            "native_unit_of_measurement": self.native_unit_of_measurement,
            "last_valid_state": self.last_valid_state,
            "last_valid_changed": self.last_valid_changed,
            "energy_offset": self.energy_offset,
            "last_panel_reading": self.last_panel_reading,
            "last_dip_delta": self.last_dip_delta,
            "pending_dip_baseline": self.pending_dip_baseline,
            "pending_dip_delta": self.pending_dip_delta,
            "confirmed_dip_baseline": self.confirmed_dip_baseline,
            "confirmed_dip_delta": self.confirmed_dip_delta,
            "confirmed_dip_ticks_left": self.confirmed_dip_ticks_left,
            "pending_dip_booked_at": self.pending_dip_booked_at,
            "confirmed_dip_booked_at": self.confirmed_dip_booked_at,
            "disprovable_dips": self.disprovable_dips,
            "implausible_reading": self.implausible_reading,
            "implausible_since": self.implausible_since,
            "last_panel_reading_at": self.last_panel_reading_at,
        }

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Initialize extra stored data from a dict.

        Args:
            restored: Dictionary containing the stored data

        Returns:
            SpanEnergyExtraStoredData instance or None if restoration fails

        """
        try:
            return cls(
                native_value=restored.get("native_value"),
                native_unit_of_measurement=restored.get("native_unit_of_measurement"),
                last_valid_state=restored.get("last_valid_state"),
                last_valid_changed=restored.get("last_valid_changed"),
                energy_offset=restored.get("energy_offset"),
                last_panel_reading=restored.get("last_panel_reading"),
                last_dip_delta=restored.get("last_dip_delta"),
                pending_dip_baseline=restored.get("pending_dip_baseline"),
                pending_dip_delta=restored.get("pending_dip_delta"),
                confirmed_dip_baseline=restored.get("confirmed_dip_baseline"),
                confirmed_dip_delta=restored.get("confirmed_dip_delta"),
                confirmed_dip_ticks_left=restored.get("confirmed_dip_ticks_left"),
                pending_dip_booked_at=restored.get("pending_dip_booked_at"),
                confirmed_dip_booked_at=restored.get("confirmed_dip_booked_at"),
                disprovable_dips=restored.get("disprovable_dips"),
                implausible_reading=restored.get("implausible_reading"),
                implausible_since=restored.get("implausible_since"),
                last_panel_reading_at=restored.get("last_panel_reading_at"),
            )
        except (AttributeError, KeyError, TypeError):
            return None


def coerce_grace_period_minutes(raw_value: int | float | str | None) -> int:
    """Ensure grace period minutes is a non-negative integer.

    Args:
        raw_value: The raw config value for grace period minutes.

    Returns:
        Validated integer (defaults to 15 if invalid, clamps to 0 minimum).

    """
    if raw_value is None:
        return 15
    try:
        minutes = int(raw_value)
    except (TypeError, ValueError):
        minutes = 15

    if minutes < 0:
        minutes = 0

    return minutes


def handle_offline_grace_period(
    last_valid_state: float | None,
    last_valid_changed: datetime | None,
    current_native_value: NativeSensorValue,
    grace_minutes: int,
) -> tuple[NativeSensorValue, float | None, datetime | None]:
    """Handle grace period logic when panel is offline.

    Args:
        last_valid_state: The last known good numeric state.
        last_valid_changed: When the last valid state was recorded.
        current_native_value: The current native value on the entity.
        grace_minutes: Already-coerced grace period in minutes.

    Returns:
        Tuple of (new_native_value, updated_last_valid_state, updated_last_valid_changed).

    """
    # If we don't yet have a tracked valid state, fall back to the current
    # native value (e.g., restored state) to avoid returning None during a
    # brief offline period immediately after startup.
    if last_valid_state is None and isinstance(current_native_value, int | float):
        last_valid_state = float(current_native_value)
        last_valid_changed = last_valid_changed or datetime.now(tz=UTC)

    if last_valid_state is None:
        # No previous valid state, set to None (HA reports unknown)
        return None, None, last_valid_changed

    if last_valid_changed is None:
        last_valid_changed = datetime.now(tz=UTC)

    try:
        raw_delta = datetime.now(tz=UTC) - last_valid_changed
        # Clamp to zero to handle backward clock jumps (DST / NTP sync) that would
        # otherwise produce a negative delta and silently extend the grace window
        # indefinitely.
        time_since_last_valid = max(raw_delta, timedelta(0))
        grace_period_duration = timedelta(minutes=grace_minutes)
    except Exception as err:  # noqa: BLE001  # pragma: no cover - defensive
        _LOGGER.debug("Grace period calculation failed: %s", err)
        return last_valid_state, last_valid_state, last_valid_changed

    if time_since_last_valid <= grace_period_duration:
        # Still within grace period - use last valid state
        return last_valid_state, last_valid_state, last_valid_changed

    # Grace period expired - set to None (makes sensor unknown)
    return None, last_valid_state, last_valid_changed


def initialize_from_last_state(
    last_state: State | None,
) -> tuple[float | None, datetime | None]:
    """Seed grace tracking from HA's last stored state when extra data is missing.

    Args:
        last_state: The HA state object from async_get_last_state().

    Returns:
        Tuple of (last_valid_state, last_valid_changed) or (None, None).

    """
    restored_value, restored_changed = _parse_numeric_state(last_state)
    if restored_value is None:
        return None, None

    return restored_value, restored_changed or datetime.now(tz=UTC)
