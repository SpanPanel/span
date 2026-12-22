"""Diagnostics support for the Span Panel integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from span_panel_api import (
    MaskedTree,
    SpanMqttClient,
    SpanPanelSnapshot,
    ca_fingerprint,
    shared_meter_groups,
)
from span_panel_api.exceptions import SpanPanelValidationError

from .adoption import adopted_control_count, classify
from .const import (
    CONF_EBUS_BROKER_PASSWORD,
    CONF_EBUS_BROKER_USERNAME,
    CONF_HOP_PASSPHRASE,
    CONF_PANEL_CA_PEM,
    DOMAIN,
    PANEL_CA_PENDING,
)
from .counter_plausibility import implausible_counters
from .diagnostics_masking import (
    MASKED,
    circuit_labels,
    has_circuit_id_shape,
    mask_circuit_entity_id,
    replace_names,
    without_serial,
)
from .extension import battery_key_of_scope, charger_key_of_scope
from .helpers import (
    circuit_device_name,
    has_solar_source,
    identity_digest,
    shared_relay_groups,
)
from .id_builder import match_circuit_id
from .naming import panel_label
from .runtime import SpanPanelConfigEntry, loaded_runtime_data
from .schema_validation import SchemaFindings
from .util import (
    SUB_DEVICE_BESS,
    SUB_DEVICE_EVSE,
    battery_key_of_device_identifier,
    charger_key_of_device_identifier,
    circuit_id_of_device,
)

if TYPE_CHECKING:
    from .bess_binding import BessBinding, BessBindingMode
    from .package_rating_manager import PackageRatingsDiagnostics
    from .pv_binding import PvBinding, PvBindingMode

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_EBUS_BROKER_PASSWORD,
    CONF_EBUS_BROKER_USERNAME,
    # No longer persisted as of entry version 7, but an entry that has not yet
    # been through the migration still carries it.
    CONF_HOP_PASSPHRASE,
    # Not a secret — it is a public certificate — but multi-KB, and it would
    # drown the dump. The diagnostically useful value is its fingerprint, which
    # is injected separately below; `async_redact_data` is key-based and cannot
    # transform a value.
    CONF_PANEL_CA_PEM,
    "password",
    "username",
}
"""Config-entry keys whose values are replaced before the payload leaves.

Key-based, and only over `entry.as_dict()`. It knows nothing about wire
property names and cannot be taught them cheaply, so anything added to this
payload from the panel has to be safe by construction rather than by redaction.
That is the constraint `_discovery` is built to — see its docstring.
"""


class EntityRow(TypedDict):
    """One registry entry, as it appears in the payload."""

    entity_id: str
    unique_id: str
    disabled_by: str | None
    hidden_by: str | None
    device_id: str | None


def _entity_registry_rows(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, snapshot: SpanPanelSnapshot
) -> list[EntityRow]:
    """Every registry entry this config entry owns, with the fields that explain it.

    The registry is where an upgrade complaint is actually settled, and none of it
    is reachable from the UI: Home Assistant shows "This entity is disabled" and
    not *by what*, and a user without shell access to `.storage` has no way to
    read it. Diagnosing a sensor that came back disabled after an upgrade meant
    guessing between four causes that look identical on screen.

    `disabled_by` names which of them it was -- `integration` is the registration
    default having been applied, which only happens to an entity the registry
    considers new; `user`, `config_entry` and `device` are three different things
    and three different fixes. `unique_id` answers the question underneath it,
    because an entity whose id changed is a new entity no matter how familiar its
    name looks, and that is the one answer that would make an upgrade a defect
    rather than a surprise.

    Every field is registry bookkeeping, and two carry what must not leave.
    `entity_id` holds a circuit's name, so `_entity_ids_shown` shows its label
    instead. `unique_id` embeds the panel serial, which `without_serial` replaces
    over the whole payload. An entity on a
    battery's own card also embeds that card's battery key, which is usually
    the battery's serial, and one on a charger's card the charger's key, its
    serial; each is shown where it appears as the `battery` and `evse` blocks
    show it (`shown_sub_device_key`), so the row still says which card it is
    on.
    """
    registry = er.async_get(hass)
    entity_id_shown = _entity_ids_shown(hass, entry, snapshot)
    cards = _keyed_cards(hass, entry, snapshot)

    def unique_id_shown(registry_entry: er.RegistryEntry) -> str:
        card = None if registry_entry.device_id is None else cards.get(registry_entry.device_id)
        if card is None:
            return registry_entry.unique_id
        return registry_entry.unique_id.replace(
            f"_{card.token}_{card.key}", f"_{card.token}_{card.shown}"
        )

    return sorted(
        (
            EntityRow(
                entity_id=entity_id_shown(registry_entry),
                unique_id=unique_id_shown(registry_entry),
                disabled_by=registry_entry.disabled_by.value
                if registry_entry.disabled_by
                else None,
                hidden_by=registry_entry.hidden_by.value if registry_entry.hidden_by else None,
                device_id=registry_entry.device_id,
            )
            for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id)
        ),
        key=lambda row: row["entity_id"],
    )


def _entity_ids_shown(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, snapshot: SpanPanelSnapshot
) -> Callable[[er.RegistryEntry], str]:
    """Return how each registry entry's entity id is shown: with no circuit's name in it.

    An entity of a circuit, one the panel no longer reports included, keeps
    only what is known to be no one's text (`mask_circuit_entity_id`). One on a
    battery's, an inverter's or a charger's card can be named after the circuit
    feeding it, so every circuit's name is replaced there. The panel's own
    entities are named after no circuit, and are shown as they are: replacing
    names in them would only turn a circuit called "Main" into a false reading.
    """
    serial = snapshot.serial_number
    labels = circuit_labels(snapshot)
    names: dict[str, dict[str, str]] = {
        circuit_id: {
            name: labels[circuit_id] or "Circuit"
            for name in (circuit.name, circuit_device_name(circuit, circuit_id))
            if name
        }
        for circuit_id, circuit in snapshot.circuits.items()
    }
    circuit_of_device: dict[str, str] = {}
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if not isinstance(device, dr.ChildDeviceEntry):
            continue
        circuit_id = circuit_id_of_device(serial, device)
        if circuit_id is None:
            continue
        circuit_of_device[device.id] = circuit_id
        for name in (device.name, device.name_by_user):
            if name:
                names.setdefault(circuit_id, {}).setdefault(
                    name, labels.get(circuit_id) or "Circuit"
                )
    every_name = {name: label for own in names.values() for name, label in own.items()}
    panel_name = panel_label(hass, entry)
    panel_device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, serial), entry.entry_id
    )
    panel_device_id = None if panel_device is None else panel_device.id
    card_prefixes = tuple(
        f"span_{serial}_{token}_" for token in ("pv", SUB_DEVICE_EVSE, SUB_DEVICE_BESS)
    )

    def shown(row: er.RegistryEntry) -> str:
        circuit_id = None if row.device_id is None else circuit_of_device.get(row.device_id)
        if circuit_id is None and not row.unique_id.startswith(card_prefixes):
            circuit_id = match_circuit_id(row.unique_id, snapshot.circuits)
            if circuit_id is None and has_circuit_id_shape(row.unique_id):
                return mask_circuit_entity_id(row.entity_id, {}, panel_name)
        if circuit_id is not None:
            return mask_circuit_entity_id(row.entity_id, names[circuit_id], panel_name)
        if row.device_id == panel_device_id:
            return row.entity_id
        return replace_names(row.entity_id, every_name)

    return shown


def _package_ratings(
    reported: PackageRatingsDiagnostics, labels: Mapping[str, str]
) -> PackageRatingsDiagnostics:
    """Return the package ratings with each circuit's name as its label, or masked where the circuit has left the panel."""
    return {
        **reported,
        "packages": {
            circuit_id: {**row, "label": labels.get(circuit_id, MASKED)}
            for circuit_id, row in reported["packages"].items()
        },
        "unacknowledged": {
            circuit_id: {**row, "label": labels.get(circuit_id, MASKED)}
            for circuit_id, row in reported["unacknowledged"].items()
        },
    }


class DiscoveredRow(TypedDict):
    """One declared-but-unread property, as it appears in the payload."""

    path: str
    datatype: str
    unit: str | None
    retained: bool | None


class DiscoveryBlock(TypedDict):
    """The `schema_discovery` section. Typed so the shape is checked, not described.

    Four keys per row and no more: a fifth would be the seam a wire value slips
    through, and this is what makes adding one a type error rather than a review
    comment.
    """

    available: bool
    count: int
    properties: list[DiscoveredRow]


def _discovery(findings: SchemaFindings | None) -> DiscoveryBlock:
    """Report what the panel declares that this integration reads nothing from.

    Maintainer-facing, and the reason it is here rather than anywhere a user
    looks: a diagnostics attachment on an issue is where the question "what does
    that fleet publish that we ignore" actually gets asked, and aggregating a
    few attachments is how the rate gets measured. Nothing is created from it —
    no entity, no Repair, no notification.

    **Declarations, never values.** Each row is the property's path, its declared
    datatype and unit, and whether the panel has published a value for it. A
    diagnostics payload leaves the house into issues and forum posts, and
    `TO_REDACT` above is key-based over the config entry — it could not protect a
    wire value put here, so no wire value is put here. `test_diagnostics` asserts
    that against the adapter's reference capture rather than leaving it to review.

    `available` is False while the adapter has not reported metadata yet, which
    is a real state on a reconnect. It is not the same as an empty report: an
    empty `properties` list means the panel declares nothing this integration
    ignores, which is a finding.
    """
    if findings is None:
        return {"available": False, "count": 0, "properties": []}
    return {
        "available": True,
        "count": len(findings.discovered),
        "properties": [
            {
                "path": entry.path,
                "datatype": entry.datatype,
                "unit": entry.unit,
                "retained": entry.retained,
            }
            for entry in findings.discovered
        ],
    }


class DeviceTreeBlock(TypedDict):
    """The `device_tree` section and, when there is no tree, why.

    `device_tree_unavailable` is absent when the tree is present, so a reader
    tells "this panel has no tree to give" from "the export was dropped from the
    report" by the key rather than by guessing at a bare `None`.
    """

    device_tree: MaskedTree | None
    device_tree_unavailable: NotRequired[Literal["not_described"]]


def _device_tree(client: SpanMqttClient) -> DeviceTreeBlock:
    """Return the panel's device tree as the library masks it, or the reason there is none.

    **Masked by the library, not here.** Serials, device ids and site details are
    replaced where the tree is exported, so this function adds nothing to the
    payload that the library has not already made safe: it forwards the export
    whole and never reads a wire value itself.

    The tree is the adapter's last view, so a panel that has gone offline still
    reports it -- that is the report a maintainer most needs. `not_described` is
    a panel whose root device has not described itself yet.
    """
    tree = client.masked_tree()
    if tree is not None:
        return {"device_tree": tree}
    return {"device_tree": None, "device_tree_unavailable": "not_described"}


class AdoptedDeviceRow(TypedDict):
    """One adopted device, as it appears in the payload.

    No `name`, no `serial_number`. Both are on `AdoptedDevice` and both reach the
    device card, but neither answers the question this block exists to ask -- and
    a vendor-set device name is free text a household chose. The type, the shape
    and the counts are what a maintainer needs.

    **`proxied` rather than `parent`.** The parent is a device id, and a device id
    can embed a serial: producers derive a DER's id preferring a serial over a
    default slug, which is why this repository holds PV's `info/serial-number`
    unvalued. Reporting the id verbatim would leak the serial this block
    deliberately withholds. The boolean answers the question a maintainer
    actually has -- has a *proxied* unmodelled device appeared -- and carries no
    identity.
    """

    device_type: str
    model: str | None
    proxied: bool
    property_count: int
    properties: list[AdoptedPropertyRow]


class AdoptedPropertyRow(TypedDict):
    """One adopted property's declaration, with no value.

    The same rule `DiscoveredRow` follows and for the same reason: `TO_REDACT` is
    key-based over the config entry and cannot protect a wire value put here.
    `platform` is included because it is derived from the other three and is the
    decision a maintainer would otherwise recompute by hand.
    """

    path: str
    datatype: str
    unit: str | None
    settable: bool
    platform: str


class AdoptionBlock(TypedDict):
    """The `adopted_devices` section.

    `controls` counts the adopted properties that write back to the panel rather
    than only reporting. It is the highest-consequence thing adoption creates, so
    it is worth a number in the one artefact that reaches a maintainer.
    """

    count: int
    controls: int
    devices: list[AdoptedDeviceRow]


def _adoption(snapshot: SpanPanelSnapshot) -> AdoptionBlock:
    """Report the devices this integration models nothing for.

    Declarations, never values -- see `AdoptedPropertyRow`. Empty on every panel
    that publishes only device types this integration reads, which is every panel
    seen so far, and a non-empty block is the first evidence that the schema's
    vendor extensibility is being used in the field.
    """
    return {
        "count": len(snapshot.adopted_devices),
        "controls": adopted_control_count(snapshot),
        "devices": [
            {
                "device_type": device.device_type,
                "model": device.model,
                "proxied": device.proxied,
                "property_count": len(device.properties),
                "properties": [
                    {
                        "path": declaration.path,
                        "datatype": declaration.datatype,
                        "unit": declaration.unit,
                        "settable": declaration.settable,
                        "platform": classify(declaration).value,
                    }
                    for declaration in device.properties
                ],
            }
            for device in snapshot.adopted_devices
        ],
    }


class PvInverterRow(TypedDict):
    """One inverter in the `pv` section: where it is fed from, and whether it has a card and a link of its own."""

    feed_circuit_id: str | None
    relative_position: str | None
    connected: bool | None
    own_card: bool
    own_link: bool


class PvBlock(TypedDict):
    """The `pv` section. Typed so the shape is checked, not described.

    Every key that names an inverter goes through `_pv`'s `shown`, so a device-id
    key cannot reach the payload undigested by a field added beside the others.
    """

    mode: PvBindingMode
    bound_circuit_id: str | None
    legacy_key: str | None
    solar_card_reads: str | None
    solar_link: bool
    withheld: list[str]
    inverters: dict[str, PvInverterRow]


def _pv_power_without_source(snapshot: SpanPanelSnapshot) -> float | None:
    """Return the PV flow the panel publishes with no solar source to attribute it to, or None.

    Reported as published, 0.0 included. Such a flow makes the Solar device on
    its own (`has_pv`), with no inverter or solar circuit behind it.
    """
    power = snapshot.power_flow_pv
    if power is None or has_solar_source(snapshot):
        return None
    return power


def _pv(snapshot: SpanPanelSnapshot, identity: PvBinding) -> PvBlock:
    """Which inverter the Solar card reads, and each inverter's place.

    A device-id key can embed the panel serial (`<panel-serial>-<pv-identifier>`),
    so it is digested as the capability tokens are; a circuit id is shown as
    the `circuits` block already shows it. `legacy_key` is the inverter the Solar
    card's PV entities describe at this setup, and `solar_card_reads` adds what
    they read when no one inverter is it: the inverters together, or nothing yet.
    """

    def shown(key: str) -> str:
        pv = snapshot.pv_inverters.get(key)
        if key == identity.bound_key or (pv is not None and pv.feed_circuit_id is not None):
            return key
        return identity_digest(key)

    legacy = None if identity.legacy_key is None else shown(identity.legacy_key)
    # What the Solar card's PV entities read: one inverter, the inverters
    # together (unbound with several), or nothing yet.
    reads: str | None
    if legacy is not None:
        reads = legacy
    elif identity.bound_key is not None:
        reads = identity.bound_key
    elif identity.mode == "unbound" and len(snapshot.pv_inverters) > 1:
        reads = "together"
    else:
        reads = None

    return {
        "mode": identity.mode,
        "bound_circuit_id": identity.bound_key,
        "legacy_key": legacy,
        "solar_card_reads": reads,
        "solar_link": identity.solar_link,
        "withheld": sorted(shown(key) for key in identity.withheld),
        "inverters": {
            shown(key): {
                "feed_circuit_id": pv.feed_circuit_id,
                "relative_position": pv.relative_position,
                "connected": pv.connected,
                "own_card": identity.has_own_card(key),
                "own_link": key in identity.inverter_links,
            }
            for key, pv in snapshot.pv_inverters.items()
        },
    }


class BatteryRow(TypedDict):
    """One battery in the `battery` section: where it is fed from, its link, and whether it has a card of its own."""

    feed_circuit_id: str | None
    connected: bool | None
    own_card: bool


class BatteryBlock(TypedDict):
    """The `battery` section. Typed so the shape is checked, not described.

    `connected`, `soe_percentage` and `soe_kwh` are what the battery card
    reads. Every key that names a battery goes through `_battery`'s `shown`, so
    a serial cannot reach the payload undigested by a field added beside the
    others.
    """

    connected: bool | None
    soe_percentage: float | None
    soe_kwh: float | None
    mode: BessBindingMode
    bound_key: str | None
    legacy_battery_key: str | None
    card_reads: str | None
    batteries: dict[str, BatteryRow]


def shown_sub_device_key(key: str, feed_circuit_id: str | None) -> str:
    """Return a battery's or a charger's key as diagnostics show it: its feeding circuit's id as `circuits` shows it, else digested.

    A battery's key is its serial, else the circuit feeding it, else its
    device id; a charger's is its serial, else its device id. A device id can
    embed a serial too, so every key but a circuit's is digested as the
    capability tokens are. A key no device holds now -- a card's from before
    its key moved -- has no feeding circuit, and is digested too.
    """
    if feed_circuit_id is not None and key == feed_circuit_id:
        return key
    return identity_digest(key)


def _shown_battery_key(snapshot: SpanPanelSnapshot, key: str) -> str:
    """Return a battery key as diagnostics show it (`shown_sub_device_key`)."""
    battery = snapshot.batteries.get(key)
    return shown_sub_device_key(key, None if battery is None else battery.feed_circuit_id)


def _shown_charger_key(snapshot: SpanPanelSnapshot, key: str) -> str:
    """Return a charger key as diagnostics show it (`shown_sub_device_key`)."""
    charger = snapshot.evse.get(key)
    return shown_sub_device_key(key, None if charger is None else charger.feed_circuit_id)


@dataclass(frozen=True, slots=True)
class _KeyedCard:
    """A card whose identifier, and its entities' unique ids, carry a device's key after `_{token}_`."""

    token: str
    """`bess` for a battery's own card, `evse` for a charger's."""

    key: str
    shown: str
    """The key as diagnostics show it."""


def _keyed_cards(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, snapshot: SpanPanelSnapshot
) -> dict[str, _KeyedCard]:
    """`{registry device id: card}` for every battery's own card and charger's card this entry registers, current or not."""
    panel_identifier = snapshot.serial_number
    cards: dict[str, _KeyedCard] = {}
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        for domain, identifier in device.identifiers:
            if domain != DOMAIN:
                continue
            battery_key = battery_key_of_device_identifier(panel_identifier, identifier)
            if battery_key is not None:
                shown = _shown_battery_key(snapshot, battery_key)
                cards[device.id] = _KeyedCard(SUB_DEVICE_BESS, battery_key, shown)
            charger_key = charger_key_of_device_identifier(panel_identifier, identifier)
            if charger_key is not None:
                shown = _shown_charger_key(snapshot, charger_key)
                cards[device.id] = _KeyedCard(SUB_DEVICE_EVSE, charger_key, shown)
    return cards


def _curation_shown(
    snapshot: SpanPanelSnapshot, records: dict[str, dict[str, str]]
) -> dict[str, dict[str, str]]:
    """Return the curation records, each battery or charger key in a key's scope shown as `_keyed_cards` shows it.

    A key is `{scope}/{node}/{property}`, a battery's own scope is
    `bess_{battery key}` and a charger's `evse_{charger key}`; the node and
    property are Homie ids, which hold no `/`, so the scope is everything
    before the last two.
    """
    shown: dict[str, dict[str, str]] = {}
    for key, record in records.items():
        parts = key.rsplit("/", 2)
        scope = parts[0] if len(parts) == 3 else None
        battery_key = None if scope is None else battery_key_of_scope(scope)
        charger_key = None if scope is None else charger_key_of_scope(scope)
        if battery_key is not None:
            scope = f"{SUB_DEVICE_BESS}_{_shown_battery_key(snapshot, battery_key)}"
        elif charger_key is not None:
            scope = f"{SUB_DEVICE_EVSE}_{_shown_charger_key(snapshot, charger_key)}"
        else:
            shown[key] = record
            continue
        shown["/".join((scope, *parts[1:]))] = record
    return shown


def _battery(snapshot: SpanPanelSnapshot, identity: BessBinding) -> BatteryBlock:
    """Which battery the battery card reads, what it reads, and each battery's place.

    Every key is shown by `_shown_battery_key`. `card_reads` is the battery
    the card reads, `together` where it reads several batteries together, or
    nothing yet.
    """

    def shown(key: str) -> str:
        return _shown_battery_key(snapshot, key)

    source = identity.source(snapshot)
    reads: str | None
    if identity.bound_key is not None:
        reads = shown(identity.bound_key)
    elif len(snapshot.batteries) == 1:
        reads = shown(next(iter(snapshot.batteries)))
    elif snapshot.batteries:
        reads = "together"
    else:
        reads = None
    legacy = snapshot.legacy_battery_key

    return {
        "connected": source.connected,
        "soe_percentage": source.soe_percentage,
        "soe_kwh": source.soe_kwh,
        "mode": identity.mode,
        "bound_key": None if identity.bound_key is None else shown(identity.bound_key),
        "legacy_battery_key": None if legacy is None else shown(legacy),
        "card_reads": reads,
        "batteries": {
            shown(key): {
                "feed_circuit_id": battery.feed_circuit_id,
                "connected": battery.connected,
                "own_card": identity.has_own_card(key),
            }
            for key, battery in snapshot.batteries.items()
        },
    }


def _panel_ca(entry: SpanPanelConfigEntry) -> dict[str, Any]:
    """How this entry's broker connection is anchored, without the PEM itself.

    The fingerprint is what a support conversation actually needs: it says
    whether two installs see the same panel CA, and whether the anchor moved.
    A malformed stored PEM is reported as such rather than raising — diagnostics
    that fail to render are worse than diagnostics that name the problem.
    """
    pem = entry.data.get(CONF_PANEL_CA_PEM)
    if not pem:
        return {"pinned": False, "pending": bool(entry.data.get(PANEL_CA_PENDING))}
    try:
        return {"pinned": True, "pending": False, "fingerprint": ca_fingerprint(str(pem))}
    except SpanPanelValidationError as err:
        return {"pinned": True, "pending": False, "fingerprint_error": str(err)}


def _not_loaded(entry: SpanPanelConfigEntry) -> dict[str, object]:
    """Report why an entry with no runtime data is not loaded, and the entry itself.

    Home Assistant offers the download for every entry, loaded or not, and an
    entry setup refused has nothing else to report. A panel on spanos2 firmware
    is the common case: setup refuses it and retries, and its owner is the one
    most likely to download diagnostics. `state` and `reason` are what Home
    Assistant shows on the entry's card; the config entry is redacted as a
    loaded entry's is.
    """
    return {
        "config_entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "state": entry.state.value,
        "reason": entry.reason,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: SpanPanelConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry, or why it is not loaded when it has no runtime data."""
    runtime_data = loaded_runtime_data(entry)
    if runtime_data is None:
        return without_serial(_not_loaded(entry), entry.unique_id)
    coordinator = runtime_data.coordinator
    snapshot = coordinator.data

    panel_data: dict[str, Any] = {
        "serial_number": snapshot.serial_number,
        "firmware_version": snapshot.firmware_version,
        "panel_size": snapshot.panel_size,
        # Whether the upstream lugs are the utility connection point. First thing
        # worth knowing on a "my grid sensor reads wrong" report: where this is
        # False, `instant_grid_power_w` is this panel's feed rather than the
        # site's grid, and the two grid figures differ legitimately.
        "lugs_at_service_entrance": snapshot.lugs_at_service_entrance,
        "instant_grid_power_w": snapshot.instant_grid_power_w,
        "power_flow_grid": snapshot.power_flow_grid,
    }

    # Whether the panel reports a Wi-Fi network is kept: it says how the panel
    # is connected. Its name is not, because it says where the panel is, and
    # `TO_REDACT` covers only the config entry.
    if snapshot.wifi_ssid is not None:
        panel_data["wifi_ssid"] = REDACTED
    if snapshot.eth0_link is not None:
        panel_data["eth0_link"] = snapshot.eth0_link
    if snapshot.wlan_link is not None:
        panel_data["wlan_link"] = snapshot.wlan_link

    labels = circuit_labels(snapshot)
    circuit_data: dict[str, dict[str, Any]] = {}
    for circuit_id, circuit in snapshot.circuits.items():
        circuit_data[circuit_id] = {
            "name": labels[circuit_id],
            "relay_state": circuit.relay_state,
            "relay_state_target": circuit.relay_state_target,
            "priority": circuit.priority,
            "priority_target": circuit.priority_target,
            "is_user_controllable": circuit.is_user_controllable,
            "instant_power_w": circuit.instant_power_w,
            "produced_energy_wh": circuit.produced_energy_wh,
            "consumed_energy_wh": circuit.consumed_energy_wh,
            "device_type": circuit.device_type,
            "tabs": circuit.tabs,
        }

    # Each charger by its key, and its node id, shown as its card's entities
    # show it: a charger's key is its serial.
    evse_data: dict[str, dict[str, Any]] = {}
    if snapshot.evse:
        for evse_id, evse in snapshot.evse.items():
            evse_data[_shown_charger_key(snapshot, evse_id)] = {
                "node_id": shown_sub_device_key(evse.node_id, evse.feed_circuit_id),
                "feed_circuit_id": evse.feed_circuit_id,
                "status": evse.status,
                "lock_state": evse.lock_state,
                "advertised_current_a": evse.advertised_current_a,
            }

    payload = {
        "config_entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "panel_ca": _panel_ca(entry),
        "entities": _entity_registry_rows(hass, entry, snapshot),
        "panel": panel_data,
        "circuits": circuit_data,
        # One row per group of circuits that share one meter or one relay: each
        # member reports the same readings, so a support case can see a double
        # count in the Energy dashboard for what it is.
        "shared_meter_groups": shared_meter_groups(snapshot.circuits),
        "shared_relay_groups": shared_relay_groups(snapshot.circuits),
        # The package ratings the user copied from the SPAN app, keyed by circuit
        # id as `circuits` is, with the spaces each was copied for, and the ones
        # the rule removed that the notice still lists, none once it is
        # dismissed. Labels are the ones `circuits` carries.
        "package_ratings": _package_ratings(
            coordinator.package_rating_manager.diagnostics(snapshot), labels
        ),
        # Counter readings beyond what the circuit's breaker could ever have
        # passed: shown as published, never used as the dip baseline.
        "implausible_counters": [asdict(row) for row in implausible_counters(snapshot)],
        # PV power the panel publishes with no solar source to attribute it to:
        # the Solar device then has no inverter or solar circuit behind it.
        "pv_power_without_source_w": _pv_power_without_source(snapshot),
        "evse": evse_data,
        "battery": _battery(snapshot, runtime_data.bess_binding),
        "pv": _pv(snapshot, runtime_data.pv_binding),
        "coordinator": {
            "panel_offline": coordinator.panel_offline,
            "last_update_success": coordinator.last_update_success,
        },
        "schema_discovery": _discovery(coordinator.schema_findings),
        # Masked by the library and safe by construction, the rule `TO_REDACT`'s
        # docstring states: nothing here is redacted again.
        **_device_tree(coordinator.client),
        "adopted_devices": _adoption(snapshot),
        # Keys and enum values only -- no wire values, no user free text (names
        # and icons live in Core's registry, not here). Same withholding rules
        # as the adoption block above.
        "adopted_curation": _curation_shown(snapshot, runtime_data.curation.as_dicts()),
    }
    return without_serial(payload, snapshot.serial_number)
