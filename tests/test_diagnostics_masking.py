"""No circuit name and no panel serial reaches the diagnostics download, and what replaces them can still be read.

Names are planted, because the captures' own were made generic before they were
published. The library masks `device_tree` and tests that itself.
"""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.diagnostics import async_get_config_entry_diagnostics
from custom_components.span_panel.diagnostics_masking import (
    circuit_labels,
    mask_circuit_entity_id,
    replace_names,
    without_serial,
)
from custom_components.span_panel.util import circuit_device

from .captures_replay import CAPTURES, Capture, RetainedTree, devices_of_type, panel_device_id
from .factories import SpanCircuitSnapshotFactory, SpanPanelSnapshotFactory
from .replayed_panel import install_replay

_TYPE_CIRCUIT = "energy.ebus.device.circuit"
_NAME = "info/name"
_SERIAL = "info/serial-number"
_GONE = "0123456789abcdef0123456789abcdef"
"""The id of a circuit the panel no longer reports."""


def _named_by_the_owner(tree: RetainedTree) -> RetainedTree:
    named = {device_id: dict(topics) for device_id, topics in tree.items()}
    for number, circuit_id in enumerate(devices_of_type(named, _TYPE_CIRCUIT)):
        if named[circuit_id].get(_NAME):
            named[circuit_id][_NAME] = f"Emma{number}'s Bedroom"
    return named


@pytest.mark.parametrize("captured", CAPTURES, ids=[c.name for c in CAPTURES])
async def test_no_circuit_name_or_serial_reaches_the_download(
    hass: HomeAssistant, captured: Capture
) -> None:
    tree = _named_by_the_owner(captured.tree())
    serial = tree[panel_device_id(tree)][_SERIAL]
    entry = await install_replay(hass, tree, captured.name)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    snapshot = entry.runtime_data.coordinator.data
    renamed, typed = [
        (device, sensor)
        for circuit_id in snapshot.circuits
        if (device := circuit_device(devices, serial, circuit_id, config_entry_id=entry.entry_id))
        is not None
        for sensor in er.async_entries_for_device(entities, device.id, True)
        if sensor.unique_id.endswith("_power")
    ][:2]
    devices.async_update_child_device(renamed[0].id, name_by_user="Oliver's Den")
    entities.async_update_entity(renamed[1].entity_id, new_entity_id="sensor.oliver_s_den_power")
    entities.async_update_entity(typed[1].entity_id, new_entity_id="sensor.where_oliver_sleeps")
    entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"span_{serial.lower()}_{_GONE}_power",
        config_entry=entry,
        suggested_object_id="span_panel_oliver_heater_power",
    )
    entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"span_{serial}_evse_planted_status",
        config_entry=entry,
        suggested_object_id="charger_oliver_s_den_status",
    )

    payload = await async_get_config_entry_diagnostics(hass, entry)

    rows = {row["unique_id"]: row["entity_id"] for row in payload["entities"]}
    assert len(rows) == len(er.async_entries_for_config_entry(entities, entry.entry_id))
    assert rows[f"span_masked-panel_{_GONE}_power"] == "sensor.span_panel_masked_power"
    assert "sensor.masked" in rows.values()
    charger_row = rows["span_masked-panel_evse_planted_status"]
    assert charger_row.startswith("sensor.charger_"), "a card named after a renamed circuit device"
    without_the_tree = json.dumps(
        {key: value for key, value in payload.items() if key != "device_tree"}, default=str
    ).casefold()
    for text in ("emma", "oliver"):
        assert text not in without_the_tree, text
    if serial.casefold() != "masked-panel":
        assert serial.casefold() not in json.dumps(payload, default=str).casefold()
        assert serial.casefold().replace("-", "_") not in without_the_tree


def test_circuits_are_labelled_by_their_spaces() -> None:
    circuits = {
        "circuit-10": ("Emma", [44]),
        "circuit-9": ("Oliver", [44]),
        "circuit-1": ("Den", [16, 14]),
        "circuit-2": ("Commissioned PV System", [2, 4]),
        "circuit-3": ("", [6]),
        "circuit-4": ("Shed", []),
    }
    snapshot = SpanPanelSnapshotFactory.create(
        circuits={
            circuit_id: SpanCircuitSnapshotFactory.create(
                circuit_id=circuit_id, name=name, tabs=tabs
            )
            for circuit_id, (name, tabs) in circuits.items()
        }
    )
    assert circuit_labels(snapshot) == {
        "circuit-9": "Circuit 44 (1)",
        "circuit-10": "Circuit 44 (2)",
        "circuit-1": "Circuit 14-16",
        "circuit-2": "Commissioned PV System",
        "circuit-3": "",
        "circuit-4": "Circuit without a space",
    }


@pytest.mark.parametrize(
    ("entity_id", "shown"),
    [
        (
            "sensor.span_panel_emma_s_room_consumed_energy",
            "sensor.span_panel_circuit_5_consumed_energy",
        ),
        ("sensor.span_panel_circuit_5_power", "sensor.span_panel_circuit_5_power"),
        (
            "switch.upstairs_east_span_panel_emma_s_room_breaker",
            "switch.masked_span_panel_circuit_5_breaker",
        ),
        ("sensor.old_name_power_2", "sensor.masked_power_2"),
    ],
)
def test_a_circuits_entity_id_keeps_only_what_is_no_ones_text(entity_id: str, shown: str) -> None:
    assert mask_circuit_entity_id(entity_id, {"Emma's Room": "Circuit 5"}, "Span Panel") == shown


def test_a_name_is_replaced_whole_and_longest_first() -> None:
    names = {"Den": "Circuit 1", "Den Lights": "Circuit 2"}
    assert (
        replace_names("sensor.charger_den_lights_power", names) == "sensor.charger_circuit_2_power"
    )
    assert replace_names("sensor.garden_power", names) == "sensor.garden_power"


def test_the_serial_is_replaced_in_values_and_keys_whatever_its_case() -> None:
    payload = {"NT-0000-Abcde-1": ["span_nt-0000-abcde_power", 5], "id": "sensor.nt_0000_abcde_x"}
    assert without_serial(payload, "nt-0000-Abcde") == {
        "masked-panel-1": ["span_masked-panel_power", 5],
        "id": "sensor.masked_panel_x",
    }
    assert without_serial(payload, None) == payload
