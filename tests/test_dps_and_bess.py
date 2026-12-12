"""Tests for GFE override buttons, the GFE sensor's forming device, and BESS sensors."""

from typing import Final
from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
import pytest
from span_panel_api import SpanBatterySnapshot, SpanPanelSnapshot
from span_panel_api.exceptions import SpanPanelServerError

from custom_components.span_panel.binary_sensor import BESS_CONNECTED_SENSOR
from custom_components.span_panel.button import (
    GFE_OVERRIDE_DESCRIPTION,
    SpanPanelGFEOverrideButton,
)
from custom_components.span_panel.helpers import has_bess
from custom_components.span_panel.sensor_definitions import (
    BESS_METADATA_SENSORS,
    PANEL_DATA_STATUS_SENSORS,
)
from custom_components.span_panel.sensor_panel import SpanPanelPanelStatus

from .adapter_fixtures import schema_one_snapshot, schema_one_tree
from .factories import SpanPanelSnapshotFactory
from .helpers import add_through_platform, coordinator_stand_in

MID_DEVICE: Final = "bess-mid"
"""Device id of the capture's MID."""

BESS_DEVICE: Final = "bess"
"""Device id of the capture's BESS, whose `$description` names it `Battery`."""

MID_GRID_FORMING_ENTITY: Final = "grid/grid-forming-entity"
"""The MID topic naming the device that forms the grid, by its device id."""

# ---------------------------------------------------------------------------
# BESS Connected Binary Sensor
# ---------------------------------------------------------------------------


class TestBessConnectedBinarySensor:
    """Tests for the bess_connected binary sensor."""

    def test_bess_connected_true(self) -> None:
        """Connected=True -> is_on=True."""
        snapshot = SpanPanelSnapshotFactory.create(
            battery=SpanBatterySnapshot(soe_percentage=85.0, connected=True),
        )
        assert BESS_CONNECTED_SENSOR.value_fn(snapshot) is True

    def test_bess_connected_false(self) -> None:
        """Connected=False -> is_on=False."""
        snapshot = SpanPanelSnapshotFactory.create(
            battery=SpanBatterySnapshot(soe_percentage=85.0, connected=False),
        )
        assert BESS_CONNECTED_SENSOR.value_fn(snapshot) is False

    def test_bess_connected_none(self) -> None:
        """Connected=None -> is_on=None."""
        snapshot = SpanPanelSnapshotFactory.create(
            battery=SpanBatterySnapshot(soe_percentage=85.0, connected=None),
        )
        assert BESS_CONNECTED_SENSOR.value_fn(snapshot) is None

    def test_bess_sensor_not_created_without_bess(self) -> None:
        """No BESS (soe_percentage=None) -> has_bess returns False."""
        snapshot = SpanPanelSnapshotFactory.create(
            battery=SpanBatterySnapshot(),
        )
        assert not has_bess(snapshot)

    def test_bess_sensor_created_with_bess(self) -> None:
        """BESS present (soe_percentage set) -> has_bess returns True."""
        snapshot = SpanPanelSnapshotFactory.create(
            battery=SpanBatterySnapshot(soe_percentage=85.0, connected=True),
        )
        assert has_bess(snapshot)


# ---------------------------------------------------------------------------
# GFE Override Buttons
# ---------------------------------------------------------------------------


def _make_gfe_coordinator(
    dominant_power_source: str | None = "GRID",
    battery: SpanBatterySnapshot | None = None,
    dsm_state: str = "DSM_ON_GRID",
) -> MagicMock:
    """Build a mock coordinator for GFE button tests.

    `dsm_state` is what the button's availability guard reads; `dominant_power_source`
    stays because other tests here assert on the GFE sensor itself.
    """
    snapshot = SpanPanelSnapshotFactory.create(
        dominant_power_source=dominant_power_source,
        dsm_state=dsm_state,
        battery=battery if battery is not None else SpanBatterySnapshot(),
    )

    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.transport_dead = False
    coordinator.config_entry = MagicMock()
    coordinator.config_entry.title = "SPAN Panel"
    coordinator.config_entry.data = {}
    coordinator.config_entry.options = {}
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


class TestGFEOverrideButtons:
    """Tests for the GFE override button entities."""

    def test_grid_button_unique_id(self) -> None:
        """Grid override button has expected unique ID."""
        coordinator = _make_gfe_coordinator()
        button = SpanPanelGFEOverrideButton(
            coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID"
        )
        assert button._attr_unique_id is not None
        assert "gfe_override" in str(button._attr_unique_id)

    @pytest.mark.asyncio
    async def test_grid_button_press_publishes_grid(self) -> None:
        """Pressing the grid button calls set_dominant_power_source with GRID."""
        coordinator = _make_gfe_coordinator()
        button = SpanPanelGFEOverrideButton(
            coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID"
        )
        button.hass = MagicMock()

        coordinator.client = AsyncMock()
        coordinator.client.set_dominant_power_source = AsyncMock()

        await button.async_press()

        coordinator.client.set_dominant_power_source.assert_called_once_with("GRID")
        coordinator.async_request_refresh.assert_called_once()

    @pytest.mark.asyncio
    async def test_button_server_error(self) -> None:
        """SpanPanelServerError surfaces as a translated Home Assistant error."""
        coordinator = _make_gfe_coordinator()

        button = SpanPanelGFEOverrideButton(coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID")
        button.hass = MagicMock()

        coordinator.client = AsyncMock()
        coordinator.client.set_dominant_power_source = AsyncMock(
            side_effect=SpanPanelServerError("test error")
        )

        with pytest.raises(HomeAssistantError) as raised:
            await button.async_press()

        assert raised.value.translation_key == "gfe_override_failed"

    def test_available_when_bess_offline_and_not_grid(self) -> None:
        """Button is available when BESS is offline and the panel is not on grid."""
        coordinator = _make_gfe_coordinator(
            dsm_state="DSM_OFF_GRID",
            battery=SpanBatterySnapshot(soe_percentage=50.0, connected=False),
        )
        coordinator.panel_offline = False
        button = SpanPanelGFEOverrideButton(
            coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID"
        )
        assert button.available is True

    def test_unavailable_when_bess_online(self) -> None:
        """Button is unavailable when BESS is communicating."""
        coordinator = _make_gfe_coordinator(
            dominant_power_source="BATTERY",
            battery=SpanBatterySnapshot(soe_percentage=50.0, connected=True),
        )
        coordinator.panel_offline = False
        button = SpanPanelGFEOverrideButton(
            coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID"
        )
        assert button.available is False

    def test_unavailable_when_gfe_is_grid(self) -> None:
        """Button is unavailable when GFE is already GRID."""
        coordinator = _make_gfe_coordinator(
            dominant_power_source="GRID",
            battery=SpanBatterySnapshot(soe_percentage=50.0, connected=False),
        )
        coordinator.panel_offline = False
        button = SpanPanelGFEOverrideButton(
            coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID"
        )
        assert button.available is False

    def test_available_when_no_bess(self) -> None:
        """Button is available when no BESS is commissioned and the panel is not on grid."""
        coordinator = _make_gfe_coordinator(
            dsm_state="DSM_OFF_GRID",
            battery=SpanBatterySnapshot(),
        )
        coordinator.panel_offline = False
        button = SpanPanelGFEOverrideButton(
            coordinator, GFE_OVERRIDE_DESCRIPTION, "GRID"
        )
        assert button.available is True


# ---------------------------------------------------------------------------
# Grid Forming Entity sensor: the forming device's name
# ---------------------------------------------------------------------------


async def _grid_forming_entity_state(hass: HomeAssistant, snapshot: SpanPanelSnapshot) -> State:
    """Add the Grid Forming Entity sensor through a real platform and return its state.

    Asserted on the state Home Assistant holds rather than on the attribute
    helper: the helper can be right while the class that renders this sensor
    never attaches what it returns.

    A panel sensor is added `unknown` and reads the panel on its first
    coordinator update, which is delivered here as the coordinator delivers it.
    """
    coordinator, entry = coordinator_stand_in(hass, snapshot)
    description = next(d for d in PANEL_DATA_STATUS_SENSORS if d.key == "grid_forming_entity")
    sensor = SpanPanelPanelStatus(coordinator, description, snapshot)
    await add_through_platform(hass, entry, "sensor", sensor)
    sensor._handle_coordinator_update()
    await hass.async_block_till_done()
    assert sensor.entity_id is not None
    state = hass.states.get(sensor.entity_id)
    assert state is not None, f"{sensor.entity_id} has no state"
    return state


def _battery_forming() -> SpanPanelSnapshot:
    """Return the capture with its MID naming the capture's BESS as the forming device.

    Through the real adapter, so the name is the one it resolves from the BESS's
    own `$description` rather than a value this test wrote down.
    """
    tree = schema_one_tree()
    tree[MID_DEVICE][MID_GRID_FORMING_ENTITY] = BESS_DEVICE
    return schema_one_snapshot(tree)


class TestGridFormingDeviceAttribute:
    """The Grid Forming Entity sensor's `grid_forming_device` attribute."""

    @pytest.mark.asyncio
    async def test_the_grid_forming_entity_state_carries_the_forming_device(
        self, hass: HomeAssistant
    ) -> None:
        """A Homie device id is not a Home Assistant device id, so the name is shown.

        The state keeps the closed enum automations compare against; the attribute
        refines it with the part a person recognises.
        """
        state = await _grid_forming_entity_state(hass, _battery_forming())

        assert state.state == "battery"
        assert state.attributes["grid_forming_device"] == "Battery"

    @pytest.mark.asyncio
    async def test_the_attribute_is_omitted_when_the_grid_forms(self, hass: HomeAssistant) -> None:
        """There is no device to name, so the attribute stays off the sensor, never empty."""
        snapshot = schema_one_snapshot()
        assert snapshot.mid is not None, "the capture's MID is the premise"

        state = await _grid_forming_entity_state(hass, snapshot)

        assert state.state == "grid"
        assert "grid_forming_device" not in state.attributes

    @pytest.mark.asyncio
    async def test_the_attribute_is_omitted_without_a_mid(self, hass: HomeAssistant) -> None:
        """A panel that declares no MID has no forming device to name."""
        snapshot = schema_one_snapshot(schema_one_tree(without=MID_DEVICE))
        assert snapshot.mid is None

        state = await _grid_forming_entity_state(hass, snapshot)

        assert "grid_forming_device" not in state.attributes


# ---------------------------------------------------------------------------
# BESS metadata sensor declarations
# ---------------------------------------------------------------------------


def test_bess_part_number_sensor_is_declared() -> None:
    """The BESS SKU is surfaced, and declares the field it reads."""
    part = next(d for d in BESS_METADATA_SENSORS if d.key == "part_number")

    assert part.field_path == "battery.part_number"
    assert part.derived is None
