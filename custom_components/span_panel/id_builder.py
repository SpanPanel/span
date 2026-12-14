"""Pure ID construction and suffix mapping functions for Span Panel integration.

This module contains functions that build unique IDs and map suffixes, and
the device identifier of each circuit's own device.
It has NO dependency on Home Assistant, coordinator, or entity registry --
only logging and span_panel_api types.
"""

from __future__ import annotations

from collections.abc import Collection
import logging
from typing import Final

from span_panel_api import SpanPanelSnapshot

_LOGGER = logging.getLogger(__name__)

# Global suffix mappings for API description keys to user-friendly/entity suffixes
# These mappings drive consistent unique_id/entity_id suffixes across all sensors,
# including Net Energy and import/export flows, and are used for reverse lookups.

# Circuit sensor API field mappings (used by get_user_friendly_suffix)
# Includes power, produced/consumed, net energy, and import/export energy
CIRCUIT_SUFFIX_MAPPING = {
    "instantPowerW": "power",
    "producedEnergyWh": "energy_produced",
    "consumedEnergyWh": "energy_consumed",
    "netEnergyWh": "energy_net",
    "importedEnergyWh": "energy_imported",
    "exportedEnergyWh": "energy_exported",
    "circuit_priority": "priority",
    "current": "current",
    "breaker_rating": "breaker_rating",
}
"""**Closed.** A compatibility shim for the keys that predate snake_case, not a house style.

Every entry here translates a legacy camelCase description key into the suffix
its entities have carried since before 2.0.8, so a changed entry moves a live
`unique_id` on every installed panel, and a moved `unique_id` costs the
statistics.

It governs the `unique_id` only -- the wording an entity id ends with lives in
`naming.py`.

So the rule for anything new is **verbatim**: a description key added from here on
resolves to itself, exactly as the sub-device builders (`build_bess_unique_id`,
`build_mid_unique_id`, `build_evse_unique_id`) have always done. Their keys were
written snake_case and never needed translating.

`tests/test_suffix_mappings_are_closed.py` holds these dictionaries to their
exact contents. It fails on an added key, a removed key and a changed value,
because all three move a live id.
"""


# Panel sensor API field mappings (used by get_user_friendly_suffix)
# Includes main meter/feedthrough produced, consumed, and net energy
PANEL_SUFFIX_MAPPING = {
    "instantGridPowerW": "grid_power",  # Descriptive to differentiate from other power types
    "feedthroughPowerW": "feed_through_power",
    "batteryPowerW": "battery_power",
    "pvPowerW": "pv_power",
    "gridPowerFlowW": "grid_power_flow",
    "sitePowerW": "site_power",
    "mainMeterEnergyProducedWh": "main_meter_energy_produced",  # Consistent naming
    "mainMeterEnergyConsumedWh": "main_meter_energy_consumed",  # Consistent naming
    "mainMeterNetEnergyWh": "main_meter_energy_net",  # Consistent naming
    "feedthroughEnergyProducedWh": "feed_through_energy_produced",  # Consistent naming
    "feedthroughEnergyConsumedWh": "feed_through_energy_consumed",  # Consistent naming
    "feedthroughNetEnergyWh": "feed_through_energy_net",  # Consistent naming
    "batteryPercentage": "battery_percentage",
}
"""**Closed.** A compatibility shim for the keys that predate snake_case, not a house style.

Every entry here translates a legacy camelCase description key into the suffix
its entities have carried since before 2.0.8, so a changed entry moves a live
`unique_id` on every installed panel, and a moved `unique_id` costs the
statistics.

It governs the `unique_id` only -- the wording an entity id ends with lives in
`naming.py`.

So the rule for anything new is **verbatim**: a description key added from here on
resolves to itself, exactly as the sub-device builders (`build_bess_unique_id`,
`build_mid_unique_id`, `build_evse_unique_id`) have always done. Their keys were
written snake_case and never needed translating.

`tests/test_suffix_mappings_are_closed.py` holds these dictionaries to their
exact contents. It fails on an added key, a removed key and a changed value,
because all three move a live id.
"""


# Panel entity suffix mappings (used by get_panel_entity_suffix)
# These are the actual entity_id/unique_id suffixes used for panel sensors
# (e.g., "main_meter_net_energy" / "feed_through_net_energy").
PANEL_ENTITY_SUFFIX_MAPPING = {
    "instantGridPowerW": "current_power",
    "feedthroughPowerW": "feed_through_power",
    "batteryPowerW": "battery_power",
    "pvPowerW": "pv_power",
    "gridPowerFlowW": "grid_power_flow",
    "sitePowerW": "site_power",
    "mainMeterEnergyProducedWh": "main_meter_produced_energy",
    "mainMeterEnergyConsumedWh": "main_meter_consumed_energy",
    "mainMeterNetEnergyWh": "main_meter_net_energy",
    "feedthroughEnergyProducedWh": "feed_through_produced_energy",
    "feedthroughEnergyConsumedWh": "feed_through_consumed_energy",
    "feedthroughNetEnergyWh": "feed_through_net_energy",
    "batteryPercentage": "battery_level",
}
"""**Closed.** A compatibility shim for the keys that predate snake_case, not a house style.

Every entry here translates a legacy camelCase description key into the suffix
its entities have carried since before 2.0.8, so a changed entry moves a live
`unique_id` on every installed panel, and a moved `unique_id` costs the
statistics.

It governs the `unique_id` only -- the wording an entity id ends with lives in
`naming.py`.

So the rule for anything new is **verbatim**: a description key added from here on
resolves to itself, exactly as the sub-device builders (`build_bess_unique_id`,
`build_mid_unique_id`, `build_evse_unique_id`) have always done. Their keys were
written snake_case and never needed translating.

`tests/test_suffix_mappings_are_closed.py` holds these dictionaries to their
exact contents. It fails on an added key, a removed key and a changed value,
because all three move a live id.
"""


# Combined mapping for general suffix lookup
ALL_SUFFIX_MAPPINGS = {**CIRCUIT_SUFFIX_MAPPING, **PANEL_SUFFIX_MAPPING}


def get_suffix_from_sensor_key(sensor_key: str) -> str:
    """Extract the suffix from a sensor key for use with entity ID helpers.

    Args:
        sensor_key: Sensor key like "span_abc123_solar_inverter_power" or "span_abc123_house_total_consumption"

    Returns:
        User-friendly suffix like "power" or "consumption"

    Examples:
        get_suffix_from_sensor_key("span_abc123_solar_inverter_power") → "power"
        get_suffix_from_sensor_key("span_abc123_solar_inverter_energy_produced") → "energy_produced"
        get_suffix_from_sensor_key("span_abc123_house_total_consumption") → "consumption"

    """
    # Remove device prefix (span_{serial}_) from sensor key
    # Sensor keys follow pattern: span_{serial}_{actual_sensor_name}
    parts = sensor_key.split("_")
    if len(parts) >= 3 and parts[0] == "span":
        # Reconstruct the sensor name without the device prefix
        sensor_name = "_".join(parts[2:])
    else:
        # Fallback if pattern doesn't match expected format
        sensor_name = sensor_key

    # For solar sensors, the suffix is the last part after "solar_inverter_"
    if sensor_name.startswith("solar_inverter_"):
        return sensor_name.replace("solar_inverter_", "")

    # For other sensors, the suffix is typically the last part or last few parts
    # Look for well-established suffix patterns
    established_suffixes = [
        "energy_produced",
        "energy_consumed",
        "energy_net",
        "current_power",
        "grid_power",
        "total_power",
        "instant_power",
        "consumption",
        "production",
        "power",
        "energy",
    ]

    # Check if the sensor name ends with any established suffix
    for suffix in established_suffixes:
        if sensor_name.endswith(suffix):
            return suffix

    # If no established pattern matches, return the last part after the last underscore
    name_parts = sensor_name.split("_")
    return name_parts[-1] if name_parts else sensor_name


def get_user_friendly_suffix(description_key: str) -> str:
    """Convert API description keys to user-friendly suffixes for consistent naming."""
    # If we have a direct mapping, use it
    if description_key in ALL_SUFFIX_MAPPINGS:
        return ALL_SUFFIX_MAPPINGS[description_key]

    # Otherwise, sanitize by converting dots to underscores and making lowercase
    return description_key.replace(".", "_").lower()


def get_panel_entity_suffix(description_key: str) -> str:
    """Convert panel API description keys to entity ID suffixes for unique ID consistency.

    This ensures panel unique IDs use the same suffix as entity IDs for consistency.
    """
    # If we have a direct mapping, use it
    if description_key in PANEL_ENTITY_SUFFIX_MAPPING:
        return PANEL_ENTITY_SUFFIX_MAPPING[description_key]

    # Otherwise, fall back to the general suffix mapping
    return get_user_friendly_suffix(description_key)


def match_circuit_id(unique_id: str, circuit_ids: Collection[str]) -> str | None:
    """Return the circuit id `unique_id` names, or None.

    A circuit id is opaque: it is compared only as a whole run of `_`-separated
    segments, after the `span_{serial}_` prefix, against the ids the live snapshot
    holds. The longest run that is a known id wins, so an id that is a prefix of
    another, or one containing `_`, resolves to the one meant. With no ids there is
    no match, never a guess from the id's shape.

    Skipping the prefix means a serial can never be read as a circuit id. Ids
    without the prefix are searched whole.

    **A battery's id names no circuit.** Every id whose first segment after the
    prefix is `BESS_UNIQUE_ID_TOKEN` is a battery's (`build_bess_unique_id`,
    `build_bess_unit_unique_id`), and a battery's own card is keyed by the
    circuit feeding it where no serial names the battery. Read as a circuit's,
    its `meter_power` would take that circuit's `power` role in the topology,
    and a service or a favorite naming it would reach the circuit. An inverter's
    card keyed by its feeding circuit still matches it, as it always has.

    The device-id migration does not match ids it re-keys: it builds every old
    one with `circuit_entity_unique_ids`, from the circuit's old id.
    """
    if not circuit_ids:
        return None
    segments = unique_id.split("_")
    if segments[0] == "span" and len(segments) > 2:
        segments = segments[2:]
        if segments[0] == BESS_UNIQUE_ID_TOKEN and len(segments) > 1:
            return None
    best: str | None = None
    for start in range(len(segments)):
        for end in range(start + 1, len(segments) + 1):
            candidate = "_".join(segments[start:end])
            if candidate in circuit_ids and (best is None or len(candidate) > len(best)):
                best = candidate
    return best


# ---------------------------------------------------------------------------
# build_*_unique_id — DO NOT "normalise" without a migration path.
#
# Historically, build_circuit_unique_id, build_panel_unique_id, and
# construct_synthetic_unique_id lower-case the serial; build_switch_unique_id,
# build_binary_sensor_unique_id, build_select_unique_id, build_bess_unique_id,
# and build_evse_unique_id do NOT. On panels with a mixed-case serial this
# means a single install has some unique_ids with the serial lower-cased and
# others with the serial preserved as-is.
#
# This is an inconsistency, but it is benign: HA's entity registry keys on
# string equality, not case-folded equality, so every deployed entity still
# matches itself on every restart. Unifying the casing would silently rewrite
# what these functions return and orphan every existing switch, binary_sensor,
# select, BESS, and EVSE entity on any live install whose serial contains
# upper-case characters. The registry would then recreate those entities under
# the new unique_ids with default names — breaking dashboards, automations,
# and statistics history.
#
# If you ever truly need to align these, do it together with a config-entry
# migration that walks the registry and renames stored unique_ids to match
# the new convention. Do not change a single one of these return strings in
# isolation.
# ---------------------------------------------------------------------------


def build_circuit_unique_id(serial: str, circuit_id: str, description_key: str) -> str:
    """Build unique ID for circuit sensors using consistent pattern (pure function).

    Args:
        serial: Panel serial number
        circuit_id: Circuit ID from panel API (UUID or tab number)
        description_key: Sensor description key (e.g., "instantPowerW")

    Returns:
        Unique ID like "span_{serial}_{circuit_id}_{consistent_suffix}"

    """
    consistent_suffix = get_user_friendly_suffix(description_key)
    return f"span_{serial.lower()}_{circuit_id}_{consistent_suffix}"


def build_panel_unique_id(serial: str, description_key: str) -> str:
    """Build unique ID for panel-level sensors using entity ID suffix pattern (pure function).

    Args:
        serial: Panel serial number
        description_key: Sensor description key (e.g., "instantGridPowerW")

    Returns:
        Unique ID like "span_{serial}_{entity_suffix}" (matches entity ID suffix)

    """
    entity_suffix = get_panel_entity_suffix(description_key)
    return f"span_{serial.lower()}_{entity_suffix}"


def build_switch_unique_id(serial: str, circuit_id: str) -> str:
    """Build unique ID for switch entities using consistent pattern (pure function).

    Args:
        serial: Panel serial number
        circuit_id: Circuit ID from panel API

    Returns:
        Unique ID like "span_{serial}_relay_{circuit_id}"

    """
    return f"span_{serial}_relay_{circuit_id}"


def build_binary_sensor_unique_id(serial: str, description_key: str) -> str:
    """Build unique ID for binary sensor entities using consistent pattern (pure function).

    Args:
        serial: Panel serial number
        description_key: Sensor description key (e.g., "doorState")

    Returns:
        Unique ID like "span_{serial}_{description_key}"

    """
    return f"span_{serial}_{description_key}"


def build_select_unique_id(serial: str, select_id: str) -> str:
    """Build unique ID for select entities using consistent pattern (pure function).

    Args:
        serial: Panel serial number
        select_id: Select entity identifier

    Returns:
        Unique ID like "span_{serial}_select_{select_id}"

    """
    return f"span_{serial}_select_{select_id}"


BESS_UNIQUE_ID_TOKEN: Final = "bess"
"""The segment after `span_{serial}_` in every battery entity's unique id, the card's and each battery's own.

Written by `build_bess_unique_id` and `build_bess_unit_unique_id`, and read by
`match_circuit_id`, which names no circuit for an id carrying it. The same
word as `util.SUB_DEVICE_BESS`, the device identifiers' token, but a unique
id's: `util` imports this module, so the one cannot be built from the other.
"""


def build_bess_unique_id(serial: str, description_key: str) -> str:
    """Build unique ID for BESS sensor entities (pure function).

    Returns: "span_{serial}_bess_{description_key}"
    """
    return f"span_{serial}_{BESS_UNIQUE_ID_TOKEN}_{description_key}"


def build_bess_unit_unique_id(serial: str, key: str, description_key: str) -> str:
    """Build unique ID for the entities of a battery the battery card does not read (pure function).

    Returns: "span_{serial}_bess_{key}_{description_key}"

    `key` is the battery's `batteries` key at the setup that creates the
    entity: its serial, else its feeding circuit's id, else its device id. The
    serial is not lower-cased, matching `build_bess_unique_id`.

    Never one of the battery card's ids, whatever the key: those are
    `span_{serial}_bess_{suffix}` for a fixed set of suffixes, and none of
    them ends in `_` followed by a description key an own card is built with.
    The battery card's own entities keep the ids they have always had.
    """
    return f"span_{serial}_{BESS_UNIQUE_ID_TOKEN}_{key}_{description_key}"


def build_mid_unique_id(serial: str, description_key: str) -> str:
    """Build unique ID for Microgrid Interconnect Device sensors (pure function).

    Returns: "span_{serial}_mid_{description_key}"

    Keyed on the panel serial rather than the MID's own, matching `build_bess_unique_id`.
    The MID is one per enclosure, so the panel serial already makes it unique, and a
    device-derived key would move if the BESS the MID ships with were ever replaced.
    """
    return f"span_{serial}_mid_{description_key}"


def build_evse_unique_id(serial: str, evse_id: str, description_key: str) -> str:
    """Build unique ID for EVSE sensor/binary_sensor entities (pure function).

    Returns: "span_{serial}_evse_{evse_id}_{description_key}"
    """
    return f"span_{serial}_evse_{evse_id}_{description_key}"


def circuit_entity_unique_ids(serial: str, circuit_id: str) -> dict[tuple[str, str], str]:
    """Return every unique id built for one circuit's own entities, by domain and key.

    The circuit's sensors over every key of `CIRCUIT_SUFFIX_MAPPING`, whether or
    not a sensor is still built from it, then its breaker switch and its
    priority select: the builders the platforms create with, so a row any
    release registered for the circuit is among these. The mapping is closed
    (`tests/test_suffix_mappings_are_closed.py`), so the set is too. A charger's
    feed circuit's sensors, on the charger's device, are the same sensors.

    For the device-id migration, which asks for a circuit's old id and its new
    one and pairs the two answers key by key. No unique id is ever parsed to
    find the circuit it names.
    """
    unique_ids = {
        ("sensor", description_key): build_circuit_unique_id(serial, circuit_id, description_key)
        for description_key in CIRCUIT_SUFFIX_MAPPING
    }
    unique_ids["switch", "relay"] = build_switch_unique_id(serial, circuit_id)
    unique_ids["select", "priority"] = build_select_unique_id(serial, circuit_id)
    return unique_ids


def build_pv_inverter_unique_id(serial: str, inverter_key: str, description_key: str) -> str:
    """Build unique ID for one inverter's entities on a multi-inverter panel (pure function).

    Returns: "span_{serial}_pv_{inverter_key}_{description_key}"

    `inverter_key` is the library's `pv_inverters` key: the feeding circuit's id
    where a circuit feeds the inverter, the inverter's device id otherwise. Never
    the inverter's serial, which is often unpublished. The serial is not
    lower-cased, matching `build_evse_unique_id`, the other per-instance builder.

    A panel with one inverter does not reach this: its entities keep the
    panel-scoped ids they have always had.
    """
    return f"span_{serial}_pv_{inverter_key}_{description_key}"


def construct_synthetic_unique_id(serial: str, sensor_name: str) -> str:
    """Build unique ID for synthetic sensors using consistent pattern (pure function).

    Args:
        serial: Panel serial number
        sensor_name: Complete sensor name with suffix (e.g., "solar_inverter_power")

    Returns:
        Unique ID like "span_{serial}_{sensor_name}"

    """
    return f"span_{serial.lower()}_{sensor_name}"


def construct_circuit_unique_id(
    snapshot: SpanPanelSnapshot, circuit_id: str, description_key: str
) -> str:
    """Construct unique ID for circuit sensors using consistent pattern.

    Args:
        snapshot: The panel snapshot data
        circuit_id: Circuit ID from panel API (UUID or tab number)
        description_key: Sensor description key (e.g., "instantPowerW")

    Returns:
        Unique ID like "span_{serial}_{circuit_id}_{consistent_suffix}"

    Examples:
        span_abc123_aaaaaaaaaaaaaaaaaaaaaaaaaaaa0001_power
        span_abc123_circuit_15_energy_produced

    """
    return build_circuit_unique_id(snapshot.serial_number, circuit_id, description_key)


def construct_panel_unique_id(snapshot: SpanPanelSnapshot, description_key: str) -> str:
    """Construct unique ID for panel-level sensors using consistent pattern.

    Args:
        snapshot: The panel snapshot data
        description_key: Sensor description key (e.g., "instantGridPowerW")

    Returns:
        Unique ID like "span_{serial}_{consistent_suffix}" (uses descriptive consistent names)

    Examples:
        span_abc123_grid_power
        span_abc123_feed_through_power
        span_abc123_dsm_state

    """
    return build_panel_unique_id(snapshot.serial_number, description_key)


def construct_switch_unique_id(snapshot: SpanPanelSnapshot, circuit_id: str) -> str:
    """Construct unique ID for switch entities using consistent pattern.

    Args:
        snapshot: The panel snapshot data
        circuit_id: Circuit ID from panel API

    Returns:
        Unique ID like "span_{serial}_relay_{circuit_id}"

    Examples:
        span_abc123_relay_aaaaaaaaaaaaaaaaaaaaaaaaaaaa0001

    """
    return build_switch_unique_id(snapshot.serial_number, circuit_id)


def construct_binary_sensor_unique_id(snapshot: SpanPanelSnapshot, description_key: str) -> str:
    """Construct unique ID for binary sensor entities using consistent pattern.

    Args:
        snapshot: The panel snapshot data
        description_key: Sensor description key (e.g., "doorState")

    Returns:
        Unique ID like "span_{serial}_{description_key}"

    Examples:
        span_abc123_doorState
        span_abc123_eth0Link

    """
    return build_binary_sensor_unique_id(snapshot.serial_number, description_key)


def construct_select_unique_id(snapshot: SpanPanelSnapshot, select_id: str) -> str:
    """Construct unique ID for select entities using consistent pattern.

    Args:
        snapshot: The panel snapshot data
        select_id: Select entity identifier

    Returns:
        Unique ID like "span_{serial}_select_{select_id}"

    Examples:
        span_abc123_select_priority_mode

    """
    return build_select_unique_id(snapshot.serial_number, select_id)


# ---------------------------------------------------------------------------
# Device identifiers. A device identifier keys a device in the device registry,
# as a unique ID keys an entity in the entity registry, and the same rule holds:
# a changed return string here orphans every live device it named.
# ---------------------------------------------------------------------------


CIRCUIT_DEVICE_TOKEN: Final = "circuit"
"""The infix marking a device identifier as a circuit's own: `{panel serial}_circuit_{circuit id}`.

Distinct from every token `util.classify_sub_device_identifier` reads directly
after the panel's identifier (`bess`, `mid`, `evse` and `pv`, and `adopted`, which
names no kind), so the token never makes a circuit's device read as a
sub-device. Changing it re-creates
every circuit device without the name and area a user gave it.
"""


def build_circuit_device_identifier(serial: str, circuit_id: str) -> str:
    """Build the device registry identifier of a circuit's own device (pure function).

    Returns: "{serial}_circuit_{circuit_id}"

    `serial` is the panel's serial unchanged, as the panel device's own
    identifier carries it, and never lower-cased as `build_circuit_unique_id`
    lower-cases it. `circuit_id` is the snapshot's circuit key, taken whole and
    never reshaped. Read back by `circuit_id_from_device_identifier`.
    """
    return f"{serial}_{CIRCUIT_DEVICE_TOKEN}_{circuit_id}"


def circuit_id_from_device_identifier(serial: str, identifier: str) -> str | None:
    """Return the circuit id a device identifier names on this panel, or None.

    The reading end of `build_circuit_device_identifier`. It answers only for an
    identifier of exactly the form `{serial}_circuit_{circuit id}`, with `serial`
    spelled as given and a non-empty id, and returns the id whole, whatever it
    contains. It never infers a circuit from an identifier's shape, so another
    panel's circuit device, the panel's own device and every sub-device all
    answer None, even where a sub-device's key is a circuit's id.
    """
    prefix = f"{serial}_{CIRCUIT_DEVICE_TOKEN}_"
    if not identifier.startswith(prefix):
        return None
    return identifier[len(prefix) :] or None
