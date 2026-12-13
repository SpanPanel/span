"""Support for Span Panel monitor."""

from __future__ import annotations

import logging
from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from span_panel_api import SpanPanelSnapshot

from .adoption import create_adopted_sensors
from .bess_binding import (
    battery_card_feed,
    battery_card_reads_a_battery,
    own_battery_cards,
    own_card_feed,
    own_card_power_held,
)
from .const import (
    CONF_DEVICE_NAME,
    ENABLE_PANEL_NET_ENERGY_SENSORS,
    USE_CIRCUIT_NUMBERS,
)
from .coordinator import SpanPanelCoordinator
from .energy_orientation import EnergyRole
from .extension import create_extension_sensors
from .helpers import (
    battery_has_telemetry,
    has_bess,
    has_evse,
    has_mid,
    has_pcs,
    has_power_flows,
    has_pv,
    has_shed_forecast,
    resolve_evse_display_suffix,
    resolve_pv_display_suffixes,
)
from .pv_binding import solar_card_feed, solar_card_reads_a_source
from .runtime import SpanPanelConfigEntry
from .sensor_base import SpanEnergySensorBase, SpanSensorBase
from .sensor_circuit import SpanCircuitEnergySensor, SpanCircuitPowerSensor
from .sensor_definitions import (
    BATTERY_POWER_FLOW_SENSOR,
    BATTERY_POWER_FROM_FEED_SENSOR,
    BATTERY_POWER_SENSOR,
    BATTERY_SENSOR,
    BESS_METADATA_SENSORS,
    BESS_TELEMETRY_SENSORS,
    BESS_UNIT_BATTERY_SENSOR,
    BESS_UNIT_POWER_SENSOR,
    CURRENT_POWER_SENSOR,
    DECLARED_PANEL_READINGS,
    DOWNSTREAM_L1_CURRENT_SENSOR,
    DOWNSTREAM_L2_CURRENT_SENSOR,
    EVSE_SENSORS,
    FEEDTHROUGH_POWER_SENSOR,
    GRID_POWER_FLOW_SENSOR,
    L1_VOLTAGE_SENSOR,
    L2_VOLTAGE_SENSOR,
    MAIN_BREAKER_RATING_SENSOR,
    MID_SENSORS,
    PANEL_DATA_STATUS_SENSORS,
    PANEL_ENERGY_SENSORS,
    PCS_SENSORS,
    PV_INVERTER_POWER_SENSOR,
    PV_METADATA_SENSORS,
    PV_POWER_FLOW_SENSOR,
    PV_POWER_FROM_FEED_SENSOR,
    PV_POWER_SENSOR,
    SHED_FORECAST_SENSORS,
    SITE_POWER_SENSOR,
    STATUS_SENSORS,
    UPSTREAM_L1_CURRENT_SENSOR,
    UPSTREAM_L2_CURRENT_SENSOR,
    circuit_sensor_descriptions,
)
from .sensor_evse import SpanEvseSensor
from .sensor_feed import (
    SpanBessUnitPowerSensor,
    SpanCardFeedPowerSensor,
    SpanFeedPowerSensor,
    SpanPVInverterPowerSensor,
)
from .sensor_panel import (
    SpanBessMetadataSensor,
    SpanBessUnitSensor,
    SpanMidSensor,
    SpanPanelBattery,
    SpanPanelCurrentPowerSensor,
    SpanPanelEnergySensor,
    SpanPanelFeedthroughPowerSensor,
    SpanPanelPanelStatus,
    SpanPanelPowerSensor,
    SpanPanelStatus,
    SpanPcsSensor,
    SpanPVInverterSensor,
    SpanPVMetadataSensor,
    SpanShedForecastSensor,
)
from .util import (
    bess_device_info,
    evse_device_info,
    mid_device_info,
    pv_device_info,
    pv_inverter_device_info,
    resolve_sub_device_info,
)

# Export the sensor classes for backward compatibility with tests
__all__ = [
    "SpanBessMetadataSensor",
    "SpanBessUnitSensor",
    "SpanMidSensor",
    "SpanCircuitEnergySensor",
    "SpanCircuitPowerSensor",
    "SpanEnergySensorBase",
    "SpanPVInverterSensor",
    "SpanPVMetadataSensor",
    "SpanPanelBattery",
    "SpanPanelEnergySensor",
    "SpanPanelPanelStatus",
    "SpanPanelPowerSensor",
    "SpanPanelStatus",
    "SpanPcsSensor",
    "SpanSensorBase",
    "SpanShedForecastSensor",
]

_LOGGER: logging.Logger = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SpanPanelConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensor platform."""
    try:
        coordinator = config_entry.runtime_data.coordinator
        snapshot: SpanPanelSnapshot = config_entry.runtime_data.setup_snapshot

        # Create all native sensors (panel, circuit, and battery sensors)
        entities = create_native_sensors(coordinator, snapshot, config_entry)

        # Readings from devices this integration models nothing for. Appended
        # rather than merged into `create_native_sensors`: those are curated
        # descriptions and these are declarations, and the two inventories answer
        # different questions -- see `adoption`.
        adopted = create_adopted_sensors(
            coordinator,
            snapshot,
            dr.async_get(hass),
            config_entry_id=config_entry.entry_id,
            panel_device_id=config_entry.runtime_data.panel_device_id,
            overlay=config_entry.runtime_data.curation,
        )

        # Vendor extensions on devices this integration *does* model, which
        # adoption deliberately leaves alone -- see `extension`.
        extensions = create_extension_sensors(
            coordinator,
            snapshot,
            dr.async_get(hass),
            er.async_get(hass),
            config_entry_id=config_entry.entry_id,
            overlay=config_entry.runtime_data.curation,
            pv_binding=config_entry.runtime_data.pv_binding,
            bess_binding=config_entry.runtime_data.bess_binding,
        )

        # Add all native sensor entities
        async_add_entities([*entities, *adopted, *extensions])

        # Force immediate coordinator refresh to ensure all sensors update right away
        await coordinator.async_request_refresh()

        _LOGGER.debug("Native sensor platform setup completed with %d entities", len(entities))
    except Exception:
        _LOGGER.exception("Error in async_setup_entry")
        raise


def create_panel_sensors(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    config_entry: ConfigEntry,
) -> list[SpanPanelPanelStatus | SpanPanelStatus | SpanPanelPowerSensor | SpanPanelEnergySensor]:
    """Create panel-level sensors."""
    entities: list[
        SpanPanelPanelStatus | SpanPanelStatus | SpanPanelPowerSensor | SpanPanelEnergySensor
    ] = [
        SpanPanelPanelStatus(coordinator, description, snapshot)
        for description in PANEL_DATA_STATUS_SENSORS
    ]

    # Add panel power sensors, each by the class that renders its own attributes
    entities.append(SpanPanelCurrentPowerSensor(coordinator, CURRENT_POWER_SENSOR, snapshot))
    entities.append(
        SpanPanelFeedthroughPowerSensor(coordinator, FEEDTHROUGH_POWER_SENSOR, snapshot)
    )

    # Add panel energy sensors
    # Filter out net energy sensors if disabled
    panel_net_energy_enabled = config_entry.options.get(ENABLE_PANEL_NET_ENERGY_SENSORS, True)

    for description in PANEL_ENERGY_SENSORS:
        # Skip net energy sensors if disabled
        is_net_energy_sensor = description.energy_role is EnergyRole.NET

        if not panel_net_energy_enabled and is_net_energy_sensor:
            continue
        entities.append(SpanPanelEnergySensor(coordinator, description, snapshot))

    # Add hardware status sensors (Door State, WiFi, Cellular, etc.)
    entities.extend(
        SpanPanelStatus(coordinator, description, snapshot) for description in STATUS_SENSORS
    )

    # Add v2 diagnostic sensors (conditionally created when data is available)
    if snapshot.l1_voltage is not None:
        entities.append(SpanPanelPanelStatus(coordinator, L1_VOLTAGE_SENSOR, snapshot))
    if snapshot.l2_voltage is not None:
        entities.append(SpanPanelPanelStatus(coordinator, L2_VOLTAGE_SENSOR, snapshot))
    if snapshot.upstream_l1_current_a is not None:
        entities.append(SpanPanelPanelStatus(coordinator, UPSTREAM_L1_CURRENT_SENSOR, snapshot))
    if snapshot.upstream_l2_current_a is not None:
        entities.append(SpanPanelPanelStatus(coordinator, UPSTREAM_L2_CURRENT_SENSOR, snapshot))
    if snapshot.downstream_l1_current_a is not None:
        entities.append(SpanPanelPanelStatus(coordinator, DOWNSTREAM_L1_CURRENT_SENSOR, snapshot))
    if snapshot.downstream_l2_current_a is not None:
        entities.append(SpanPanelPanelStatus(coordinator, DOWNSTREAM_L2_CURRENT_SENSOR, snapshot))
    if snapshot.main_breaker_rating_a is not None:
        entities.append(SpanPanelPanelStatus(coordinator, MAIN_BREAKER_RATING_SENSOR, snapshot))
    entities.extend(
        SpanPanelPanelStatus(coordinator, reading.description, snapshot)
        for reading in DECLARED_PANEL_READINGS
        if _declared(coordinator, reading.field_path) is True
    )

    return entities


def _declared(coordinator: SpanPanelCoordinator, field_path: str) -> bool | None:
    """Whether the panel declares the property behind `field_path`; None while that is not known.

    Read from the adapter's field metadata, which holds a resolved row for a
    property exactly where some device declares it, whether or not a value has
    arrived. The value cannot answer this: a declared property may not have
    published yet, and an undeclared one never will. None where the client has
    no metadata to read, so each caller chooses what an unknown answer means
    for its own entity.
    """
    metadata = coordinator.client.field_metadata
    if metadata is None:
        return None
    row = metadata.get(field_path)
    return row is not None and row.resolved


def _build_evse_device_info_map(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> dict[str, DeviceInfo]:
    """Build a mapping of EVSE feed circuit IDs to their EVSE DeviceInfo.

    Circuit sensors for EVSE feed circuits are assigned to the EVSE sub-device
    instead of their circuit's own device, keeping all charger-related entities
    together. Only the sensors: the feed circuit's breaker switch and priority
    select go on its circuit's device like every other circuit's.
    """
    if not snapshot.evse:
        return {}

    panel_name = (
        coordinator.config_entry.data.get(CONF_DEVICE_NAME, coordinator.config_entry.title)
        or "Span Panel"
    )
    panel_identifier = snapshot.serial_number

    use_circuit_numbers = coordinator.config_entry.options.get(USE_CIRCUIT_NUMBERS, False)

    mapping: dict[str, DeviceInfo] = {}
    for evse in snapshot.evse.values():
        display_suffix = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers)
        mapping[evse.feed_circuit_id] = resolve_sub_device_info(
            coordinator.hass,
            coordinator.config_entry.entry_id,
            evse_device_info(
                panel_identifier,
                evse,
                panel_name,
                display_suffix,
                panel_device_id=coordinator.config_entry.runtime_data.panel_device_id,
            ),
        )

    return mapping


def create_circuit_sensors(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    config_entry: ConfigEntry,
) -> list[SpanCircuitPowerSensor | SpanCircuitEnergySensor]:
    """Create each circuit's sensors: the ones `circuit_sensor_descriptions` lists for it.

    Which sensors a circuit gets is decided there and nowhere else, because the
    conversion to circuit devices reads the same answer to know which registry
    rows this platform is about to add again.
    """
    entities: list[SpanCircuitPowerSensor | SpanCircuitEnergySensor] = []

    # Build EVSE device info so feed circuit sensors land on the charger device
    evse_device_map = _build_evse_device_info_map(coordinator, snapshot)

    for circuit_id, circuit in snapshot.circuits.items():
        device_override = evse_device_map.get(circuit_id)
        for description in circuit_sensor_descriptions(circuit, config_entry.options):
            # An energy sensor is a description that declares its part in the
            # circuit's energy. Power, Current and Breaker Rating declare none.
            sensor_class = (
                SpanCircuitPowerSensor
                if description.energy_role is None
                else SpanCircuitEnergySensor
            )
            entities.append(
                sensor_class(
                    coordinator,
                    description,
                    snapshot,
                    circuit_id,
                    device_info_override=device_override,
                )
            )

    return entities


def _build_bess_device_info(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> DeviceInfo:
    """DeviceInfo for the battery card, describing the battery its entities read; see `bess_binding`."""
    panel_name = (
        coordinator.config_entry.data.get(CONF_DEVICE_NAME, coordinator.config_entry.title)
        or "Span Panel"
    )

    return resolve_sub_device_info(
        coordinator.hass,
        coordinator.config_entry.entry_id,
        bess_device_info(
            snapshot.serial_number,
            coordinator.config_entry.runtime_data.bess_binding.source(snapshot),
            panel_name,
            panel_device_id=coordinator.config_entry.runtime_data.panel_device_id,
        ),
    )


def _build_mid_device_info(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> DeviceInfo:
    """DeviceInfo for the Microgrid Interconnect sub-device."""
    panel_name = (
        coordinator.config_entry.data.get(CONF_DEVICE_NAME, coordinator.config_entry.title)
        or "Span Panel"
    )
    mid = snapshot.mid
    if mid is None:
        raise ValueError("cannot build MID device info for a snapshot with no MID")
    return resolve_sub_device_info(
        coordinator.hass,
        coordinator.config_entry.entry_id,
        mid_device_info(
            snapshot.serial_number,
            mid,
            panel_name,
            panel_device_id=coordinator.config_entry.runtime_data.panel_device_id,
        ),
    )


def create_mid_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanMidSensor]:
    """Create the Microgrid Interconnect sub-device and its sensors.

    Presence is the library's optional `mid` field rather than a sentinel value, so
    there is nothing to infer, and a panel that declares no MID gets no device.

    Gated on what the snapshot carries, never on a version or a config flag. A panel
    that gains a MID mid-life reports it as a capability change, the coordinator
    reloads, and the device appears.
    """
    if not has_mid(snapshot):
        return []

    mid_info = _build_mid_device_info(coordinator, snapshot)
    return [SpanMidSensor(coordinator, desc, snapshot, mid_info) for desc in MID_SENSORS]


def create_shed_forecast_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanShedForecastSensor]:
    """Create the backup-planning forecast sensors the panel can actually fill.

    Two gates, not one, because absence has two shapes here. `has_shed_forecast`
    answers whether the panel publishes the capability at all — false on any
    firmware that omits the node, and the reason a reload creates these when a
    panel gains it mid-life. The per-description check then answers whether
    *this* estimate is among what the node publishes: the catalog marks all four
    times SHOULD rather than MUST, so a partial node is legal and the half it
    omits must produce no entity rather than one permanently unknown.

    The presence test is the description's own `value_fn`. The field a sensor
    reads is exactly the field whose absence should suppress it, so asking the
    reader is what keeps the gate from drifting away from the read.

    Both gates read what the snapshot carries, never a version or a config flag.
    """
    if not has_shed_forecast(snapshot):
        return []

    return [
        SpanShedForecastSensor(coordinator, description, snapshot)
        for description in SHED_FORECAST_SENSORS
        if description.value_fn(snapshot) is not None
    ]


def create_pcs_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanPcsSensor]:
    """Create the Power Control System sensors, where the panel runs one.

    **One gate, not two, and that is the difference from every other capability
    here.** The shed forecast and the BESS telemetry gate a second time on each
    description's own `value_fn`, because a property that arrives unpublished
    would otherwise become a permanently-unknown entity. That reasoning does not
    transfer: `pcs` publishes properties that are legally `0.0`, `false` and
    `UNCONFIGURED`, and a PCS which exists and is switched off publishes them on
    every limit, flag and enablement. A per-reading gate would create the
    entities on a configured panel and delete them the moment somebody turned
    the PCS off, which is the state a user most wants to see reported.

    So presence is the node, which `has_pcs` reads off the library's `None`
    contract, and a property the node omits degrades to unknown on an entity that
    stays. Both results the capability marks `SHOULD`, so a panel publishing the
    node without them is unusual firmware rather than an expected shape.

    Gated on what the snapshot carries, never on a version, so a panel that gains
    the capability reaches `detect_capabilities` and picks the entities up on the
    reload.
    """
    if not has_pcs(snapshot):
        return []

    return [SpanPcsSensor(coordinator, description, snapshot) for description in PCS_SENSORS]


def create_battery_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanPanelBattery | SpanPanelPowerSensor | SpanFeedPowerSensor | SpanBessMetadataSensor]:
    """Create the battery card's sensors while the battery it reads is published.

    All BESS sensors live on the BESS sub-device. Every one of them reads the
    battery `bess_binding` binds the card to, or the batteries together, so
    another battery published beside it changes nothing on the card. Battery
    Power reads the circuit that feeds the bound battery where one does, and
    the panel's battery flow otherwise (`battery_card_feed`). The card is built
    only while that unit is published (`battery_card_reads_a_battery`), as
    every battery's own card is.
    """
    identity = coordinator.config_entry.runtime_data.bess_binding
    if not battery_card_reads_a_battery(identity, snapshot):
        return []

    bess_info = _build_bess_device_info(coordinator, snapshot)
    battery = identity.source(snapshot)
    feed = battery_card_feed(identity, snapshot)

    entities: list[
        SpanPanelBattery | SpanPanelPowerSensor | SpanFeedPowerSensor | SpanBessMetadataSensor
    ] = [
        SpanPanelPowerSensor(
            coordinator, BATTERY_POWER_SENSOR, snapshot, device_info_override=bess_info
        )
        if feed is None
        else SpanCardFeedPowerSensor(
            coordinator, BATTERY_POWER_FROM_FEED_SENSOR, snapshot, feed, bess_info
        ),
        SpanPanelBattery(
            coordinator, BATTERY_SENSOR, snapshot, identity, device_info_override=bess_info
        ),
    ]

    # Add BESS metadata sensors
    entities.extend(
        SpanBessMetadataSensor(coordinator, desc, snapshot, bess_info, identity)
        for desc in BESS_METADATA_SENSORS
    )

    # What the BESS reports about itself, gated per description because it comes
    # from capability nodes a BESS may not have. `battery_has_telemetry` answers
    # whether the battery the card reads publishes either node at all, and that
    # battery's own capability token (`per_device_capability_tokens`) is the
    # reason a reload creates these when it gains them mid-life, beside another
    # battery that already reports or not. The per-description check then asks whether *this*
    # reading is among what it publishes: a BESS with a `meter` node and no
    # `status` node is legal, and the half it omits must produce no entity
    # rather than one permanently unknown.
    #
    # The presence test is the description's own `value_fn`, so the gate cannot
    # drift away from the read it is gating.
    if battery_has_telemetry(battery):
        entities.extend(
            SpanBessMetadataSensor(coordinator, desc, snapshot, bess_info, identity)
            for desc in BESS_TELEMETRY_SENSORS
            if desc.value_fn(battery) is not None
        )

    return entities


def create_battery_unit_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanBessUnitSensor | SpanBessUnitPowerSensor]:
    """Create the sensors of every battery the battery card does not read, each on its own card.

    The battery card's sensors, read from that battery: state of charge, the
    metadata, and the telemetry the battery publishes, gated as the battery
    card gates its own. Battery Power only where a circuit feeds the battery,
    read from that circuit, and either the battery has no meter of its own or
    the registry already holds the row (`own_card_feed`): the site's battery
    flow is not this battery's.
    """
    entities: list[SpanBessUnitSensor | SpanBessUnitPowerSensor] = []
    registry = er.async_get(coordinator.hass)
    for card in own_battery_cards(
        coordinator.config_entry.runtime_data.bess_binding,
        snapshot,
        _panel_name(coordinator),
        use_circuit_numbers=coordinator.config_entry.options.get(USE_CIRCUIT_NUMBERS, False),
        panel_device_id=coordinator.config_entry.runtime_data.panel_device_id,
    ):
        descriptions = [BESS_UNIT_BATTERY_SENSOR, *BESS_METADATA_SENSORS]
        if battery_has_telemetry(card.battery):
            descriptions.extend(
                desc for desc in BESS_TELEMETRY_SENSORS if desc.value_fn(card.battery) is not None
            )
        feed = own_card_feed(
            card.battery,
            power_row_held=own_card_power_held(
                registry, coordinator.config_entry.entry_id, snapshot.serial_number, card.key
            ),
        )
        if feed is not None:
            entities.append(
                SpanBessUnitPowerSensor(
                    coordinator,
                    BESS_UNIT_POWER_SENSOR,
                    snapshot,
                    card.key,
                    resolve_sub_device_info(
                        coordinator.hass, coordinator.config_entry.entry_id, card.sub_device_info
                    ),
                    feed,
                )
            )
        entities.extend(
            SpanBessUnitSensor(coordinator, description, snapshot, card)
            for description in descriptions
        )
    return entities


def _panel_name(coordinator: SpanPanelCoordinator) -> str:
    return (
        coordinator.config_entry.data.get(CONF_DEVICE_NAME, coordinator.config_entry.title)
        or "Span Panel"
    )


def _build_pv_device_info(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> DeviceInfo:
    """DeviceInfo for the Solar card, describing what its PV entities read; see `pv_binding`."""
    return resolve_sub_device_info(
        coordinator.hass,
        coordinator.config_entry.entry_id,
        pv_device_info(
            snapshot.serial_number,
            coordinator.config_entry.runtime_data.pv_binding.source(snapshot),
            _panel_name(coordinator),
            panel_device_id=coordinator.config_entry.runtime_data.panel_device_id,
        ),
    )


def create_pv_inverter_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanPVInverterSensor | SpanPVInverterPowerSensor]:
    """Create a card and metadata sensors for every inverter the Solar card does not read (see `pv_binding`).

    PV Power too, where a circuit feeds the inverter, read from that circuit;
    an inverter no circuit feeds, upstream of the panel, has no reading of its
    own, and counts toward the panel's PV Power Flow only.
    """
    use_circuit_numbers = coordinator.config_entry.options.get(USE_CIRCUIT_NUMBERS, False)
    suffixes = resolve_pv_display_suffixes(snapshot, use_circuit_numbers)
    identity = coordinator.config_entry.runtime_data.pv_binding
    entities: list[SpanPVInverterSensor | SpanPVInverterPowerSensor] = []
    for key, inverter in snapshot.pv_inverters.items():
        if not identity.has_own_card(key):
            continue
        info = resolve_sub_device_info(
            coordinator.hass,
            coordinator.config_entry.entry_id,
            pv_inverter_device_info(
                snapshot.serial_number,
                key,
                inverter,
                _panel_name(coordinator),
                suffixes[key],
                panel_device_id=coordinator.config_entry.runtime_data.panel_device_id,
            ),
        )
        if inverter.feed_circuit_id is not None:
            entities.append(
                SpanPVInverterPowerSensor(
                    coordinator,
                    PV_INVERTER_POWER_SENSOR,
                    snapshot,
                    key,
                    info,
                    inverter.feed_circuit_id,
                )
            )
        entities.extend(
            SpanPVInverterSensor(coordinator, description, snapshot, key, info)
            for description in PV_METADATA_SENSORS
        )
    return entities


def create_power_flow_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanPanelPowerSensor | SpanFeedPowerSensor | SpanPVMetadataSensor]:
    """Create the power-flow sensors, each where the panel publishes it, and the Solar card's.

    PV Power and the PV metadata sensors -- on the Solar card, while it is
    built (`solar_card_reads_a_source`). PV Power reads the circuit that feeds
    what the card describes where one does, and the panel's solar flow
    otherwise (`solar_card_feed`).
    PV Power Flow -- on the panel's device, while PV is commissioned (`has_pv`).
    Battery Power Flow -- on the panel's device, while a battery is
    commissioned (`has_bess`).
    Grid Power and Site Power -- while the power-flows node is publishing.

    The site's totals are on the panel's device, where the wire puts them: the
    `power-flows` node is a property of the distribution enclosure. PV Power is
    on the Solar card, as Battery Power is on the battery card, and the PV
    metadata sensors beside it read through `pv_binding`. Every other
    inverter's metadata is `create_pv_inverter_sensors`'.

    Nothing pins an entity_id. An installation that already has the Solar
    card's five keeps the ids it has, because the registry never renames an
    entity it already knows; a new one gets whatever Home Assistant derives
    from the card's name, which is the standard assignment and what every
    other sub-device entity gets. The two shapes differ by install date and
    that is deliberate -- see `test_pv_device.py`.
    """
    entities: list[SpanPanelPowerSensor | SpanFeedPowerSensor | SpanPVMetadataSensor] = []

    identity = coordinator.config_entry.runtime_data.pv_binding
    if solar_card_reads_a_source(identity, snapshot):
        pv_info = _build_pv_device_info(coordinator, snapshot)
        feed = solar_card_feed(identity, snapshot)
        entities.append(
            SpanPanelPowerSensor(
                coordinator,
                PV_POWER_SENSOR,
                snapshot,
                device_info_override=pv_info,
            )
            if feed is None
            else SpanCardFeedPowerSensor(
                coordinator, PV_POWER_FROM_FEED_SENSOR, snapshot, feed, pv_info
            )
        )
        entities.extend(
            SpanPVMetadataSensor(coordinator, desc, snapshot, pv_info, identity)
            for desc in PV_METADATA_SENSORS
        )

    if has_pv(snapshot):
        entities.append(SpanPanelPowerSensor(coordinator, PV_POWER_FLOW_SENSOR, snapshot))
    if has_bess(snapshot):
        entities.append(SpanPanelPowerSensor(coordinator, BATTERY_POWER_FLOW_SENSOR, snapshot))

    if has_power_flows(snapshot):
        entities.append(SpanPanelPowerSensor(coordinator, GRID_POWER_FLOW_SENSOR, snapshot))
        entities.append(SpanPanelPowerSensor(coordinator, SITE_POWER_SENSOR, snapshot))

    return entities


EVSE_ADVERTISED_CURRENT_PATH: Final = "evse.advertised_current_a"
"""The one EVSE reading a charger may not declare: a charger with no meter offers none."""


def create_evse_sensors(
    coordinator: SpanPanelCoordinator, snapshot: SpanPanelSnapshot
) -> list[SpanEvseSensor]:
    """Create EVSE sensors for each commissioned charger.

    The advertised current only where a charger declares it: a charger with no
    meter has nothing to offer the reading from. Unknown metadata keeps it, as
    every release before this one did.
    """
    if not has_evse(snapshot):
        return []
    advertised_declared = _declared(coordinator, EVSE_ADVERTISED_CURRENT_PATH) is not False
    entities: list[SpanEvseSensor] = []
    for evse_id in snapshot.evse:
        entities.extend(
            SpanEvseSensor(coordinator, desc, snapshot, evse_id)
            for desc in EVSE_SENSORS
            if desc.field_path != EVSE_ADVERTISED_CURRENT_PATH or advertised_declared
        )
    return entities


def create_native_sensors(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    config_entry: ConfigEntry,
) -> list[
    SpanPanelPanelStatus
    | SpanPanelStatus
    | SpanPanelPowerSensor
    | SpanPanelEnergySensor
    | SpanCircuitPowerSensor
    | SpanCircuitEnergySensor
    | SpanPanelBattery
    | SpanBessMetadataSensor
    | SpanBessUnitSensor
    | SpanPVMetadataSensor
    | SpanPVInverterSensor
    | SpanFeedPowerSensor
    | SpanEvseSensor
    | SpanMidSensor
    | SpanShedForecastSensor
    | SpanPcsSensor
]:
    """Create all native sensors for the platform."""
    entities: list[
        SpanPanelPanelStatus
        | SpanPanelStatus
        | SpanPanelPowerSensor
        | SpanPanelEnergySensor
        | SpanCircuitPowerSensor
        | SpanCircuitEnergySensor
        | SpanPanelBattery
        | SpanBessMetadataSensor
        | SpanBessUnitSensor
        | SpanPVMetadataSensor
        | SpanPVInverterSensor
        | SpanFeedPowerSensor
        | SpanEvseSensor
        | SpanMidSensor
        | SpanShedForecastSensor
        | SpanPcsSensor
    ] = []

    # Create different sensor types
    entities.extend(create_panel_sensors(coordinator, snapshot, config_entry))
    entities.extend(create_circuit_sensors(coordinator, snapshot, config_entry))
    entities.extend(create_battery_sensors(coordinator, snapshot))
    entities.extend(create_battery_unit_sensors(coordinator, snapshot))
    entities.extend(create_mid_sensors(coordinator, snapshot))
    entities.extend(create_shed_forecast_sensors(coordinator, snapshot))
    entities.extend(create_pcs_sensors(coordinator, snapshot))
    entities.extend(create_power_flow_sensors(coordinator, snapshot))
    entities.extend(create_pv_inverter_sensors(coordinator, snapshot))
    entities.extend(create_evse_sensors(coordinator, snapshot))

    return entities
