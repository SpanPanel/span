"""Constants for the Span Panel integration."""

import enum
from typing import Final

DOMAIN: Final = "span_panel"

CONF_SERIAL_NUMBER = "serial_number"
CONF_USE_SSL = "use_ssl"
CONF_DEVICE_NAME = "device_name"

# v2 API / MQTT configuration (stored in config entry data)
CONF_API_VERSION = "api_version"
CONF_EBUS_BROKER_HOST = "ebus_broker_host"
CONF_EBUS_BROKER_USERNAME = "ebus_broker_username"
CONF_EBUS_BROKER_PASSWORD = "ebus_broker_password"  # nosec B105
CONF_EBUS_BROKER_PORT = "ebus_broker_mqtts_port"
CONF_HOP_PASSPHRASE = "hop_passphrase"  # nosec B105
CONF_HTTP_PORT = "http_port"
CONF_HTTPS_PORT = "https_port"
CONF_PANEL_CA_PEM = "panel_ca_pem"
CONF_PANEL_SERIAL = "panel_serial"
CONF_REGISTERED_FQDN = "registered_fqdn"

DEFAULT_HTTPS_PORT = 443
"""Where the panel serves TLS. Configurable for the same reason `http_port` is:
a reverse proxy on the panel's VLAN does not have to listen on 443."""

DEFAULT_MQTTS_PORT = 8883
"""Where the panel serves MQTT over TLS.

A fallback and nothing more: the panel publishes this port during registration
and every v2 entry carries it, so a stored value is what is actually used. It is
here for the reader that has to name a port when `entry.data` holds something
unusable, rather than refuse an otherwise healthy entry over it."""

PANEL_CA_PENDING = "panel_ca_pending"
"""Set in `entry.data` for a v2 entry that predates CA pinning.

The CA cannot be fetched in `async_migrate_entry` — that runs during startup, so
a network call there delays boot whenever the panel is unreachable and leaves a
failed fetch with no recovery path. The flag defers it to the first successful
setup, which retries on every subsequent one for free. Same shape as
`SOLAR_MIGRATION_PENDING`.

**Only the migration sets this.** A newly configured entry always carries a pin,
because the config flow fetches and confirms the CA before it authenticates and
refuses to continue without one — registration is the exchange that carries the
passphrase.

An upgraded entry is a different case, but not a risk-free one, and the
difference is not that nothing is at stake. Its MQTTS session authenticates with
the broker password, and with no `ca_pem` the library falls back to fetching the
CA over unauthenticated plaintext HTTP on every connect and trusting whatever
answers — which is the substitution this pin exists to close. So an unpinned
upgraded entry is exposed on each connect until the flag settles.

Starting anyway is still right, for a different reason: that exposure is exactly
the status quo ante. It is what the entry already had under 3.0.1, and refusing
to start does not remove it — it removes the integration, and an integration
that will not start protects nothing. Retrying converts a pre-existing, bounded
exposure into a closed one at the first successful setup; refusing converts it
into a guaranteed outage with the credential no safer."""

SOLAR_MIGRATION_PENDING = "solar_migration_pending"
"""Set in `entry.data` by the v3 -> v4 migration while release 1's solar entities are still to move.

Only that migration sets it. Setup moves the entities and clears it, clears it
where they cannot move, or leaves it latched for the next setup where nothing
says which circuit they were; see `solar_migration`."""

# Binary sensor / status field keys (used in entity definitions)
SYSTEM_DOOR_STATE = "doorState"
SYSTEM_DOOR_STATE_CLOSED = "CLOSED"
SYSTEM_DOOR_STATE_UNKNOWN = "UNKNOWN"
SYSTEM_DOOR_STATE_OPEN = "OPEN"
SYSTEM_ETHERNET_LINK = "eth0Link"
SYSTEM_CELLULAR_LINK = "wwanLink"
SYSTEM_WIFI_LINK = "wlanLink"
PANEL_STATUS = "panel_status"
PV_PANEL_LINK_KEY = "pv_panel_link"
"""The solar inverter link sensor's key, on the Solar card and on each inverter's own card.

Here rather than only on the description in `binary_sensor`, because
`pv_binding` builds the per-inverter link sensors' unique ids from it and must
not import a platform module to learn its key.
"""
BESS_CONNECTED_KEY = "bess_connected"
"""The battery link sensor's key, on the battery card and on each battery's own card.

Here for the reason `PV_PANEL_LINK_KEY` is: `bess_binding` builds the own
cards' unique ids from it for the device-id migration.
"""
# The charger's card's entity keys below are here for the reason
# `PV_PANEL_LINK_KEY` is: `charger_cards` builds every unique id a charger's
# card carries from them, with the sensors' own keys, to re-key the card when
# the charger's key moves, and must not import a platform module to learn them.
EVSE_CHARGING_KEY: Final = "evse_charging"
"""A charger's charging sensor's key."""
EVSE_EV_CONNECTED_KEY: Final = "evse_ev_connected"
"""A charger's vehicle-plugged-in sensor's key."""
EVSE_PANEL_LINK_KEY: Final = "evse_panel_link"
"""A charger's link sensor's key."""
EVSE_LOCK_KEY: Final = "lock"
"""A charger's connector lock's key."""
EVSE_CHARGE_CURRENT_LIMIT_KEY: Final = "evse_charge_current_limit"
"""A charger's charge-current limit's key."""

USE_DEVICE_PREFIX = "use_device_prefix"
USE_CIRCUIT_NUMBERS = "use_circuit_numbers"

# Migration constants
MIGRATION_COMPLETED = "migration_completed"
GENERATED_YAML = "generated_yaml"
MIGRATION_VERSION = "migration_version"

# SPAN Panel State Constants
# DSM (Demand Side Management) States
DSM_ON_GRID = "DSM_ON_GRID"
DSM_OFF_GRID = "DSM_OFF_GRID"

# Panel Run Configuration States
PANEL_ON_GRID = "PANEL_ON_GRID"
PANEL_OFF_GRID = "PANEL_OFF_GRID"
PANEL_BACKUP = "PANEL_BACKUP"


# Entity naming pattern options
ENTITY_NAMING_PATTERN = "entity_naming_pattern"

# Net energy sensor configuration
ENABLE_PANEL_NET_ENERGY_SENSORS = "enable_panel_net_energy_sensors"
ENABLE_CIRCUIT_NET_ENERGY_SENSORS = "enable_circuit_net_energy_sensors"
ENABLE_ENERGY_DIP_COMPENSATION = "enable_energy_dip_compensation"
DEFAULT_ENERGY_DIP_COMPENSATION = False
"""What an entry that never stored `ENABLE_ENERGY_DIP_COMPENSATION` does: compensate
nothing. Installs from before the option have no value for it; a new install stores
the config flow's choice, which starts on. Read by the sensors and pre-filled by the
General Options form, so saving that form never changes what the sensors do."""
NEW_INSTALL_ENERGY_DIP_COMPENSATION = True
"""The config flow's starting choice for a new install, which it stores."""

# Current monitoring configuration
DEFAULT_CONTINUOUS_THRESHOLD_PCT = 80
DEFAULT_SPIKE_THRESHOLD_PCT = 100
DEFAULT_WINDOW_DURATION_M = 15
DEFAULT_COOLDOWN_DURATION_M = 15
DEFAULT_NOTIFICATION_TITLE_TEMPLATE = "SPAN: {name} {alert_type}"
DEFAULT_NOTIFICATION_MESSAGE_TEMPLATE = (
    "{name} at {current_a}A ({utilization_pct}% of {breaker_rating_a}A rating) at {local_time}"
)
DEFAULT_NOTIFICATION_PRIORITY = "default"
NOTIFICATION_PRIORITIES: Final[tuple[str, ...]] = (
    "default",
    "passive",
    "active",
    "time-sensitive",
    "critical",
)
EVENT_CURRENT_ALERT = "span_panel_current_alert"

# Fired whenever a circuit's package ratings, or what they are judged as, change,
# so a card can re-fetch the ratings it shows. Carries `config_entry_id` and
# `circuit_ids`.
EVENT_PACKAGE_RATINGS_CHANGED = "span_panel_package_ratings_changed"

# Fired alongside a schema Repair so an automation can react without polling
# the issue registry. Same bus-event shape as the current alert above.
EVENT_SCHEMA_ISSUE = "span_panel_schema_issue"
EVENT_CONTROL_COMMAND = "span_panel_control_command"

# Graph time horizon configuration
VALID_GRAPH_HORIZONS: Final[tuple[str, ...]] = ("5m", "1h", "1d", "1w", "1M")
DEFAULT_GRAPH_HORIZON = "5m"

# Mains leg identifiers
MAINS_LEGS: Final[tuple[str, ...]] = (
    "upstream_l1",
    "upstream_l2",
    "downstream_l1",
    "downstream_l2",
)

# Panel sidebar settings (domain-level, shared across config entries)
PANEL_SHOW_SIDEBAR: Final = "show_panel"
PANEL_ADMIN_ONLY: Final = "panel_admin_only"

DEFAULT_SNAPSHOT_INTERVAL: Final[float] = 5.0


class CircuitRelayState(enum.Enum):
    """Enumeration representing the possible relay states for a circuit."""

    OPEN = "Open"
    CLOSED = "Closed"
    UNKNOWN = "Unknown"


class CircuitPriority(enum.Enum):
    """Enumeration representing the possible circuit priority levels."""

    NEVER = "never"
    SOC_THRESHOLD = "soc_threshold"
    OFF_GRID = "off_grid"
    UNKNOWN = "unknown"


class EntityNamingPattern(enum.Enum):
    """Entity naming pattern options for user selection."""

    FRIENDLY_NAMES = (
        "friendly_names"  # Device + Friendly Name (e.g., span_panel_kitchen_outlets_power)
    )
    CIRCUIT_NUMBERS = (
        "circuit_numbers"  # Device + Circuit Numbers (e.g., span_panel_circuit_1_power)
    )
    LEGACY_NAMES = (
        "legacy_names"  # No Device Prefix (e.g., kitchen_outlets_power) - Read-only for pre-1.0.4
    )
