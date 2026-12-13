"""Sensor definitions for SPAN Panel integration.

This file contains sensor definitions for all native integration sensors:
- Panel status sensors (grid state, run config, relay state, dominant power source, vendor cloud)
- Hardware status sensors (software version)
- Panel power and energy sensors (grid, feedthrough, battery, site)
- Circuit power and energy sensors
- Battery sensor

Disabled by default from 2.1.0, because the SPAN API's own values are unreliable
(#234): Feedthrough Power, Feedthrough Produced Energy, Feedthrough Consumed
Energy, Downstream L1 Current, Downstream L2 Current. The default applies at
first registration only, so existing installs keep them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Final, NamedTuple

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfRatio,
    UnitOfTime,
)
from homeassistant.helpers.entity import EntityCategory
from span_panel_api import (
    SpanBatterySnapshot,
    SpanCircuitSnapshot,
    SpanEvseSnapshot,
    SpanMidSnapshot,
    SpanPanelSnapshot,
    SpanPcsSnapshot,
    SpanPVSnapshot,
)

from .const import ENABLE_CIRCUIT_NET_ENERGY_SENSORS
from .energy_orientation import (
    EnergyRole,
    NetEnergy,
    PanelMeter,
    circuit_is_generation,
    circuit_net_orientation,
    panel_meter_net_orientation,
)
from .field_paths import (
    DerivedReason,
    FieldPathDeclarationMixin,
    iter_source_field_declarations,
)


@dataclass(frozen=True)
class SpanPanelCircuitsRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for Span Panel circuit sensors."""

    value_fn: Callable[[SpanCircuitSnapshot], float | None]


@dataclass(frozen=True, kw_only=True)
class SpanPanelCircuitsSensorEntityDescription(
    SensorEntityDescription, SpanPanelCircuitsRequiredKeysMixin
):
    """Describes a Span Panel circuit sensor entity."""

    legacy_names: tuple[str, ...] = ()
    """Labels this description carried before, which an older release may have
    written into the registry's `name`. Consulted only to hand that field back --
    never to name anything, so a label can be reworded without a migration."""

    energy_role: EnergyRole | None = None
    """The part this sensor plays in its circuit's energy: a counter, or the Net of
    the two. Declared rather than matched on `key`, for the reason the shed-forecast
    mixin gives: a pairing is data, and a substring match is how a rename silently
    unpairs it. Its meter is the instance's circuit."""

    net_energy: NetEnergy[SpanCircuitSnapshot] | None = None
    """The Net's definition, set exactly when `energy_role` is Net. `value_fn` is
    its `value`, and the sensor's dip adjustment reads its orientation."""


@dataclass(frozen=True)
class SpanPanelDataRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for Span Panel data sensors."""

    value_fn: Callable[[SpanPanelSnapshot], float | str | None]


@dataclass(frozen=True, kw_only=True)
class SpanPanelDataSensorEntityDescription(SensorEntityDescription, SpanPanelDataRequiredKeysMixin):
    """Describes a Span Panel data sensor entity."""

    energy_role: EnergyRole | None = None
    """The part this sensor plays on `panel_meter`. Set on the six
    `PANEL_ENERGY_SENSORS` and nothing else, always together with `panel_meter`."""

    panel_meter: PanelMeter | None = None
    """The panel meter whose counters this sensor reads; set with `energy_role`."""

    net_energy: NetEnergy[SpanPanelSnapshot] | None = None
    """The Net's definition, set exactly when `energy_role` is Net. `value_fn` is
    its `value`, and the sensor's dip adjustment reads its orientation."""


@dataclass(frozen=True)
class SpanPanelStatusRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for Span Panel status sensors."""

    value_fn: Callable[[SpanPanelSnapshot], str]


@dataclass(frozen=True, kw_only=True)
class SpanPanelStatusSensorEntityDescription(
    SensorEntityDescription, SpanPanelStatusRequiredKeysMixin
):
    """Describes a Span Panel status sensor entity."""


@dataclass(frozen=True)
class SpanPanelBatteryRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for Span Panel battery sensors."""

    value_fn: Callable[[SpanBatterySnapshot], float | None]


@dataclass(frozen=True, kw_only=True)
class SpanPanelBatterySensorEntityDescription(
    SensorEntityDescription, SpanPanelBatteryRequiredKeysMixin
):
    """Describes a Span Panel battery sensor entity."""


# Panel data status sensor definitions
PANEL_DATA_STATUS_SENSORS: tuple[
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
] = (
    SpanPanelDataSensorEntityDescription(
        key="dsm_state",
        derived=DerivedReason.NO_SOURCE_FIELD,
        translation_key="dsm_state",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        options=["dsm_off_grid", "dsm_on_grid", "unknown"],
        value_fn=lambda s: s.dsm_state,
    ),
    SpanPanelDataSensorEntityDescription(
        key="dsm_grid_state",
        derived=DerivedReason.NO_SOURCE_FIELD,
        translation_key="dsm_grid_state",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=["dsm_off_grid", "dsm_on_grid", "unknown"],
        value_fn=lambda s: s.dsm_state,  # deprecated alias — reads dsm_state
    ),
    SpanPanelDataSensorEntityDescription(
        key="current_run_config",
        derived=DerivedReason.NO_SOURCE_FIELD,
        translation_key="current_run_config",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=["panel_backup", "panel_off_grid", "panel_on_grid", "unknown"],
        value_fn=lambda s: s.current_run_config,
    ),
    SpanPanelDataSensorEntityDescription(
        key="main_relay_state",
        field_path="panel.main_relay_state",
        translation_key="main_relay_state",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=["closed", "open", "unknown"],
        value_fn=lambda s: s.main_relay_state,
    ),
    SpanPanelDataSensorEntityDescription(
        key="grid_forming_entity",
        # Named although the reason is `NO_SOURCE_FIELD`: the library derives
        # the field from the MID's grid-forming entity and maps no row for it.
        # See `DerivedReason.NO_SOURCE_FIELD` for what naming it obliges.
        field_path="panel.dominant_power_source",
        derived=DerivedReason.NO_SOURCE_FIELD,
        translation_key="grid_forming_entity",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=["battery", "generator", "grid", "none", "pv", "unknown"],
        value_fn=lambda s: s.dominant_power_source or "unknown",
    ),
    SpanPanelDataSensorEntityDescription(
        key="vendor_cloud",
        field_path="panel.vendor_cloud",
        translation_key="vendor_cloud",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        options=["connected", "unconnected", "unknown"],
        value_fn=lambda s: s.vendor_cloud or "unknown",
    ),
)

# Hardware status sensor definitions
STATUS_SENSORS: tuple[SpanPanelStatusSensorEntityDescription,] = (
    SpanPanelStatusSensorEntityDescription(
        key="software_version",
        field_path="panel.firmware_version",
        translation_key="software_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.firmware_version,
    ),
)

# Battery sensor definition (conditionally created when battery data available)
BATTERY_SENSOR: SpanPanelBatterySensorEntityDescription = SpanPanelBatterySensorEntityDescription(
    key="storage_battery_percentage",
    field_path="battery.soe_percentage",
    translation_key="battery_level",
    native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.BATTERY,
    value_fn=lambda b: b.soe_percentage,
)


# ---------------------------------------------------------------------------
# Composing readings that may not have been reported
# ---------------------------------------------------------------------------
#
# `span-panel-api` reports a reading the panel has not sent as `None` rather
# than fabricating `0.0`, because on a cumulative counter the two are not
# interchangeable: a consumer compensating for firmware counter resets reads a
# fabricated zero as a reset and books the whole counter as an offset
# (`SpanPanel/span#259`).
#
# A derived sensor has to carry that distinction rather than flatten it. These
# were written as `(a or 0) - (b or 0)`, which answers `0` for a circuit that
# has reported nothing — reintroducing exactly the fabrication the library
# stopped making, one layer further out and past the point where anything can
# tell. Returning `None` instead reaches `_process_raw_value`, which renders the
# sensor unknown and, on a `TOTAL_INCREASING` sensor, skips dip compensation so
# the absent reading never becomes a baseline.


def _negated(value: float | None) -> float | None:
    """Flip the sign of a reading, preserving `None` and avoiding `-0.0`.

    Negative zero compares equal to `0.0` and renders as "-0.0", which is the
    reason the original expression ended in `or 0.0`. That guard could not also
    survive `None`, because `-None` raises before it is reached.
    """
    if value is None:
        return None
    return -value or 0.0


# ---------------------------------------------------------------------------
# Panel diagnostic sensors (promoted from attributes)
# ---------------------------------------------------------------------------

# L1/L2 voltage sensors (v2 only, conditionally created)
L1_VOLTAGE_SENSOR: SpanPanelDataSensorEntityDescription = SpanPanelDataSensorEntityDescription(
    key="l1_voltage",
    field_path="panel.l1_voltage",
    translation_key="l1_voltage",
    device_class=SensorDeviceClass.VOLTAGE,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfElectricPotential.VOLT,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
    suggested_display_precision=1,
    value_fn=lambda s: s.l1_voltage,
)

L2_VOLTAGE_SENSOR: SpanPanelDataSensorEntityDescription = SpanPanelDataSensorEntityDescription(
    key="l2_voltage",
    field_path="panel.l2_voltage",
    translation_key="l2_voltage",
    device_class=SensorDeviceClass.VOLTAGE,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfElectricPotential.VOLT,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
    suggested_display_precision=1,
    value_fn=lambda s: s.l2_voltage,
)

# Upstream/downstream lug current sensors (v2 only, conditionally created)
UPSTREAM_L1_CURRENT_SENSOR: SpanPanelDataSensorEntityDescription = (
    SpanPanelDataSensorEntityDescription(
        key="upstream_l1_current",
        field_path="panel.upstream_l1_current_a",
        translation_key="upstream_l1_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        suggested_display_precision=2,
        value_fn=lambda s: s.upstream_l1_current_a,
    )
)

UPSTREAM_L2_CURRENT_SENSOR: SpanPanelDataSensorEntityDescription = (
    SpanPanelDataSensorEntityDescription(
        key="upstream_l2_current",
        field_path="panel.upstream_l2_current_a",
        translation_key="upstream_l2_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        suggested_display_precision=2,
        value_fn=lambda s: s.upstream_l2_current_a,
    )
)

DOWNSTREAM_L1_CURRENT_SENSOR: SpanPanelDataSensorEntityDescription = (
    SpanPanelDataSensorEntityDescription(
        key="downstream_l1_current",
        field_path="panel.downstream_l1_current_a",
        # Unreliable in the SPAN API; see the module docstring (#234).
        entity_registry_enabled_default=False,
        translation_key="downstream_l1_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
        value_fn=lambda s: s.downstream_l1_current_a,
    )
)

DOWNSTREAM_L2_CURRENT_SENSOR: SpanPanelDataSensorEntityDescription = (
    SpanPanelDataSensorEntityDescription(
        key="downstream_l2_current",
        field_path="panel.downstream_l2_current_a",
        # Unreliable in the SPAN API; see the module docstring (#234).
        entity_registry_enabled_default=False,
        translation_key="downstream_l2_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
        value_fn=lambda s: s.downstream_l2_current_a,
    )
)

# Main breaker rating sensor (v2 only, conditionally created)
MAIN_BREAKER_RATING_SENSOR: SpanPanelDataSensorEntityDescription = (
    SpanPanelDataSensorEntityDescription(
        key="main_breaker_rating",
        field_path="panel.main_breaker_rating_a",
        translation_key="main_breaker_rating",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.main_breaker_rating_a,
    )
)


class DeclaredPanelReading(NamedTuple):
    """A panel sensor created only where the panel declares the property it reads."""

    field_path: str
    """The snapshot field, as the adapter's field metadata names it."""

    description: SpanPanelDataSensorEntityDescription


# Panel readings the adapter's reference payload does not declare, so its
# reference metadata produces no row for them and each is `NO_SOURCE_FIELD` to
# the producible gate. Where a panel does declare one, the adapter publishes a
# resolved row for it, and that row is what creates the sensor
# (`sensor._declared`): a panel without the property gains no permanently
# unknown entity.
BUSBAR_CURRENT_SENSOR: Final = SpanPanelDataSensorEntityDescription(
    key="busbar_current",
    derived=DerivedReason.NO_SOURCE_FIELD,
    translation_key="busbar_current",
    device_class=SensorDeviceClass.CURRENT,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
    entity_category=EntityCategory.DIAGNOSTIC,
    suggested_display_precision=1,
    value_fn=lambda s: s.busbar_current_a,
)

FREQUENCY_SENSOR: Final = SpanPanelDataSensorEntityDescription(
    key="frequency",
    derived=DerivedReason.NO_SOURCE_FIELD,
    translation_key="frequency",
    device_class=SensorDeviceClass.FREQUENCY,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfFrequency.HERTZ,
    suggested_display_precision=2,
    value_fn=lambda s: s.frequency_hz,
)

UPSTREAM_PROTECTION_RATING_SENSOR: Final = SpanPanelDataSensorEntityDescription(
    key="upstream_protection_rating",
    derived=DerivedReason.NO_SOURCE_FIELD,
    translation_key="upstream_protection_rating",
    native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False,
    value_fn=lambda s: s.upstream_protection_rating_a,
)
"""The protection ahead of the upstream lugs, beside `main_breaker_rating` and shaped like it."""

DECLARED_PANEL_READINGS: Final = (
    DeclaredPanelReading("panel.busbar_current_a", BUSBAR_CURRENT_SENSOR),
    DeclaredPanelReading("panel.frequency_hz", FREQUENCY_SENSOR),
    DeclaredPanelReading("panel.upstream_protection_rating_a", UPSTREAM_PROTECTION_RATING_SENSOR),
)

# ---------------------------------------------------------------------------
# Shed forecast (v1.0 `shed-forecast`, conditionally created)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpanShedForecastRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for the backup-planning forecast sensors.

    Carries a second reader beside `value_fn`, which the other panel mixins do
    not need. The capability publishes each live estimate with a
    hypothetical-full-charge twin, and the twin refines the number on screen
    rather than standing on its own — so it belongs to the sensor as an
    attribute, and which twin belongs to which sensor is a fact about the
    pairing rather than about the entity class.

    Declared here so that pairing is data. Reading it off `description.key`
    inside the entity would put a string comparison between the two halves of
    something the catalog states outright, which is how a rename silently
    swaps two plausible-looking durations.
    """

    value_fn: Callable[[SpanPanelSnapshot], int | None]

    full_charge_attribute: str
    """Attribute name the hypothetical twin is published under."""

    full_charge_fn: Callable[[SpanPanelSnapshot], int | None]
    """Reads the twin. `None` when the panel does not publish it."""


@dataclass(frozen=True, kw_only=True)
class SpanShedForecastSensorEntityDescription(
    SensorEntityDescription, SpanShedForecastRequiredKeysMixin
):
    """Describes one of the two backup-planning forecast sensors."""


SHED_FORECAST_SENSORS: tuple[
    SpanShedForecastSensorEntityDescription,
    SpanShedForecastSensorEntityDescription,
] = (
    SpanShedForecastSensorEntityDescription(
        key="time_to_priority_shed",
        field_path="panel.shed_time_to_priority_shed_min",
        translation_key="time_to_priority_shed",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=lambda s: s.shed_time_to_priority_shed_min,
        full_charge_attribute="full_charge_time_to_priority_shed",
        full_charge_fn=lambda s: s.shed_full_charge_time_to_priority_shed_min,
    ),
    SpanShedForecastSensorEntityDescription(
        key="shed_total_time_remaining",
        field_path="panel.shed_total_time_remaining_min",
        translation_key="shed_total_time_remaining",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=lambda s: s.shed_total_time_remaining_min,
        full_charge_attribute="full_charge_total_time_remaining",
        full_charge_fn=lambda s: s.shed_full_charge_total_time_remaining_min,
    ),
)
"""The two live estimates from `energy.ebus.capability.shed-forecast` 0.1.

**Enabled by default, and not diagnostic.** These are the numbers a user plans a
backup around — how long before the panel starts shedding circuits, how long
before the battery is spent — so they belong beside the power and energy
sensors rather than under the diagnostics fold. That is the whole argument for
surfacing them ahead of the rest of the unread v1.0 surface.

**Plain `field_path` declarations.** The adapter maps both estimates, so the
producible gate covers them, and each gets its unit checked against the panel's
own `$description`, its Repair mention and its unavailability.

The two hypothetical-full-charge figures ride as attributes rather than as
sensors of their own. They answer "what would this installation give me from a
full battery", which moves when the hardware does and not as the battery
drains; a separate entity would put a near-constant on a graph beside the
countdown it qualifies.
"""


# ---------------------------------------------------------------------------
# Power Control System (v1.0 `pcs`, conditionally created)
# ---------------------------------------------------------------------------


class PcsConstraintFamily(NamedTuple):
    """One amps-native constraint class, and how to read its three properties.

    `energy.ebus.capability.pcs` 0.3 publishes each arbitration input as an
    identical `{<source>-import-limit, -enablement, -active}` triplet, and says
    so as a rule: a vendor "MAY publish further amps-native limits using the
    same triplet". So the four families are one shape repeated, and the
    attribute builder is written once over this table rather than four times
    over twelve field names — where a copied line would put an enablement in an
    active flag and still read plausibly.

    `attribute` is the name the limit is published under, and the enablement and
    active flags extend it. The names mirror the wire property ids so a user
    reading the catalog and a user reading the attribute list see the same
    words.
    """

    attribute: str
    limit_fn: Callable[[SpanPcsSnapshot], float | None]
    enablement_fn: Callable[[SpanPcsSnapshot], str | None]
    active_fn: Callable[[SpanPcsSnapshot], bool | None]


PCS_CONSTRAINT_FAMILIES: tuple[
    PcsConstraintFamily,
    PcsConstraintFamily,
    PcsConstraintFamily,
    PcsConstraintFamily,
] = (
    PcsConstraintFamily(
        attribute="feed_import_limit",
        limit_fn=lambda p: p.feed_import_limit_a,
        enablement_fn=lambda p: p.feed_import_limit_enablement,
        active_fn=lambda p: p.feed_import_limit_active,
    ),
    PcsConstraintFamily(
        attribute="operator_import_limit",
        limit_fn=lambda p: p.operator_import_limit_a,
        enablement_fn=lambda p: p.operator_import_limit_enablement,
        active_fn=lambda p: p.operator_import_limit_active,
    ),
    PcsConstraintFamily(
        attribute="off_grid_import_limit",
        limit_fn=lambda p: p.off_grid_import_limit_a,
        enablement_fn=lambda p: p.off_grid_import_limit_enablement,
        active_fn=lambda p: p.off_grid_import_limit_active,
    ),
    PcsConstraintFamily(
        attribute="requested_import_limit",
        limit_fn=lambda p: p.requested_import_limit_a,
        enablement_fn=lambda p: p.requested_import_limit_enablement,
        active_fn=lambda p: p.requested_import_limit_active,
    ),
)
"""The four constraint classes the catalog names, in the order it names them.

The FSR first because it is the only standing one: `feed_import_limit` is the
commissioned floor that "cannot be lost", and the other three are conditional —
an operator cap set over a fleet API, an islanded cap, and a limit the owner
asked for. A reader scanning the attributes meets the permanent one first.
"""


def _no_pcs_attributes(pcs: SpanPcsSnapshot) -> dict[str, float | str | bool]:
    """Return nothing — the default for a PCS sensor with no attributes of its own."""
    return {}


def pcs_arbitration_attributes(pcs: SpanPcsSnapshot) -> dict[str, float | str | bool]:
    """Return the arbitration inputs behind the effective import limit.

    They belong to the sensor that shows the limit itself.

    `capabilities/pcs.md` is explicit that what a PCS publishes is "the
    **result**: the effective `import-limit` and the `binding-constraint`". That
    is the entity; these are the working. Twelve of them, which is why they are
    attributes: a dashboard with twelve near-constant amperages on it is not a
    dashboard, and eleven of these move only when somebody reconfigures the
    panel.

    Each is omitted when the panel does not publish it, rather than appearing as
    `None`. Three of the four classes are `MAY`, so an absent family is
    conformant firmware; an attribute present and empty would read as a reading
    the panel failed to produce.

    `pcs_enabled` rides here rather than as its own entity because it is
    subsumed: the `pcs_active` binary sensor is the fact an automation triggers
    on, and a PCS that is not enabled cannot be active.
    """
    attributes: dict[str, float | str | bool] = {}

    if pcs.enabled is not None:
        attributes["pcs_enabled"] = pcs.enabled

    for family in PCS_CONSTRAINT_FAMILIES:
        limit = family.limit_fn(pcs)
        if limit is not None:
            attributes[family.attribute] = limit
        enablement = family.enablement_fn(pcs)
        if enablement is not None:
            attributes[f"{family.attribute}_enablement"] = enablement
        active = family.active_fn(pcs)
        if active is not None:
            attributes[f"{family.attribute}_active"] = active

    return attributes


@dataclass(frozen=True, kw_only=True)
class SpanPcsRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for the Power Control System sensors.

    Keyword-only for the reason `FieldPathDeclarationMixin` is: a mixin's fields
    flatten ahead of `EntityDescription.key`, which has no default, so a
    defaulted positional field here would make every description
    unconstructable.

    `attributes_fn` is carried on the description rather than decided inside the
    entity, for the reason the shed-forecast pairing is: the alternative is a
    comparison against `description.key` in `extra_state_attributes`, which puts
    a string match between an entity and the data it publishes and silently
    stops matching after a rename.
    """

    value_fn: Callable[[SpanPcsSnapshot], float | str | None]

    attributes_fn: Callable[[SpanPcsSnapshot], dict[str, float | str | bool]] = _no_pcs_attributes
    """What this sensor publishes beside its state. Empty for most."""


@dataclass(frozen=True, kw_only=True)
class SpanPcsSensorEntityDescription(SensorEntityDescription, SpanPcsRequiredKeysMixin):
    """Describes a Power Control System sensor entity."""


PCS_BINDING_CONSTRAINT_OPTIONS: tuple[str, ...] = (
    "fsr",
    "doe",
    "voltage",
    "off_grid",
    "requested",
    "operator",
    "none",
    "unknown",
)
"""`binding-constraint`'s enum, lowercased for Home Assistant's state keys.

The catalog's eight members, in its order. Publishers MAY extend the enum
through the property's Homie `$format`, so this is the interoperable core rather
than a closed set — a vendor value arrives as a state Home Assistant does not
recognise, which is a visible gap rather than a silent re-labelling.
"""


PCS_SENSORS: tuple[SpanPcsSensorEntityDescription, SpanPcsSensorEntityDescription] = (
    SpanPcsSensorEntityDescription(
        key="pcs_import_limit",
        field_path="pcs.import_limit_a",
        translation_key="pcs_import_limit",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        # Diagnostic, which is where this integration files a panel-level
        # electrical characteristic. The line is not "amps are diagnostic" --
        # `circuit_current` and `evse_advertised_current` are amps and are
        # correctly primary, because they are what a circuit or a charger is doing
        # right now. It is that the panel's own voltages, lug currents, breaker
        # ratings and limits describe the installation rather than its activity,
        # and all of those are diagnostic. `main_breaker_rating` is the closest
        # analogue -- also an ampere ceiling on the panel -- and so are both of
        # this sensor's own PCS siblings, which left this the only member of its
        # group on the primary card.
        #
        # It is a ceiling the panel arbitrated, not a measurement of what is
        # flowing, and it carries the four constraint limits it was arbitrated
        # from as attributes -- which is what a diagnostic looks like. The
        # category costs nothing operationally: it groups the entity on the device
        # page and keeps it out of auto-generated dashboards, and automations,
        # templates and long-term statistics are unaffected.
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
        value_fn=lambda p: p.import_limit_a,
        attributes_fn=pcs_arbitration_attributes,
    ),
    SpanPcsSensorEntityDescription(
        key="pcs_binding_constraint",
        field_path="pcs.binding_constraint",
        translation_key="pcs_binding_constraint",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=list(PCS_BINDING_CONSTRAINT_OPTIONS),
        value_fn=lambda p: None if p.binding_constraint is None else p.binding_constraint.lower(),
    ),
)
"""What the enclosure's Power Control System publishes as a result.

**The effective limit is the entity, and the arbitration is its attributes.**
The capability says the PCS reconciles every active import constraint — some of
them in watts on `doe`, some in volts on `voltage-response` — to one enforced
current limit, and that "what `pcs` publishes is the **result**". So the result
is what gets an entity a user can graph and alarm on. The twelve amps-native
inputs behind it are on that entity as attributes: they explain a number rather
than being numbers anyone watches, and eleven of them move only on
reconfiguration.

`pcs_binding_constraint` is the second half of that result and the reason the
first is interpretable — it names which constraint class won the `min()`, which
is the difference between "the panel is limiting me to 40 A" and "the panel is
limiting me to 40 A *because the utility sent an envelope*". Diagnostic and
enabled by default: it is short, it changes rarely, and it is useless filed
where nobody finds it.

**Enabled by default and not diagnostic, for the limit.** A PCS actively
throttling import is a fact about the user's electricity supply, not about the
integration's health.

**Plain `field_path` declarations.** The adapter maps both results, so the
producible gate covers them: `pcs_import_limit` gets unit validation against the
panel's own `$description`, and each sensor its Repair mention and its
unavailability when the panel stops resolving the property.
"""


# ---------------------------------------------------------------------------
# Circuit diagnostic sensors (promoted from attributes)
# ---------------------------------------------------------------------------

# Per-circuit current sensor (v2 only, conditionally created)
CIRCUIT_CURRENT_SENSOR: SpanPanelCircuitsSensorEntityDescription = (
    SpanPanelCircuitsSensorEntityDescription(
        key="circuit_current",
        field_path="circuit.current_a",
        name="Current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        value_fn=lambda c: c.current_a,
    )
)

# Per-circuit breaker rating sensor (v2 only, conditionally created)
CIRCUIT_BREAKER_RATING_SENSOR: SpanPanelCircuitsSensorEntityDescription = (
    SpanPanelCircuitsSensorEntityDescription(
        key="circuit_breaker_rating",
        field_path="circuit.breaker_rating_a",
        name="Breaker Rating",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda c: c.breaker_rating_a,
    )
)

# ---------------------------------------------------------------------------
# BESS metadata sensors (on BESS sub-device)
# ---------------------------------------------------------------------------

UNIT_COUNT_ATTRIBUTE: Final = "unit_count"
"""The nameplate sensors' attribute: how many physical units stand behind the battery or inverter."""


def _no_unit_attributes(_unit: SpanBatterySnapshot | SpanPVSnapshot) -> dict[str, int]:
    """Publish nothing beside the reading: every battery and PV metadata sensor but the nameplate ones."""
    return {}


def unit_count_attributes(unit: SpanBatterySnapshot | SpanPVSnapshot) -> dict[str, int]:
    """Return the unit's count as its `unit_count` attribute, where it is valued.

    The `attributes_fn` of the battery and PV Nameplate Capacity sensors.

    The `connection/count` of the one circuit or lugs device naming the battery
    or inverter, as the library reads it onto the unit's record. Omitted where
    that connection declares no count or has not published one, where no
    connection or more than one names the unit, and on a record describing
    several units together: the library leaves `unit_count` `None` in each, so
    an absent count is never shown as 0 or 1.

    An attribute of the nameplate sensor rather than a sensor of its own: it
    qualifies the rating beside it. It is read on every update, so a count the
    panel publishes, changes or withdraws shows at once, with no reload.
    """
    return {} if unit.unit_count is None else {UNIT_COUNT_ATTRIBUTE: unit.unit_count}


@dataclass(frozen=True)
class SpanBessMetadataRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for BESS metadata sensors."""

    value_fn: Callable[[SpanBatterySnapshot], float | str | None]


@dataclass(frozen=True, kw_only=True)
class SpanBessMetadataSensorEntityDescription(
    SensorEntityDescription, SpanBessMetadataRequiredKeysMixin
):
    """Describes a BESS metadata sensor entity.

    `attributes_fn` is carried on the description, as on
    `SpanPcsSensorEntityDescription` and for its reason: one entity class renders
    every sensor on a battery's card, and only the Nameplate Capacity carries the
    unit count (`unit_count_attributes`).
    """

    attributes_fn: Callable[[SpanBatterySnapshot], dict[str, int]] = _no_unit_attributes
    """What this sensor publishes beside its state, from the battery it reads. Empty for most."""


@dataclass(frozen=True)
class SpanMidRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for MID sensors."""

    value_fn: Callable[[SpanMidSnapshot], str | None]


@dataclass(frozen=True, kw_only=True)
class SpanMidSensorEntityDescription(SensorEntityDescription, SpanMidRequiredKeysMixin):
    """Describes a sensor on the Microgrid Interconnect Device."""


MID_SENSORS: tuple[SpanMidSensorEntityDescription, ...] = (
    SpanMidSensorEntityDescription(
        key="mid_grid_state",
        derived=DerivedReason.NO_SOURCE_FIELD,
        translation_key="mid_grid_state",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=["up", "down", "degraded", "unknown"],
        value_fn=lambda m: (m.grid_state or "unknown").lower(),
    ),
)
"""Sensors on the MID device.

Only `grid-state` — utility-supply health, which no other entity reports, and the
one non-metadata addition the MID brings.

Islanding state and the grid-forming entity are deliberately *not* duplicated here.
Both already reach a user through entities that predate the MID device — `dsm_state`
and `grid_forming_entity` on the panel — and those must keep their ids and their
history.
Showing the same fact twice is not the benign cell of the absorb-or-surface policy;
adding a fact nobody had is.
"""


BESS_METADATA_SENSORS: tuple[
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
] = (
    SpanBessMetadataSensorEntityDescription(
        key="vendor",
        field_path="battery.vendor_name",
        translation_key="bess_vendor",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda b: b.vendor_name,
    ),
    SpanBessMetadataSensorEntityDescription(
        key="model",
        field_path="battery.model",
        translation_key="bess_model",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda b: b.model,
    ),
    SpanBessMetadataSensorEntityDescription(
        key="part_number",
        field_path="battery.part_number",
        translation_key="bess_part_number",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda b: b.part_number,
    ),
    SpanBessMetadataSensorEntityDescription(
        key="serial_number",
        field_path="battery.serial_number",
        translation_key="bess_serial_number",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda b: b.serial_number,
    ),
    SpanBessMetadataSensorEntityDescription(
        key="firmware_version",
        field_path="battery.software_version",
        translation_key="bess_firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda b: b.software_version,
    ),
    SpanBessMetadataSensorEntityDescription(
        key="nameplate_capacity",
        field_path="battery.nameplate_capacity_kwh",
        translation_key="bess_nameplate_capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        attributes_fn=unit_count_attributes,
        value_fn=lambda b: b.nameplate_capacity_kwh,
    ),
    SpanBessMetadataSensorEntityDescription(
        key="soe_kwh",
        field_path="battery.soe_kwh",
        translation_key="bess_soe_kwh",
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
        value_fn=lambda b: b.soe_kwh,
    ),
)

BESS_METER_POWER_SENSOR: Final = SpanBessMetadataSensorEntityDescription(
    key="meter_power",
    field_path="battery.power_w",
    translation_key="bess_meter_power",
    device_class=SensorDeviceClass.POWER,
    state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfPower.WATT,
    suggested_display_precision=0,
    value_fn=lambda b: b.power_w,
)
"""Meter Power: the battery's own meter, discharge-positive; the first of `BESS_TELEMETRY_SENSORS`."""

BESS_TELEMETRY_SENSORS: tuple[
    SpanBessMetadataSensorEntityDescription,
    SpanBessMetadataSensorEntityDescription,
] = (
    BESS_METER_POWER_SENSOR,
    SpanBessMetadataSensorEntityDescription(
        key="communication_state",
        field_path="battery.communication_state",
        translation_key="bess_communication_state",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        options=["ok", "degraded", "lost", "unknown"],
        value_fn=lambda b: None if b.communication_state is None else b.communication_state.lower(),
    ),
)
"""What the BESS reports about *itself*, as opposed to what the panel reports about it.

Separate from `BESS_METADATA_SENSORS` because these are created conditionally and
those are not. Every metadata sensor exists on any commissioned BESS, filled or
empty. These two come from capability nodes a BESS may simply not have, so
absence has to mean no entity rather than a permanently unknown one, and mixing
the two rules into one tuple would mean deciding per description which applied.

**Power is enabled by default and not diagnostic; communication state is
neither.** The battery's own charge/discharge figure is a reading a user graphs
and automates on. Its link health is a fault signal, so it lands the way the
other diagnostics do, off by default.

**`bess_meter_power` is not `battery_power`, and the names say so.** The existing
`battery_power` sensor reads `panel.power_flow_battery`, the enclosure's own
arbitrated flow figure; this one reads the BESS's `meter/active-power`, the
battery's own meter.

**They agree, and this is why.** Through firmware r202633 both wire properties
carry the *same* sign as each other -- a live panel capture and `ebus-panel-sim`
0.6.0 both publish `-3500.0` for the pair -- and each path applies exactly one
negation. From r202639 the BESS meter is published as the negation of the flow
figure and the library passes it through instead, so the two entities land on one
convention on either firmware. A sensor whose sign contradicted the one beside it
would be worse than no sensor.

**The shared convention is discharge-positive, and that was measured.** This
docstring used to claim charge-positive. Driving the producer into
self-consumption with the grid at zero forces the direction -- PV 4181 W plus
battery 1917 W meeting a 6099 W load, so the battery is discharging -- and both
sensors read `+1917.49`. Positive means the battery is *discharging*.

That is the same convention the other three power-flow sensors follow, which is
why it is right rather than merely consistent: `pv_power` is positive while
producing, `grid_power_flow` positive while importing, `battery_power` positive
while discharging. Every one is "positive means power flowing toward the house",
and each is reached by the same single negation of a wire value in the opposite
frame. The library's helper was renamed `_charge_positive` -> `_discharge_positive`
for the same reason.

**What is settled is that the sign did not regress.** `BATTERY_POWER_SENSOR`
reads the same source with the same single negation, device and state class
as the one released in 2.0.8, and the library passes `power_flow_battery`
through untouched. Whatever a live panel showed then, it shows now -- except
that an unpublished value now reads unknown where 2.0.8 reported 0 W. `bess_meter_power` was briefly withdrawn on the belief that it would
disagree with its neighbor on real firmware; the capture showed the two wire
properties aligned on the panel *and* on the emitter, so it cannot, and it is
restored.

**The library picks the frame, not this integration.** It reads the release
build number from the panel's firmware version and, where that does not parse,
compares the BESS meter's sign with `power-flows/battery`. `battery.power_w`
arrives discharge-positive on every firmware, so this sensor reads it as is.

**Plain `field_path` declarations.** The adapter maps both properties, so the
producible gate covers them: `bess_meter_power` gets its unit checked against
the BESS's own `$description`, and each sensor its Repair mention and its
unavailability when the panel stops resolving the property.
"""

BESS_UNIT_BATTERY_SENSOR: SpanBessMetadataSensorEntityDescription = (
    SpanBessMetadataSensorEntityDescription(
        key="battery_level",
        field_path=BATTERY_SENSOR.field_path,
        translation_key=BATTERY_SENSOR.translation_key,
        native_unit_of_measurement=BATTERY_SENSOR.native_unit_of_measurement,
        state_class=BATTERY_SENSOR.state_class,
        suggested_display_precision=BATTERY_SENSOR.suggested_display_precision,
        device_class=BATTERY_SENSOR.device_class,
        value_fn=lambda b: b.soe_percentage,
    )
)
"""`BATTERY_SENSOR` on the card of a battery the battery card does not read.

The same source field, translation, unit, class and precision, under the key
`battery_level`, which the card's unique ids carry. `BATTERY_SENSOR` keeps the
key it has always had, `storage_battery_percentage`, which the battery card's
panel-scoped id is built from; an own card has no such id to keep. Typed as a
metadata description so that one entity class renders every sensor on an own
card, as `SpanPVInverterSensor` renders every sensor on an inverter's.
"""

# ---------------------------------------------------------------------------
# PV metadata sensors (on the solar sub-device, or on each inverter's)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpanPVMetadataRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for PV metadata sensors.

    The value_fn takes one inverter's snapshot, as the BESS metadata ones take
    the battery's, so the same three descriptions serve the Solar card, through
    `pv_binding`, and each inverter's own card.
    """

    value_fn: Callable[[SpanPVSnapshot], float | str | None]


@dataclass(frozen=True, kw_only=True)
class SpanPVMetadataSensorEntityDescription(
    SensorEntityDescription, SpanPVMetadataRequiredKeysMixin
):
    """Describes a PV metadata sensor entity.

    `attributes_fn` as on `SpanBessMetadataSensorEntityDescription`: only the PV
    Nameplate Capacity carries the unit count.
    """

    attributes_fn: Callable[[SpanPVSnapshot], dict[str, int]] = _no_unit_attributes
    """What this sensor publishes beside its state, from the inverter it reads. Empty for most."""


PV_METADATA_SENSORS: tuple[
    SpanPVMetadataSensorEntityDescription,
    SpanPVMetadataSensorEntityDescription,
    SpanPVMetadataSensorEntityDescription,
] = (
    SpanPVMetadataSensorEntityDescription(
        key="pv_vendor",
        field_path="pv.vendor_name",
        translation_key="pv_vendor",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda pv: pv.vendor_name,
    ),
    SpanPVMetadataSensorEntityDescription(
        key="pv_product",
        field_path="pv.model",
        translation_key="pv_product",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda pv: pv.model,
    ),
    SpanPVMetadataSensorEntityDescription(
        key="pv_nameplate_capacity",
        field_path="pv.nameplate_capacity_w",
        translation_key="pv_nameplate_capacity",
        native_unit_of_measurement=UnitOfPower.WATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        # The array's DC size as recorded at installation: informational, and
        # never a limit on what `pv_power` can read. The name stays
        # "PV Nameplate Capacity" because renaming it would change the entity id
        # every new installation derives.
        attributes_fn=unit_count_attributes,
        value_fn=lambda pv: pv.nameplate_capacity_w,
    ),
)


# Panel power sensor definitions
CURRENT_POWER_SENSOR: Final = SpanPanelDataSensorEntityDescription(
    key="instantGridPowerW",
    field_path="panel.instant_grid_power_w",
    translation_key="instant_grid_power",
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=lambda s: s.instant_grid_power_w,
)
"""Current Power: the upstream lugs' meter, rendered by `SpanPanelCurrentPowerSensor`."""

FEEDTHROUGH_POWER_SENSOR: Final = SpanPanelDataSensorEntityDescription(
    key="feedthroughPowerW",
    field_path="panel.feedthrough_power_w",
    # Unreliable in the SPAN API; see the module docstring (#234).
    entity_registry_enabled_default=False,
    translation_key="feedthrough_power",
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=lambda s: s.feedthrough_power_w,
)
"""Feed Through Power: the downstream lugs' meter, rendered by `SpanPanelFeedthroughPowerSensor`."""

PANEL_POWER_SENSORS: tuple[
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
] = (CURRENT_POWER_SENSOR, FEEDTHROUGH_POWER_SENSOR)

# Battery power sensor (conditionally created when BESS is commissioned)
BATTERY_POWER_SENSOR: SpanPanelDataSensorEntityDescription = SpanPanelDataSensorEntityDescription(
    key="batteryPowerW",
    field_path="panel.power_flow_battery",
    translation_key="battery_power",
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=lambda s: _negated(s.power_flow_battery),
)

# PV power sensor (conditionally created when PV is commissioned)
PV_POWER_SENSOR: SpanPanelDataSensorEntityDescription = SpanPanelDataSensorEntityDescription(
    key="pvPowerW",
    field_path="panel.power_flow_pv",
    translation_key="pv_power",
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=lambda s: _negated(s.power_flow_pv),
)

PV_POWER_FLOW_SENSOR: SpanPanelDataSensorEntityDescription = replace(
    PV_POWER_SENSOR, key="pv_power_flow", translation_key="pv_power_flow"
)
"""PV Power Flow: the panel's own reading of the site's solar, on the panel's device.

PV Power's description under a key of its own, so a unique id of its own. PV
Power is the Solar card's reading; this is the site's total wherever the solar
is.
"""

BATTERY_POWER_FLOW_SENSOR: SpanPanelDataSensorEntityDescription = replace(
    BATTERY_POWER_SENSOR, key="battery_power_flow", translation_key="battery_power_flow"
)
"""Battery Power Flow: the panel's own reading of the site's battery flow, on the panel's device; see `PV_POWER_FLOW_SENSOR`."""


def _delivered(circuit: SpanCircuitSnapshot) -> float | None:
    """Return a feeding circuit's power as its unit delivers it: positive while the unit delivers to the house.

    The library reads `instant_power_w` in one of two frames. A breaker in the
    panel is into-the-device, a load reading positive, so a unit delivering
    through it reads negative there and is negated here. A meter outside the
    panel (`measures_outside_panel`) is import-positive, positive while power
    flows into the panel, which is the unit delivering, so it is read as
    published. An inverter producing and a battery discharging both deliver, so
    both read positive in either case; through a breaker, the inverter's as its
    generation circuit's Power does and the battery's as its own meter does
    (`bess_meter_power`, discharge-positive). `None`, never 0, where the
    circuit publishes no reading.
    """
    if circuit.measures_outside_panel:
        return circuit.instant_power_w
    return _negated(circuit.instant_power_w)


PV_POWER_FROM_FEED_SENSOR: Final = SpanPanelCircuitsSensorEntityDescription(
    key=PV_POWER_SENSOR.key,
    field_path="circuit.instant_power_w",
    translation_key=PV_POWER_SENSOR.translation_key,
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=_delivered,
)
"""PV Power on the Solar card, read from the circuit that feeds the inverter the card describes.

`PV_POWER_SENSOR`'s key, so the same unique id, and its label; the reading
is the feeding circuit's, through the gate the circuit's own Power passes
(`circuit.instant_power_w`). The card reads the flow instead where no circuit
feeds what it describes (`pv_binding.solar_card_feed`).
"""

BATTERY_POWER_FROM_FEED_SENSOR: Final = replace(
    PV_POWER_FROM_FEED_SENSOR,
    key=BATTERY_POWER_SENSOR.key,
    translation_key=BATTERY_POWER_SENSOR.translation_key,
)
"""Battery Power on the battery card, read from the circuit that feeds its bound battery; see `bess_binding.battery_card_feed`."""

PV_INVERTER_POWER_SENSOR: Final = replace(PV_POWER_FROM_FEED_SENSOR, key="pv_power")
"""PV Power on a further inverter's own card, read from the circuit that feeds it, built only where one does."""

BESS_UNIT_POWER_SENSOR: Final = replace(BATTERY_POWER_FROM_FEED_SENSOR, key="battery_power")
"""Battery Power on a further battery's own card, read from the circuit that feeds it; see `bess_binding.own_card_feed`."""

# Grid power flow sensor (conditionally created when power-flows data is available)
GRID_POWER_FLOW_SENSOR: SpanPanelDataSensorEntityDescription = SpanPanelDataSensorEntityDescription(
    key="gridPowerFlowW",
    field_path="panel.power_flow_grid",
    translation_key="grid_power_flow",
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=lambda s: _negated(s.power_flow_grid),
)

# Site power sensor (conditionally created when power-flows data is available)
SITE_POWER_SENSOR: SpanPanelDataSensorEntityDescription = SpanPanelDataSensorEntityDescription(
    key="sitePowerW",
    field_path="panel.power_flow_site",
    translation_key="site_power",
    native_unit_of_measurement=UnitOfPower.WATT,
    state_class=SensorStateClass.MEASUREMENT,
    suggested_display_precision=0,
    device_class=SensorDeviceClass.POWER,
    value_fn=lambda s: s.power_flow_site,
)

# Each meter's Net, declared once: the description's value function and the
# sensor's dip adjustment both read the orientation here.
_MAIN_METER_NET_ENERGY: Final = NetEnergy[SpanPanelSnapshot](
    orientation_of=panel_meter_net_orientation,
    consumed=lambda s: s.main_meter_energy_consumed_wh,
    produced=lambda s: s.main_meter_energy_produced_wh,
)

# Through the same path as the others. Its counters are `TOTAL` and never
# compensated, so their offsets, and with them its adjustment, are zero.
_FEEDTHROUGH_NET_ENERGY: Final = NetEnergy[SpanPanelSnapshot](
    orientation_of=panel_meter_net_orientation,
    consumed=lambda s: s.feedthrough_energy_consumed_wh,
    produced=lambda s: s.feedthrough_energy_produced_wh,
)

_CIRCUIT_NET_ENERGY: Final = NetEnergy[SpanCircuitSnapshot](
    orientation_of=circuit_net_orientation,
    consumed=lambda c: c.consumed_energy_wh,
    produced=lambda c: c.produced_energy_wh,
)

# Panel energy sensor definitions
# Net is listed after its Produced and Consumed siblings, and the order is
# load-bearing. Net reads their dip offsets during the same coordinator
# fan-out; listeners run in the order the entities were added, and the
# platform adds them in this order. Listed earlier, Net would add the previous
# update's offsets and show a one-update spike whenever a dip is booked.
# `tests/test_net_energy_fanout.py` pins it.
PANEL_ENERGY_SENSORS: tuple[
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
] = (
    SpanPanelDataSensorEntityDescription(
        key="mainMeterEnergyProducedWh",
        energy_role=EnergyRole.PRODUCED,
        panel_meter=PanelMeter.MAIN_METER,
        field_path="panel.main_meter_energy_produced_wh",
        translation_key="main_meter_produced_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=lambda s: s.main_meter_energy_produced_wh,
    ),
    SpanPanelDataSensorEntityDescription(
        key="mainMeterEnergyConsumedWh",
        energy_role=EnergyRole.CONSUMED,
        panel_meter=PanelMeter.MAIN_METER,
        field_path="panel.main_meter_energy_consumed_wh",
        translation_key="main_meter_consumed_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=lambda s: s.main_meter_energy_consumed_wh,
    ),
    SpanPanelDataSensorEntityDescription(
        key="feedthroughEnergyProducedWh",
        energy_role=EnergyRole.PRODUCED,
        panel_meter=PanelMeter.FEEDTHROUGH,
        field_path="panel.feedthrough_energy_produced_wh",
        # Unreliable in the SPAN API; see the module docstring (#234).
        entity_registry_enabled_default=False,
        translation_key="feedthrough_produced_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=lambda s: s.feedthrough_energy_produced_wh,
    ),
    SpanPanelDataSensorEntityDescription(
        key="feedthroughEnergyConsumedWh",
        energy_role=EnergyRole.CONSUMED,
        panel_meter=PanelMeter.FEEDTHROUGH,
        field_path="panel.feedthrough_energy_consumed_wh",
        # Unreliable in the SPAN API; see the module docstring (#234).
        entity_registry_enabled_default=False,
        translation_key="feedthrough_consumed_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=lambda s: s.feedthrough_energy_consumed_wh,
    ),
    SpanPanelDataSensorEntityDescription(
        key="mainMeterNetEnergyWh",
        energy_role=EnergyRole.NET,
        panel_meter=PanelMeter.MAIN_METER,
        net_energy=_MAIN_METER_NET_ENERGY,
        derived=DerivedReason.MULTIPLE_FIELDS,
        translation_key="main_meter_net_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        value_fn=_MAIN_METER_NET_ENERGY.value,
    ),
    SpanPanelDataSensorEntityDescription(
        key="feedthroughNetEnergyWh",
        energy_role=EnergyRole.NET,
        panel_meter=PanelMeter.FEEDTHROUGH,
        net_energy=_FEEDTHROUGH_NET_ENERGY,
        derived=DerivedReason.MULTIPLE_FIELDS,
        translation_key="feedthrough_net_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        entity_registry_enabled_default=False,
        value_fn=_FEEDTHROUGH_NET_ENERGY.value,
    ),
)

# Circuit sensor definitions
# Net is listed after its Produced and Consumed siblings, and the order is
# load-bearing. Net reads their dip offsets during the same coordinator
# fan-out; listeners run in the order the entities were added, and the
# platform adds them in this order. Listed earlier, Net would add the previous
# update's offsets and show a one-update spike whenever a dip is booked.
# `tests/test_net_energy_fanout.py` pins it.
CIRCUIT_SENSORS: tuple[
    SpanPanelCircuitsSensorEntityDescription,
    SpanPanelCircuitsSensorEntityDescription,
    SpanPanelCircuitsSensorEntityDescription,
    SpanPanelCircuitsSensorEntityDescription,
] = (
    SpanPanelCircuitsSensorEntityDescription(
        key="circuit_power",
        field_path="circuit.instant_power_w",
        name="Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.POWER,
        value_fn=lambda c: (
            _negated(c.instant_power_w) if circuit_is_generation(c) else c.instant_power_w
        ),
        entity_registry_enabled_default=True,
        entity_registry_visible_default=True,
    ),
    SpanPanelCircuitsSensorEntityDescription(
        key="circuit_energy_produced",
        energy_role=EnergyRole.PRODUCED,
        field_path="circuit.produced_energy_wh",
        name="Produced Energy",
        legacy_names=("Energy Produced",),
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=lambda c: c.produced_energy_wh,
        entity_registry_enabled_default=True,
        entity_registry_visible_default=True,
    ),
    SpanPanelCircuitsSensorEntityDescription(
        key="circuit_energy_consumed",
        energy_role=EnergyRole.CONSUMED,
        field_path="circuit.consumed_energy_wh",
        name="Consumed Energy",
        legacy_names=("Energy Consumed",),
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=lambda c: c.consumed_energy_wh,
        entity_registry_enabled_default=True,
        entity_registry_visible_default=True,
    ),
    SpanPanelCircuitsSensorEntityDescription(
        key="circuit_energy_net",
        energy_role=EnergyRole.NET,
        net_energy=_CIRCUIT_NET_ENERGY,
        derived=DerivedReason.MULTIPLE_FIELDS,
        name="Net Energy",
        legacy_names=("Energy Net",),
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.ENERGY,
        value_fn=_CIRCUIT_NET_ENERGY.value,
        entity_registry_enabled_default=True,
        entity_registry_visible_default=True,
    ),
)


def circuit_sensor_descriptions(
    circuit: SpanCircuitSnapshot, options: Mapping[str, object]
) -> tuple[SpanPanelCircuitsSensorEntityDescription, ...]:
    """Return the sensors a setup under `options` builds for a circuit, in the order it adds them.

    The one answer to which of a circuit's sensors exist. The sensor platform
    reads it to build them, and the conversion to circuit devices reads it to
    tell which registry rows a platform is about to add again
    (`circuit_device_conversion`). Two copies would drift, and a row converted
    for an entity no platform then adds keeps an ID base that no longer fits
    the device it was moved to.

    - Power and the two energy counters, always.
    - Net Energy, unless the entry's options switch circuit net energy off.
    - Current and Breaker Rating, only where the circuit publishes the value.

    `CIRCUIT_SENSORS` keeps its order, which Net Energy depends on.
    """
    net_energy = options.get(ENABLE_CIRCUIT_NET_ENERGY_SENSORS, True)
    descriptions = [
        description
        for description in CIRCUIT_SENSORS
        if net_energy or description.energy_role is not EnergyRole.NET
    ]
    if circuit.current_a is not None:
        descriptions.append(CIRCUIT_CURRENT_SENSOR)
    if circuit.breaker_rating_a is not None:
        descriptions.append(CIRCUIT_BREAKER_RATING_SENSOR)
    return tuple(descriptions)


# ---------------------------------------------------------------------------
# EVSE (EV Charger) sensor definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpanEvseRequiredKeysMixin(FieldPathDeclarationMixin):
    """Required keys mixin for EVSE sensors."""

    value_fn: Callable[[SpanEvseSnapshot], float | str | None]


@dataclass(frozen=True, kw_only=True)
class SpanEvseSensorEntityDescription(SensorEntityDescription, SpanEvseRequiredKeysMixin):
    """Describes an EVSE sensor entity."""


EVSE_SENSORS: tuple[
    SpanEvseSensorEntityDescription,
    SpanEvseSensorEntityDescription,
    SpanEvseSensorEntityDescription,
    SpanEvseSensorEntityDescription,
] = (
    SpanEvseSensorEntityDescription(
        key="evse_status",
        field_path="evse.status",
        translation_key="evse_status",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "available",
            "charging",
            "faulted",
            "finishing",
            "preparing",
            "reserved",
            "suspended_ev",
            "suspended_evse",
            "unavailable",
            "unknown",
        ],
        value_fn=lambda e: e.status or "unknown",
    ),
    SpanEvseSensorEntityDescription(
        key="evse_advertised_current",
        field_path="evse.advertised_current_a",
        translation_key="evse_advertised_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
        suggested_display_precision=1,
        value_fn=lambda e: e.advertised_current_a,
    ),
    SpanEvseSensorEntityDescription(
        key="evse_lock_state",
        field_path="evse.lock_state",
        translation_key="evse_lock_state",
        device_class=SensorDeviceClass.ENUM,
        options=["locked", "unlocked", "unknown"],
        value_fn=lambda e: e.lock_state or "unknown",
    ),
    # The charger's SKU, shaped like `bess_part_number`: build metadata, so
    # diagnostic and off by default, and a plain `field_path` because the
    # adapter maps the property, `info/part-number`. It was the one unread
    # declaration whose promotion the producible gate could demand, and adding
    # the schema_1 metadata row is what demanded it.
    SpanEvseSensorEntityDescription(
        key="evse_part_number",
        field_path="evse.part_number",
        translation_key="evse_part_number",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda e: e.part_number,
    ),
)


def all_sensor_descriptions() -> tuple[SensorEntityDescription, ...]:
    """Every sensor description, without deduplication.

    A tuple rather than a dict because no one key identifies every description:
    `description.key` and `field_path` are different namespaces, and not every
    description names a field. Callers key by whichever suits them; see
    `sensor_descriptions_by_field_path`.
    """
    return (
        *PANEL_DATA_STATUS_SENSORS,
        *STATUS_SENSORS,
        *MID_SENSORS,
        *BESS_METADATA_SENSORS,
        *BESS_TELEMETRY_SENSORS,
        *PCS_SENSORS,
        *PV_METADATA_SENSORS,
        *PANEL_POWER_SENSORS,
        *PANEL_ENERGY_SENSORS,
        *CIRCUIT_SENSORS,
        *EVSE_SENSORS,
        *SHED_FORECAST_SENSORS,
        BATTERY_SENSOR,
        BESS_UNIT_BATTERY_SENSOR,
        BATTERY_POWER_SENSOR,
        PV_POWER_SENSOR,
        BATTERY_POWER_FLOW_SENSOR,
        PV_POWER_FLOW_SENSOR,
        PV_POWER_FROM_FEED_SENSOR,
        BATTERY_POWER_FROM_FEED_SENSOR,
        PV_INVERTER_POWER_SENSOR,
        BESS_UNIT_POWER_SENSOR,
        GRID_POWER_FLOW_SENSOR,
        SITE_POWER_SENSOR,
        L1_VOLTAGE_SENSOR,
        L2_VOLTAGE_SENSOR,
        UPSTREAM_L1_CURRENT_SENSOR,
        UPSTREAM_L2_CURRENT_SENSOR,
        DOWNSTREAM_L1_CURRENT_SENSOR,
        DOWNSTREAM_L2_CURRENT_SENSOR,
        MAIN_BREAKER_RATING_SENSOR,
        *(reading.description for reading in DECLARED_PANEL_READINGS),
        CIRCUIT_CURRENT_SENSOR,
        CIRCUIT_BREAKER_RATING_SENSOR,
    )


def sensor_descriptions_by_field_path() -> dict[str, SensorEntityDescription]:
    """Every sensor description with a source field, keyed by that field path.

    Keyed by field path because that is how the adapter keys its metadata;
    `description.key` is a different namespace and would not line up.
    Descriptions that name no field are excluded — they read several fields, or
    none, so no single path identifies them.

    A `NO_SOURCE_FIELD` description that names its field is included too. The
    adapter maps no row for such a field, so validation never consults its
    entry here; including it keeps this map a plain index of what each sensor
    names rather than a second copy of the gate's rule.

    A field path can have more than one reader: Battery Power and Battery
    Power Flow read the same flow, as PV Power and PV Power Flow do, and a
    unit's power read from its feeding circuit reads `circuit.instant_power_w`
    as the circuit's Power does. Only the
    first is kept, which is safe only while the readers agree on
    `native_unit_of_measurement`, all this map is consulted for;
    `test_readers_of_the_same_field_path_agree_on_unit` pins that rather than
    leaving it to chance.

    Lives here rather than at the call site so no consumer has to know how a
    description declares its field; `field_paths.iter_source_field_declarations`
    holds that rule.
    """
    by_field_path: dict[str, SensorEntityDescription] = {}
    for field_path, description in iter_source_field_declarations(all_sensor_descriptions()):
        by_field_path.setdefault(field_path, description)
    return by_field_path
