"""The name a notice or a Repair gives the panel it is about.

One rule, the dashboard's and the card's: the user's name for the panel's
device, else the entry's title, else the name the device was registered under.
A blank part counts as absent, and the label is shown trimmed.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.span_panel.const import CONF_DEVICE_NAME, DOMAIN
from custom_components.span_panel.naming import panel_label

from .helpers import PANEL_NAME, add_panel_entry, register_panel_device

_SERIAL = "sp3-000000-013"
_OTHER_SERIAL = "sp3-000000-014"


def _panel(
    hass: HomeAssistant,
    *,
    entry_id: str = "entry-label",
    serial: str = _SERIAL,
    title: str = "Span Panel 13",
    name_by_user: str | None = None,
) -> MockConfigEntry:
    """Add an entry titled `title` and register its panel device, renamed to `name_by_user`."""
    entry = add_panel_entry(hass, entry_id, serial)
    hass.config_entries.async_update_entry(entry, title=title)
    device_id = register_panel_device(hass, entry, serial)
    if name_by_user is not None:
        dr.async_get(hass).async_update_device(device_id, name_by_user=name_by_user)
    return entry


async def test_the_user_s_name_for_the_panel_device_wins_over_the_title(
    hass: HomeAssistant,
) -> None:
    entry = _panel(hass, name_by_user="Garage Panel")

    assert panel_label(hass, entry) == "Garage Panel"


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
async def test_a_blank_user_name_falls_back_to_the_title(hass: HomeAssistant, blank: str) -> None:
    entry = _panel(hass, name_by_user=blank)

    assert panel_label(hass, entry) == "Span Panel 13"


async def test_with_no_user_name_the_title_names_the_panel_not_the_device_s_name(
    hass: HomeAssistant,
) -> None:
    """Renaming the entry changes its title and leaves the device's name as it was."""
    entry = _panel(hass, title="Main House")

    assert panel_label(hass, entry) == "Main House"


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
async def test_a_blank_title_falls_back_to_the_device_s_name(
    hass: HomeAssistant, blank: str
) -> None:
    """A Repair raised before setup retitles a blank title still names the panel."""
    entry = _panel(hass, title=blank)

    assert panel_label(hass, entry) == PANEL_NAME


async def test_an_entry_whose_device_is_not_registered_is_named_by_its_title(
    hass: HomeAssistant,
) -> None:
    """A panel refused before its first setup registered its device."""
    entry = add_panel_entry(hass, "entry-unregistered", _SERIAL)
    hass.config_entries.async_update_entry(entry, title="Span Panel 13")

    assert panel_label(hass, entry) == "Span Panel 13"


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
async def test_a_refused_panel_with_a_blank_title_is_named_by_its_stored_device_name(
    hass: HomeAssistant, blank: str
) -> None:
    """Refused before its first setup registered its device, and its title emptied after.

    No setup runs to retitle it, and the certificate authority fix flow reads
    the label then. The device's name is still known: the `device_name` the
    entry stored, which setup registers the device under.
    """
    entry = add_panel_entry(hass, "entry-refused", _SERIAL)
    hass.config_entries.async_update_entry(
        entry, title=blank, data={**entry.data, CONF_DEVICE_NAME: "Span Panel 13"}
    )

    assert panel_label(hass, entry) == "Span Panel 13"


async def test_the_label_is_shown_trimmed(hass: HomeAssistant) -> None:
    entry = _panel(hass, name_by_user="  Garage Panel  ")

    assert panel_label(hass, entry) == "Garage Panel"


async def test_each_panel_is_named_by_its_own_device(hass: HomeAssistant) -> None:
    """Two panels, one renamed: each label is its own panel's, never the other's."""
    first = _panel(hass, name_by_user="Garage Panel")
    second = _panel(hass, entry_id="entry-label-2", serial=_OTHER_SERIAL, title="Span Panel 14")

    assert (panel_label(hass, first), panel_label(hass, second)) == (
        "Garage Panel",
        "Span Panel 14",
    )


async def test_a_device_another_entry_owns_does_not_name_the_panel(hass: HomeAssistant) -> None:
    """The panel's device is found within its own entry, as setup registers it."""
    entry = add_panel_entry(hass, "entry-label", _SERIAL)
    hass.config_entries.async_update_entry(entry, title="Span Panel 13")
    other = MockConfigEntry(domain="other_domain", entry_id="entry-other")
    other.add_to_hass(hass)
    stranger = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={(DOMAIN, _SERIAL)}, name="Stranger"
    )
    dr.async_get(hass).async_update_device(stranger.id, name_by_user="Stranger's Name")

    assert panel_label(hass, entry) == "Span Panel 13"
