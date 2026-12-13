"""Panel-level sensors for Span Panel integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, NotRequired, TypedDict

from homeassistant.helpers.device_registry import DeviceInfo
from span_panel_api import (
    FeedsRole,
    SpanBatterySnapshot,
    SpanMidSnapshot,
    SpanPanelSnapshot,
    SpanPcsSnapshot,
    SpanPVSnapshot,
)

from .coordinator import SpanPanelCoordinator
from .energy_orientation import EnergyBinding
from .helpers import (
    build_bess_unique_id_for_entry,
    build_bess_unit_unique_id_for_entry,
    build_mid_unique_id_for_entry,
    build_pv_inverter_unique_id_for_entry,
    construct_panel_unique_id_for_entry,
    construct_synthetic_unique_id_for_entry,
    get_panel_entity_suffix,
    has_mid,
    has_pcs,
)
from .sensor_base import SpanEnergySensorBase, SpanSensorBase
from .sensor_definitions import (
    UNIT_COUNT_ATTRIBUTE,
    SpanBessMetadataSensorEntityDescription,
    SpanMidSensorEntityDescription,
    SpanPanelBatterySensorEntityDescription,
    SpanPanelDataSensorEntityDescription,
    SpanPanelStatusSensorEntityDescription,
    SpanPcsSensorEntityDescription,
    SpanPVMetadataSensorEntityDescription,
    SpanShedForecastSensorEntityDescription,
)
from .util import EMPTY_PV, resolve_sub_device_info

if TYPE_CHECKING:
    from datetime import date, datetime
    from decimal import Decimal

    from homeassistant.helpers.typing import StateType

    from .bess_binding import BessBinding, OwnBatteryCard
    from .pv_binding import PvBinding


# Keys from the panel sensors' extra_state_attributes that we omit from the
# recorder, one set per class that publishes them. Each changes only when the panel
# is rewired or recommissioned, its service re-rated or its firmware updated. On
# the panel power sensors, `amperage` beside them changes with every reading, and
# each such change would otherwise copy them into a new attribute row: `voltage` on
# every one of them (SpanPanelPowerSensor, whose set its Current Power and Feed
# Through Power subclasses carry in), and each subclass's own keys beside it. The
# software version sensor's `data_model_version` and `panel_size` are kept out with
# them. They stay on the live entity for the UI and automations. `amperage` and
# `grid_forming_device` are not among them: one follows the reading, the other names
# whichever device forms the grid now, and both are history worth keeping.
PANEL_POWER_SENSOR_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset({"voltage"})


class PowerAttributes(TypedDict):
    """What a power sensor publishes beside its reading (`power_attributes`)."""

    voltage: int
    amperage: float | None


class CurrentPowerAttributes(PowerAttributes):
    """Current Power's attributes: the power ones, and where the panel sits in the feed where it has said."""

    at_service_entrance: NotRequired[bool | None]
    fed_by_device_type: NotRequired[str]
    service_rating: NotRequired[int]


class FeedthroughPowerAttributes(PowerAttributes):
    """Feed Through Power's attributes: the power ones, and what the feedthrough feeds where the panel has said."""

    feeds_role: NotRequired[FeedsRole]


def power_attributes(value: StateType | date | datetime | Decimal) -> PowerAttributes:
    """Return what a power sensor publishes beside its reading: the voltage, and the amperage it implies.

    The standard panel voltage, and the amperage the reading implies at it
    (P = V * I, so I = P / V). A power the panel did not report, offline or
    otherwise, has no amperage either. Shared by the panel's power sensors and
    a unit's power read from its feeding circuit (`sensor_feed`), which record
    `voltage` alike (`PANEL_POWER_SENSOR_UNRECORDED_ATTRIBUTES`).
    """
    amperage = round(float(value) / 240.0, 2) if isinstance(value, int | float) else None
    return PowerAttributes(voltage=240, amperage=amperage)


_CURRENT_POWER_SENSOR_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset(
    {"at_service_entrance", "fed_by_device_type", "service_rating"}
)
_FEEDTHROUGH_POWER_SENSOR_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset({"feeds_role"})
_SOFTWARE_VERSION_SENSOR_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset(
    {"data_model_version", "panel_size"}
)

# The nameplate sensors' unit count changes only when units are added or removed,
# so it is kept out of the recorder as the fixed keys above are, and stays on the
# live entity for the UI and automations. On the four classes that render the
# battery and PV metadata; only a nameplate sensor publishes it.
_UNIT_COUNT_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset({UNIT_COUNT_ATTRIBUTE})


def _grid_forming_device_name(snapshot: SpanPanelSnapshot) -> str | None:
    """Return the forming device's readable name, when the library knows it.

    The state stays the source *class* — `GRID`, `BATTERY`, `PV` — because that is the
    closed enum automations compare against and it must not change. The MID also names
    *which* device, and that belongs here: an attribute refines a value already on
    screen without adding entity-list noise, and cannot break an automation that never
    referenced it.

    Deliberately the display name and not the wire id. `sim-40t-001-SIM-BESS-40T-001` is
    a Homie device id, not a Home Assistant one, and an opaque string on a dashboard is
    worse than none. The id stays in the snapshot for correlation and diagnostics.

    `None` on a panel that declares no MID, so the attribute simply does not appear
    there. The conditional is about what the *panel* publishes, not about which library
    is installed.
    """
    mid = snapshot.mid
    if mid is None:
        return None
    return mid.grid_forming_device_name


def _shed_policy_attributes(snapshot: SpanPanelSnapshot) -> dict[str, Any]:
    """Render the shed policy for a person rather than as a JSON blob.

    `shed/policy` is one `json` property carrying an algorithm name and its
    parameters, and the two SoC thresholds inside it are the numbers that make
    the panel's shedding behaviour predictable -- what state of charge sheds the
    SOC_THRESHOLD circuits, and what state of charge brings them back.

    **The raw document survives whenever the parse did not fully succeed.** The
    property's `$format` schema is versioned in its own `$id`, which is the
    publisher saying a different algorithm may arrive; when one does, the
    library reports its name and no thresholds, and showing the document beside
    the name is strictly more than showing nothing. A user can read it; an
    exception would have taken the sensor down instead.

    Absent members are omitted rather than rendered as `None`, matching the
    forecast sensors: an empty attribute reads as a value the panel failed to
    produce, a missing one as firmware that does not carry it.
    """
    attributes: dict[str, Any] = {}
    if snapshot.shed_policy_algorithm is not None:
        attributes["shed_algorithm"] = snapshot.shed_policy_algorithm
    if snapshot.shed_soc_threshold_shed_percent is not None:
        attributes["soc_threshold_shed"] = snapshot.shed_soc_threshold_shed_percent
    if snapshot.shed_soc_threshold_release_percent is not None:
        attributes["soc_threshold_release"] = snapshot.shed_soc_threshold_release_percent
    thresholds_complete = (
        snapshot.shed_soc_threshold_shed_percent is not None
        and snapshot.shed_soc_threshold_release_percent is not None
    )
    if not thresholds_complete and snapshot.shed_policy is not None:
        attributes["shed_policy"] = snapshot.shed_policy
    return attributes


class SpanPanelPanelStatus(SpanSensorBase[SpanPanelDataSensorEntityDescription, SpanPanelSnapshot]):
    """Span Panel data status sensor entity."""

    # `_residual_field_paths` stays empty on purpose. The four `panel.shed_*`
    # policy fields read for `dsm_state`'s attributes are not declarable here:
    # everything declared on an entity flows into `declared_field_paths()`,
    # where the producible gate demands the adapter map a row for it, and it
    # maps none for any of them -- a JSON policy document has no unit surface
    # for a row to describe. They are enumerated in `RESIDUAL_EXEMPT_PATHS` as
    # `Producibility.UNMAPPED` instead, beside the shed-forecast refinements and
    # the PCS attributes. `mid.grid_forming_device_name`, read for
    # `grid_forming_entity`'s attribute, is in the same position: a display
    # name resolved from another device's description has no unit surface
    # either, so the adapter maps no row for it, and it is an `UNMAPPED` entry
    # in `RESIDUAL_EXEMPT_PATHS` beside the other `mid.*` reads.

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelDataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize the Span Panel data status sensor."""
        super().__init__(data_coordinator, description, snapshot)

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelDataSensorEntityDescription,
    ) -> str:
        """Generate unique ID for panel data sensors."""
        return construct_panel_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPanelSnapshot:
        """Get the data source for the panel data status sensor."""
        return snapshot

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The shed policy on `dsm_state`, and the forming device's name on `grid_forming_entity`.

        `dsm_state` is the entity a user already looks at to know whether the
        panel is on grid or off it, and the policy is what says what happens
        next. `grid_forming_entity` states which class of source forms the
        grid, and the name says which device of that class it is. Each is
        attached to its one description rather than to every sensor this class
        renders.

        The name is omitted, never empty, when the helper has none: the grid
        itself is forming, or the panel declares no MID.
        """
        key = self.entity_description.key
        snapshot = self.coordinator.data
        if key == "dsm_state":
            return _shed_policy_attributes(snapshot) or None
        if key == "grid_forming_entity":
            forming = _grid_forming_device_name(snapshot)
            if forming is None:
                return None
            return {"grid_forming_device": forming}
        return None


class SpanShedForecastSensor(
    SpanSensorBase[SpanShedForecastSensorEntityDescription, SpanPanelSnapshot]
):
    """One of the two backup-planning estimates, with its refinements attached.

    Created only where the panel publishes the estimate this sensor reads, so a
    panel with no `shed-forecast` node gets no entity rather than one stuck at
    unknown. See `create_shed_forecast_sensors`.
    """

    # `_residual_field_paths` stays empty on purpose. The attribute reads below
    # are not declarable: the adapter maps no metadata row for those three
    # fields, so declaring them here would put them in `declared_field_paths()`
    # where the producible gate rejects a path with no row. They are enumerated
    # in `RESIDUAL_EXEMPT_PATHS` as `Producibility.UNMAPPED` instead, which is
    # where the `mid.*` attribute reads live for the same reason.

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanShedForecastSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize the shed-forecast sensor, keeping a typed handle on its description.

        `SensorEntity.entity_description` is annotated as the base
        `SensorEntityDescription`, so reading the two extra members off it would
        need either a narrowing override — which mypy rejects on a mutable
        attribute — or a `getattr`, which is the same thing with the check
        removed. Keeping the description under a name of our own is what makes
        `full_charge_fn` and `full_charge_attribute` statically checked.
        """
        super().__init__(data_coordinator, description, snapshot)
        self._forecast = description

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanShedForecastSensorEntityDescription,
    ) -> str:
        """Generate unique ID for a shed-forecast sensor."""
        return construct_panel_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPanelSnapshot:
        """Get the data source for the shed-forecast sensor."""
        return snapshot

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The hypothetical-full-charge twin, and the estimate's confidence.

        Both are omitted when the panel does not publish them, rather than
        appearing as `None`. An attribute that is present and empty reads as a
        reading the panel failed to produce; an absent one reads as a firmware
        that does not carry it, which is what this is.

        Which twin belongs to this sensor comes from the description, not from a
        comparison against `key` — the pairing is stated once, where the two
        readers sit beside each other.
        """
        snapshot = self.coordinator.data
        attributes: dict[str, Any] = {}

        full_charge = self._forecast.full_charge_fn(snapshot)
        if full_charge is not None:
            attributes[self._forecast.full_charge_attribute] = full_charge

        confidence = snapshot.shed_forecast_confidence
        if confidence is not None:
            attributes["forecast_confidence"] = confidence

        return attributes or None


class SpanPcsSensor(SpanSensorBase[SpanPcsSensorEntityDescription, SpanPcsSnapshot]):
    """A reading from the enclosure's Power Control System.

    Created only where the panel declares a `pcs` node, so a panel that runs no
    PCS gets no entity rather than one stuck at unknown. See `create_pcs_sensors`.
    """

    # `_residual_field_paths` stays empty on purpose. The thirteen fields
    # `pcs_arbitration_attributes` reads are not declarable here: the adapter
    # maps no metadata row for them, so declaring them would put them in
    # `declared_field_paths()` where the producible gate rejects a path with no
    # row. They are enumerated in `RESIDUAL_EXEMPT_PATHS` as
    # `Producibility.UNMAPPED` instead, beside the shed-forecast refinements and
    # the `mid.*` attribute reads, which are outside the gate for the same
    # reason.

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPcsSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize a PCS sensor, keeping a typed handle on its description.

        `SensorEntity.entity_description` is annotated as the base
        `SensorEntityDescription`, so reading `attributes_fn` off it would need a
        narrowing override mypy rejects, or a `getattr` that removes the check.
        The same move `SpanShedForecastSensor` makes for its twin readers.
        """
        super().__init__(data_coordinator, description, snapshot)
        self._pcs = description

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPcsSensorEntityDescription,
    ) -> str:
        """Generate unique ID for a PCS sensor."""
        return construct_panel_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def _data_source_present(self, snapshot: SpanPanelSnapshot) -> bool:
        """Whether the snapshot carries a PCS: `has_pcs`, the gate these entities were created by."""
        return has_pcs(snapshot)

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPcsSnapshot:
        """Get the data source for the PCS sensor.

        The PCS is optional, so a snapshot without one has no data source.
        Entities are created only when `has_pcs` is true, and a snapshot without
        the node makes them unavailable rather than reaching this (see
        `_data_source_present`), the same contract `SpanMidSensor` has. The
        raise is the guard for a caller that skipped that check.
        """
        pcs = snapshot.pcs
        if pcs is None:
            raise ValueError("PCS sensor asked for a data source on a snapshot with no PCS")
        return pcs

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The arbitration inputs behind this sensor's reading, where it has any.

        Which attributes belong to which sensor comes from the description, not
        from a comparison against `key`: `pcs_binding_constraint` publishes none
        and `pcs_import_limit` publishes twelve, and stating that as data is what
        keeps a rename from silently moving them.

        Individually omitted when the panel does not publish them — three of the
        four constraint classes are `MAY`, so an absent family is conformant
        firmware rather than a reading that failed.
        """
        pcs = self.coordinator.data.pcs
        if pcs is None:
            return None

        return self._pcs.attributes_fn(pcs) or None


class SpanPanelStatus(SpanSensorBase[SpanPanelStatusSensorEntityDescription, SpanPanelSnapshot]):
    """Span Panel hardware status sensor entity."""

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | _SOFTWARE_VERSION_SENSOR_UNRECORDED_ATTRIBUTES
    )

    _residual_field_paths: ClassVar[tuple[str, ...]] = ("panel.data_model_version",)
    """The data model version, read for an attribute rather than by the `value_fn`.

    A plain residual and not an exemption: the adapter maps
    `info/data-model-version`, so the producible gate covers it. This class
    renders only the software version sensor, so the declaration names no other
    entity.

    `panel.wifi_ssid` was declared here while this sensor rendered the SSID; the
    read moved to `SpanPanelWifiLinkBinarySensor` and the declaration went with
    it, because the declaration exists to let a Repair name the entity that made
    the read. `panel.panel_size` is not declared: the adapter maps no row for
    it, so it is an entry in `RESIDUAL_EXEMPT_PATHS` instead.
    """

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelStatusSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize the Span Panel hardware status sensor."""
        super().__init__(data_coordinator, description, snapshot)

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelStatusSensorEntityDescription,
    ) -> str:
        """Generate unique ID for panel status sensors."""
        return construct_panel_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPanelSnapshot:
        """Get the data source for the panel status sensor."""
        return snapshot

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes for the software version sensor.

        **No `wifi_ssid` here. It moved to the Wi-Fi Link binary sensor and is
        not coming back; do not restore it "for compatibility".** A network name
        on a firmware-version sensor was incoherent — it only ever sat here
        because `panel_size` was already occupying this attribute block — and the
        entity that reports whether Wi-Fi is up is the one that should report
        which network it is up on.

        The compatibility argument for keeping a copy does not hold up. At v2.0.8
        `STATUS_SENSORS` held four descriptions, so the attribute appeared on
        four sensors; the other three have since moved to
        `SpanPanelPanelStatus`, which narrowed it to this one sensor without
        anybody recording that it had happened. This is that narrowing finished
        and written down rather than half-done and undocumented.
        `test_the_ssid_moved_off_the_software_version_sensor` pins the absence.

        `panel_size` is untouched and stays here, and `data_model_version` sits
        beside it: the eBus data model version the panel publishes, which says
        which generation of the data model the firmware speaks. Omitted where the
        panel has not published it.

        No `grid_forming_device` either. It names the device forming the grid,
        so it belongs on the Grid Forming Entity sensor, and
        `SpanPanelPanelStatus` is the class that renders that sensor and
        attaches it. This class never rendered it, so the attribute never
        reached a user from here.
        """
        snapshot = self.coordinator.data
        attributes: dict[str, Any] = {}

        attributes["panel_size"] = snapshot.panel_size
        if snapshot.data_model_version is not None:
            attributes["data_model_version"] = snapshot.data_model_version

        return attributes or None


class SpanPanelBattery(
    SpanSensorBase[SpanPanelBatterySensorEntityDescription, SpanBatterySnapshot]
):
    """The battery card's state of charge, reading the battery `bess_binding` binds the card to."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelBatterySensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        identity: BessBinding,
        device_info_override: DeviceInfo | None = None,
    ) -> None:
        """Initialize the Span Panel battery sensor."""
        # Set before the base initializer, so nothing it runs finds the entity without its source.
        self._identity = identity
        super().__init__(data_coordinator, description, snapshot)

        if device_info_override is not None:
            self._attr_device_info = device_info_override

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelBatterySensorEntityDescription,
    ) -> str:
        """Generate unique ID for battery sensors."""
        return construct_panel_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanBatterySnapshot:
        """Get the data source for the battery sensor: the bound battery, or the batteries together."""
        return self._identity.source(snapshot)


def _service_entrance_was_read(coordinator: SpanPanelCoordinator) -> bool:
    """Whether `lugs_at_service_entrance` is a reading the panel has given.

    The attribute exists to tell a topology from a fault, so it is published
    only where the panel has answered. The adapter reads the answer from the
    upstream lugs' own `connection/fed-by-device-id`, and sets `None` while
    that property is declared and not yet published: the feed may still name a
    device, and either answer would be a guess a user would act on.

    Omission rather than a third value: nothing renders a missing attribute,
    while an `unknown` string would be a new row on a dashboard meaning "ignore
    me".

    The test is whether the panel has answered and never what it answered.
    Suppressing `True` as "probably not a reading" would silence the real
    reading a panel at the service entrance publishes. `is not None` alone
    cannot tell an answer from the snapshot model's default, `True`; it holds
    because the adapter always writes the field, from the lugs, when it builds
    a snapshot. Nor does it ask which adapter produced the snapshot, so a later
    schema generation that answers the same question is not shut out.

    **Why the value and not the field metadata**, which is how every other "did
    the adapter produce this" question in this integration is settled
    (`schema_validation`, `SpanPanelEntity._reads_an_unresolved_field`). A
    metadata row states a *reading's* unit and datatype, and the property behind
    this field is topology rather than a reading, so the adapter lists it in
    `_CONSUMED_WITHOUT_A_ROW` and emits no row for it. The metadata map is
    therefore silent whether or not the lugs have answered.
    """
    return coordinator.data.lugs_at_service_entrance is not None


class SpanPanelPowerSensor(SpanSensorBase[SpanPanelDataSensorEntityDescription, SpanPanelSnapshot]):
    """Panel power sensor with calculated amperage attribute.

    Renders Battery Power, PV Power, Grid Power and Site Power itself, and is the
    base of `SpanPanelCurrentPowerSensor` and `SpanPanelFeedthroughPowerSensor`,
    which render Current Power and Feed Through Power. An attribute that
    qualifies one sensor alone belongs to that sensor's subclass and never here,
    where it would read as qualifying every other sensor's value too.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly, as each
    # subclass carries this one in.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | PANEL_POWER_SENSOR_UNRECORDED_ATTRIBUTES
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelDataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        device_info_override: DeviceInfo | None = None,
    ) -> None:
        """Initialize the enhanced panel power sensor."""
        super().__init__(data_coordinator, description, snapshot)

        if device_info_override is not None:
            self._attr_device_info = device_info_override

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelDataSensorEntityDescription,
    ) -> str:
        """Generate unique ID for panel power sensors."""
        entity_suffix = get_panel_entity_suffix(description.key)
        return construct_synthetic_unique_id_for_entry(
            self.coordinator, snapshot, entity_suffix, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPanelSnapshot:
        """Get the data source for the panel power sensor."""
        return snapshot

    @property
    def extra_state_attributes(self) -> PowerAttributes:
        """Return the voltage and the amperage the reading implies; see `power_attributes`."""
        return power_attributes(self.native_value)


class SpanPanelCurrentPowerSensor(SpanPanelPowerSensor):
    """Current Power, which also says where this panel sits in the feed.

    **It carries `at_service_entrance`.** It reads the upstream lugs' meter,
    which is grid flow only where those lugs are the utility connection point. A
    BESS wired ahead of the main lugs, or a panel fed by another panel, leaves it
    metering that panel's own feed instead, and `power_flow_grid` -- the `Grid
    Power Flow` sensor -- is then the site-level figure. Both readings are
    correct; they simply stop being the same number.

    That disagreement is what this attribute exists for. Someone whose two grid
    figures differ has no way to tell a topology from a fault, and the answer now
    sits on the sensor they are already looking at.

    Published only where it is a reading -- see `_service_entrance_was_read`. A
    guess is worse here than no answer, because either value is one a user would
    act on.

    **And `fed_by_device_type` beside it**: the class of the device feeding the
    upstream lugs, as the lugs' `connection/fed-by-device-type` states it --
    `bess` for a battery ahead of the main lugs, `distribution-enclosure` for
    another panel. Where `at_service_entrance` says the lugs are not the utility
    connection, this says what they are connected to instead. Omitted where the
    lugs have not published it.

    **And `service_rating`**: the utility service's rating in amperes, as the
    upstream lugs' `connection/service-rating` states it. It describes the
    service feeding the site, not the protection limiting this panel, so current
    monitoring never judges against it; the mains are judged against
    `package_ratings.mains_limit_a`. Omitted where the lugs do not declare it or
    have not published it, never shown as 0. Read from each update's snapshot,
    so a changed rating shows in place with no reload.

    Attributes rather than entities, deliberately. Topology is static -- a
    panel's position in a chain does not change without an electrician, nor its
    service's rating without the utility -- so a sensor would be a permanent row
    recording one unchanging value into the database forever. They are also
    additive on an entity that already exists, so they reach an upgraded install
    without touching the registry: no `entity_id`, no `unique_id`, no
    `state_class`, no statistics.

    Not a Repair, for the reason the Repairs list means something: nothing is
    broken and there is nothing to act on. The panel is wired the way it is wired.

    Its own class, not a branch on `SpanPanelPowerSensor`, because
    `_residual_field_paths` is a `ClassVar` and that class backs five other
    sensors. Declaring the feeding class there would claim they all read it, and
    a Repair consults the declaration to name the entities a dead field took
    with it.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanPanelPowerSensor._unrecorded_attributes | _CURRENT_POWER_SENSOR_UNRECORDED_ATTRIBUTES
    )

    _residual_field_paths: ClassVar[tuple[str, ...]] = ("panel.lugs_fed_by_device_type",)
    """The feeding device's class, read for an attribute rather than by the `value_fn`.

    A plain residual and not an exemption: the adapter maps the upstream lugs'
    `connection/fed-by-device-type`, so the producible gate covers it.
    `panel.lugs_at_service_entrance` is not declared: the adapter maps no row
    for it, so it is an entry in `RESIDUAL_EXEMPT_PATHS` instead. So is
    `panel.service_rating_a`: the adapter's reference payload declares no
    service rating, so it has no row there and the producible gate would reject
    it as a residual.
    """

    @property
    def extra_state_attributes(self) -> CurrentPowerAttributes:
        """Return the power attributes, and where the panel sits in the feed where it has said."""
        power = super().extra_state_attributes
        attributes = CurrentPowerAttributes(voltage=power["voltage"], amperage=power["amperage"])
        snapshot = self.coordinator.data

        if _service_entrance_was_read(self.coordinator):
            attributes["at_service_entrance"] = snapshot.lugs_at_service_entrance
        if snapshot.lugs_fed_by_device_type is not None:
            attributes["fed_by_device_type"] = snapshot.lugs_fed_by_device_type
        if snapshot.service_rating_a is not None:
            attributes["service_rating"] = snapshot.service_rating_a

        return attributes


class SpanPanelFeedthroughPowerSensor(SpanPanelPowerSensor):
    """Feed Through Power, which also says what the feedthrough feeds.

    **It carries `feeds_role`**, the downstream lugs' `connection/feeds-role`:
    what the panel says the feedthrough feeds, such as `LOADS`, or `UNUSED`,
    which says the feedthrough was surveyed and nothing is connected to it.
    `UNUSED` is a published answer, and the sensor stays where it is given:
    removing a sensor an install already has would break it. Omitted where the
    panel has no downstream lugs, they declare no role, or they have not
    published one.

    Its own class for the reason `SpanPanelCurrentPowerSensor` is: the role
    qualifies this sensor's reading and no other's.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanPanelPowerSensor._unrecorded_attributes
        | _FEEDTHROUGH_POWER_SENSOR_UNRECORDED_ATTRIBUTES
    )

    @property
    def extra_state_attributes(self) -> FeedthroughPowerAttributes:
        """Return the power attributes, and the feedthrough's role where the panel has said."""
        power = super().extra_state_attributes
        attributes = FeedthroughPowerAttributes(
            voltage=power["voltage"], amperage=power["amperage"]
        )
        role = self.coordinator.data.feedthrough_feeds_role

        if role is not None:
            attributes["feeds_role"] = role

        return attributes


class SpanPanelEnergySensor(
    SpanEnergySensorBase[SpanPanelDataSensorEntityDescription, SpanPanelSnapshot]
):
    """Panel energy sensor with grace period tracking."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPanelDataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
    ) -> None:
        """Initialize the panel energy sensor, bound to the meter its description declares."""
        self._bind_energy(
            EnergyBinding(
                meter=description.panel_meter,
                role=description.energy_role,
                net=description.net_energy,
            )
        )
        super().__init__(data_coordinator, description, snapshot)

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPanelDataSensorEntityDescription,
    ) -> str:
        """Generate unique ID for panel energy sensors."""
        entity_suffix = get_panel_entity_suffix(description.key)
        return construct_synthetic_unique_id_for_entry(
            self.coordinator, snapshot, entity_suffix, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPanelSnapshot:
        """Get the data source for the panel energy sensor."""
        return snapshot

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes including grace period and voltage."""
        # Get base grace period attributes
        base_attributes = super().extra_state_attributes or {}
        attributes = dict(base_attributes)

        # Add voltage attribute (standard panel voltage)
        attributes["voltage"] = 240

        return attributes or None


class SpanBessMetadataSensor(
    SpanSensorBase[SpanBessMetadataSensorEntityDescription, SpanBatterySnapshot]
):
    """BESS metadata or telemetry sensor on the battery card.

    It reads the battery `bess_binding` binds the card to, or the batteries
    together, so a second battery published beside it changes nothing it shows.
    The Nameplate Capacity it renders carries that battery's unit count
    (`unit_count_attributes`); a card reading the batteries together has none.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | _UNIT_COUNT_UNRECORDED_ATTRIBUTES
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanBessMetadataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        device_info_override: DeviceInfo,
        identity: BessBinding,
    ) -> None:
        """Initialize the BESS metadata sensor."""
        # Set before the base initializer, so nothing it runs finds the entity without its source.
        self._identity = identity
        super().__init__(data_coordinator, description, snapshot)
        self._attr_device_info = device_info_override
        # A typed handle: `SensorEntity` annotates `entity_description` as the
        # base description, as `SpanShedForecastSensor` explains.
        self._metadata = description

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanBessMetadataSensorEntityDescription,
    ) -> str:
        """Generate unique ID for BESS metadata sensors."""
        return build_bess_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanBatterySnapshot:
        """Get the data source for the BESS metadata sensor: the bound battery, or the batteries together."""
        return self._identity.source(snapshot)

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Return what the description publishes beside the reading: the Nameplate Capacity's unit count."""
        return self._metadata.attributes_fn(self.get_data_source(self.coordinator.data)) or None


class SpanBessUnitSensor(
    SpanSensorBase[SpanBessMetadataSensorEntityDescription, SpanBatterySnapshot]
):
    """A sensor on the card of a battery the battery card does not read.

    The per-battery counterpart of `SpanPanelBattery` and
    `SpanBessMetadataSensor`, shaped like `SpanPVInverterSensor`: the unique id
    carries the battery's key at this setup, and the entity sits on that
    battery's card (`bess_binding.own_battery_cards`). It reads the battery
    through `OwnBatteryCard.read`, so a key that moves in the running session
    does not blank it, and a battery that leaves reads as `EMPTY_BATTERY`. The
    next setup re-keys the card and this entity's unique id to the battery's
    new key, keeping its entity id (`bess_binding.own_card_moves`). Its
    Nameplate Capacity carries the battery's unit count, as the battery card's does.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | _UNIT_COUNT_UNRECORDED_ATTRIBUTES
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanBessMetadataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        card: OwnBatteryCard,
    ) -> None:
        """Initialize the sensor on battery `card.key`'s card."""
        # Before the base initializer, which builds the unique id from it.
        self._card = card
        super().__init__(data_coordinator, description, snapshot)
        self._attr_device_info = resolve_sub_device_info(
            data_coordinator.hass, data_coordinator.config_entry.entry_id, card.sub_device_info
        )
        # A typed handle: `SensorEntity` annotates `entity_description` as the
        # base description, as `SpanShedForecastSensor` explains.
        self._metadata = description

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanBessMetadataSensorEntityDescription,
    ) -> str:
        """Generate unique ID from the battery's key."""
        return build_bess_unit_unique_id_for_entry(
            self.coordinator, snapshot, self._card.key, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanBatterySnapshot:
        """Get this battery's snapshot."""
        return self._card.read(snapshot)

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Return what the description publishes beside the reading: the Nameplate Capacity's unit count."""
        return self._metadata.attributes_fn(self.get_data_source(self.coordinator.data)) or None


class SpanMidSensor(SpanSensorBase[SpanMidSensorEntityDescription, SpanMidSnapshot]):
    """A sensor on the Microgrid Interconnect Device sub-device."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanMidSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        device_info_override: DeviceInfo,
    ) -> None:
        """Initialize the MID sensor."""
        super().__init__(data_coordinator, description, snapshot)
        self._attr_device_info = device_info_override

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanMidSensorEntityDescription,
    ) -> str:
        """Generate unique ID for MID sensors."""
        return build_mid_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def _data_source_present(self, snapshot: SpanPanelSnapshot) -> bool:
        """Whether the snapshot carries a MID: `has_mid`, the gate these entities were created by."""
        return has_mid(snapshot)

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanMidSnapshot:
        """Get the data source for the MID sensor.

        The MID is optional, so a snapshot without one has no data source. Entities are
        only created when `has_mid` is true, and a snapshot without the MID makes them
        unavailable rather than reaching this (see `_data_source_present`). The raise
        is the guard for a caller that skipped that check.
        """
        mid = snapshot.mid
        if mid is None:
            raise ValueError("MID sensor asked for a data source on a snapshot with no MID")
        return mid


class SpanPVMetadataSensor(SpanSensorBase[SpanPVMetadataSensorEntityDescription, SpanPVSnapshot]):
    """PV metadata sensor entity on the PV sub-device, for a panel with one inverter.

    On the panel's own card until the inverter got one of its own, which put the
    inverter's vendor and model beside the *panel's* vendor and model on the card
    whose job is saying which enclosure this is.

    The unique_id stays the panel-scoped one `construct_panel_unique_id_for_entry`
    has always built, because a unique_id is an identity and these are the same
    three entities they were. Only the device they hang off changes, which is a
    registry update Home Assistant performs itself when the entity re-registers.

    The `entity_id` is not touched either way. An installation that already has
    these three keeps the panel-scoped ids it has, because the registry never
    renames an entity it already knows; a new one gets the id Home Assistant
    derives from the inverter's device name. That asymmetry is intended -- see
    `test_pv_device.py`.

    It reads the inverter `pv_binding` binds the Solar card to, or the
    inverters together. Every other inverter gets `SpanPVInverterSensor`. The
    PV Nameplate Capacity carries that inverter's unit count
    (`unit_count_attributes`); a card reading the inverters together has none.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | _UNIT_COUNT_UNRECORDED_ATTRIBUTES
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPVMetadataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        device_info_override: DeviceInfo,
        identity: PvBinding,
    ) -> None:
        """Initialize the PV metadata sensor."""
        # Set before the base initializer, so nothing it runs finds the entity without its source.
        self._identity = identity
        super().__init__(data_coordinator, description, snapshot)
        self._attr_device_info = device_info_override
        # A typed handle: `SensorEntity` annotates `entity_description` as the
        # base description, as `SpanShedForecastSensor` explains.
        self._metadata = description

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPVMetadataSensorEntityDescription,
    ) -> str:
        """Generate unique ID for PV metadata sensors."""
        return construct_panel_unique_id_for_entry(
            self.coordinator, snapshot, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPVSnapshot:
        """Get the data source for the PV metadata sensor."""
        return self._identity.source(snapshot)

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Return what the description publishes beside the reading: the PV Nameplate Capacity's unit count."""
        return self._metadata.attributes_fn(self.get_data_source(self.coordinator.data)) or None


class SpanPVInverterSensor(SpanSensorBase[SpanPVMetadataSensorEntityDescription, SpanPVSnapshot]):
    """One inverter's metadata sensor, for an inverter the Solar card does not read.

    The per-inverter counterpart of `SpanPVMetadataSensor`, built from the same
    descriptions and shaped like `SpanEvseSensor`: the unique id carries the
    inverter's `pv_inverters` key, and the entity sits on that inverter's card.
    An inverter that leaves the snapshot reads as `EMPTY_PV`, as a departed
    charger reads as `EMPTY_EVSE`. Its PV Nameplate Capacity carries the
    inverter's unit count, as the Solar card's does.
    """

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanSensorBase._unrecorded_attributes | _UNIT_COUNT_UNRECORDED_ATTRIBUTES
    )

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanPVMetadataSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        inverter_key: str,
        device_info_override: DeviceInfo,
    ) -> None:
        """Initialize the inverter sensor."""
        # Before the base initializer, which builds the unique id from it.
        self._inverter_key = inverter_key
        super().__init__(data_coordinator, description, snapshot)
        self._attr_device_info = device_info_override
        # A typed handle: `SensorEntity` annotates `entity_description` as the
        # base description, as `SpanShedForecastSensor` explains.
        self._metadata = description

    def _generate_unique_id(
        self,
        snapshot: SpanPanelSnapshot,
        description: SpanPVMetadataSensorEntityDescription,
    ) -> str:
        """Generate unique ID from the inverter's key."""
        return build_pv_inverter_unique_id_for_entry(
            self.coordinator, snapshot, self._inverter_key, description.key, self._device_name
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanPVSnapshot:
        """Get this inverter's snapshot."""
        return snapshot.pv_inverters.get(self._inverter_key, EMPTY_PV)

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Return what the description publishes beside the reading: the PV Nameplate Capacity's unit count."""
        return self._metadata.attributes_fn(self.get_data_source(self.coordinator.data)) or None
