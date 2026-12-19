"""Base sensor classes for Span Panel integration."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
import logging
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util
from span_panel_api import SpanPanelSnapshot

from .circuit_object_ids import CircuitIdBaseSource
from .const import DEFAULT_ENERGY_DIP_COMPENSATION, DOMAIN, ENABLE_ENERGY_DIP_COMPENSATION
from .coordinator import SpanPanelCoordinator
from .counter_plausibility import possible_climb_wh
from .energy_dip import (
    DipEvent,
    DipOutcome,
    PendingDip,
    build_dip_attributes,
    process_energy_dip,
)
from .energy_orientation import EnergyBinding
from .entity import SpanPanelEntity
from .grace_period import (  # noqa: F401
    SpanEnergyExtraStoredData,
    StoredDip,
    _parse_numeric_state,
    coerce_grace_period_minutes,
    handle_offline_grace_period,
    initialize_from_last_state,
)
from .naming import release_registry_name_written_by_older_release
from .options import ENERGY_REPORTING_GRACE_PERIOD, option_bool
from .sensor_definitions import SpanPanelCircuitsSensorEntityDescription

_LOGGER: logging.Logger = logging.getLogger(__name__)


def _parse_utc(value: str | None) -> datetime | None:
    """Read a stored ISO timestamp back as UTC-aware, or None if absent or unreadable."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _stored_booked_at(dip: PendingDip | None) -> str | None:
    """Return when a dip was booked as it is stored, or None without a dip or a known time."""
    return dip.booked_at.isoformat() if dip is not None and dip.booked_at is not None else None


# Sentinel value to distinguish "never synced" from "circuit name is None"
_NAME_UNSET: object = object()

# Keys from Span energy sensors' extra_state_attributes that we omit from the recorder
# (SpanEnergySensorBase: panel-wide and circuit energy entities). High-churn grace/dip
# diagnostics dominated DB growth (#197). tabs and voltage are merged in by circuit
# subclasses; they stay on the live entity for Developer tools and automations.
# Omitting a key here keeps its value out of `state_attributes` only: a change to it
# still fires `state_changed`, and the recorder still writes a `states` row. Which is
# why the grace keys appear only while the panel is offline (#361).
_ENERGY_SENSOR_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset(
    {
        "energy_offset",
        "grace_period_remaining",
        "last_dip_delta",
        "last_valid_changed",
        "last_valid_state",
        "tabs",
        "using_grace_period",
        "voltage",
    }
)


def description_label(description: SensorEntityDescription) -> str:
    """Return the description's own label, or a neutral word where it declares none.

    A description with a `translation_key` declares no `name` -- it declares
    `None` or leaves the field `UNDEFINED` -- and a sensor that reaches here with
    neither is a programming error rather than a user-visible state, so "Sensor"
    keeps it readable instead of rendering a sentinel.
    """
    name = description.name
    if isinstance(name, str) and name:
        return name
    return "Sensor"


class SpanSensorBase[T: SensorEntityDescription, D](SpanPanelEntity, SensorEntity, ABC):
    """Abstract base class for Span Panel sensors with overridable methods."""

    _attr_has_entity_name = True

    _is_sub_device: bool = False
    """True when this circuit sensor is shown on a sub-device's card rather than its circuit's.

    Set by the circuit classes when they are handed a `device_info_override`,
    which only a charger's feed circuit is. Such a sensor supplies no base at
    all: it composes from its label on the sub-device's card, which is the
    shape the sub-device's own sensors have.
    """

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: T,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize Span Panel Sensor base entity."""
        super().__init__(data_coordinator, context=description)
        self.entity_description = description

        if hasattr(description, "device_class"):
            self._attr_device_class = description.device_class

        if hasattr(description, "options") and description.options:
            self._attr_options = list(description.options)

        self._attr_device_info = self._build_device_info(data_coordinator, snapshot)

        # Check if entity already exists in registry for name sync
        if snapshot.serial_number and description.key:
            self._attr_unique_id = self._generate_unique_id(snapshot, description)

            # Entities with translation_key get their name from translations/en.json.
            # Only set _attr_name for entities without translation_key (e.g.,
            # circuit sensors whose names include the dynamic circuit name).
            if not getattr(description, "translation_key", None):
                entity_registry = er.async_get(data_coordinator.hass)
                existing_entity_id = entity_registry.async_get_entity_id(
                    "sensor", DOMAIN, self._attr_unique_id
                )

                # One name path, in both naming modes, carried as
                # `original_name`. That field ranks below the object-id base
                # below, so what is displayed can no longer decide what
                # "Recreate entity IDs" proposes.
                self._attr_name = self._generate_panel_name(snapshot, description)

                # The id itself is Home Assistant's to compose. This entity
                # supplies at most its base; `entity_id` is left unset so Core
                # assembles the rest from the user's `entity_id_parts`.
                self._span_id_base_source = self._id_base_source(
                    snapshot, description, self._attr_unique_id
                )

                # The one exception is a circuit sensor being created in
                # circuit-numbers mode, which is given its circuit number as
                # its id, once. Core keeps the preset only until the entity is
                # next added, and composes from the base above from then on.
                creation_entity_id = self._entity_id_at_creation(
                    snapshot, description, self._attr_unique_id
                )
                if creation_entity_id is not None:
                    self.entity_id = creation_entity_id

                if existing_entity_id:
                    self._release_synced_registry_name(
                        snapshot, description, entity_registry, existing_entity_id
                    )
        else:
            # Fallback for entities without unique_id
            self._attr_name = self._generate_panel_name(snapshot, description)

        # Set entity registry defaults if they exist in the description
        if hasattr(description, "entity_registry_enabled_default"):
            self._attr_entity_registry_enabled_default = description.entity_registry_enabled_default
        if hasattr(description, "entity_registry_visible_default"):
            self._attr_entity_registry_visible_default = description.entity_registry_visible_default

        # Initialize name sync tracking
        # Use sentinel to distinguish "never synced" from "circuit name is None"
        if snapshot.serial_number and description.key and self._attr_unique_id:
            entity_registry = er.async_get(data_coordinator.hass)
            existing_entity_id = entity_registry.async_get_entity_id(
                "sensor", DOMAIN, self._attr_unique_id
            )
            if not existing_entity_id:
                self._previous_circuit_name: str | None | object = _NAME_UNSET
            # Entity exists, get current circuit name for comparison
            elif hasattr(self, "circuit_id"):
                circuit = snapshot.circuits.get(getattr(self, "circuit_id", ""))
                self._previous_circuit_name = circuit.name if circuit else None
            else:
                self._previous_circuit_name = None
        else:
            self._previous_circuit_name = _NAME_UNSET

        # Use standard coordinator pattern - entities will update automatically
        # when coordinator data changes

    @abstractmethod
    def _generate_unique_id(self, snapshot: SpanPanelSnapshot, description: T) -> str:
        """Generate unique ID for the sensor.

        Subclasses must implement this to define their unique ID strategy.

        Args:
            snapshot: The panel snapshot data
            description: The sensor description

        Returns:
            Unique ID string

        """

    def _id_base_source(
        self,
        snapshot: SpanPanelSnapshot,
        description: T,
        unique_id: str,
    ) -> CircuitIdBaseSource | None:
        """Return what this entity's id base is worked out from, or None to leave the id to Core.

        `None` -- the default, and the answer for every entity that is not a
        circuit sensor on its circuit's device -- leaves `_span_id_base_source`
        unset, so Home Assistant composes the id from the display name exactly
        as it always has.

        `unique_id` is the entity's own, which a circuit sensor records its
        base's recipe under and finds its registry row by, to read its
        suffix's spelling back from the id the row has each time Core asks.
        """
        return None

    def _entity_id_at_creation(
        self, snapshot: SpanPanelSnapshot, description: T, unique_id: str
    ) -> str | None:
        """Return the id to create this entity with, or None to leave it to Core.

        `None` -- the default -- for every entity Core composes the id of,
        which is every one but a circuit sensor being created in
        circuit-numbers mode.
        """
        return None

    def _generate_panel_name(self, snapshot: SpanPanelSnapshot, description: T) -> str | None:
        """Generate the displayed name for the sensor, in either naming mode.

        The description's label, which for a circuit sensor is all of it: the
        circuit's name is its device's, which is what makes a circuit renamed
        in the SPAN app show through. A description that declares a
        `translation_key` instead is normally not asked at all, since its name
        comes from `translations/en.json`.

        Args:
            snapshot: The panel snapshot data
            description: The sensor description

        Returns:
            Panel name string

        """
        return description_label(description)

    def _release_synced_registry_name(
        self,
        snapshot: SpanPanelSnapshot,
        description: T,
        entity_registry: er.EntityRegistry,
        existing_entity_id: str,
    ) -> None:
        """Give the registry's `name` back to the user, where an older release took it.

        Circuit-numbers mode used to deliver the panel's name by writing the
        registry's `name`. That field is the *user's* override, and Home Assistant
        reads it ahead of `suggested_object_id` when generating an entity id -- so
        occupying it made "Recreate entity IDs" propose a friendly-name id for a
        circuit-numbered entity, converting the whole panel if accepted.

        The name now travels as `original_name` instead, so this only has to let
        go of what the old scheme wrote. Only a name this integration would have
        written is cleared; anything else is the user's and is left exactly where
        it is, which is the same test the write used to gate on.

        Every label the description has carried counts, not just its current one:
        a label reworded between releases left installs holding the older string,
        and a write we no longer recognise is a write we would never hand back.
        """
        circuit = snapshot.circuits.get(getattr(self, "circuit_id", ""))
        if not (circuit and circuit.name):
            return
        # Only the circuit descriptions declare a reworded label, and only a
        # circuit entity reaches this line at all -- the guard above returns for
        # anything with no circuit behind it.
        legacy_names = (
            description.legacy_names
            if isinstance(description, SpanPanelCircuitsSensorEntityDescription)
            else ()
        )
        release_registry_name_written_by_older_release(
            entity_registry,
            existing_entity_id,
            circuit.name,
            (description_label(description), *legacy_names),
        )

    def _sync_circuit_name(self) -> None:
        """Follow a circuit renamed on the panel, by reloading so its device is renamed.

        One path for both modes. The circuit's name lives on the circuit's
        device, which this entity's device info names and only an add
        re-registers, so a reload is what renames it -- circuit-numbers mode
        used to write the registry's `name` in place instead, which was quicker
        but handed that field the last word over entity id generation. See
        `_release_synced_registry_name`.

        A charger feed circuit's sensors ask too: in circuit-names mode the
        charger's device carries the name of the circuit that feeds it.
        """
        if not hasattr(self, "circuit_id"):
            return

        circuit = self.coordinator.data.circuits.get(getattr(self, "circuit_id", ""))
        if not circuit:
            return

        current_circuit_name = circuit.name

        # Whether or not the user has named this entity. Their name is the
        # entity's own and the reload leaves it alone; the circuit's name is
        # the device's, and an entity that skipped the reload for its own name
        # would leave the device on the old one -- for good, where the user has
        # named every entity on the circuit. A name the user gave the device
        # itself still wins what is displayed; that is Home Assistant's.
        if self._previous_circuit_name is _NAME_UNSET:
            _LOGGER.info(
                "First update: syncing circuit device name to panel name '%s', requesting reload",
                current_circuit_name,
            )
            self._previous_circuit_name = current_circuit_name
            self.coordinator.request_reload()
        elif current_circuit_name != self._previous_circuit_name:
            _LOGGER.info(
                "Auto-sync detected circuit name change from '%s' to '%s' for sensor, requesting integration reload",
                self._previous_circuit_name,
                current_circuit_name,
            )
            self._previous_circuit_name = current_circuit_name
            self.coordinator.request_reload()

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._sync_circuit_name()
        self._update_native_value()
        super()._handle_coordinator_update()

    @property
    def available(self) -> bool:
        """Return entity availability.

        Keep entities available during a panel_offline condition so sensors can show
        their grace period state (last_valid_state) or None when grace period expires.

        The unresolved-field probe runs first: the grace-period branch below
        returns True unconditionally, so probing after it would let every
        offline sensor keep reporting a field the adapter cannot resolve.

        The transport probe runs for the same reason and answers the harder
        case: a grace period is a bet that the reading will be true again
        shortly, and a transport that has stopped for good makes that bet
        unpayable.

        So does the source probe, `_data_source_present`: a sensor whose
        optional node the snapshot does not carry has nothing to read, offline
        or not.
        """
        if self._reads_an_unresolved_field:
            return False
        if not self._transport_available:
            return False
        if not self._data_source_present(self.coordinator.data):
            return False
        if self.coordinator.panel_offline:
            return True
        return super().available

    @property
    def _expects_numeric(self) -> bool:
        """Return True if HA expects this sensor to have a numeric value.

        HA raises ValueError when a sensor with a numeric device_class,
        state_class, or native_unit_of_measurement reports a string state
        like STATE_UNKNOWN.  These sensors must use None instead.
        """
        if getattr(self.entity_description, "state_class", None) is not None:
            return True
        if getattr(self.entity_description, "native_unit_of_measurement", None) is not None:
            return True
        dc = getattr(self.entity_description, "device_class", None)
        if dc is not None and dc != SensorDeviceClass.ENUM:
            return True
        return False

    def _unknown_value(self) -> StateType:
        """Return the appropriate 'unknown' value for this sensor."""
        return None if self._expects_numeric else STATE_UNKNOWN

    def _update_native_value(self) -> None:
        """Update the native value of the sensor."""
        if self.coordinator.panel_offline:
            self._handle_offline_state()
            return

        self._handle_online_state()

    def _handle_offline_state(self) -> None:
        """Report unknown while the panel is offline, power included.

        Power used to read 0.0 here, which is a reading nobody took: a dashboard
        cannot tell it from a panel drawing nothing, and the recorder averages it
        into the hours of the outage. It has no grace period either. That holds
        an energy counter's last value, which stays true while the panel is gone
        because the next reading carries on from it; an instantaneous reading
        held past the moment it was taken is a claim about now that nothing
        measured. The counters with a grace period never reach this method:
        `SpanEnergySensorBase` takes the offline path itself.
        """
        _LOGGER.debug(
            "STATUS_SENSOR_DEBUG: Panel is offline for %s",
            self.entity_id or self._attr_unique_id,
        )

        self._attr_native_value = self._unknown_value()

    def _handle_online_state(self) -> None:
        """Handle sensor state when panel is online.

        A snapshot without this sensor's source is not read at all: the entity
        is unavailable (see `available`), and asking `get_data_source` would
        only raise its guard into a WARNING on every update.
        """
        if not self._data_source_present(self.coordinator.data):
            self._attr_native_value = self._unknown_value()
            return
        value_function: Callable[[D], float | int | str | None] | None = getattr(
            self.entity_description, "value_fn", None
        )
        if value_function is None:
            _LOGGER.debug(
                "STATUS_SENSOR_DEBUG: No value_function for %s",
                self.entity_id or self._attr_unique_id,
            )
            self._attr_native_value = self._unknown_value()
            return

        try:
            data_source: D = self.get_data_source(self.coordinator.data)
            self._log_debug_info(data_source)
            raw_value = self._read_raw_value(value_function, data_source)
            self._process_raw_value(raw_value)
        except (AttributeError, KeyError, IndexError) as err:
            _LOGGER.debug(
                "Value lookup failed for %s (%s): %s",
                self.entity_id or self._attr_unique_id,
                getattr(self.entity_description, "key", "?"),
                err,
            )
            self._attr_native_value = self._unknown_value()
        except Exception as err:  # noqa: BLE001  # pragma: no cover - defensive
            # Avoid noisy stack traces from value functions; fall back to unknown
            _LOGGER.warning(
                "Value function failed for %s (%s); reporting unknown",
                self.entity_id or self._attr_unique_id,
                err,
            )
            self._attr_native_value = self._unknown_value()

    def _read_raw_value(
        self,
        value_function: Callable[[D], float | int | str | None],
        data_source: D,
    ) -> float | int | str | None:
        """Read this sensor's raw value from the data source its update fetched.

        A hook, so a sensor whose reading also depends on its siblings can add to it
        before it is processed; see `SpanEnergySensorBase._read_raw_value`. The
        data source is passed in rather than fetched again.
        """
        return value_function(data_source)

    def _log_debug_info(self, data_source: D) -> None:
        """Log debug information for circuit sensors."""
        # Only do debug logging if we have valid data and the panel is online
        if (
            not self.coordinator.panel_offline
            and hasattr(self, "id")
            and hasattr(data_source, "instant_power_w")
        ):
            circuit_id = getattr(self, "id", STATE_UNKNOWN)
            instant_power = getattr(data_source, "instant_power_w", None)
            description_key = getattr(self.entity_description, "key", STATE_UNKNOWN)
            _LOGGER.debug(
                "CIRCUIT_POWER_DEBUG: Circuit %s, sensor %s, instant_power=%s, data_source type=%s",
                circuit_id,
                description_key,
                instant_power,
                type(data_source).__name__,
            )

    def _process_raw_value(self, raw_value: float | str | None) -> None:
        """Process the raw value from the value function."""
        if raw_value is None:
            self._attr_native_value = self._unknown_value()
        elif isinstance(raw_value, float | int):
            self._attr_native_value = float(raw_value)
        else:
            str_value = str(raw_value)
            # For enum sensors, ensure the value is in the options list before
            # setting it — HA raises ValueError if the state is not in options.
            # Values are normalized to lowercase to satisfy HA's translation key
            # requirement ([a-z0-9-_]+); HA uses the state value directly as the
            # translation key lookup.
            #
            # Options are declared statically on each description, from the states
            # `en.json` renders. They used to be discovered here instead, which could
            # not work: options would only ever list states the panel had already
            # reached, so a state it had not yet visited was absent from its own
            # "Possible states" — and every panel advertised a different set
            # depending on what it had lived through.
            #
            # The append survives as a last resort so an undeclared value degrades to
            # a shown state rather than a ValueError. It is a warning rather than a
            # debug line because reaching it means the panel published outside the
            # enum its own catalog declares, which is a producer defect and not
            # something a consumer should absorb quietly. It also renders untranslated,
            # as a raw key.
            if self._attr_device_class is SensorDeviceClass.ENUM:
                str_value = str_value.lower()
                if not hasattr(self, "_attr_options") or self._attr_options is None:
                    self._attr_options = []
                if str_value not in self._attr_options:
                    self._attr_options.append(str_value)
                    _LOGGER.warning(
                        "%s reported '%s', which is not one of its declared states %s. "
                        "Showing it untranslated; the panel is publishing outside the "
                        "enum its catalog declares.",
                        self.entity_id or self._attr_unique_id,
                        str_value,
                        sorted(o for o in self._attr_options if o != str_value),
                    )
            self._attr_native_value = str_value

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> D:
        """Get the data source for the sensor."""
        raise NotImplementedError("Subclasses must implement this method")

    def _data_source_present(self, snapshot: SpanPanelSnapshot) -> bool:
        """Whether `snapshot` carries the node this sensor reads, so `get_data_source` can answer.

        True here, for every sensor whose source is always on the snapshot. A
        sensor reading an optional node, the MID or the PCS, answers from the
        node's presence: a snapshot without it has nothing to read, so the
        sensor is unavailable rather than unknown, and its value is never
        asked for. The node can be missing from a snapshot taken while the
        panel is still announcing its tree, or after it stops publishing one.
        """
        return True


class SpanEnergySensorBase[T: SensorEntityDescription, D](SpanSensorBase[T, D], RestoreSensor, ABC):
    """Base class for energy sensors that includes grace period tracking.

    This class extends SpanSensorBase with:
    - Grace period tracking for offline scenarios
    - State restoration across HA restarts via RestoreSensor mixin
    - Automatic persistence of last_valid_state and last_valid_changed

    High-churn diagnostic attributes are listed in ``extra_state_attributes`` for
    the UI but omitted from recorder history via ``_unrecorded_attributes`` so the
    database is not flooded with unique attribute blobs on every energy update.
    The grace-period ones are published only while the panel is offline, so an
    unchanged reading writes no new state (see ``extra_state_attributes``).
    """

    _unrecorded_attributes = _ENERGY_SENSOR_UNRECORDED_ATTRIBUTES

    _energy_binding: EnergyBinding[D] | None = None
    """Set once, by `_bind_energy`, before `__init__` runs; read through `_energy`."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: T,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize the energy sensor with grace period tracking.

        Refuses a subclass that has not bound its energy: a sensor that forgot
        would otherwise register as no meter's counter and give its Net no
        adjustment, silently.
        """
        if self._energy_binding is None:
            raise TypeError(
                f"{type(self).__name__} must call _bind_energy before SpanEnergySensorBase.__init__"
            )
        super().__init__(data_coordinator, description, snapshot)
        self._last_valid_state: float | None = None
        self._last_valid_changed: datetime | None = None
        self._grace_period_minutes = data_coordinator.config_entry.options.get(
            ENERGY_REPORTING_GRACE_PERIOD, 15
        )
        # Track if we've restored data (used for logging)
        self._restored_from_storage: bool = False

        # Energy dip compensation state
        self._energy_offset: float = 0.0
        self._last_panel_reading: float | None = None
        # When the counter came to read that, which bounds how far the next
        # reading can have climbed. A repeat does not move it: any message from
        # the panel re-reads every counter, and so does a reconnect, from the
        # snapshot before the outage.
        self._last_panel_reading_at: datetime | None = None
        # The last rating the panel gave this counter's meter. One missing from
        # a single snapshot says nothing about the meter.
        self._known_rated_power_w: float | None = None
        self._last_dip_delta: float | None = None
        # A dip that has been compensated but not yet settled — see
        # `process_energy_dip`. Any of these being set means part of
        # `_energy_offset` is provisional and may still be taken back: the
        # first is waiting on evidence, the second has it and is waiting out
        # the window in which that evidence could still be an artefact, and the
        # last are past that window but could still be disproved by a climb no
        # use explains.
        self._pending_dip: PendingDip | None = None
        self._recently_confirmed_dip: PendingDip | None = None
        self._disprovable_dips: tuple[PendingDip, ...] = ()
        # The reading this counter last published beyond what its breaker could
        # ever have passed, and when that first happened; both None while it
        # reads plausibly. Such a reading is never the dip baseline.
        self._implausible_reading: float | None = None
        self._implausible_since: datetime | None = None
        self._is_total_increasing: bool = (
            getattr(description, "state_class", None) == SensorStateClass.TOTAL_INCREASING
        )
        self._dip_compensation_enabled: bool = option_bool(
            data_coordinator.config_entry.options.get(ENABLE_ENERGY_DIP_COMPENSATION),
            DEFAULT_ENERGY_DIP_COMPENSATION,
        )

    @property
    def energy_offset(self) -> float:
        """Return the dip offset this sensor is applying to its reading: 0.0 while it compensates nothing.

        What its meter's Net adds for it, so it answers by the same cached flag
        `_process_raw_value` reads. The option is re-read on every update, while
        the held offset is discarded only by the reload that follows a change, so
        between the two this sensor already reports its raw reading and its Net
        has to stop adding the offset on the same update. The offset itself is
        kept: turning the option back on before a reload resumes it on both.
        """
        return self._energy_offset if self._dip_compensation_enabled else 0.0

    def _bind_energy(self, binding: EnergyBinding[D]) -> None:
        """Record this sensor's meter, role and Net definition, once.

        Called by each subclass's `__init__` before it reaches this class's, from
        its description: a subclass binds rather than passing these to `__init__`
        because the circuit classes share a cooperative `__init__` with the power
        sensor, which takes no such arguments. Binding twice is a programming
        error, because the coordinator may already hold the first binding's key.
        """
        if self._energy_binding is not None:
            raise RuntimeError(f"{type(self).__name__} bound its energy twice")
        self._energy_binding = binding

    @property
    def _energy(self) -> EnergyBinding[D]:
        """Return the sensor's binding, raising if `_bind_energy` was never called."""
        binding = self._energy_binding
        if binding is None:
            raise TypeError(f"{type(self).__name__} never called _bind_energy")
        return binding

    def _read_raw_value(
        self,
        value_function: Callable[[D], float | int | str | None],
        data_source: D,
    ) -> float | int | str | None:
        """Read the raw value; a Net also adds its siblings' dip offsets, oriented as its value is.

        Produced and Consumed compensate their own dips. Net is a `TOTAL` sensor
        and compensates nothing itself, so it reads their offsets through the
        coordinator and stays equal to compensated credit minus compensated debit.
        The orientation is its `NetEnergy`'s, whose `value` is also its value
        function, so the value and the adjustment cannot disagree.
        """
        raw_value = super()._read_raw_value(value_function, data_source)
        # Narrowed before the partial is built: a sensor on no meter has no
        # siblings to read, so it gets no adjustment rather than a None meter.
        binding = self._energy
        net = binding.net
        meter = binding.meter
        if (
            net is None
            or meter is None
            or isinstance(raw_value, bool)
            or not isinstance(raw_value, int | float)
        ):
            return raw_value
        offset_of = partial(self.coordinator.dip_offset, meter)
        return raw_value + net.orientation_of(data_source).adjustment(offset_of)

    def _reading_is_implausible(self, reading: float) -> bool:
        """Whether a reading is beyond anything this counter's meter could have passed.

        False here: only a counter with a breaker rating behind it has a bound,
        and the circuit energy sensors override this to apply it.
        """
        return False

    def _rated_power_w(self) -> float | None:
        """Return the power this counter's meter is rated to pass, in W; None where unrated.

        None here: each subclass knows the breaker its own meter stands behind.
        """
        return None

    def _possible_climb(self, now: datetime) -> float | None:
        """Return the most this counter can have climbed since it last moved, in Wh.

        None where nothing bounds it: a meter no snapshot has given a rating, or
        a last reading whose time is not known, as one an earlier release stored.
        """
        rated = self._rated_power_w()
        if rated is not None:
            self._known_rated_power_w = rated
        if self._known_rated_power_w is None or self._last_panel_reading_at is None:
            return None
        return possible_climb_wh(self._known_rated_power_w, now - self._last_panel_reading_at)

    def _process_raw_value(self, raw_value: float | str | None) -> None:
        """Process the raw value with energy dip compensation for TOTAL_INCREASING sensors.

        An implausible reading is reported as published, with the offset already
        held, and is never the baseline: it neither books a dip nor becomes
        `_last_panel_reading`, so the panel correcting it later is measured
        against the last plausible reading instead.
        """
        if (
            self._dip_compensation_enabled
            and self._is_total_increasing
            and isinstance(raw_value, float | int)
        ):
            raw_float = float(raw_value)
            if self._reading_is_implausible(raw_float):
                self._flag_implausible(raw_float)
                super()._process_raw_value(raw_float + self._energy_offset)
                return
            self._implausible_reading = None
            self._implausible_since = None
            now = dt_util.utcnow()
            outcome = process_energy_dip(
                raw_float,
                self._last_panel_reading,
                self._energy_offset,
                self._pending_dip,
                self._recently_confirmed_dip,
                self._possible_climb(now),
                now,
                self._disprovable_dips,
            )
            self._apply_dip_event(outcome)
            self._energy_offset = outcome.offset
            self._pending_dip = outcome.pending
            self._recently_confirmed_dip = outcome.recently_confirmed
            self._disprovable_dips = outcome.disprovable
            if raw_float != self._last_panel_reading:
                self._last_panel_reading = raw_float
                self._last_panel_reading_at = now
            super()._process_raw_value(outcome.compensated)
        else:
            super()._process_raw_value(raw_value)

    def _flag_implausible(self, reading: float) -> None:
        """Record an implausible reading; warn once, when the counter first reads it."""
        if self._implausible_since is None:
            self._implausible_since = dt_util.utcnow()
            _LOGGER.warning(
                "%s reads %s Wh, more than its breaker could pass in a lifetime; the "
                "reading is shown as published and never used as the dip-compensation baseline",
                self.entity_id or self._attr_unique_id,
                reading,
            )
        self._implausible_reading = reading

    def _apply_dip_event(self, outcome: DipOutcome) -> None:
        """Record the diagnostic, and tell the coordinator once a dip is final.

        The notification waits for the dip to *settle* rather than firing when
        it is first seen, or even when it is first corroborated. Reporting on
        sight is what made `SpanPanel/span#259` so loud — a notification naming
        essentially every circuit on the panel, for an event that had not
        happened. Reporting on corroboration would be quieter but still
        premature, because the reading after it can take the offset back; a
        persistent notification cannot be taken back, so it is held until
        nothing can undo what it describes. A dip that gets retracted produces
        no notification at all, because nothing happened.

        `last_dip_delta` is set when the dip is booked or re-measured, since it
        describes what the counter did and the compensation is applied from that
        moment, and cleared on retraction, since by then the counter turns out
        not to have done it.
        """
        if outcome.event is DipEvent.BOOKED:
            self._last_dip_delta = outcome.delta
        elif outcome.event is DipEvent.REMEASURED:
            self._last_dip_delta = outcome.delta
            _LOGGER.debug(
                "Energy dip re-measured for %s: the low reading was false, %s Wh short, offset now %s",
                self.entity_id or self._attr_unique_id,
                outcome.delta,
                outcome.offset,
            )
        elif outcome.event is DipEvent.RETRACTED:
            self._last_dip_delta = None
            _LOGGER.debug(
                "Energy dip retracted for %s: %s Wh given back, offset back to %s",
                self.entity_id or self._attr_unique_id,
                outcome.delta,
                outcome.offset,
            )
        elif outcome.event is DipEvent.CONFIRMED:
            _LOGGER.debug(
                "Energy dip corroborated for %s: %s Wh, reported if it settles",
                self.entity_id or self._attr_unique_id,
                outcome.delta,
            )

        # Checked separately from `event`: a dip can settle on the same reading
        # that books or retracts another one.
        if outcome.settled is not None:
            self.coordinator.report_energy_dip(
                self.entity_id or self._attr_unique_id or "unknown",
                outcome.settled,
                outcome.offset,
            )

    def _restore_dip_state(self, restored: SpanEnergyExtraStoredData) -> None:
        """Take back the dip compensation state a previous run stored.

        A stored baseline that is itself an implausible reading -- one an
        earlier release kept -- is dropped rather than restored, so it can never
        anchor a dip; the flag and when it was first seen come back as stored.
        """
        if restored.energy_offset is not None:
            self._energy_offset = restored.energy_offset
        if restored.last_panel_reading is not None and not self._reading_is_implausible(
            restored.last_panel_reading
        ):
            self._last_panel_reading = restored.last_panel_reading
            self._last_panel_reading_at = _parse_utc(restored.last_panel_reading_at)
        if restored.implausible_reading is not None:
            self._implausible_reading = restored.implausible_reading
            self._implausible_since = _parse_utc(restored.implausible_since)
        if restored.last_dip_delta is not None:
            self._last_dip_delta = restored.last_dip_delta
        if restored.pending_dip_baseline is not None and restored.pending_dip_delta is not None:
            self._pending_dip = PendingDip(
                baseline=restored.pending_dip_baseline,
                delta=restored.pending_dip_delta,
                booked_at=_parse_utc(restored.pending_dip_booked_at),
            )
        if (
            restored.confirmed_dip_baseline is not None
            and restored.confirmed_dip_delta is not None
            and restored.confirmed_dip_ticks_left is not None
        ):
            self._recently_confirmed_dip = PendingDip(
                baseline=restored.confirmed_dip_baseline,
                delta=restored.confirmed_dip_delta,
                confirmed_ticks_left=restored.confirmed_dip_ticks_left,
                booked_at=_parse_utc(restored.confirmed_dip_booked_at),
            )
        self._disprovable_dips = tuple(
            PendingDip(dip["baseline"], dip["delta"], 0, _parse_utc(dip["booked_at"]))
            for dip in restored.disprovable_dips or ()
        )
        _LOGGER.debug(
            "Restored energy dip compensation for %s: offset=%s, last_reading=%s, last_dip=%s",
            self.entity_id or self._attr_unique_id,
            self._energy_offset,
            self._last_panel_reading,
            self._last_dip_delta,
        )

    async def async_added_to_hass(self) -> None:
        """Restore grace period state when entity is added to Home Assistant.

        This method is called when the entity is added to HA, which happens
        during startup or when the integration is reloaded. We use this
        opportunity to restore the grace period tracking state from storage.

        Dip compensation state is restored BEFORE calling super() because
        super() registers the coordinator listener, and the SPAN coordinator
        may immediately push a snapshot via async_set_updated_data() which
        calls async_update_listeners() synchronously. If that push fires before
        the offset is restored, _process_raw_value() runs with _energy_offset=0,
        reports the raw panel counter to HA, and HA statistics treats the value
        drop as a counter reset — permanently inflating the energy sum.
        """
        # Pre-fetch stored extra data so dip state can be applied before the
        # coordinator listener is registered inside super().
        last_extra_data = await self.async_get_last_extra_data()
        restored = (
            SpanEnergyExtraStoredData.from_dict(last_extra_data.as_dict())
            if last_extra_data is not None
            else None
        )

        # Restore dip compensation state before super() registers the listener.
        if restored and self._dip_compensation_enabled and self._is_total_increasing:
            self._restore_dip_state(restored)

        # Offer this counter's offset to its meter's Net before the coordinator
        # listener exists, so a Net added after it reads it from the first update.
        binding = self._energy
        if binding.meter is not None and binding.counter is not None:
            self.coordinator.register_energy_sensor(binding.meter, binding.counter, self)

        # Register the coordinator listener (and base RestoreSensor setup).
        await super().async_added_to_hass()

        # Complete grace period restoration from the already-fetched extra data.
        if restored:
            if restored.last_valid_state is not None:
                self._last_valid_state = restored.last_valid_state

            if restored.last_valid_changed is not None:
                try:
                    parsed = datetime.fromisoformat(restored.last_valid_changed)
                    # Ensure UTC-aware: old storage may have naive timestamps
                    self._last_valid_changed = (
                        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
                    )
                    self._restored_from_storage = True
                    _LOGGER.debug(
                        "Restored grace period state for %s: "
                        "last_valid_state=%s, last_valid_changed=%s",
                        self.entity_id or self._attr_unique_id,
                        self._last_valid_state,
                        self._last_valid_changed,
                    )
                except (ValueError, TypeError) as e:
                    _LOGGER.warning(
                        "Failed to parse restored last_valid_changed for %s: %s",
                        self.entity_id or self._attr_unique_id,
                        e,
                    )

        # Seed grace period tracking from the last stored HA state when extra data
        # is missing (e.g., after first install or early offline event).
        await self._initialize_grace_period_from_last_state()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep everything this sensor holds across an edit to its id.

        Defined so that Core changes this sensor's id in place: this class
        defines `async_added_to_hass`, and Core removes and adds again an entity
        whose class defines an add hook unless that class or a subclass of it
        defines this method (`SpanPanelEntity.async_entity_id_changed`).

        Nothing is needed beyond the base class's. The dip offset, the pending
        and corroborated dips and the grace period's last valid reading are this
        object's own, so in place none of them is restored again from what was
        stored before. Core moves the restore-state tracking to the new id, so
        a shutdown stores them under it. The coordinator holds this sensor by
        its meter and counter (`register_energy_sensor`), not by its id, and a
        settled dip is reported under the id the sensor has when it settles.
        """
        super().async_entity_id_changed(old_entity_id)

    async def _initialize_grace_period_from_last_state(self) -> None:
        """Seed grace tracking from HA's last stored state when extra data is missing."""

        if self._last_valid_state is not None:
            return

        try:
            last_state = await self.async_get_last_state()
        except Exception as err:  # noqa: BLE001  # pragma: no cover - defensive
            _LOGGER.debug(
                "Grace period restore: failed for %s: %s",
                self.entity_id or self._attr_unique_id,
                err,
            )
            return

        value, changed = initialize_from_last_state(last_state)
        if value is not None:
            self._last_valid_state = value
            self._last_valid_changed = changed
            self._restored_from_storage = True
            _LOGGER.debug(
                "Grace period initialized for %s: value=%s, changed=%s",
                self.entity_id or self._attr_unique_id,
                value,
                changed,
            )

    @property
    def extra_restore_state_data(self) -> SensorExtraStoredData:
        """Return sensor-specific state data to be restored.

        This data is automatically saved by Home Assistant when the
        integration is unloaded or HA shuts down, and restored when
        the entity is added back to HA.
        """
        return SpanEnergyExtraStoredData(
            native_value=(
                float(self._attr_native_value)
                if isinstance(self._attr_native_value, int | float)
                else None
            ),
            native_unit_of_measurement=self.native_unit_of_measurement,
            last_valid_state=self._last_valid_state,
            last_valid_changed=(
                self._last_valid_changed.isoformat() if self._last_valid_changed else None
            ),
            energy_offset=self._energy_offset or None,
            last_panel_reading=self._last_panel_reading,
            last_panel_reading_at=(
                self._last_panel_reading_at.isoformat() if self._last_panel_reading_at else None
            ),
            last_dip_delta=self._last_dip_delta,
            pending_dip_baseline=self._pending_dip.baseline if self._pending_dip else None,
            pending_dip_delta=self._pending_dip.delta if self._pending_dip else None,
            confirmed_dip_baseline=(
                self._recently_confirmed_dip.baseline if self._recently_confirmed_dip else None
            ),
            confirmed_dip_delta=(
                self._recently_confirmed_dip.delta if self._recently_confirmed_dip else None
            ),
            confirmed_dip_ticks_left=(
                self._recently_confirmed_dip.confirmed_ticks_left
                if self._recently_confirmed_dip
                else None
            ),
            pending_dip_booked_at=_stored_booked_at(self._pending_dip),
            confirmed_dip_booked_at=_stored_booked_at(self._recently_confirmed_dip),
            disprovable_dips=[
                StoredDip(baseline=dip.baseline, delta=dip.delta, booked_at=_stored_booked_at(dip))
                for dip in self._disprovable_dips
            ]
            or None,
            implausible_reading=self._implausible_reading,
            implausible_since=(
                self._implausible_since.isoformat() if self._implausible_since else None
            ),
        )

    def _update_native_value(self) -> None:
        """Update the native value with grace period logic for energy sensors."""
        if self.coordinator.panel_offline:
            # Use grace period logic when offline
            self._handle_offline_grace_period()
            return

        # Panel is online - use normal update logic from parent class
        super()._update_native_value()

        self._track_valid_state(self._attr_native_value)

    def _track_valid_state(self, value: StateType | date | Decimal | None) -> None:
        """Update last valid state tracking when a numeric value is available."""
        if value is not None and isinstance(value, int | float | Decimal):
            self._last_valid_state = float(value)
            self._last_valid_changed = datetime.now(tz=UTC)

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator with grace period tracking."""
        self._sync_circuit_name()

        # Update grace period from options in case it changed
        self._grace_period_minutes = self.coordinator.config_entry.options.get(
            ENERGY_REPORTING_GRACE_PERIOD, 15
        )

        # Update dip compensation flag from options in case it changed
        self._dip_compensation_enabled = option_bool(
            self.coordinator.config_entry.options.get(ENABLE_ENERGY_DIP_COMPENSATION),
            DEFAULT_ENERGY_DIP_COMPENSATION,
        )

        # Use the overridden _update_native_value method which handles grace period
        self._update_native_value()

        # Call the parent's parent class coordinator update to avoid the intermediate parent's logic
        super(SpanSensorBase, self)._handle_coordinator_update()

    def _handle_offline_grace_period(self) -> None:
        """Handle grace period logic when panel is offline."""
        result = handle_offline_grace_period(
            self._last_valid_state,
            self._last_valid_changed,
            self._attr_native_value,
            coerce_grace_period_minutes(self._grace_period_minutes),
        )
        self._attr_native_value = result[0]
        self._last_valid_state = result[1]
        self._last_valid_changed = result[2]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the dip diagnostics, and the grace period's while the panel is offline.

        **The grace-period attributes appear only while the panel is offline**,
        the only time the grace period they describe applies. Online,
        `last_valid_state` is the state and `last_valid_changed` is the time of
        this update, except while a reading is missing and the sensor is unknown.

        That timestamp moving on every update is also why they must stay off an
        online sensor. Home Assistant fires `state_changed` for any change to a
        live attribute, and the recorder writes a `states` row for each one, so
        it cost a row per snapshot per energy sensor whatever the reading did
        (#361). `_unrecorded_attributes` cannot prevent that: it keeps the value
        out of `state_attributes`, not the row out of `states`.

        The tracking itself is unaffected. `_track_valid_state` still records
        every valid reading, and `extra_restore_state_data` still saves it, so a
        grace period that starts after a restart starts from the right time.
        """
        attributes: dict[str, Any] = {}

        if self.coordinator.panel_offline and self._last_valid_changed is not None:
            if self._last_valid_state is not None:
                attributes["last_valid_state"] = str(self._last_valid_state)
            attributes["last_valid_changed"] = self._last_valid_changed.isoformat()

            # Calculate grace period remaining (coerce + sync back to instance)
            grace_minutes = coerce_grace_period_minutes(self._grace_period_minutes)
            self._grace_period_minutes = grace_minutes
            if grace_minutes > 0:
                time_since_last_valid = datetime.now(tz=UTC) - self._last_valid_changed
                grace_period_duration = timedelta(minutes=grace_minutes)
                remaining_seconds = (grace_period_duration - time_since_last_valid).total_seconds()
                remaining_minutes = max(0, int(remaining_seconds / 60))
                attributes["grace_period_remaining"] = str(remaining_minutes)

                # Offline is already given, so the last valid reading is in use
                # for as long as the grace period has time left.
                if remaining_seconds > 0:
                    attributes["using_grace_period"] = "True"

        # Energy dip compensation attributes
        dip_attrs = build_dip_attributes(
            self._energy_offset,
            self._last_dip_delta,
            self._is_total_increasing,
            self._dip_compensation_enabled,
        )
        attributes.update(dip_attrs)

        return attributes or None
