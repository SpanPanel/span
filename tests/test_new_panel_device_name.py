"""The name a new panel's entry and device are given, beside the panels already set up.

The config flow names a new panel "Span Panel", else "Span Panel 2", and so on.
The name becomes the entry's title, its stored `device_name` and the panel
device's name, and Home Assistant composes every entity ID on the panel from
the device's name. So a name is taken when its entity-ID form matches any of
those for a panel already set up: the entry's title, its `device_name`, or its
panel device's `name` or `name_by_user`. A retitled entry, a renamed device and
a name spelled in other capitals all still hold the entity IDs they gave.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from itertools import count, islice
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import DetectionResult, V2AuthResponse, V2StatusInfo

from custom_components.span_panel.config_flow_validation import LeafVerdict, PanelLeafHost
from custom_components.span_panel.const import (
    CONF_API_VERSION,
    CONF_HOP_PASSPHRASE,
    DOMAIN,
    ENTITY_NAMING_PATTERN,
    EntityNamingPattern,
)
from custom_components.span_panel.naming import unused_panel_name

from .captures_replay import ReplayClient, RetainedTree, capture, replay, snapshot

PASSPHRASE: Final = "synthetic-passphrase"
FAKE_CA_PEM: Final = "-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n"


def _detection(serial: str) -> DetectionResult:
    return DetectionResult(
        api_version="v2",
        status_info=V2StatusInfo(serial_number=serial, firmware_version="2.0.0"),
    )


def _registration(serial: str, host: str) -> V2AuthResponse:
    return V2AuthResponse(
        access_token="synthetic-token",
        token_type="bearer",
        iat_ms=1700000000000,
        ebus_broker_host=host,
        ebus_broker_mqtts_port=8883,
        ebus_broker_ws_port=8080,
        ebus_broker_wss_port=8443,
        ebus_broker_username="synthetic-user",
        ebus_broker_password="synthetic-password",
        hostname=f"{serial}.local",
        serial_number=serial,
        hop_passphrase=PASSPHRASE,
    )


def _reached_at_the_host_given(
    _hass: HomeAssistant, host: str, _tls_port: int, _ca_pem: str
) -> PanelLeafHost:
    return PanelLeafHost(host, LeafVerdict.TRUSTED)


@contextmanager
def _panel_reachable() -> Iterator[None]:
    """Answer the flow's CA, leaf and TLS steps without a network, for every panel."""
    with (
        patch(
            "custom_components.span_panel.config_flow.async_fetch_panel_ca",
            new=AsyncMock(return_value=FAKE_CA_PEM),
        ),
        patch(
            "custom_components.span_panel.config_flow.async_leaf_chains_to_ca",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.span_panel.config_flow.async_leaf_verdict",
            new=AsyncMock(return_value=LeafVerdict.TRUSTED),
        ),
        patch(
            "custom_components.span_panel.config_flow.async_panel_leaf_host",
            new=AsyncMock(side_effect=_reached_at_the_host_given),
        ),
        patch(
            "custom_components.span_panel.config_flow.ca_fingerprint",
            return_value="0" * 64,
        ),
        patch(
            "custom_components.span_panel.config_flow.build_panel_ssl_context",
            return_value=MagicMock(),
        ),
        patch(
            "custom_components.span_panel.config_flow_validation.build_panel_ssl_context",
            return_value=MagicMock(),
        ),
        patch("custom_components.span_panel.config_flow.validate_host", return_value=True),
    ):
        yield


async def _add_panel(hass: HomeAssistant, serial: str, host: str) -> ConfigEntry:
    """Add a panel through the config flow, as a user does, accepting every default."""
    with (
        patch(
            "custom_components.span_panel.config_flow.detect_api_version",
            return_value=_detection(serial),
        ),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            return_value=_registration(serial, host),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: host}
        )
        assert result["step_id"] == "choose_v2_auth", result
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )
        assert result["step_id"] == "choose_entity_naming_initial", result
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {ENTITY_NAMING_PATTERN: EntityNamingPattern.FRIENDLY_NAMES.value},
        )
        await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY, result
    entry = result["result"]
    assert isinstance(entry, ConfigEntry)
    return entry


def _panel_device(hass: HomeAssistant, entry: ConfigEntry) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, str(entry.unique_id)), entry.entry_id
    )
    assert device is not None, f"{entry.title} has no panel device"
    return device


def _entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    return {
        registry_entry.entity_id
        for registry_entry in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


# ---------------------------------------------------------------------------
# The sequence that collided live: add, retitle, add
# ---------------------------------------------------------------------------


async def test_a_panel_added_after_another_is_retitled_takes_a_name_of_its_own(
    hass: HomeAssistant,
) -> None:
    """The second panel's device gets a name of its own, so none of its IDs take Core's `_2`.

    The first panel is retitled, so no title says "Span Panel" any more, but its
    device and every entity ID on it still do.
    """
    first_tree = capture("main32_r202639").tree()
    second_tree = capture("main32_r202645-cascade").tree()
    trees: Mapping[str, RetainedTree] = {
        snapshot(first_tree).serial_number: first_tree,
        snapshot(second_tree).serial_number: second_tree,
    }
    first_serial, second_serial = trees

    def client_for(_host: str, serial: str, *_args: object, **_kwargs: object) -> ReplayClient:
        return ReplayClient(replay(trees[serial]))

    with (
        _panel_reachable(),
        patch("custom_components.span_panel.SpanMqttClient", side_effect=client_for),
    ):
        first = await _add_panel(hass, first_serial, "192.0.2.21")
        assert first.state is ConfigEntryState.LOADED
        assert _panel_device(hass, first).name == "Span Panel"

        hass.config_entries.async_update_entry(first, title="Two PV Upstream")
        await hass.async_block_till_done()
        assert first.state is ConfigEntryState.LOADED

        second = await _add_panel(hass, second_serial, "192.0.2.22")
        assert second.state is ConfigEntryState.LOADED

    assert second.title == "Span Panel 2"
    assert second.data["device_name"] == "Span Panel 2"
    assert _panel_device(hass, second).name == "Span Panel 2"
    assert _panel_device(hass, first).name == "Span Panel"

    first_ids = _entity_ids(hass, first)
    second_ids = _entity_ids(hass, second)
    assert first_ids and second_ids
    suffixed = sorted(
        entity_id for entity_id in second_ids if entity_id.removesuffix("_2") in first_ids
    )
    assert suffixed == []
    assert any(entity_id.startswith("sensor.span_panel_2_") for entity_id in second_ids)


# ---------------------------------------------------------------------------
# Each name a panel already set up holds
# ---------------------------------------------------------------------------


NEW_SERIAL: Final = "synthetic-new-panel"


async def _name_given_beside(hass: HomeAssistant) -> str:
    """Add a panel beside the entries the test set up, setup left out, and return its name."""
    with (
        _panel_reachable(),
        patch(
            "custom_components.span_panel.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        entry = await _add_panel(hass, NEW_SERIAL, "192.0.2.30")
    assert entry.title == entry.data["device_name"]
    return str(entry.title)


def _existing_entry(
    hass: HomeAssistant, serial: str, *, title: str, device_name: str | None
) -> MockConfigEntry:
    data: dict[str, object] = {CONF_HOST: f"{serial}.example", CONF_API_VERSION: "v2"}
    if device_name is not None:
        data["device_name"] = device_name
    entry = MockConfigEntry(domain=DOMAIN, title=title, data=data, unique_id=serial)
    entry.add_to_hass(hass)
    return entry


def _existing_panel_device(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    name: str,
    name_by_user: str | None = None,
) -> None:
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(entry.unique_id))},
        name=name,
    )
    if name_by_user is not None:
        registry.async_update_device(device.id, name_by_user=name_by_user)


async def test_an_entry_s_title_is_taken(hass: HomeAssistant) -> None:
    """A title the user gave an entry is held, whatever name its panel stored."""
    _existing_entry(hass, "synthetic-a", title="Span Panel", device_name="Workshop")

    assert await _name_given_beside(hass) == "Span Panel 2"


async def test_a_stored_device_name_apart_from_the_title_is_taken(hass: HomeAssistant) -> None:
    """An entry retitled since it was named still holds the name it stored."""
    _existing_entry(hass, "synthetic-a", title="Span Panel", device_name="Span Panel")
    _existing_entry(hass, "synthetic-b", title="Workshop", device_name="Span Panel 2")

    assert await _name_given_beside(hass) == "Span Panel 3"


async def test_a_panel_device_the_user_renamed_holds_its_name(hass: HomeAssistant) -> None:
    """A device renamed in Home Assistant gives its entity IDs that name, so it is taken."""
    entry = _existing_entry(hass, "synthetic-a", title="Span Panel", device_name="Span Panel")
    _existing_panel_device(hass, entry, name="Span Panel", name_by_user="Span Panel 2")

    assert await _name_given_beside(hass) == "Span Panel 3"


async def test_a_panel_device_s_registry_name_is_taken(hass: HomeAssistant) -> None:
    """The device's own name is taken even where the entry's title and stored name differ from it."""
    entry = _existing_entry(hass, "synthetic-a", title="Workshop", device_name=None)
    _existing_panel_device(hass, entry, name="Span Panel")

    assert await _name_given_beside(hass) == "Span Panel 2"


async def test_another_entry_s_panel_device_is_read_by_its_own_identifier(
    hass: HomeAssistant,
) -> None:
    """A device under another entry's serial does not take a name for this one."""
    entry = _existing_entry(hass, "synthetic-a", title="Workshop", device_name="Workshop")
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-a_bess")},
        name="Span Panel",
    )

    assert await _name_given_beside(hass) == "Span Panel"


async def test_a_name_that_spells_the_same_entity_id_is_taken(hass: HomeAssistant) -> None:
    """Capitals and punctuation that compose the same entity ID hold the name."""
    _existing_entry(hass, "synthetic-a", title="span panel", device_name="span panel")
    _existing_entry(hass, "synthetic-b", title="SPAN-PANEL 2", device_name="SPAN-PANEL 2")

    assert await _name_given_beside(hass) == "Span Panel 3"


async def test_the_first_panel_is_span_panel(hass: HomeAssistant) -> None:
    """With nothing set up, the base name is free."""
    assert await _name_given_beside(hass) == "Span Panel"


NUMBERS_A_NAME_MAY_READ: Final = 10


def _numbers_read_one_at_a_time(start: int) -> Iterator[int]:
    """Count from `start` as `itertools.count` does, failing once more numbers are read than any test needs.

    The numbered names are endless, so reading them all at once never returns
    and fills memory. This turns that into an immediate failure.
    """
    yield from islice(count(start), NUMBERS_A_NAME_MAY_READ)
    raise AssertionError(
        f"read more than {NUMBERS_A_NAME_MAY_READ} numbered names: the candidates are not read lazily"
    )


async def test_the_numbered_names_are_read_one_at_a_time(hass: HomeAssistant) -> None:
    """Only the names up to the first free one are made, so the endless numbering never runs away."""
    _existing_entry(hass, "synthetic-a", title="Span Panel", device_name="Span Panel")
    _existing_entry(hass, "synthetic-b", title="Span Panel 2", device_name="Span Panel 2")

    with patch(
        "custom_components.span_panel.naming.count", side_effect=_numbers_read_one_at_a_time
    ):
        assert unused_panel_name(hass, "Span Panel") == "Span Panel 3"
