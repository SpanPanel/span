"""One config entry set up over replayed panels, as Home Assistant runs it, across their updates.

A `Panel` is an entry whose every setup connects to the tree the panel serves at
that moment, through `captures_replay.ReplayClient`: set it up on one tree, push
another to the running session, or restart it on a third, as a panel that took
a firmware update does. Everything else is the integration's real setup.

`install_replay` is the one-shot form: a fresh installation of one tree, set up
and settled, optionally restarted on the tree a firmware update leaves. It is
what every capture replay test installs with, the expected-entity record
included, and `FRESH_INSTALL_OPTIONS` is what both forms set an entry up with.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Final
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import SpanPanelSnapshot
from span_panel_api.protocol import SchemaAdapter

from custom_components.span_panel.config_flow import STEP_USER_DATA_SCHEMA
from custom_components.span_panel.const import (
    CONF_API_VERSION,
    CONF_EBUS_BROKER_HOST,
    CONF_EBUS_BROKER_PASSWORD,
    CONF_EBUS_BROKER_PORT,
    CONF_EBUS_BROKER_USERNAME,
    DOMAIN,
    ENABLE_ENERGY_DIP_COMPENSATION,
    NEW_INSTALL_ENERGY_DIP_COMPENSATION,
    USE_CIRCUIT_NUMBERS,
    USE_DEVICE_PREFIX,
)
from custom_components.span_panel.control_gate import DEFAULT_ALLOW_CONTEXTLESS_CONTROL
from custom_components.span_panel.current_monitor import StoredMonitoring, _store_for
from custom_components.span_panel.id_builder import (
    build_circuit_device_identifier,
    build_circuit_unique_id,
)
from custom_components.span_panel.migrations import (
    CURRENT_CONFIG_MINOR_VERSION,
    CURRENT_CONFIG_VERSION,
)
from custom_components.span_panel.options import (
    ALLOW_CONTEXTLESS_CONTROL,
    ENERGY_DISPLAY_PRECISION,
    POWER_DISPLAY_PRECISION,
)
from custom_components.span_panel.runtime import SpanPanelRuntimeData, loaded_runtime_data

from .captures_replay import ReplayClient, RetainedTree, replay, snapshot

PANEL_NAME: Final = "Span Panel"
"""What the config flow names a first panel, in the entry's title and data."""

_USER_STEP_DEFAULTS: Final[Mapping[str, object]] = STEP_USER_DATA_SCHEMA({})
"""What the config flow's first step fills in when a user changes nothing."""

FRESH_INSTALL_OPTIONS: Final[Mapping[str, object]] = {
    # The naming flags the flow writes when no naming pattern was chosen.
    USE_DEVICE_PREFIX: True,
    USE_CIRCUIT_NUMBERS: False,
    POWER_DISPLAY_PRECISION: _USER_STEP_DEFAULTS[POWER_DISPLAY_PRECISION],
    ENERGY_DISPLAY_PRECISION: _USER_STEP_DEFAULTS[ENERGY_DISPLAY_PRECISION],
    ENABLE_ENERGY_DIP_COMPENSATION: NEW_INSTALL_ENERGY_DIP_COMPENSATION,
    ALLOW_CONTEXTLESS_CONTROL: DEFAULT_ALLOW_CONTEXTLESS_CONTROL,
}
"""The options the config flow writes when a user accepts every default."""


# ---------------------------------------------------------------------------
# One panel, over the trees a test sets it up on
# ---------------------------------------------------------------------------


@dataclass
class Panel:
    """One config entry, set up over whichever tree the panel is serving."""

    hass: HomeAssistant
    entry: MockConfigEntry
    tree: RetainedTree
    monitored: bool = False
    """Whether current monitoring was switched on before the first setup, as the store records it."""
    clients: list[ReplayClient] = field(default_factory=list)
    _seeded: bool = False

    def client(self) -> ReplayClient:
        """Build the client a setup connects with, over the tree served now."""
        client = ReplayClient(replay(self.tree))
        self.clients.append(client)
        return client

    @property
    def runtime(self) -> SpanPanelRuntimeData:
        """The loaded entry's runtime data."""
        runtime = loaded_runtime_data(self.entry)
        assert runtime is not None, "the entry is not loaded"
        return runtime

    @property
    def snapshot(self) -> SpanPanelSnapshot:
        """What the coordinator holds."""
        return self.runtime.coordinator.data

    @property
    def serial(self) -> str:
        """The panel's serial, which every unique id and identifier is built from."""
        return str(self.entry.unique_id)

    async def set_up(self, tree: RetainedTree) -> None:
        """Set the entry up over `tree`, then stream it once, as a live panel's first push."""
        self.tree = tree
        if self.monitored and not self._seeded:
            await self._switch_monitoring_on()
        assert await self.hass.config_entries.async_setup(self.entry.entry_id) is True
        await self.hass.async_block_till_done()
        assert self.entry.state is ConfigEntryState.LOADED
        await self.push(tree)

    async def _switch_monitoring_on(self) -> None:
        """Record monitoring as on in the store, keeping whatever else a test seeded there.

        Once, before the first setup: a later setup reads whatever the test has
        made of it since.
        """
        store = _store_for(self.hass, self.entry)
        stored = await store.async_load() or StoredMonitoring()
        stored["enabled"] = True
        await store.async_save(stored)
        self._seeded = True

    async def push(self, tree: RetainedTree) -> None:
        """Stream `tree` to the running session and serve it from now on, as the panel publishing it does.

        Served as well as streamed because a push can reload the entry -- a
        device added or removed changes the panel's declared structure -- and
        the reload's setup connects to the tree the panel serves.
        """
        self.tree = tree
        await self.clients[-1].push(replay(tree))
        await self.hass.async_block_till_done()

    async def report_connection(self, connected: bool) -> None:
        """Report the running session's broker connection lost or back, as the library does on each edge."""
        self.clients[-1].report_connection(connected)
        await self.hass.async_block_till_done()

    async def unload(self) -> None:
        """Unload the entry, as Home Assistant stopping does."""
        assert await self.hass.config_entries.async_unload(self.entry.entry_id) is True
        await self.hass.async_block_till_done()

    async def restart_on(self, tree: RetainedTree) -> None:
        """Unload and set up again over `tree`: Home Assistant restarted after the update."""
        await self.unload()
        await self.set_up(tree)

    async def call(self, service: str, **data: object) -> None:
        """Call one of the integration's services as an automation would, with no user."""
        await self.hass.services.async_call(DOMAIN, service, dict(data), blocking=True)
        await self.hass.async_block_till_done()

    def entity_id(self, domain: str, unique_id: str) -> str:
        """Return the entity id registered under a unique id, or fail naming it."""
        entity_id = er.async_get(self.hass).async_get_entity_id(domain, DOMAIN, unique_id)
        assert entity_id is not None, f"no {domain} entity {unique_id}"
        return entity_id

    def power(self, circuit_id: str) -> str:
        """Return the entity id of a circuit's power sensor."""
        return self.entity_id(
            "sensor", build_circuit_unique_id(self.serial, circuit_id, "instantPowerW")
        )

    def monitoring(self, circuit_id: str) -> Mapping[str, object]:
        """Return what monitoring reports for a circuit, read through its status as the card reads it."""
        monitor = self.runtime.coordinator.current_monitor
        assert monitor is not None, "monitoring is not running"
        status = monitor.get_monitoring_status()["circuits"]
        current = build_circuit_unique_id(self.serial, circuit_id, "current")
        entity_id = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, current)
        entry: Mapping[str, object] = status[
            entity_id if entity_id is not None else self.power(circuit_id)
        ]
        return entry

    def circuit_device(self, circuit_id: str) -> dr.ChildDeviceEntry:
        """Return a circuit's own device, or fail naming the circuit."""
        device = dr.async_get(self.hass).async_get_child_device_by_identifier(
            (DOMAIN, build_circuit_device_identifier(self.serial, circuit_id)), self.entry.entry_id
        )
        assert device is not None, f"{circuit_id} has no device"
        return device


@contextmanager
def states_written(
    hass: HomeAssistant, entity_ids: Iterable[str]
) -> Iterator[list[tuple[str, str]]]:
    """Record every state written for these entities while the block runs, in order, as `(entity_id, state)`.

    Every write, not the state left at the end: a reload replaces what an
    update wrote before it, and only the record shows it. An entity that is
    removed from Home Assistant but stays registered and enabled -- at an
    unload, or a reload that no longer builds it -- writes `unavailable`, and
    that is recorded. Only an entity removed from the registry, or a disabled
    one, has its state removed rather than written, which is not recorded.
    """
    written: list[tuple[str, str]] = []

    @callback
    def _record(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is not None:
            written.append((event.data["entity_id"], new_state.state))

    unsubscribe = async_track_state_change_event(hass, list(entity_ids), _record)
    try:
        yield written
    finally:
        unsubscribe()


@contextmanager
def replayed_panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve, by serial."""
    made: dict[str, Panel] = {}

    def make(
        tree: RetainedTree,
        *,
        options: Mapping[str, object] = FRESH_INSTALL_OPTIONS,
        monitored: bool = True,
        entry_id: str = "entry-device-ids",
    ) -> Panel:
        serial = snapshot(tree).serial_number
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_API_VERSION: "v2",
                CONF_HOST: "192.0.2.10",
                "device_name": PANEL_NAME,
                CONF_EBUS_BROKER_HOST: f"{serial}.local",
                CONF_EBUS_BROKER_USERNAME: "replay-user",
                CONF_EBUS_BROKER_PASSWORD: "replay-password",
                CONF_EBUS_BROKER_PORT: 8883,
            },
            options=dict(options),
            title=PANEL_NAME,
            entry_id=entry_id,
            unique_id=serial,
            version=CURRENT_CONFIG_VERSION,
            minor_version=CURRENT_CONFIG_MINOR_VERSION,
        )
        entry.add_to_hass(hass)
        made[serial] = Panel(hass, entry, tree, monitored=monitored)
        return made[serial]

    def client_for(_host: str, serial: str, *_args: object, **_kwargs: object) -> ReplayClient:
        return made[serial].client()

    with patch("custom_components.span_panel.SpanMqttClient", side_effect=client_for):
        yield make


# ---------------------------------------------------------------------------
# Installing a replay for real
# ---------------------------------------------------------------------------


async def install_replay(
    hass: HomeAssistant,
    tree: RetainedTree,
    stem: str,
    *,
    updated_to: RetainedTree | None = None,
) -> MockConfigEntry:
    """Set the tree up the way a fresh installation of it is set up, its states settled.

    With `updated_to`, the installation is then unloaded and set up again on
    that tree, as Home Assistant restarting after the panel's firmware update.
    """
    adapter = replay(tree)
    serial = adapter.build_snapshot().serial_number
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_API_VERSION: "v2",
            CONF_HOST: "192.0.2.10",
            "device_name": PANEL_NAME,
            CONF_EBUS_BROKER_HOST: f"{serial}.local",
            CONF_EBUS_BROKER_USERNAME: "replay-user",
            CONF_EBUS_BROKER_PASSWORD: "replay-password",
            CONF_EBUS_BROKER_PORT: 8883,
        },
        options=dict(FRESH_INSTALL_OPTIONS),
        title=PANEL_NAME,
        entry_id=f"entry-{stem}",
        unique_id=serial,
        version=CURRENT_CONFIG_VERSION,
        minor_version=CURRENT_CONFIG_MINOR_VERSION,
    )
    entry.add_to_hass(hass)
    await _set_up_replay(hass, entry, adapter)
    if updated_to is not None:
        assert await hass.config_entries.async_unload(entry.entry_id) is True
        await hass.async_block_till_done()
        await _set_up_replay(hass, entry, replay(updated_to))
    return entry


async def _set_up_replay(
    hass: HomeAssistant, entry: MockConfigEntry, adapter: SchemaAdapter
) -> None:
    """Set the entry up over the adapter's tree, then update its listeners once, as the first push does."""
    with patch("custom_components.span_panel.SpanMqttClient", return_value=ReplayClient(adapter)):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
        # What the first streamed snapshot does on a live panel. Without it an
        # entity whose state is written only from a coordinator update reads
        # whatever an unrelated update happened to leave, which varies by run.
        runtime = loaded_runtime_data(entry)
        assert runtime is not None
        runtime.coordinator.async_update_listeners()
        await hass.async_block_till_done()
