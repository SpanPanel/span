"""A blank entry title never names a panel: not its device, nor a sub-device.

Home Assistant takes any string as an entry's title, so a user can empty it or
leave it spaces. An entry from before 1.20 stored no `device_name` and is named
by its title, so such a title once named its panel. Setup now retitles an entry
whose title is blank, as it does one still titled with its serial, and
`naming.panel_device_name` passes over a blank name.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Final
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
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
from custom_components.span_panel.naming import (
    is_blank_name,
    panel_device_name,
)

from .captures_replay import ReplayClient, RetainedTree, capture, replay, snapshot
from .replayed_panel import FRESH_INSTALL_OPTIONS

BLANKS: Final = ("", "   ")
"""An emptied title, and one of spaces alone."""

TREE: Final = "r202645-g"
"""A capture with a battery, a charger, a microgrid interconnect and solar: a sub-device of each kind named after the panel."""


def _entry(
    hass: HomeAssistant, tree: RetainedTree, *, title: str, device_name: str | None
) -> MockConfigEntry:
    serial = snapshot(tree).serial_number
    data: dict[str, object] = {
        CONF_API_VERSION: "v2",
        CONF_HOST: "192.0.2.70",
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
        version=CURRENT_CONFIG_VERSION,
        minor_version=CURRENT_CONFIG_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


@contextmanager
def _replaying(tree: RetainedTree) -> Iterator[None]:
    """Connect every setup while the block runs, reloads included, to the replayed tree."""
    with patch(
        "custom_components.span_panel.SpanMqttClient",
        side_effect=lambda *_args, **_kwargs: ReplayClient(replay(tree)),
    ):
        yield


def _device_names(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, str | None]:
    """Return the name of the panel's device and of every sub-device named after the panel, by identifier."""
    devices = dr.async_get(hass)
    return {
        ",".join(sorted(value for _, value in device.identifiers)): device.name
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
    }


def _entity_ids(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, str]:
    return {
        registry_entry.unique_id: registry_entry.entity_id
        for registry_entry in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


def _assert_named_span_panel(
    hass: HomeAssistant, entry: MockConfigEntry, *, kept: Mapping[str, str | None] | None = None
) -> None:
    """Check the panel's device is "Span Panel" and every sub-device's name starts with it.

    `kept` holds the names before a rename: the charger card's name was built
    from a fallback (the capture's charger publishes no model), and such a card
    keeps the name it was created with (`SubDeviceInfo.name_from_fallback`).
    """
    serial = str(entry.unique_id)
    names = _device_names(hass, entry)
    assert names.pop(serial) == "Span Panel"
    assert names, "the capture's sub-devices were not set up"
    for identifier, name in names.items():
        assert name is not None
        if kept is not None and "_evse_" in identifier:
            assert name == kept[identifier]
        else:
            assert name.startswith("Span Panel "), name


async def test_a_title_of_spaces_alone_names_the_panel_span_panel(hass: HomeAssistant) -> None:
    """An entry with no stored name, titled with spaces alone, gives its devices "Span Panel" and its title a name."""
    tree = capture(TREE).tree()
    entry = _entry(hass, tree, title="   ", device_name=None)

    with _replaying(tree):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.title == "Span Panel"
    _assert_named_span_panel(hass, entry)


@pytest.mark.parametrize("blank", BLANKS)
@pytest.mark.parametrize("stored", [None, "Garage Panel"], ids=["no-stored-name", "stored-name"])
async def test_an_emptied_title_is_retitled_and_never_names_the_panel(
    hass: HomeAssistant, blank: str, stored: str | None
) -> None:
    """Emptying a set-up entry's title reloads it with a name, through setup and a reload after.

    With a stored name, the panel's devices keep it. With none, the panel was
    named by its title, and is now named "Span Panel", but for the charger card
    whose name came from a fallback. Every entity ID stays.
    """
    tree = capture(TREE).tree()
    entry = _entry(hass, tree, title="Garage Panel", device_name=stored)

    with _replaying(tree):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
        names_before = _device_names(hass, entry)
        ids_before = _entity_ids(hass, entry)

        hass.config_entries.async_update_entry(entry, title=blank)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert entry.title == "Span Panel"
        assert _entity_ids(hass, entry) == ids_before
        if stored is None:
            _assert_named_span_panel(hass, entry, kept=names_before)
        else:
            assert _device_names(hass, entry) == names_before

        assert await hass.config_entries.async_reload(entry.entry_id) is True
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert entry.title == "Span Panel"
        assert _entity_ids(hass, entry) == ids_before
        if stored is None:
            _assert_named_span_panel(hass, entry, kept=names_before)
        else:
            assert _device_names(hass, entry) == names_before


async def test_a_blank_title_is_retitled_past_a_name_another_panel_holds(
    hass: HomeAssistant,
) -> None:
    """A blank-titled entry takes the first name no other entry holds, as a new panel does."""
    MockConfigEntry(
        domain=DOMAIN,
        title="Span Panel",
        unique_id="synthetic-other-panel",
        disabled_by=ConfigEntryDisabler.USER,
    ).add_to_hass(hass)
    tree = capture(TREE).tree()
    entry = _entry(hass, tree, title="", device_name=None)

    with _replaying(tree):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    assert entry.title == "Span Panel 2"
    assert _device_names(hass, entry)[str(entry.unique_id)] == "Span Panel 2"


@pytest.mark.parametrize("blank", BLANKS)
def test_a_blank_name_is_blank(blank: str) -> None:
    """Empty and spaces alone are blank; a name with spaces around it is not."""
    assert is_blank_name(blank)
    assert not is_blank_name(" Garage Panel ")


@pytest.mark.parametrize("blank", BLANKS)
def test_panel_device_name_passes_over_a_blank_stored_name(blank: str) -> None:
    """A blank stored name falls to the title, and a name keeps the spaces around it."""
    stored_blank = MockConfigEntry(
        domain=DOMAIN, title="Garage Panel", data={CONF_DEVICE_NAME: blank}
    )
    padded = MockConfigEntry(domain=DOMAIN, title=" Garage Panel ", data={})

    assert panel_device_name(stored_blank) == "Garage Panel"
    assert panel_device_name(padded) == " Garage Panel "
