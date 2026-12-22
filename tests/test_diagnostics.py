"""Tests for Span Panel diagnostics."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
import json
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.diagnostics import REDACTED
from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator
from span_panel_api import (
    ExtensionSubject,
    FieldMetadata,
    MaskedTree,
    SpanBatterySnapshot,
    SpanPanelSnapshot,
    SpanPVSnapshot,
    TreeExportingAdapter,
)

from custom_components.span_panel import SpanPanelRuntimeData
from custom_components.span_panel.const import (
    CONF_API_VERSION,
    CONF_EBUS_BROKER_HOST,
    CONF_EBUS_BROKER_PASSWORD,
    CONF_EBUS_BROKER_PORT,
    CONF_EBUS_BROKER_USERNAME,
    CONF_HOP_PASSPHRASE,
    CONF_HTTP_PORT,
    DOMAIN,
)
from custom_components.span_panel.bess_binding import UNDECIDED_BESS_BINDING, BessBinding
from custom_components.span_panel.curation import (
    CurationOverlay,
    CurationRecord,
    async_load_curation,
    async_save_record,
)
from custom_components.span_panel.diagnostics import (
    async_get_config_entry_diagnostics,
    shown_sub_device_key,
)
from custom_components.span_panel.extension import create_extension_sensors, extension_curation_key
from custom_components.span_panel.helpers import identity_digest
from custom_components.span_panel.migrations import (
    CURRENT_CONFIG_MINOR_VERSION,
    CURRENT_CONFIG_VERSION,
)
from custom_components.span_panel.diagnostics_masking import MASKED_SERIAL
from custom_components.span_panel.notices import async_restore
from custom_components.span_panel.package_rating_manager import PackageRatingManager
from custom_components.span_panel.pv_binding import PvBinding, StoredPvBinding, resolve
from custom_components.span_panel.util import evse_device_identifier

from .adapter_fixtures import schema_one_snapshot, schema_one_tree
from .captures_replay import capture, replay
from .conftest import FLAT_PANEL_SCHEMA
from .factories import (
    SpanBatterySnapshotFactory,
    SpanCircuitSnapshotFactory,
    SpanEvseSnapshotFactory,
    SpanPanelSnapshotFactory,
    bess_binding_for,
    pv_binding_for,
)
from .helpers import register_panel_device
from .replayed_panel import Panel, replayed_panels

CHARGER_CAPTURE: Final = "r202645-g"
"""A capture with a charger, which keys it by its serial."""


async def test_config_entry_diagnostics_includes_redacted_runtime_data(
    hass: HomeAssistant,
) -> None:
    """Return redacted diagnostics with optional runtime sections populated."""
    snapshot = SpanPanelSnapshotFactory.create(
        serial_number="sp3-diag-001",
        firmware_version="spanos3/r202639/03",
        panel_size=32,
        wifi_ssid="Span WiFi",
        eth0_link=True,
        wlan_link=False,
        circuits={
            "uuid_kitchen": SpanCircuitSnapshotFactory.create(
                circuit_id="uuid_kitchen",
                name="Kitchen",
                relay_state="CLOSED",
                priority="SOC_THRESHOLD",
                instant_power_w=245.5,
                produced_energy_wh=10.0,
                consumed_energy_wh=2500.0,
                device_type="circuit",
                tabs=[5, 6],
            )
        },
        evse={"evse-0": SpanEvseSnapshotFactory.create()},
        battery=SpanBatterySnapshotFactory.create(
            connected=True,
            soe_percentage=84.0,
            soe_kwh=11.2,
        ),
    )
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    # Explicit: a MagicMock answers `len()` and iteration happily, so leaving
    # this unset would let the discovery block render as an empty report rather
    # than as the "no metadata yet" state it actually is.
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None

    # Version 6 deliberately: an entry that has not yet been through the v7
    # migration still carries the passphrase, and redaction must still cover it.
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=6,
        data={
            CONF_ACCESS_TOKEN: "access-secret",
            CONF_EBUS_BROKER_PASSWORD: "mqtt-password",
            CONF_EBUS_BROKER_USERNAME: "mqtt-user",
            CONF_HOP_PASSPHRASE: "hop-secret",
        },
        title="SPAN Panel",
        unique_id="sp3-diag-001",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["config_entry"]["data"][CONF_ACCESS_TOKEN] == REDACTED
    assert result["config_entry"]["data"][CONF_EBUS_BROKER_PASSWORD] == REDACTED
    assert result["config_entry"]["data"][CONF_EBUS_BROKER_USERNAME] == REDACTED
    assert result["config_entry"]["data"][CONF_HOP_PASSPHRASE] == REDACTED

    assert result["panel"] == {
        "serial_number": MASKED_SERIAL,
        "firmware_version": "spanos3/r202639/03",
        "panel_size": 32,
        "lugs_at_service_entrance": True,
        "instant_grid_power_w": 2500.75,
        "power_flow_grid": None,
        "wifi_ssid": REDACTED,
        "eth0_link": True,
        "wlan_link": False,
    }
    assert result["circuits"]["uuid_kitchen"] == {
        "name": "Circuit 5-6",
        "relay_state": "CLOSED",
        "relay_state_target": None,
        "priority": "SOC_THRESHOLD",
        "priority_target": None,
        "is_user_controllable": True,
        "instant_power_w": 245.5,
        "produced_energy_wh": 10.0,
        "consumed_energy_wh": 2500.0,
        "device_type": "circuit",
        "tabs": [5, 6],
    }
    # A charger's key and node id are its serial, so both are digested.
    assert result["evse"][identity_digest("evse-0")] == {
        "node_id": identity_digest("evse-0"),
        "feed_circuit_id": "evse_circuit_1",
        "status": "CHARGING",
        "lock_state": "LOCKED",
        "advertised_current_a": 32.0,
    }
    # A snapshot with no `batteries` map, as the flat schema gives: nothing is
    # decided, and the card reads `battery`.
    assert result["battery"] == {
        "connected": True,
        "soe_percentage": 84.0,
        "soe_kwh": 11.2,
        "mode": "undecided",
        "bound_key": None,
        "legacy_battery_key": None,
        "card_reads": None,
        "batteries": {},
    }
    assert result["coordinator"] == {
        "panel_offline": False,
        "last_update_success": True,
    }


async def test_config_entry_diagnostics_omits_optional_sections_when_unavailable(
    hass: HomeAssistant,
) -> None:
    """Return empty optional sections when the snapshot lacks them."""
    snapshot = SimpleNamespace(
        serial_number="sp3-diag-002",
        firmware_version="spanos3/r202633/02",
        panel_size=None,
        wifi_ssid=None,
        eth0_link=None,
        wlan_link=None,
        circuits={
            # The real model, not a namespace: every field the diagnostics dump
            # reads off a circuit is present on `SpanCircuitSnapshot`, and a hand
            # -rolled double that omitted two of them is what kept a pair of
            # unreachable `hasattr` guards alive in the dump.
            "uuid_minimal": SpanCircuitSnapshotFactory.create(
                circuit_id="uuid_minimal",
                name="",
                relay_state="OPEN",
                priority="NEVER",
                is_user_controllable=False,
                instant_power_w=0.0,
                produced_energy_wh=0.0,
                consumed_energy_wh=0.0,
                tabs=[],
            )
        },
        evse={},
        pv_inverters={},
        publishes_solar_roles=False,
        power_flow_pv=None,
        # What v1.0 publishes for a panel that declares no battery.
        battery=SpanBatterySnapshot(present=False),
        batteries={},
        legacy_battery_key=None,
        adopted_devices=(),
        lugs_at_service_entrance=True,
        instant_grid_power_w=0.0,
        power_flow_grid=None,
    )
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = True
    coordinator.last_update_success = False
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None

    entry = MockConfigEntry(domain=DOMAIN, data={}, title="SPAN Panel")
    entry.add_to_hass(hass)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, "sp3-diag-002"),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        # What a panel declaring no battery resolves to.
        bess_binding=UNDECIDED_BESS_BINDING,
        setup_snapshot=snapshot,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["panel"] == {
        "serial_number": MASKED_SERIAL,
        "firmware_version": "spanos3/r202633/02",
        "panel_size": None,
        "lugs_at_service_entrance": True,
        "instant_grid_power_w": 0.0,
        "power_flow_grid": None,
    }
    assert result["circuits"]["uuid_minimal"] == {
        "name": "",
        "relay_state": "OPEN",
        "relay_state_target": None,
        "priority": "NEVER",
        "priority_target": None,
        "is_user_controllable": False,
        "instant_power_w": 0.0,
        "produced_energy_wh": 0.0,
        "consumed_energy_wh": 0.0,
        "device_type": "circuit",
        "tabs": [],
    }
    assert result["evse"] == {}
    assert result["battery"] == {
        "connected": None,
        "soe_percentage": None,
        "soe_kwh": None,
        "mode": "undecided",
        "bound_key": None,
        "legacy_battery_key": None,
        "card_reads": None,
        "batteries": {},
    }
    assert result["coordinator"] == {
        "panel_offline": True,
        "last_update_success": False,
    }


BATTERY_SERIAL = "tg000000000001zz"
"""A synthetic battery serial, the key of a battery fed through the lugs."""

BATTERY_CIRCUIT = "0123456789abcdef0123456789abcdef"
"""The circuit feeding a battery that publishes no serial, which is then its key."""


def _batteries_snapshot() -> SpanPanelSnapshot:
    """Two batteries: one keyed by its serial, one by the circuit feeding it."""
    by_serial = SpanBatterySnapshot(
        soe_percentage=100.0,
        soe_kwh=13.5,
        serial_number=BATTERY_SERIAL,
        connected=True,
        present=True,
        device_id=f"sp3-diag-004-{BATTERY_SERIAL}",
        node_id=BATTERY_SERIAL,
    )
    by_circuit = SpanBatterySnapshot(
        soe_percentage=50.0,
        soe_kwh=6.75,
        connected=False,
        present=True,
        feed_circuit_id=BATTERY_CIRCUIT,
        device_id="sp3-diag-004-bess-2",
        node_id=BATTERY_CIRCUIT,
    )
    return replace(
        SpanPanelSnapshotFactory.create(serial_number="sp3-diag-004"),
        battery=SpanBatterySnapshot(soe_percentage=75.0, soe_kwh=20.25, connected=False, present=True),
        batteries={BATTERY_SERIAL: by_serial, BATTERY_CIRCUIT: by_circuit},
        legacy_battery_key=BATTERY_SERIAL,
    )


async def _battery_block(hass: HomeAssistant, binding: BessBinding) -> Mapping[str, object]:
    snapshot = _batteries_snapshot()
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="SPAN Panel", unique_id="sp3-diag-004")
    entry.add_to_hass(hass)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=binding,
        setup_snapshot=snapshot,
    )
    result = await async_get_config_entry_diagnostics(hass, entry)
    block: Mapping[str, object] = result["battery"]
    assert BATTERY_SERIAL not in json.dumps(block), "a battery serial reached the payload"
    return block


async def test_diagnostics_names_the_battery_the_card_reads_by_a_masked_key(hass: HomeAssistant) -> None:
    """A serial key is digested wherever it is named; a feeding circuit's id is shown as `circuits` shows it."""
    block = await _battery_block(
        hass, BessBinding("battery", BATTERY_SERIAL, f"sp3-diag-004-{BATTERY_SERIAL}")
    )

    masked = identity_digest(BATTERY_SERIAL)
    assert block == {
        "connected": True,
        "soe_percentage": 100.0,
        "soe_kwh": 13.5,
        "mode": "battery",
        "bound_key": masked,
        "legacy_battery_key": masked,
        "card_reads": masked,
        "batteries": {
            masked: {"feed_circuit_id": None, "connected": True, "own_card": False},
            BATTERY_CIRCUIT: {"feed_circuit_id": BATTERY_CIRCUIT, "connected": False, "own_card": True},
        },
    }


async def test_diagnostics_reports_an_unbound_card_reading_the_batteries_together(
    hass: HomeAssistant,
) -> None:
    block = await _battery_block(hass, BessBinding("unbound", None, None))

    assert block["mode"] == "unbound"
    assert block["card_reads"] == "together"
    assert block["soe_percentage"] == 75.0
    assert block["bound_key"] is None
    assert block["legacy_battery_key"] == identity_digest(BATTERY_SERIAL)


async def test_diagnostics_reports_the_entity_registry(hass: HomeAssistant) -> None:
    """The registry is where an upgrade complaint is settled, and the UI hides it.

    Home Assistant says "This entity is disabled" without saying by what, and a
    user without shell access to `.storage` cannot read `disabled_by` at all. Four
    causes look identical on screen and need four different fixes, so the field
    that distinguishes them has to leave the machine somehow.

    `unique_id` rides along because it answers the question underneath: an entity
    whose id changed is a new entity however familiar its name, and that is the
    difference between an upgrade defect and a surprise.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={}, title="SPAN Panel")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "span_sp3_diag_003_l1_voltage",
        config_entry=entry,
        suggested_object_id="span_panel_l1_voltage",
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    snapshot = SpanPanelSnapshotFactory.create(serial_number="sp3-diag-003")
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    # The real runtime data, not a namespace, for the reason the circuit double
    # above is the real model: a hand-rolled stand-in carrying only the fields
    # the dump happened to read when it was written goes stale silently, and
    # mypy cannot see the drift on a `SimpleNamespace`.
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    rows = {row["entity_id"]: row for row in result["entities"]}
    assert "sensor.span_panel_l1_voltage" in rows
    row = rows["sensor.span_panel_l1_voltage"]
    assert row["disabled_by"] == "integration"
    assert row["unique_id"] == "span_masked_panel_l1_voltage"


async def test_diagnostics_reports_the_stored_curation(hass: HomeAssistant) -> None:
    """What the user asserted about adopted rows is the other half of the adoption block.

    The adoption block says what the panel published. Without this one, a
    maintainer reading an attachment cannot tell a state class the integration
    derived from one the household declared, and those two fail differently.

    Seeded through the store rather than by handing an overlay in, because what
    the payload has to carry is what a *loaded* entry holds: the overlay
    diagnostics reads is the one setup read off disk.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="curated-entry", title="SPAN Panel")
    entry.add_to_hass(hass)
    await async_save_record(
        hass,
        entry,
        "bess/battery-2/cell-voltage",
        CurationRecord(state_class=SensorStateClass.MEASUREMENT, device_class="voltage"),
    )
    await async_save_record(hass, entry, "bess/battery-2/enabled", CurationRecord(promote=True))

    snapshot = SpanPanelSnapshotFactory.create(serial_number="sp3-diag-004")
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=await async_load_curation(hass, entry),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["adopted_curation"] == {
        "bess/battery-2/cell-voltage": {"state_class": "measurement", "device_class": "voltage"},
        "bess/battery-2/enabled": {"entity_category": "none"},
    }
    # Keys and enum values, and the assertion is on the shape rather than on a
    # filter this test applies: a record that grew a name, an icon or a wire
    # value would be a leak the payload cannot redact, because `TO_REDACT` is
    # key-based over the config entry and reaches nothing here.
    assert all(
        set(record) <= {"state_class", "device_class", "entity_category"}
        for record in result["adopted_curation"].values()
    )


async def test_diagnostics_reports_which_inverter_the_solar_card_reads(hass: HomeAssistant) -> None:
    """The first facts a span#269-style report needs: a circuit-fed inverter, shown by its circuit."""
    snapshot = schema_one_snapshot()
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="pv-diag-entry", title="SPAN Panel")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    identity = pv_binding_for(snapshot)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=identity,
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    (key,) = snapshot.pv_inverters
    inverter = snapshot.pv_inverters[key]
    assert result["pv"] == {
        "mode": "inverter",
        "bound_circuit_id": key,
        "legacy_key": key,
        "solar_card_reads": key,
        "solar_link": True,
        "withheld": [],
        "inverters": {
            key: {
                "feed_circuit_id": inverter.feed_circuit_id,
                "relative_position": inverter.relative_position,
                "connected": inverter.connected,
                "own_card": False,
                "own_link": False,
            }
        },
    }


async def test_diagnostics_says_an_unbound_card_reads_several_inverters_together(hass: HomeAssistant) -> None:
    snapshot = replace(
        SpanPanelSnapshotFactory.create(serial_number="sp3-diag-pv2"),
        pv_inverters={
            "c-1": SpanPVSnapshot(device_id="pv-1", node_id="c-1", feed_circuit_id="c-1"),
            "c-2": SpanPVSnapshot(device_id="pv-2", node_id="c-2", feed_circuit_id="c-2"),
        },
    )
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="pv-diag-two", title="SPAN Panel")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["pv"]["mode"] == "unbound"
    assert result["pv"]["solar_card_reads"] == "together"
    assert {row["own_card"] for row in result["pv"]["inverters"].values()} == {True}
    # Neither inverter's circuit publishes a link record, so neither card, nor the Solar card, has a link.
    assert {row["own_link"] for row in result["pv"]["inverters"].values()} == {False}
    assert result["pv"]["solar_link"] is False


async def _pv_block(hass: HomeAssistant, entry_id: str, snapshot: SpanPanelSnapshot, binding: PvBinding) -> dict[str, object]:
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id=entry_id, title="SPAN Panel")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = False
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=binding,
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )
    result = await async_get_config_entry_diagnostics(hass, entry)
    block: dict[str, object] = result["pv"]
    return block


SERIAL_PV = "sp3-diag-serial-001"
DEVICE_ID_KEY = f"{SERIAL_PV}-pv"
"""An inverter no circuit feeds is keyed by its device id, which embeds the panel serial."""


async def test_an_unfed_inverters_device_id_key_is_digested_where_the_card_reads_it(hass: HomeAssistant) -> None:
    """Unbound, one inverter no circuit feeds: its key is shown digested, as the Solar card's legacy key too."""
    snapshot = replace(
        SpanPanelSnapshotFactory.create(serial_number=SERIAL_PV),
        pv_inverters={DEVICE_ID_KEY: SpanPVSnapshot(device_id=DEVICE_ID_KEY, node_id=DEVICE_ID_KEY)},
    )
    binding = resolve(snapshot, None, frozenset(), link_held=False, inverter_links_held=frozenset())[0]
    assert binding.legacy_key == DEVICE_ID_KEY

    block = await _pv_block(hass, "pv-diag-unfed", snapshot, binding)

    digest = identity_digest(DEVICE_ID_KEY)
    assert block["mode"] == "unbound"
    assert block["legacy_key"] == digest
    assert block["solar_card_reads"] == digest
    assert block["inverters"] == {
        digest: {
            "feed_circuit_id": None,
            "relative_position": None,
            "connected": None,
            "own_card": False,
            "own_link": False,
        }
    }
    assert SERIAL_PV not in json.dumps(block)


async def test_a_withheld_inverters_device_id_key_is_digested(hass: HomeAssistant) -> None:
    """Pending: the bound circuit is published, its inverter is not, and a device-id inverter is withheld."""
    snapshot = replace(
        SpanPanelSnapshotFactory.create(
            serial_number=SERIAL_PV, circuits={"c-bound": SpanCircuitSnapshotFactory.create(circuit_id="c-bound")}
        ),
        pv_inverters={DEVICE_ID_KEY: SpanPVSnapshot(device_id=DEVICE_ID_KEY, node_id=DEVICE_ID_KEY)},
    )
    binding = resolve(snapshot, StoredPvBinding(circuit_id="c-bound"), frozenset(), link_held=False, inverter_links_held=frozenset())[0]
    assert binding.withheld == frozenset({DEVICE_ID_KEY})

    block = await _pv_block(hass, "pv-diag-withheld", snapshot, binding)

    digest = identity_digest(DEVICE_ID_KEY)
    assert block["mode"] == "inverter"
    assert block["bound_circuit_id"] == "c-bound"
    assert block["legacy_key"] == "c-bound"
    assert block["withheld"] == [digest]
    assert block["inverters"] == {
        digest: {
            "feed_circuit_id": None,
            "relative_position": None,
            "connected": None,
            "own_card": False,
            "own_link": False,
        }
    }
    assert SERIAL_PV not in json.dumps(block)


# -- site data never leaves the house in a dump ------------------------------


def _export(tree: dict[str, dict[str, str]]) -> MaskedTree:
    """The masked export the library produces for `tree`, replayed as the broker delivers it."""
    adapter = replay(tree)
    assert isinstance(adapter, TreeExportingAdapter)
    export = adapter.export_masked_tree()
    assert export is not None
    return export


def _reference_entry(
    hass: HomeAssistant,
    snapshot: SpanPanelSnapshot,
    tree: dict[str, dict[str, str]] | None = None,
    *,
    panel_offline: bool = False,
) -> MockConfigEntry:
    """Return an entry in `hass` whose coordinator holds `snapshot`, as diagnostics reads it.

    Given `tree`, the client exports the library's real masked tree for it, so a
    test of what reaches the dump is a test of what the library masks.

    Everything diagnostics reads from the coordinator is a real value, the
    package ratings included, so no mock's repr reaches the dump: its id is a
    run of digits that can contain any value a privacy test looks for
    (`_dumped`).
    """
    entry = MockConfigEntry(domain=DOMAIN, title="SPAN Panel", unique_id=snapshot.serial_number)
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.panel_offline = panel_offline
    coordinator.transport_dead = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None if tree is None else _export(tree)
    coordinator.package_rating_manager = PackageRatingManager(hass, entry)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, snapshot.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )
    return entry


def _dumped(result: Mapping[str, object]) -> str:
    """Return the dump as the text a user posts, which a privacy test searches for a value.

    It must hold no mock: a mock's repr carries its id, a run of digits, so a
    search for a postal code or any other digits could match it by chance.
    """
    text = json.dumps(result, default=str)
    assert "Mock" not in text, "a mock reached the dump; give `_reference_entry` a real value"
    return text


async def test_diagnostics_redact_the_wifi_network_name(hass: HomeAssistant) -> None:
    """The network name says where the panel is, and a dump is posted where anyone reads it.

    That the panel reports one is kept, because it says the panel is on Wi-Fi;
    what it is, is not.
    """
    snapshot = schema_one_snapshot()
    assert snapshot.wifi_ssid

    result = await async_get_config_entry_diagnostics(
        hass, _reference_entry(hass, snapshot, schema_one_tree())
    )

    assert result["panel"]["wifi_ssid"] == REDACTED
    assert snapshot.wifi_ssid not in _dumped(result)


async def test_diagnostics_hold_no_postal_code(hass: HomeAssistant) -> None:
    """The postal code the panel publishes reaches no dump, and its entity is not taken away.

    The entity is disabled by default and stays where an install already holds
    it: removing it would remove one a user may have enabled. A new install
    creates none (`test_privacy.py`).
    """
    snapshot = schema_one_snapshot()
    (postal_code,) = (
        row for row in snapshot.extension_properties if row.path == "status/postal-code"
    )
    assert postal_code.value

    entry = _reference_entry(hass, snapshot, schema_one_tree())
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert postal_code.value not in _dumped(result)

    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"span_{snapshot.serial_number}_adopted_panel/{postal_code.path}",
        config_entry=entry,
    )
    sensors = create_extension_sensors(
        entry.runtime_data.coordinator,
        snapshot,
        dr.async_get(hass),
        er.async_get(hass),
        config_entry_id=entry.entry_id,
        overlay=CurationOverlay.empty(),
        pv_binding=entry.runtime_data.pv_binding,
        bess_binding=entry.runtime_data.bess_binding,
    )
    (postal_code_sensor,) = (
        sensor
        for sensor in sensors
        if (sensor.extra_state_attributes or {}).get("wire_path") == postal_code.path
    )
    assert postal_code_sensor.entity_registry_enabled_default is False


# -- the masked device tree --------------------------------------------------


async def test_diagnostics_carry_the_masked_device_tree(hass: HomeAssistant) -> None:
    """The report carries the library's masked export as it is, so a case needs no separate capture."""
    snapshot = schema_one_snapshot()
    export = _export(schema_one_tree())

    result = await async_get_config_entry_diagnostics(
        hass, _reference_entry(hass, snapshot, schema_one_tree())
    )

    assert result["device_tree"] == export
    assert "device_tree_unavailable" not in result


async def test_diagnostics_say_an_undescribed_panel_has_no_tree(hass: HomeAssistant) -> None:
    """A panel that has not described its root yet has nothing to export, and the report says why."""
    result = await async_get_config_entry_diagnostics(
        hass, _reference_entry(hass, schema_one_snapshot())
    )

    assert result["device_tree"] is None
    assert result["device_tree_unavailable"] == "not_described"


async def test_an_offline_panel_still_reports_its_last_tree(hass: HomeAssistant) -> None:
    """A panel that dropped off is the case a report is written about, so its last tree stays."""
    export = _export(schema_one_tree())
    entry = _reference_entry(hass, schema_one_snapshot(), schema_one_tree(), panel_offline=True)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["coordinator"]["panel_offline"] is True
    assert result["device_tree"] == export


def _rated_panel(dryer_a: float | None, oven_a: float) -> SpanPanelSnapshot:
    return SpanPanelSnapshotFactory.create(
        serial_number="sp3-diag-rating",
        circuits={
            circuit_id: SpanCircuitSnapshotFactory.create(
                circuit_id=circuit_id,
                name=name,
                tabs=spaces,
                breaker_rating_a=rating,
                breaker_rating_declared=True,
            )
            for circuit_id, name, spaces, rating in (
                ("uuid_kitchen", "Kitchen", [3], 20.0),
                ("uuid_dryer", "Dryer", [5], dryer_a),
                ("uuid_oven", "Oven", [7], oven_a),
                ("uuid_heater", "Heater", [11, 9], 30.0),
            )
        },
        main_breaker_rating_a=100,
    )


async def test_diagnostics_report_the_stored_package_ratings_and_the_removals_not_yet_seen(
    hass: HomeAssistant,
) -> None:
    """Keyed by circuit id as the circuits block is: each copy, the spaces it was copied for, and whether it applies."""
    entry = MockConfigEntry(domain=DOMAIN, title="SPAN Panel", unique_id="sp3-diag-rating")
    entry.add_to_hass(hass)
    await async_restore(hass, entry)  # as setup does, so the notice the removal raises stands
    manager = PackageRatingManager(hass, entry)
    await manager.async_load()
    before = _rated_panel(dryer_a=30.0, oven_a=40.0)
    manager.begin(before, {"panel.main_breaker_rating_a": FieldMetadata(unit="A", datatype="integer")})
    manager.set_package_ratings("uuid_kitchen", before, [20, 20])
    manager.set_package_ratings("uuid_dryer", before, [30, 15])
    manager.set_package_ratings("uuid_oven", before, [40, 20])
    manager.set_package_ratings("uuid_heater", before, [30, 20])
    # The dryer's rating is declared and has not arrived again; the oven's panel rating moved, removing its copy.
    # The heater's copy, across two spaces, is kept on averaged legs.
    now = _rated_panel(dryer_a=None, oven_a=45.0)
    manager.reconcile(now, lambda: None)
    await hass.async_block_till_done()

    coordinator = MagicMock()
    coordinator.data = now
    coordinator.panel_offline = False
    coordinator.last_update_success = True
    coordinator.schema_findings = None
    coordinator.client.masked_tree.return_value = None
    coordinator.package_rating_manager = manager
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=register_panel_device(hass, entry, now.serial_number),
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(now),
        bess_binding=bess_binding_for(now),
        setup_snapshot=now,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["package_ratings"] == {
        "panel_describes_breakers": False,
        "service_rating_declaration": "declared",
        "packages": {
            "uuid_kitchen": {"label": "Circuit 3", "package_ratings_a": [20, 20], "spaces": [3], "state": "applies"},
            "uuid_dryer": {"label": "Circuit 5", "package_ratings_a": [30, 15], "spaces": [5], "state": "pending"},
            "uuid_heater": {
                "label": "Circuit 9-11",
                "package_ratings_a": [30, 20],
                "spaces": [9, 11],
                "state": "averaged_legs",
            },
        },
        "unacknowledged": {
            "uuid_oven": {
                "circuit_id": "uuid_oven",
                "label": "Circuit 7",
                "reason": "panel_rating_changed",
                "package_ratings_a": [40, 20],
                "panel_after_a": 45.0,
                "service_a": 100.0,
            }
        },
    }
    assert set(result["package_ratings"]["packages"]) <= set(result["circuits"])
    assert json.dumps(result["package_ratings"])


# -- an entry that never loaded ----------------------------------------------


def _installed_flat_entry() -> MockConfigEntry:
    """Return an entry an earlier setup left, for a panel now on spanos2 firmware.

    At the current version, so Home Assistant sets it up as it does at boot,
    with no migration first.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_API_VERSION: "v2",
            CONF_HOST: "192.0.2.50",
            CONF_ACCESS_TOKEN: "access-secret",
            CONF_EBUS_BROKER_HOST: "192.0.2.50",
            CONF_EBUS_BROKER_USERNAME: "mqtt-user",
            CONF_EBUS_BROKER_PASSWORD: "mqtt-password",
            CONF_EBUS_BROKER_PORT: 8883,
            CONF_HTTP_PORT: 80,
        },
        entry_id="diag-flat-entry",
        title="SPAN Panel",
        unique_id="sp3-diag-flat",
        version=CURRENT_CONFIG_VERSION,
        minor_version=CURRENT_CONFIG_MINOR_VERSION,
    )


async def test_a_refused_entry_downloads_why_it_is_not_loaded(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, panel_schema: AsyncMock
) -> None:
    """A flat panel's entry never loads, and its owner is the one most likely to ask for diagnostics.

    Home Assistant offers the download for every entry, loaded or not. One with
    no runtime data answers with its state and the reason setup gave, beside
    the config entry redacted as a loaded entry's is, rather than failing the
    download.
    """
    entry = _installed_flat_entry()
    entry.add_to_hass(hass)
    panel_schema.return_value = FLAT_PANEL_SCHEMA
    assert await hass.config_entries.async_setup(entry.entry_id) is False
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_key == "panel_firmware_flat"
    assert entry.reason

    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert result["state"] == ConfigEntryState.SETUP_RETRY.value
    assert result["reason"] == entry.reason
    config_entry = result["config_entry"]
    assert isinstance(config_entry, dict)
    assert config_entry["entry_id"] == entry.entry_id
    data = config_entry["data"]
    assert isinstance(data, dict)
    for key in (CONF_ACCESS_TOKEN, CONF_EBUS_BROKER_USERNAME, CONF_EBUS_BROKER_PASSWORD):
        assert data[key] == REDACTED
    dumped = json.dumps(result)
    for secret in ("access-secret", "mqtt-user", "mqtt-password"):
        assert secret not in dumped

# -- a charger's serial -------------------------------------------------------


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    with replayed_panels(hass) as make:
        yield make


# The replayed panel's coordinator leaves its refresh timer scheduled at teardown.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_diagnostics_hold_no_charger_serial(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A charger is keyed by its serial: the `evse` block, its entities' ids and its curation records show it digested.

    Masked, not dropped: the charger, every entity of its card and its curation
    record are still there, under the digest.
    """
    tree = capture(CHARGER_CAPTURE).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    (charger_key,) = panel.snapshot.evse
    serial = panel.snapshot.evse[charger_key].serial_number
    assert serial is not None
    assert serial == charger_key, "the capture keys its charger by its serial"
    curation_key = extension_curation_key(
        ExtensionSubject(kind="evse", instance_key=charger_key), "evse/vendor-reading"
    )
    assert curation_key is not None
    await async_save_record(hass, panel.entry, curation_key, CurationRecord(promote=True))
    # The overlay is read at setup.
    await panel.restart_on(tree)

    diagnostics = await async_get_config_entry_diagnostics(hass, panel.entry)

    assert serial.lower() not in json.dumps(diagnostics).lower()
    shown = identity_digest(charger_key)
    assert diagnostics["evse"] == {
        shown: {**diagnostics["evse"][shown], "node_id": identity_digest(charger_key)}
    }
    charger_card = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, evse_device_identifier(panel.serial, charger_key)), panel.entry.entry_id
    )
    assert charger_card is not None
    on_card = er.async_entries_for_device(er.async_get(hass), charger_card.id, True)
    card_rows = [row for row in diagnostics["entities"] if row["device_id"] == charger_card.id]
    assert len(card_rows) == len(on_card)
    # The charger's own entities carry its key; its feed circuit's, on the same card, do not.
    keyed = [row for row in card_rows if "_evse_" in row["unique_id"]]
    assert keyed
    assert all(f"_evse_{shown}_" in row["unique_id"] for row in keyed)
    assert list(diagnostics["adopted_curation"]) == [
        curation_key.replace(f"evse_{charger_key}/", f"evse_{shown}/")
    ]


def test_a_charger_keyed_by_its_feeding_circuit_is_shown_as_it() -> None:
    """A battery's and a charger's rule: its feeding circuit's id is shown as `circuits` shows it, any other key digested."""
    assert shown_sub_device_key("circuit-5", "circuit-5") == "circuit-5"
    assert shown_sub_device_key("dt-0000-00000", "circuit-5") == identity_digest("dt-0000-00000")
    assert shown_sub_device_key("dt-0000-00000", None) == identity_digest("dt-0000-00000")
