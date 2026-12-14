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
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import DetectionResult, V2AuthResponse, V2StatusInfo

from custom_components.span_panel.config_flow_validation import LeafVerdict, PanelLeafHost
from custom_components.span_panel.const import (
    CONF_API_VERSION,
    CONF_DEVICE_NAME,
    CONF_EBUS_BROKER_HOST,
    CONF_EBUS_BROKER_PASSWORD,
    CONF_EBUS_BROKER_PORT,
    CONF_EBUS_BROKER_USERNAME,
    CONF_HOP_PASSPHRASE,
    DOMAIN,
    ENTITY_NAMING_PATTERN,
    EntityNamingPattern,
)
from custom_components.span_panel.migrations import (
    CURRENT_CONFIG_MINOR_VERSION,
    CURRENT_CONFIG_VERSION,
)
from custom_components.span_panel.naming import unused_panel_name

from .captures_replay import ReplayClient, RetainedTree, capture, replay, snapshot
from .replayed_panel import FRESH_INSTALL_OPTIONS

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
    assert entry.unique_id is not None
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.unique_id), entry.entry_id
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
    return entry.title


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
    assert entry.unique_id is not None
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.unique_id)},
        name=name,
    )
    if name_by_user is not None:
        registry.async_update_device(device.id, name_by_user=name_by_user)


async def test_an_entry_s_title_is_taken(hass: HomeAssistant) -> None:
    """A title the user gave an entry is held, whatever name its panel stored."""
    _existing_entry(hass, "synthetic-a", title="Span Panel", device_name="Workshop")

    assert await _name_given_beside(hass) == "Span Panel 2"


async def test_an_entry_with_no_unique_id_still_holds_its_names(hass: HomeAssistant) -> None:
    """An entry the first release's user step created has no unique ID; its title and stored name still hold.

    That step created the entry without setting one, and no migration has
    added it since, so such an entry is still listed. Its panel device cannot
    be found by the serial, which it never recorded.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Span Panel",
        data={CONF_HOST: "192.0.2.50", CONF_DEVICE_NAME: "Span Panel 2"},
    )
    entry.add_to_hass(hass)
    assert entry.unique_id is None

    assert await _name_given_beside(hass) == "Span Panel 3"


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


async def test_a_sub_device_of_an_entry_does_not_hold_a_name(hass: HomeAssistant) -> None:
    """Only the panel device's names are held: the entry's battery card, under its own identifier, holds none."""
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


async def test_many_held_names_still_leave_one_free(hass: HomeAssistant) -> None:
    """However many names are held, a numbered one past them is free."""
    _existing_entry(hass, "synthetic-0", title="Span Panel", device_name="Span Panel")
    for number in range(2, 41):
        name = f"Span Panel {number}"
        _existing_entry(hass, f"synthetic-{number}", title=name, device_name=name)

    assert unused_panel_name(hass, "Span Panel") == "Span Panel 41"


async def test_an_entry_being_named_does_not_hold_its_own_names(hass: HomeAssistant) -> None:
    """Naming an existing entry reads every other entry's names, but not its own."""
    entry = _existing_entry(hass, "synthetic-a", title="Span Panel", device_name="Span Panel")
    _existing_entry(hass, "synthetic-b", title="Span Panel 2", device_name="Span Panel 2")

    assert unused_panel_name(hass, "Span Panel", besides=entry) == "Span Panel"
    assert unused_panel_name(hass, "Span Panel") == "Span Panel 3"


# ---------------------------------------------------------------------------
# Setup names an existing entry's device by the same rule
# ---------------------------------------------------------------------------


def _replayed_entry(
    hass: HomeAssistant, tree: RetainedTree, *, title: str | None, device_name: str | None
) -> MockConfigEntry:
    """Add the entry an earlier release created for the panel, titled and named as given; the serial where title is None."""
    serial = snapshot(tree).serial_number
    data: dict[str, object] = {
        CONF_API_VERSION: "v2",
        CONF_HOST: "192.0.2.40",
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
        title=serial if title is None else title,
        unique_id=serial,
        version=CURRENT_CONFIG_VERSION,
        minor_version=CURRENT_CONFIG_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    return entry


def _other_disabled_entry(hass: HomeAssistant, *, title: str, device_name: str) -> None:
    """Another panel's entry, disabled so that it is not set up beside the one under test, and still held."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.0.2.41", CONF_API_VERSION: "v2", CONF_DEVICE_NAME: device_name},
        title=title,
        unique_id="synthetic-other-panel",
        disabled_by=ConfigEntryDisabler.USER,
    )
    entry.add_to_hass(hass)


@contextmanager
def _replaying(tree: RetainedTree) -> Iterator[None]:
    """Connect every setup while the block runs, reloads included, to the replayed tree."""
    with patch(
        "custom_components.span_panel.SpanMqttClient",
        side_effect=lambda *_args, **_kwargs: ReplayClient(replay(tree)),
    ):
        yield


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def _registry_record(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, tuple[str, str | None, str | None, str | None]]:
    """Each of the entry's entities by unique ID: its entity ID, device, and that device's name and user name."""
    devices = dr.async_get(hass)
    record: dict[str, tuple[str, str | None, str | None, str | None]] = {}
    for registry_entry in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        device = (
            None
            if registry_entry.device_id is None
            else devices.async_get(registry_entry.device_id)
        )
        record[registry_entry.unique_id] = (
            registry_entry.entity_id,
            registry_entry.device_id,
            None if device is None else device.name,
            None if device is None else device.name_by_user,
        )
    return record


async def test_setup_titles_a_serial_titled_entry_with_a_name_no_other_entry_holds(
    hass: HomeAssistant,
) -> None:
    """An entry still titled with its serial is named by the same rule, so its device and IDs avoid another panel's name."""
    tree = capture("main32_r202639").tree()
    _other_disabled_entry(hass, title="Workshop", device_name="SPAN Panel")
    entry = _replayed_entry(hass, tree, title=None, device_name=None)

    with _replaying(tree):
        await _set_up(hass, entry)

    assert entry.title == "SPAN Panel 2"
    assert _panel_device(hass, entry).name == "SPAN Panel 2"
    assert any(
        entity_id.startswith("sensor.span_panel_2_") for entity_id in _entity_ids(hass, entry)
    )


def _b2_setup_name(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Name the panel as 2.4.0b2's setup did: "SPAN Panel N" from the other entries' titles alone.

    That release passed the result to `ensure_device_registered`, and wrote it
    as the title of an entry still titled with its serial. Kept here verbatim,
    so the first setup of an upgrade test leaves what that release left.
    """
    existing_titles = {
        e.title
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.title and e.title != entry.unique_id and e.entry_id != entry.entry_id
    }
    name = "SPAN Panel"
    counter = 2
    while name in existing_titles:
        name = f"SPAN Panel {counter}"
        counter += 1
    return name


@contextmanager
def _set_up_as_b2_did(hass: HomeAssistant) -> Iterator[MagicMock]:
    """Run setup's naming the way 2.4.0b2 did while the block runs; yields the stand-in for the device's name."""
    with (
        patch(
            "custom_components.span_panel.panel_device_name",
            side_effect=lambda entry: _b2_setup_name(hass, entry),
        ) as device_name,
        patch(
            "custom_components.span_panel.unused_panel_name",
            side_effect=lambda _hass, _base, *, besides: _b2_setup_name(hass, besides),
        ),
    ):
        yield device_name


@pytest.mark.parametrize(
    ("title", "device_name", "shown"),
    [
        pytest.param("Workshop", "Span Panel", "Span Panel", id="retitled-entry"),
        pytest.param("Garage Panel", None, "Garage Panel", id="no-stored-device-name"),
    ],
)
async def test_an_upgraded_entry_keeps_every_entity_id_device_and_device_name(
    hass: HomeAssistant, title: str, device_name: str | None, shown: str
) -> None:
    """An entry 2.4.0b2 set up keeps every entity ID, device and device name when this release sets it up.

    Its panel device was first registered under the serial, which setup
    renames, and another panel's entry is titled "SPAN Panel", so 2.4.0b2's
    title-only rule named this device "SPAN Panel 2" at registration before its
    entities named it again.
    """
    tree = capture("main32_r202639").tree()
    _other_disabled_entry(hass, title="SPAN Panel", device_name="Span Panel 2")
    entry = _replayed_entry(hass, tree, title=title, device_name=device_name)
    assert entry.unique_id is not None
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.unique_id)},
        name=entry.unique_id,
    )
    assert _b2_setup_name(hass, entry) == "SPAN Panel 2"

    with _replaying(tree):
        with _set_up_as_b2_did(hass) as b2_device_name:
            await _set_up(hass, entry)
        b2_device_name.assert_called_once_with(entry)
        assert _panel_device(hass, entry).name == shown
        before = _registry_record(hass, entry)
        assert before

        assert await hass.config_entries.async_unload(entry.entry_id) is True
        await hass.async_block_till_done()
        await _set_up(hass, entry)

    assert _registry_record(hass, entry) == before
    assert entry.title == title
    assert _panel_device(hass, entry).name == shown
