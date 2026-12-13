"""EVSE (EV Charger) sensors for Span Panel integration."""

from __future__ import annotations

import logging

from span_panel_api import SpanEvseSnapshot, SpanPanelSnapshot

from .const import CONF_DEVICE_NAME, USE_CIRCUIT_NUMBERS
from .coordinator import SpanPanelCoordinator
from .helpers import build_evse_unique_id_for_entry, resolve_evse_display_suffix
from .sensor_base import SpanSensorBase
from .sensor_definitions import SpanEvseSensorEntityDescription
from .util import EMPTY_EVSE, charger_for, evse_device_info, resolve_sub_device_info

_LOGGER: logging.Logger = logging.getLogger(__name__)


class SpanEvseSensor(SpanSensorBase[SpanEvseSensorEntityDescription, SpanEvseSnapshot]):
    """EVSE (EV charger) sensor entity."""

    def __init__(
        self,
        data_coordinator: SpanPanelCoordinator,
        description: SpanEvseSensorEntityDescription,
        snapshot: SpanPanelSnapshot,
        evse_id: str,
    ) -> None:
        """Initialize the EVSE sensor."""
        self._evse_id = evse_id
        # Finds the charger again under its other key, should its serial arrive
        # or vanish in this session (`charger_for`). Before the base class reads
        # the data source.
        self._evse_device_id = snapshot.evse.get(evse_id, EMPTY_EVSE).device_id
        super().__init__(data_coordinator, description, snapshot)

        # Override device_info to point to EVSE sub-device instead of panel
        panel_name = (
            data_coordinator.config_entry.data.get(
                CONF_DEVICE_NAME, data_coordinator.config_entry.title
            )
            or "Span Panel"
        )
        panel_identifier = snapshot.serial_number

        evse = snapshot.evse.get(evse_id, EMPTY_EVSE)
        use_circuit_numbers = data_coordinator.config_entry.options.get(USE_CIRCUIT_NUMBERS, False)
        display_suffix = resolve_evse_display_suffix(evse, snapshot, use_circuit_numbers)
        self._attr_device_info = resolve_sub_device_info(
            data_coordinator.hass,
            data_coordinator.config_entry.entry_id,
            evse_device_info(
                panel_identifier,
                evse,
                panel_name,
                display_suffix,
                panel_device_id=data_coordinator.config_entry.runtime_data.panel_device_id,
            ),
        )

    def _generate_unique_id(
        self, snapshot: SpanPanelSnapshot, description: SpanEvseSensorEntityDescription
    ) -> str:
        """Generate unique ID for EVSE sensors."""
        return build_evse_unique_id_for_entry(
            self.coordinator,
            snapshot,
            self._evse_id,
            description.key,
            self._device_name,
        )

    def get_data_source(self, snapshot: SpanPanelSnapshot) -> SpanEvseSnapshot:
        """Get the EVSE snapshot for this sensor's charger."""
        return charger_for(snapshot, self._evse_id, self._evse_device_id)
