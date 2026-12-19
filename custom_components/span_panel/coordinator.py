"""Span Panel Coordinator for managing data updates."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import timedelta
import logging
from time import monotonic, time as _epoch_time
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from .current_monitor import CurrentMonitor
    from .graph_horizon import GraphHorizonManager
    from .runtime import SpanPanelConfigEntry

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from span_panel_api import FieldMetadata, SpanMqttClient, SpanPanelSnapshot
from span_panel_api.exceptions import (
    SpanPanelAuthError,
    SpanPanelCAChangedError,
    SpanPanelError,
    SpanPanelStaleDataError,
)

from .const import DOMAIN
from .device_id_migration import DeviceIdGuard, HoldsOldIds
from .energy_orientation import EnergyCounter, EnergyMeter
from .energy_readings import EnergyReadings
from .entry_issues import entry_removed
from .entry_reloads import async_request_rebuild
from .helpers import (
    circuit_has_a_breaker_switch,
    circuit_has_a_priority_select,
    detect_capabilities,
)
from .leaf_repairs import async_clear_leaf_name_mismatch
from .naming import panel_label
from .notices import async_raise_list
from .package_rating_manager import PackageRatingManager
from .schema_repairs import async_sync_schema_issues
from .schema_validation import SchemaFindings, evaluate_field_metadata
from .sensor_definitions import sensor_descriptions_by_field_path
from .sub_device_identity import async_follow_sub_device_identity


class EnergyOffsetSource(Protocol):
    """An energy counter sensor that exposes its cumulative dip offset."""

    @property
    def energy_offset(self) -> float:
        """Cumulative dip compensation offset."""
        ...


_LOGGER = logging.getLogger(__name__)

_DIP_NOTICE: Final = "energy_dip"
"""The notice id a panel's energy dips are listed under."""


# Suppress the noisy "Manually updated span_panel data" DEBUG message that
# HA's DataUpdateCoordinator emits on every async_set_updated_data() call.
# In push/streaming mode this fires every ~1s and drowns out useful debug logs.


class _SuppressManualUpdateFilter(logging.Filter):
    """Filter out the HA DataUpdateCoordinator 'Manually updated' noise."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "Manually updated" not in record.getMessage()


_LOGGER.addFilter(_SuppressManualUpdateFilter())

# Fallback poll interval for MQTT streaming mode (push is the primary update path)
_STREAMING_FALLBACK_INTERVAL = timedelta(seconds=60)


class SpanPanelCoordinator(DataUpdateCoordinator[SpanPanelSnapshot]):
    """Coordinator for managing Span Panel data updates."""

    config_entry: SpanPanelConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: SpanMqttClient,
        config_entry: SpanPanelConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self._client = client
        # Track last tick for visibility into cadence
        self._last_tick_epoch: float | None = None
        # Flag to track if a reload was requested
        self._reload_requested = False
        # Set by `async_shutdown`. A rebuild asked for by a coordinator already
        # shut down is moot: whatever shut it down rebuilt or removed the entry.
        self._shut_down = False
        # Flag to track if panel is offline/unreachable
        self._panel_offline = False
        # Which counters have counted, and whether the latest snapshot was refused
        # for reading them as zero. Kept apart from `_panel_offline`, which a broker
        # reconnect clears: the panel answering does not mean its totals are loaded.
        self._energy_readings = EnergyReadings()
        self._totals_missing = False
        # Flag to track a transport that has stopped for good. Distinct from
        # offline on purpose; see `transport_dead`.
        self._transport_dead = False

        # Streaming state
        self._unregister_streaming: Callable[[], None] | None = None
        self._unregister_connection: Callable[[], None] | None = None
        self._unregister_schema_change: Callable[[], None] | None = None
        self._unregister_fatal_error: Callable[[], None] | None = None

        # Hardware capability tracking — detect when BESS/PV are commissioned
        # and trigger a reload so the factory creates the appropriate sensors.
        self._known_capabilities: frozenset[str] | None = None

        # The panel's declared structure, as `structure_fingerprint` digests it
        # -- detect a device added or removed, or a declaration changed, and
        # reload so setup builds what the tree now declares. None until the
        # first snapshot that carries a fingerprint, which is the baseline.
        self._known_structure: str | None = None

        # Per-circuit control settability — detect when the panel changes its
        # mind about whether a circuit may be operated, in either direction.
        # None until the first snapshot, which is the baseline.
        self._known_settability: dict[str, tuple[bool, bool]] | None = None

        # Armed by setup once the device-id migration has run
        # (`arm_device_id_guard`). None until then, and nothing is asked. See
        # `_device_ids_changed`.
        self._device_id_guard: DeviceIdGuard | None = None
        self._device_id_reload_asked = False

        # Schema validation — runs once SUCCESSFULLY; a pass that finds no
        # metadata yet leaves the flag unset so a later one can still answer.
        self._schema_validated = False
        self._findings: SchemaFindings | None = None
        # True once `async_setup_entry` has forwarded the platforms and asked for
        # the first reconcile. Before that there are no entities for a finding to
        # name; after it, a late first success must reconcile itself.
        self._platforms_ready = False

        # Which entities read which snapshot field, recorded by the entities
        # themselves as they are added to hass. Authoritative rather than
        # reverse-engineered: three platforms build unique_ids three different
        # ways, so deriving entity ids from entity descriptions gets most of
        # them wrong. See `SpanPanelEntity.async_added_to_hass`.
        self._entity_ids_by_field_path: dict[str, set[str]] = {}

        # Energy dip compensation — sensors append events here during updates;
        # drained and surfaced as a persistent notification after each cycle.
        self._pending_dip_events: list[tuple[str, float, float]] = []

        # Every meter's counter sensors, so each meter's Net Energy can read their
        # dip offsets. Keyed by `EnergyCounter` -- never by role and never by
        # string -- so a net sensor cannot be registered as an offset source.
        self._energy_offset_sources: dict[
            tuple[EnergyMeter, EnergyCounter], EnergyOffsetSource
        ] = {}

        # Current monitor — set by async_setup_entry when monitoring is enabled
        self.current_monitor: CurrentMonitor | None = None

        # Graph horizon manager — set by async_setup_entry
        self.graph_horizon_manager: GraphHorizonManager | None = None

        # Package ratings copied from the SPAN app. Built here so every reader of
        # a rating has one to ask; `async_setup_entry` loads it and runs its first
        # reconcile.
        self.package_rating_manager = PackageRatingManager(hass, config_entry)

        update_interval = _STREAMING_FALLBACK_INTERVAL

        _LOGGER.debug(
            "Span Panel coordinator: poll interval %s seconds",
            update_interval.total_seconds(),
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=update_interval,
        )

    @property
    def client(self) -> SpanMqttClient:
        """Return the underlying panel client for entity control."""
        return self._client

    @property
    def panel_offline(self) -> bool:
        """Return True if the panel is currently offline/unreachable."""
        return self._panel_offline or self._totals_missing

    @property
    def transport_dead(self) -> bool:
        """True once the transport has stopped in a way waiting cannot fix.

        Deliberately not `panel_offline`. Offline means "no data right now",
        and every consumer of it is written for a gap that closes: energy
        sensors hold their last reading through the grace period, POWER sensors
        read unknown, the panel-status binary sensor says so, and all of them
        stay available because that is the right answer for a broker that drops
        for thirty seconds.

        None of it is the right answer for a transport that is not coming
        back. The last snapshot was read before the failure and is indefinitely
        old, and a dashboard cannot tell a held reading from a live one.
        Entities that read this go unavailable, which is the one honest state
        -- it says the value is not knowable rather than substituting a
        plausible one.

        Set by the library's fatal-error channel and by the CA branch of the
        update path -- today the same condition reached two ways, since a
        changed CA is the only failure the library declares terminal. Cleared
        by a connection edge back to connected, which is the only evidence that
        disproves it; the library refuses to reconnect after a CA change, so in
        that case the edge arrives only after a person re-pins and the entry
        reloads.
        """
        return self._transport_dead

    def request_reload(self) -> None:
        """Request a reload of the integration, started once the current update is done."""
        self._reload_requested = True

    def arm_device_id_guard(self, snapshot: SpanPanelSnapshot, holds_old_ids: HoldsOldIds) -> None:
        """Arm the device-id guard with the circuit ids this session is keyed by.

        Called by `async_setup_entry` with the setup snapshot, once the device-id
        migration has re-keyed what the entry holds to it. Every entity, device
        and store the session builds or loads from then on is keyed by these.
        `holds_old_ids` is `device_id_rekey.entry_holds_old_ids` for this entry,
        which the guard asks about circuits that arrive later.
        """
        self._device_id_guard = DeviceIdGuard(snapshot.circuits.keys(), holds_old_ids)

    def _device_ids_changed(self, snapshot: SpanPanelSnapshot) -> bool:
        """Whether this snapshot carries, by new device ids, circuits this entry holds under old ones.

        Two ways (`device_id_migration.DeviceIdGuard`): the panel updating its
        firmware while this runs, so the session's circuits come back under new
        ids; or circuits this session was set up without arriving under new
        ids while the entry still holds their rows or devices under the old
        ones. Nothing in the session can read such a snapshot: a circuit
        entity looks up an id it lacks, monitoring finds none of the user's
        overrides for the circuit, and the package ratings would be judged
        against circuits they are not keyed by. So it is not reconciled,
        published or post-processed, and the entry is rebuilt: the reload's
        setup builds a fresh client, which waits for the new tree and its
        names, and migrates on it. Asked for once per session and logged
        once, straight from `entry_reloads` rather than through
        `request_reload`, which waits for the post-update tasks this skips.

        Keyed on what changed, the circuit ids, never on the firmware version,
        which arrives on its own schedule. The guard judges a set of circuits
        once, so a settled panel costs one set comparison per snapshot.
        """
        guard = self._device_id_guard
        if guard is None or not guard.migration_pending(snapshot):
            return False
        if not self._device_id_reload_asked:
            self._device_id_reload_asked = True
            _LOGGER.info(
                "%s now calls its circuits by new device ids; reloading so they are carried over",
                self.config_entry.title or "SPAN Panel",
            )
            self._async_schedule_reload()
        return True

    @callback
    def _async_schedule_reload(self) -> None:
        """Ask for this entry's rebuild, unless this coordinator is already shut down.

        `entry_reloads` decides when it runs, and runs one reload however many
        parts of the integration ask: never inside the update that asked, which
        the reload tears down; waiting for nothing but a reload of this entry
        already under way; as Home Assistant's task rather than the entry's.

        A coordinator already shut down is being replaced or removed, and a
        request from it after the new setup began would cost one more reload.
        """
        if self._shut_down:
            return
        async_request_rebuild(self.hass, self.config_entry.entry_id)

    def mark_counted(self, meter: EnergyMeter, counter: EnergyCounter) -> None:
        """Record that a counter had counted before a restart, to judge the next snapshot by."""
        self._energy_readings.mark_counted(meter, counter)

    def _totals_not_loaded(self, snapshot: SpanPanelSnapshot) -> bool:
        """Whether the panel published before it loaded its energy totals, which takes it offline.

        The snapshot is then dropped whole, as `_device_ids_changed` drops one:
        a panel that has not loaded its totals has not loaded anything else
        either. Logged once each way.
        """
        was_missing = self._totals_missing
        self._totals_missing = not self._energy_readings.are_loaded(snapshot, monotonic())
        if self._totals_missing != was_missing:
            _LOGGER.info(
                "%s %s",
                self.config_entry.title or "SPAN Panel",
                "is unavailable: it reads zero for energy it had already counted"
                if self._totals_missing
                else "has its energy totals again",
            )
        return self._totals_missing

    def _mark_panel_online(self) -> None:
        """Mark the panel online and log a recovery transition once."""
        if self._panel_offline:
            _LOGGER.info("%s is back online", self.config_entry.title or "SPAN Panel")
        self._panel_offline = False

    def _mark_panel_offline(self, reason: Exception | str) -> None:
        """Mark the panel offline and log the transition once.

        `reason` is rendered with %s — both Exception and str format
        correctly. The broker-disconnect path (from the MQTT client
        connection callback) passes a short string; the snapshot-poll
        path passes a SpanPanelStaleDataError or unexpected Exception.
        """
        if not self._panel_offline:
            _LOGGER.info(
                "%s is unavailable: %s",
                self.config_entry.title or "SPAN Panel",
                reason,
            )
        self._panel_offline = True

    def _mark_transport_dead(self, reason: Exception | str) -> None:
        """Record that the transport has failed terminally and tell the entities.

        Logged at WARNING, once. This condition does need a person -- nothing
        here retries, and the Repair raised alongside it is the only way back --
        but it is already reported at ERROR by the library that gave up on the
        transport and again by `ca_repairs.async_raise_ca_changed`, which logs
        at ERROR and raises an `IssueSeverity.ERROR` Repair. A third copy at
        that level says nothing the first two did not. This line's job is
        narrower: it records the coordinator's own transition, for whoever is
        reading the log around those two.

        The fan-out matters on the fatal-callback path. That path is not an
        update cycle -- `last_update_success` is still True and no listener
        would otherwise be notified -- so without it every entity would keep
        rendering its last value until the fallback poll came round a minute
        later and raised `UpdateFailed`. Guarded on the edge so the second
        route into the same condition does not re-render everything.
        """
        if self._transport_dead:
            return
        _LOGGER.warning(
            "%s transport has stopped and will not recover on its own: %s",
            self.config_entry.title or "SPAN Panel",
            reason,
        )
        self._transport_dead = True
        self.async_update_listeners()

    # --- Energy dip compensation ---

    def report_energy_dip(self, entity_id: str, delta: float, cumulative_offset: float) -> None:
        """Record an energy dip detected by a sensor during this update cycle.

        Called synchronously by sensors from _process_raw_value. No I/O —
        just a list append. Events are drained in _run_post_update_tasks.
        """
        self._pending_dip_events.append((entity_id, delta, cumulative_offset))

    def register_energy_sensor(
        self, meter: EnergyMeter, counter: EnergyCounter, sensor: EnergyOffsetSource
    ) -> None:
        """Register a meter's counter sensor, so that meter's Net Energy can read its dip offset."""
        self._energy_offset_sources[(meter, counter)] = sensor

    def dip_offset(self, meter: EnergyMeter, counter: EnergyCounter) -> float:
        """Return the cumulative dip offset of a meter's counter, or 0.0 with none registered.

        A user-disabled counter sensor never registers, so its Net adds nothing for
        it; a disabled sensor tracks no offset to be consistent with.
        """
        sensor = self._energy_offset_sources.get((meter, counter))
        return 0.0 if sensor is None else sensor.energy_offset

    async def _fire_dip_notification(self) -> None:
        """List this cycle's energy dips in the panel's dip notice.

        They join the dips already listed there until the user dismisses it.
        After one event each sensor's dip settles in its own time, so a notice
        per cycle would replace the list with whichever settled last.
        """
        if not self._pending_dip_events:
            return

        events = self._pending_dip_events
        self._pending_dip_events = []

        # Several panels each raise one, so it names its panel, as a notice does.
        panel = panel_label(self.hass, self.config_entry)
        async_raise_list(
            self.hass,
            self.config_entry,
            _DIP_NOTICE,
            title=f"{panel}: Energy Dip Detected",
            preamble=(
                f"The following energy sensors on {panel} reported a decrease in their "
                "counter value. Dip compensation has automatically applied "
                "offsets — no action is required for new data."
            ),
            items={
                entity_id: f"- **{entity_id}**: dip {delta:.1f} Wh "
                f"(cumulative offset {offset:.1f} Wh)"
                for entity_id, delta, offset in events
            },
        )

    # --- Streaming ---

    async def async_setup_streaming(self) -> None:
        """Set up push streaming and broker-connection state listening."""
        self._unregister_connection = self._client.register_connection_callback(
            self._on_connection_change
        )
        self._unregister_schema_change = self._client.register_schema_change_callback(
            self._on_schema_generation_change
        )
        # Subscribed here rather than only in `async_setup_entry`, which takes
        # the same channel for the Repair, because the two consumers want
        # different things from it and neither is the other's business: the
        # entry raises something a person can act on, and the coordinator marks
        # the transport dead so the entities stop answering. The library fans
        # out to every subscriber.
        self._unregister_fatal_error = self._client.register_fatal_error_callback(
            self._on_fatal_transport_error
        )
        self._unregister_streaming = self._client.register_snapshot_callback(self._on_snapshot_push)
        await self._client.start_streaming()
        _LOGGER.info("MQTT push streaming started")

    def _on_schema_generation_change(self, previous: str | None, current: str | None) -> None:
        """Reload the entry when the panel changes schema generation underneath us.

        The library rebuilds its parser on its own, which restores *reading* — values
        resolve again straight away. It cannot restore *topology*: devices and
        entities are created in `async_setup_entry` from the tree as it looked then.
        A new generation can add devices and re-key the ones there were, so without
        a reload the panel reads correctly and still shows the old device set. A
        live upgrade showed exactly that — data flowed, entities did not appear,
        and a manual reload was needed.

        Asked for rather than awaited: this is called from the client's own callback
        fan-out, and reloading the entry tears down that client. The reload starts only
        after the callback has returned (`_async_schedule_reload`), so the teardown does
        not run inside the object being torn down.
        """
        _LOGGER.warning(
            "SPAN panel changed its eBus schema generation: data-model-version %s -> %s. "
            "Reloading the integration so devices and entities match the new tree.",
            previous or "absent",
            current or "absent",
        )
        self._async_schedule_reload()

    def _on_connection_change(self, connected: bool) -> None:
        """Handle a broker connection state edge from the MQTT client.

        Called on the event loop when the bridge transitions between
        connected and disconnected. Flips the panel-offline flag and
        pushes an immediate listener update so sensors enter or exit
        grace-period logic without waiting for the 60 s fallback poll.

        Listener fan-out is guarded by a real state change so a misbehaving
        or future-version library that re-emits the same edge does not
        trigger spurious entity re-renders.

        A connect also drops any standing name-mismatch Repair, and this edge is
        the right place for it rather than a snapshot arriving: it is the exact
        event the library re-arms its own once-per-outage signal on, so the
        notice the user sees and the library's idea of whether it has reported
        anything cannot drift apart. Raising is deliberately not done here --
        `async_setup_entry` holds the one subscription that raises, so a mismatch
        is reported once however many things are listening.
        """
        was_offline = self._panel_offline
        was_dead = self._transport_dead
        if connected:
            async_clear_leaf_name_mismatch(self.hass, self.config_entry)
            self._mark_panel_online()
            # The one thing that disproves a dead transport: it connected. Not
            # folded into `_mark_panel_online`, which a successful snapshot also
            # calls -- a read that came back cannot say the failure the library
            # declared terminal has been resolved, only that this read worked.
            self._transport_dead = False
        else:
            self._mark_panel_offline("MQTT broker disconnected")
        if self._panel_offline != was_offline or self._transport_dead != was_dead:
            self.async_update_listeners()

    @callback
    def _on_fatal_transport_error(self, error: SpanPanelError) -> None:
        """Take the entities down when the library gives up on the transport.

        The reconnect loop runs fire-and-forget, so a mid-session failure has
        no call stack to surface on. Waiting for the next fallback poll to
        re-raise it would leave a minute of entities reporting values read
        before the transport died.
        """
        self._mark_transport_dead(error)

    async def _on_snapshot_push(self, snapshot: SpanPanelSnapshot) -> None:
        """Handle a pushed snapshot from MQTT streaming.

        A snapshot that carries, by new device ids, circuits this entry holds
        under old ones is dropped before anything reads it, and the entry is
        rebuilt (`_device_ids_changed`): no reconcile, no baseline moved,
        nothing published, no post-update task. One published
        before the panel loaded its totals is dropped too, and takes the panel
        offline (`_totals_not_loaded`).
        """
        if self._device_ids_changed(snapshot):
            return
        was_offline = self.panel_offline
        if self._totals_not_loaded(snapshot):
            if not was_offline:
                self.async_update_listeners()
            return
        self._mark_panel_online()
        # Before the snapshot is published: the current monitor and the panel
        # topology judge circuits by the packages resolved against it, and neither
        # may judge by one the rule has removed.
        self._reconcile_package_ratings(snapshot)
        self._check_capability_change(snapshot)
        self._check_structure_change(snapshot)
        self._check_settability_change(snapshot)
        self.async_set_updated_data(snapshot)
        await self._run_post_update_tasks(snapshot)

    async def async_shutdown(self) -> None:
        """Shut the coordinator down and release what it holds, once however often it is asked.

        It is asked more than once on every path that ends an entry. Home
        Assistant registers it with the entry's on-unload callbacks as the
        coordinator is built (`DataUpdateCoordinator.__init__`), and the
        entry's unload and a failed setup's teardown call it before those
        callbacks run. The first call does the work and every later one
        returns.

        The base class's own shutdown is part of the work: it cancels the
        scheduled refresh and shuts the refresh debouncer down, so nothing
        refreshes a coordinator whose client is closed. So is the current
        monitor's, so that whatever takes the coordinator down takes the monitor
        with it.
        """
        if self._shut_down:
            return
        self._shut_down = True
        await super().async_shutdown()

        if self.current_monitor is not None:
            self.current_monitor.async_stop()

        if self._unregister_connection is not None:
            self._unregister_connection()
            self._unregister_connection = None

        if self._unregister_schema_change is not None:
            self._unregister_schema_change()
            self._unregister_schema_change = None

        if self._unregister_fatal_error is not None:
            self._unregister_fatal_error()
            self._unregister_fatal_error = None

        if self._unregister_streaming is not None:
            self._unregister_streaming()
            self._unregister_streaming = None

        await self._client.stop_streaming()
        await self._client.close()

        _LOGGER.info("Coordinator shutdown complete")

    # --- Schema validation ---

    def _run_schema_validation(self) -> None:
        """Classify the adapter's field metadata once at startup.

        Stores the result for the platforms and the Repairs reconciler to read.
        """
        field_metadata = self._client.field_metadata

        if field_metadata is None:
            # "Unknown", NOT "nothing is wrong". `field_metadata` is None for the
            # whole _on_pre_rebuild -> retained-message window, and that fires on
            # an ORDINARY reconnect (after MQTT_FULL_REBUILD_AFTER_FAILURES), not
            # only on a generation change. Reconciling against empty findings here
            # would delete every schema issue — and with it every dismissal the
            # user has made. Keep the previous findings and skip this pass.
            _LOGGER.debug("Schema validation skipped: metadata not available yet")
            return

        self._findings = evaluate_field_metadata(
            field_metadata, sensor_descriptions_by_field_path()
        )
        # Only now: metadata is static within a session, so one success is
        # enough and re-reading identical inputs on every pass would be waste.
        self._schema_validated = True

        if self._platforms_ready:
            # A late first success. Setup already passed its reconcile point, so
            # nothing else will raise these — do it here, where the entities that
            # the findings name are guaranteed to exist.
            self._sync_repairs()

    @callback
    def async_register_field_path_entity(self, field_path: str, entity_id: str) -> None:
        """Record that `entity_id` reads `field_path`.

        Called by the entity itself, which is the only thing that knows both
        halves for certain. Circuit, panel-data and binary-sensor entities each
        build their unique_id from a different suffix rule, so a mapping derived
        from entity descriptions would silently miss most of them.
        """
        self._entity_ids_by_field_path.setdefault(field_path, set()).add(entity_id)

    @callback
    def async_unregister_field_path_entity(self, field_path: str, entity_id: str) -> None:
        """Forget an entity that is leaving hass, so it stops inflating counts."""
        entity_ids = self._entity_ids_by_field_path.get(field_path)
        if entity_ids is None:
            return
        entity_ids.discard(entity_id)
        if not entity_ids:
            del self._entity_ids_by_field_path[field_path]

    @property
    def entity_ids_by_field_path(self) -> dict[str, list[str]]:
        """Entities currently in hass, by the snapshot field each one reads."""
        return {
            field_path: sorted(entity_ids)
            for field_path, entity_ids in self._entity_ids_by_field_path.items()
        }

    @callback
    def async_sync_schema_repairs(self) -> None:
        """Reconcile Repairs now that the platforms are up.

        Called by `async_setup_entry` after the platforms are forwarded, which is
        the earliest point the entities a finding names exist: validation runs on
        the first refresh, and setup awaits that *before* forwarding anything.

        Also records that the reconcile point has passed, so a validation pass
        that first succeeds later reconciles itself rather than waiting for the
        next reload.
        """
        self._platforms_ready = True
        self._sync_repairs()

    def _sync_repairs(self) -> None:
        """Reconcile Repairs against the findings, if there are any yet.

        Findings of None means "not yet known", never "healthy" — reconciling
        against that would delete every issue and every dismissal with it.

        Nothing is reconciled for an entry that has been removed: a coordinator
        whose unload failed keeps running after it, and there is no entry left
        to raise an issue for.
        """
        if self._findings is None or entry_removed(self.hass, self.config_entry):
            return
        async_sync_schema_issues(
            self.hass, self.config_entry, self._findings, self.entity_ids_by_field_path
        )

    @property
    def unresolved_paths(self) -> frozenset[str]:
        """Field paths the adapter could not resolve. Empty when healthy."""
        return self._findings.unresolved if self._findings is not None else frozenset()

    @property
    def schema_findings(self) -> SchemaFindings | None:
        """Findings from the last completed validation pass, if any."""
        return self._findings

    # --- Hardware capability detection ---

    @staticmethod
    def _detect_capabilities(snapshot: SpanPanelSnapshot) -> frozenset[str]:
        """Derive optional hardware capabilities present in the snapshot.

        Delegates to `helpers.detect_capabilities` rather than deriving its
        own set. This was a second, hand-rolled copy that never learned about
        `mid`, `shed_forecast`, `bess_telemetry`, `pcs` or `der_link_health` --
        so a panel that gained any of them on a firmware upgrade published the
        properties, grew no entities, and requested no reload. The platforms
        gate creation on the helper; the reload trigger has to read the same
        set or the two silently disagree about what the panel can do.
        """
        return detect_capabilities(snapshot)

    def _check_capability_change(self, snapshot: SpanPanelSnapshot) -> None:
        """Check if hardware capabilities changed and request reload if expanded."""
        current = self._detect_capabilities(snapshot)
        if self._known_capabilities is None:
            # First snapshot — record baseline
            self._known_capabilities = current
            return

        new_caps = current - self._known_capabilities
        if new_caps:
            _LOGGER.info(
                "New hardware capabilities detected: %s — requesting reload",
                ", ".join(sorted(new_caps)),
            )
            self._known_capabilities = current
            self.request_reload()

    # --- Declared structure ---

    def _check_structure_change(self, snapshot: SpanPanelSnapshot) -> None:
        """Request a reload when the panel's device tree changes, so setup builds what it now declares.

        Setup builds devices and entities from the tree as it stood then, and
        nothing adds them afterwards: a circuit commissioned, a second battery,
        a connection that starts declaring a unit count all reach the user only
        through a setup. `structure_fingerprint` is the library's digest of
        which devices the tree holds and what each declares. It moves when a
        device is added or removed or a declaration changes, and never with a
        value, a description's `version` stamp or a device's `name`, so a panel
        restart reloads nothing and a rename reloads only through its own name
        sync.

        Any change, not only an addition. A removed device reloads into a setup
        that builds nothing for it; its registry rows stay, as they do for
        every device the integration registered. The library digests only a
        whole tree, so a tree still arriving after a reconnect is never
        compared.

        `None` says nothing about the structure -- a snapshot no adapter filled
        in -- and is skipped: it is never the baseline and never moves it, so
        the first fingerprint there is becomes the baseline, and reloads
        nothing.

        Beside `_check_capability_change`, not instead of it. That check sees
        presence only values show, such as a battery beginning to report; this
        one sees declarations. Both may ask on the same pass, and the pass
        reloads once.
        """
        current = snapshot.structure_fingerprint
        if current is None:
            return
        if self._known_structure is None:
            self._known_structure = current
            return
        if current != self._known_structure:
            _LOGGER.info(
                "%s changed the devices it declares — requesting reload",
                self.config_entry.title or "SPAN Panel",
            )
            self._known_structure = current
            self.request_reload()

    # --- Per-circuit control settability ---

    @staticmethod
    def _read_settability(snapshot: SpanPanelSnapshot) -> dict[str, tuple[bool, bool]]:
        """Answer, for every circuit, which control entities it would get.

        The same two predicates `switch.async_setup_entry` and
        `select.async_setup_entry` gate creation on, read here over the whole
        snapshot rather than restated. A second copy would drift, and the drift
        would be silent: the platforms and the reload trigger disagreeing about
        what the panel allows.
        """
        return {
            circuit_id: (
                circuit_has_a_breaker_switch(circuit),
                circuit_has_a_priority_select(circuit),
            )
            for circuit_id, circuit in snapshot.circuits.items()
        }

    def _check_settability_change(self, snapshot: SpanPanelSnapshot) -> None:
        """Request a reload when the panel changes its mind about a circuit.

        Both directions, which is why this lives here rather than on the
        entities. A circuit that stops being commandable keeps a switch that
        refuses every press -- an entity can see that about itself. A circuit
        that *becomes* commandable has no switch and no select at all, so there
        is nothing on it to notice; only a reader over every circuit can.

        A reload rather than a quiet availability change, because the entity
        should not exist -- or should exist and does not -- under the new
        answer, and creating and removing entities is what `async_setup_entry`
        is for. The baseline is updated on the same pass that asks for the
        reload, so a settled panel costs one dict comprehension per push and a
        changed one asks exactly once.

        Only circuits present in *both* readings are judged. A circuit can drop
        out of a snapshot and come back -- the platforms guard for exactly that
        -- and counting an absence as a settability change would turn a flap
        into a reload loop. Membership is still carried forward, so a circuit
        that leaves and returns with a different answer is caught on its return.

        One known false positive, upstream of here: a library client rebuilt
        mid-session replays retained MQTT topics, and a replay that arrives
        partial can present a circuit whose `relay-controllable` has not been
        redelivered yet. The absent field reads as True for that one dispatch,
        which looks like a settability change and costs one spurious reload per
        rebuild. It is a library item (3.1.1), not one this reader can settle --
        a partial snapshot is indistinguishable here from a real change -- and
        the one reload an entry gets however often it is asked for
        (`entry_reloads`) is what keeps the cost to one when the redelivered
        field asks again.
        """
        current = self._read_settability(snapshot)
        if self._known_settability is None:
            # First snapshot — record baseline
            self._known_settability = current
            return

        known = self._known_settability
        changed = sorted(
            circuit_id
            for circuit_id, answer in current.items()
            if circuit_id in known and known[circuit_id] != answer
        )
        self._known_settability = current
        if changed:
            _LOGGER.info(
                "Panel changed which controls it allows on circuit(s) %s — requesting reload",
                ", ".join(changed),
            )
            self.request_reload()

    # --- Post-update maintenance ---

    async def _run_post_update_tasks(self, snapshot: SpanPanelSnapshot) -> None:
        """Run maintenance tasks after a snapshot update.

        Called from both the polling path (_async_update_data) and the streaming
        path (_on_snapshot_push). The HA DataUpdateCoordinator resets its fallback
        poll timer on every async_set_updated_data() call, so during active MQTT
        streaming the polling path effectively never fires. This shared method
        ensures reload requests are processed regardless of transport mode.
        """
        # Schema validation: at most once SUCCESSFULLY, retried only while the
        # answer is still unknown. The guard is set inside `_run_schema_validation`
        # for that reason — setting it here disabled the feature for the life of
        # the entry whenever the very first pass landed in the metadata-not-ready
        # window, which an ordinary reconnect opens.
        if not self._schema_validated:
            self._run_schema_validation()

        # Fire persistent notification for any energy dips detected this cycle
        await self._fire_dip_notification()

        # Delegate snapshot to current monitor if enabled
        if self.current_monitor is not None:
            self.current_monitor.process_snapshot(snapshot)

        # Handle reload request if one was made (e.g., name sync, capability or structure change)
        if self._reload_requested:
            self._reload_requested = False
            self._async_schedule_reload()

        # A sub-device's identity published after setup's snapshot reaches its
        # card now rather than at the next reload; see `sub_device_identity`.
        # After the reload is scheduled, so nothing here can keep a snapshot
        # from getting the reload it asked for.
        async_follow_sub_device_identity(self.hass, self.config_entry, snapshot)

    def _reconcile_package_ratings(self, snapshot: SpanPanelSnapshot) -> None:
        """Judge the stored package ratings against a snapshot, before anything reads it.

        The manager reads the field metadata only while the service rating
        declaration is still unknown, so the read is handed over rather than
        made: once known, a snapshot costs no schema walk.
        """
        self.package_rating_manager.reconcile(snapshot, self._field_metadata)

    def _field_metadata(self) -> Mapping[str, FieldMetadata] | None:
        """Return the client's field metadata, None while it rebuilds."""
        return self._client.field_metadata

    # --- Data update ---

    async def _async_update_data(self) -> SpanPanelSnapshot:
        """Fetch data from the panel client.

        A snapshot that carries, by new device ids, circuits this entry holds
        under old ones is not read, and the entry is rebuilt
        (`_device_ids_changed`); the data already held is returned, as the
        offline branch returns it, so the entities keep their last values for
        the seconds the reload takes. So is one published before the panel loaded its
        totals (`_totals_not_loaded`).
        """
        try:
            # Performance timing
            cycle_start = _epoch_time()
            self._last_tick_epoch = cycle_start

            fetch_start = _epoch_time()
            snapshot = await self._client.get_snapshot()
            fetch_duration = _epoch_time() - fetch_start

            if self._device_ids_changed(snapshot) or self._totals_not_loaded(snapshot):
                return self.data

            cycle_total = _epoch_time() - cycle_start
            _LOGGER.debug(
                "SPAN Panel update cycle completed - Total: %.3fs | Fetch: %.3fs",
                cycle_total,
                fetch_duration,
            )

            self._mark_panel_online()

            # Check for new hardware capabilities (BESS, PV, power-flows)
            self._check_capability_change(snapshot)

            # Check whether the panel's device tree changed: a device added or
            # removed, or a declaration changed.
            self._check_structure_change(snapshot)

            # Check whether the panel changed which circuits it will let a user
            # operate. Both transports run it: the fallback poll is the only
            # path a panel with no live MQTT stream has.
            self._check_settability_change(snapshot)

            self._reconcile_package_ratings(snapshot)

            await self._run_post_update_tasks(snapshot)

        except SpanPanelCAChangedError as err:
            # Not an outage, and must not be marked as one. The offline branch
            # below keeps serving the last snapshot so a brief broker drop does
            # not blank the dashboard, which is right for a transport that will
            # come back and wrong for one that has stopped for good: it would
            # leave every entity showing a plausible value read before the pin
            # broke. Marking it offline used to do exactly that -- `available`
            # returns True on the offline shortcut, ahead of `UpdateFailed`, so
            # the sensors stayed available and the POWER ones read 0 W.
            #
            # Nothing is retried or torn down here. The library refuses to
            # reconnect, the Repair is raised from the fatal-error channel in
            # `async_setup_entry`, and re-pinning requires a person.
            self._mark_transport_dead(err)
            raise UpdateFailed(str(err)) from err

        except SpanPanelAuthError as err:
            raise ConfigEntryAuthFailed from err

        except ConfigEntryAuthFailed:
            raise

        except SpanPanelStaleDataError as err:
            # Expected offline path — the library signals the client
            # isn't live. Same handling as other offline errors.
            self._mark_panel_offline(err)
            if self.data is not None:
                return self.data
            raise

        except Exception as err:
            # Unexpected error — log the transition but keep the
            # coordinator ticking on last-known data for grace-period logic.
            # On first refresh (self.data is None), re-raise so
            # async_config_entry_first_refresh surfaces the error properly.
            self._mark_panel_offline(err)
            if self.data is not None:
                return self.data
            raise
        else:
            return snapshot
