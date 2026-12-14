"""Sensors on an optional node, the MID and the PCS, when a snapshot does not carry the node.

The entities exist because setup's snapshot carried the node. A later snapshot
can lack it: one taken while the panel is still announcing its tree, or one from
a panel that stopped publishing the node. Such a snapshot has nothing for these
sensors to read, so they report unavailable, and the WARNING that reading it
used to log ("Value function failed ... reporting unknown") is never reached.
The PCS's binary sensor, `pcs_active`, goes with its siblings.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
import pytest
from span_panel_api import SpanPanelSnapshot

from custom_components.span_panel.binary_sensor import (
    PCS_ACTIVE_SENSOR,
    SpanPanelBinarySensor,
    SpanPanelBinarySensorEntityDescription,
)
from custom_components.span_panel.sensor import create_mid_sensors, create_pcs_sensors
from custom_components.span_panel.sensor_panel import SpanMidSensor, SpanPcsSensor

from .adapter_fixtures import SCHEMA_ONE_PANEL, schema_one_snapshot, schema_one_tree
from .helpers import coordinator_stand_in

pytestmark = pytest.mark.usefixtures("sensor_registry_lookup")

MID_DEVICE = "bess-mid"
"""The capture's MID, which it declares as a child of the BESS."""

PCS_NODE = "pcs"
"""The enclosure node the capture's PCS is published on."""


def _without_the_mid() -> SpanPanelSnapshot:
    """Return the capture with its MID gone, built through the real adapter."""
    return schema_one_snapshot(schema_one_tree(without=MID_DEVICE))


def _without_the_pcs() -> SpanPanelSnapshot:
    """Return the capture with no `pcs` node on the enclosure, built through the real adapter."""
    tree = schema_one_tree()
    panel = tree[SCHEMA_ONE_PANEL]
    for topic in [t for t in panel if t.startswith(f"{PCS_NODE}/")]:
        del panel[topic]
    description = json.loads(panel["$description"])
    del description["nodes"][PCS_NODE]
    panel["$description"] = json.dumps(description)
    return schema_one_snapshot(tree)


def _updated(
    sensor: SpanMidSensor
    | SpanPcsSensor
    | SpanPanelBinarySensor[SpanPanelBinarySensorEntityDescription],
    coordinator: MagicMock,
    snapshot: SpanPanelSnapshot,
) -> None:
    """Hand `sensor` the coordinator update that carries `snapshot`."""
    coordinator.data = snapshot
    sensor._handle_coordinator_update()


def _integration_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return what the integration logged at WARNING or above, as rendered messages."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.span_panel")
        and record.levelno >= logging.WARNING
    ]


def _mid_sensors(hass: HomeAssistant) -> tuple[MagicMock, list[SpanMidSensor]]:
    snapshot = schema_one_snapshot()
    assert snapshot.mid is not None, "the capture's MID is the premise"
    coordinator, _entry = coordinator_stand_in(hass, snapshot)
    coordinator.last_update_success = True
    sensors = create_mid_sensors(coordinator, snapshot)
    assert sensors, "the capture's MID gets sensors"
    for sensor in sensors:
        sensor.async_write_ha_state = MagicMock()
    return coordinator, sensors


def _pcs_sensors(hass: HomeAssistant) -> tuple[MagicMock, list[SpanPcsSensor]]:
    snapshot = schema_one_snapshot()
    assert snapshot.pcs is not None, "the capture's PCS is the premise"
    coordinator, _entry = coordinator_stand_in(hass, snapshot)
    coordinator.last_update_success = True
    sensors = create_pcs_sensors(coordinator, snapshot)
    assert sensors, "the capture's PCS gets sensors"
    for sensor in sensors:
        sensor.async_write_ha_state = MagicMock()
    return coordinator, sensors


def test_mid_sensors_go_unavailable_without_a_warning_when_the_mid_is_missing(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A snapshot with no MID makes its sensors unavailable, and logs nothing above DEBUG."""
    coordinator, sensors = _mid_sensors(hass)
    absent = _without_the_mid()
    assert absent.mid is None

    for sensor in sensors:
        _updated(sensor, coordinator, absent)

        assert sensor.available is False
        assert sensor.native_value in (None, "unknown")
    assert _integration_warnings(caplog) == []


def test_mid_sensors_read_as_before_once_the_mid_is_back(hass: HomeAssistant) -> None:
    """The same sensor reads what it read before the gap, and is available again."""
    coordinator, sensors = _mid_sensors(hass)
    present = schema_one_snapshot()

    for sensor in sensors:
        _updated(sensor, coordinator, present)
        before = sensor.native_value
        assert sensor.available is True
        assert before is not None

        _updated(sensor, coordinator, _without_the_mid())
        _updated(sensor, coordinator, present)

        assert sensor.available is True
        assert sensor.native_value == before


def test_pcs_sensors_go_unavailable_without_a_warning_when_the_pcs_is_missing(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A snapshot with no PCS makes its sensors unavailable, and logs nothing above DEBUG."""
    coordinator, sensors = _pcs_sensors(hass)
    absent = _without_the_pcs()
    assert absent.pcs is None

    for sensor in sensors:
        _updated(sensor, coordinator, absent)

        assert sensor.available is False
        assert sensor.native_value in (None, "unknown")
        assert sensor.extra_state_attributes is None
    assert _integration_warnings(caplog) == []


def test_pcs_sensors_read_as_before_once_the_pcs_is_back(hass: HomeAssistant) -> None:
    """The same sensor reads what it read before the gap, and is available again."""
    coordinator, sensors = _pcs_sensors(hass)
    present = schema_one_snapshot()

    for sensor in sensors:
        _updated(sensor, coordinator, present)
        before = sensor.native_value
        assert sensor.available is True
        assert before is not None

        _updated(sensor, coordinator, _without_the_pcs())
        _updated(sensor, coordinator, present)

        assert sensor.available is True
        assert sensor.native_value == before


def test_the_data_source_still_refuses_a_snapshot_without_its_node(hass: HomeAssistant) -> None:
    """`get_data_source` keeps its raise: it guards a caller that skipped the presence check."""
    _mid_coordinator, (mid_sensor, *_) = _mid_sensors(hass)
    _pcs_coordinator, (pcs_sensor, *_) = _pcs_sensors(hass)

    with pytest.raises(ValueError, match="no MID"):
        mid_sensor.get_data_source(_without_the_mid())
    with pytest.raises(ValueError, match="no PCS"):
        pcs_sensor.get_data_source(_without_the_pcs())


def test_pcs_active_goes_unavailable_with_its_siblings_and_comes_back(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """`pcs_active` is unavailable on a snapshot with no PCS, as the PCS sensors are.

    The PCS's binary sensor is created by the same gate, `has_pcs`, so a
    snapshot without the node takes all of the PCS's entities together rather
    than leaving this one reading unknown beside siblings reading unavailable.
    It reads what it read before once the node is back.
    """
    coordinator, sensors = _pcs_sensors(hass)
    active = SpanPanelBinarySensor(coordinator, PCS_ACTIVE_SENSOR)
    active.async_write_ha_state = MagicMock()
    present = schema_one_snapshot()

    _updated(active, coordinator, present)
    before = active.is_on
    assert active.available is True
    assert before is not None

    absent = _without_the_pcs()
    _updated(active, coordinator, absent)
    for sensor in sensors:
        _updated(sensor, coordinator, absent)
        assert sensor.available is False
    assert active.available is False
    assert _integration_warnings(caplog) == []

    _updated(active, coordinator, present)
    assert active.available is True
    assert active.is_on == before
