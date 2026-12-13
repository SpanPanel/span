"""The panel's device name, as every device and entity reads it, for each way an entry can hold it.

An entry stores the name it was given as `device_name`; one from before 1.20
stored none and is named by its title, which a user can also empty. The panel's
device, each sub-device named after the panel ("Span Panel Battery") and every
entity on them read it, and Home Assistant composes entity IDs from the
devices' names. The record on file was written by 2.4.0b3's setup, so a setup
that reads the name another way shows here as a changed entity ID, device or
device name. Rewrite it only with `--update-capture-fixtures`, and read every
line before committing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
from pathlib import Path
from typing import Final
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.span_panel.const import (
    CONF_API_VERSION,
    CONF_DEVICE_NAME,
    CONF_EBUS_BROKER_HOST,
    CONF_EBUS_BROKER_PASSWORD,
    CONF_EBUS_BROKER_PORT,
    CONF_EBUS_BROKER_USERNAME,
    DOMAIN,
)
from custom_components.span_panel.migrations import (
    CURRENT_CONFIG_MINOR_VERSION,
    CURRENT_CONFIG_VERSION,
)
from custom_components.span_panel.util import SubDeviceInfo

from .captures_replay import (
    ReplayClient,
    RetainedTree,
    capture,
    description,
    devices_of_type,
    panel_device_id,
    replay,
    snapshot,
    with_second_battery,
)
from .replayed_panel import FRESH_INSTALL_OPTIONS

RECORDS: Final = Path(__file__).resolve().parent / "fixtures" / "panel_device_name"

SECOND_BATTERY_SERIAL: Final = "SYNTHETIC-BESS-0002"

SECOND_INVERTER: Final = "synthetic-second-inverter"

PV_TYPE: Final = "energy.ebus.device.pv"


def _two_batteries_charger_and_mid() -> RetainedTree:
    """Take a capture with a battery, a charger, a microgrid interconnect and solar, and give it a second battery of its own card."""
    tree = capture("r202645-g").tree()
    return with_second_battery(
        tree, device_id=f"{panel_device_id(tree)}-bess-2", serial=SECOND_BATTERY_SERIAL
    )


def _several_inverters() -> RetainedTree:
    """Take a capture with two inverters, each on a card of its own."""
    return capture("main32_r202639-upstream-pv").tree()


def _linked_inverters() -> RetainedTree:
    """Take a capture whose one inverter its circuit links to the Solar card, and add one another circuit links on a card of its own.

    The second inverter is the first's copy, published beside it and fed by a
    circuit that feeds nothing in the capture, which publishes the link record
    the capture's feeding circuit does. So the Solar card has its link, and the
    second inverter's card has its own.
    """
    tree = capture("main32_r202639").tree()
    (first,) = devices_of_type(tree, PV_TYPE)
    (inverter,) = snapshot(tree).pv_inverters.values()
    feeding = max(snapshot(tree).circuits)
    assert feeding != inverter.feed_circuit_id
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    copied = dict(description(tree, first))
    copied["name"] = SECOND_INVERTER
    result[SECOND_INVERTER] = {**tree[first], "$description": json.dumps(copied)}
    parent = copied["parent"]
    assert isinstance(parent, str)
    listed = dict(description(result, parent))
    children = listed["children"]
    assert isinstance(children, list)
    listed["children"] = [*children, SECOND_INVERTER]
    result[parent]["$description"] = json.dumps(listed)
    result[feeding].update(
        {
            "connection/feeds-device-id": SECOND_INVERTER,
            "connection/feeds-device-status": "OK",
            "connection/feeds-device-type": PV_TYPE,
        }
    )
    return result


TREES: Final[Mapping[str, Callable[[], RetainedTree]]] = {
    "batteries-charger-mid": _two_batteries_charger_and_mid,
    "inverters": _several_inverters,
    "linked-inverters": _linked_inverters,
}

NAMINGS: Final[Mapping[str, tuple[str, str | None]]] = {
    "stored-name-apart-from-title": ("Workshop", "Garage Panel"),
    "no-stored-name": ("Garage Panel", None),
    "empty-title-no-stored-name": ("", None),
}
"""Each way an entry holds the panel's name: (title, stored `device_name`)."""


def _entry(
    hass: HomeAssistant, tree: RetainedTree, title: str, device_name: str | None
) -> MockConfigEntry:
    serial = snapshot(tree).serial_number
    data: dict[str, object] = {
        CONF_API_VERSION: "v2",
        CONF_HOST: "192.0.2.60",
        CONF_EBUS_BROKER_HOST: f"{serial}.local",
        CONF_EBUS_BROKER_USERNAME: "synthetic-user",
        CONF_EBUS_BROKER_PASSWORD: "synthetic-password",
        CONF_EBUS_BROKER_PORT: 8883,
    }
    if device_name is not None:
        data[CONF_DEVICE_NAME] = device_name
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options=dict(FRESH_INSTALL_OPTIONS),
        title=title,
        unique_id=serial,
        entry_id="entry-panel-device-name",
        version=CURRENT_CONFIG_VERSION,
        minor_version=CURRENT_CONFIG_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


def _identifier(device: dr.DeviceEntry | dr.ChildDeviceEntry) -> str:
    """Name a device by its identifiers, which are stable where its registry id is not."""
    return ",".join(sorted(f"{domain}:{value}" for domain, value in device.identifiers))


def _card_names(device_info: MagicMock) -> list[list[str]]:
    """Return each sub-device card setup built, as (identifier, name), from the watched `SubDeviceInfo.device_info`.

    The registry keeps the name of whichever platform writes a card first, and
    the platforms that build the same card set up in no fixed order, so the
    names every platform builds are what show one of them reading the panel's
    name another way.
    """
    cards: set[tuple[str, str]] = set()
    for call in device_info.call_args_list:
        card = call.args[0]
        assert isinstance(card, SubDeviceInfo)
        domain, value = card.identifier
        cards.add((f"{domain}:{value}", card.name))
    return [list(card) for card in sorted(cards)]


def _record(
    hass: HomeAssistant, entry: MockConfigEntry, device_info: MagicMock
) -> dict[str, object]:
    """Return every device of the entry with its names, every card setup built, and every entity with its ID, device and name."""
    devices = dr.async_get(hass)
    owned: list[dr.DeviceEntry | dr.ChildDeviceEntry] = [
        *dr.async_entries_for_config_entry(devices, entry.entry_id),
        *dr.async_child_entries_for_config_entry(devices, entry.entry_id),
    ]
    by_id = {device.id: _identifier(device) for device in owned}
    entities = {
        registry_entry.unique_id: {
            "entity_id": registry_entry.entity_id,
            "device": None if registry_entry.device_id is None else by_id[registry_entry.device_id],
            "original_name": registry_entry.original_name,
        }
        for registry_entry in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    return {
        "cards": _card_names(device_info),
        "devices": {
            _identifier(device): {"name": device.name, "name_by_user": device.name_by_user}
            for device in owned
        },
        "entities": entities,
    }


@pytest.mark.parametrize("naming", list(NAMINGS))
@pytest.mark.parametrize("tree_name", list(TREES))
async def test_every_device_and_entity_reads_the_panel_s_name_as_on_record(
    hass: HomeAssistant, tree_name: str, naming: str, update_capture_fixtures: bool
) -> None:
    """Each entity ID, device, device name and card name a fresh setup gives is the one on record."""
    tree = TREES[tree_name]()
    title, device_name = NAMINGS[naming]
    entry = _entry(hass, tree, title, device_name)

    with (
        patch(
            "custom_components.span_panel.SpanMqttClient", return_value=ReplayClient(replay(tree))
        ),
        patch.object(
            SubDeviceInfo, "device_info", autospec=True, side_effect=SubDeviceInfo.device_info
        ) as device_info,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    actual = _record(hass, entry, device_info)
    path = RECORDS / f"{tree_name}-{naming}.json"
    if update_capture_fixtures:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(actual, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert path.exists(), f"{path.name} is not on record; write it with --update-capture-fixtures"
    assert actual == json.loads(path.read_text(encoding="utf-8"))
