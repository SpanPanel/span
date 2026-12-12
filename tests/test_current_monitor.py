"""Tests for the CurrentMonitor class."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.span_panel.const import (
    DEFAULT_CONTINUOUS_THRESHOLD_PCT,
    DEFAULT_COOLDOWN_DURATION_M,
    DEFAULT_SPIKE_THRESHOLD_PCT,
    DEFAULT_WINDOW_DURATION_M,
    DOMAIN,
    EVENT_CURRENT_ALERT,
)
from homeassistant.core import CoreState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.span_panel.alert_dispatcher import format_notification
from custom_components.span_panel.package_rating_manager import PackageRatingManager
from custom_components.span_panel.current_monitor import CurrentMonitor
from custom_components.span_panel.curation import CurationOverlay
from custom_components.span_panel.options import (
    CONTINUOUS_THRESHOLD_PCT,
    COOLDOWN_DURATION_M,
    NOTIFY_TARGETS,
    SPIKE_THRESHOLD_PCT,
    WINDOW_DURATION_M,
)
from custom_components.span_panel.runtime import SpanPanelRuntimeData
from custom_components.span_panel.services import _async_register_monitoring_services
from span_panel_api import SpanPanelSnapshot
from tests.factories import SpanCircuitSnapshotFactory, SpanPanelSnapshotFactory, bess_binding_for, pv_binding_for

# A monitor saves its overrides through Core's own `Store`, which reaches the
# disk through `hass.async_add_executor_job`, and a mock `hass` from `_make_hass`
# cannot run one. The harness's in-memory storage stands in for the disk, so a
# test that changes an override need not take a `hass` of its own.
pytestmark = pytest.mark.usefixtures("hass_storage")


def _make_options(**overrides):
    """Create options dict with monitoring enabled and defaults."""
    opts = {
        CONTINUOUS_THRESHOLD_PCT: DEFAULT_CONTINUOUS_THRESHOLD_PCT,
        SPIKE_THRESHOLD_PCT: DEFAULT_SPIKE_THRESHOLD_PCT,
        WINDOW_DURATION_M: DEFAULT_WINDOW_DURATION_M,
        COOLDOWN_DURATION_M: DEFAULT_COOLDOWN_DURATION_M,
        NOTIFY_TARGETS: "event_bus",
    }
    opts.update(overrides)
    return opts


def _make_monitor(hass, options=None, entry_id="test_entry"):
    """Create a CurrentMonitor with mocked hass and entry, built holding a panel with no circuits.

    So a test's circuits reach the monitor with its first `process_snapshot`.
    """
    if options is None:
        options = _make_options()
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.options = options
    return CurrentMonitor(
        hass, entry, PackageRatingManager(hass, entry), SpanPanelSnapshotFactory.create()
    )


def _run_coro(coro):
    """Run a coroutine synchronously so async_create_task records inner calls.

    When an event loop is already running (async tests) the coroutine is
    scheduled as an eager task so it is consumed immediately and never
    triggers an "unawaited coroutine" warning.
    """
    if not asyncio.iscoroutine(coro):
        return coro
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        return loop.create_task(coro)
    new_loop = asyncio.new_event_loop()
    try:
        return new_loop.run_until_complete(coro)
    finally:
        new_loop.close()


def _make_hass():
    """Create a minimal mock hass object."""
    hass = MagicMock()
    hass.state = CoreState.running
    hass.bus = MagicMock()
    hass.bus.async_fire = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=None)
    hass.async_create_task = MagicMock(side_effect=_run_coro)
    # Its device registry holds no device, as before a panel's entities register
    # theirs, so an alert names each circuit by the name its device will be given.
    dr.async_get(hass).async_get_child_device_by_identifier.return_value = None
    return hass


class TestSpikeDetection:
    """Tests for instantaneous spike threshold detection."""

    def test_spike_fires_when_current_meets_threshold(self):
        """A reading at exactly the breaker rating triggers a spike."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1",
            name="Kitchen",
            current_a=20.0,
            breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit},
            main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1").last_spike_alert is not None

    def test_spike_does_not_fire_below_threshold(self):
        """A reading below the threshold does not trigger a spike."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1",
            name="Kitchen",
            current_a=19.9,
            breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit},
            main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1").last_spike_alert is None

    def test_spike_uses_absolute_value_for_pv(self):
        """Negative current (PV backfeed) is checked by absolute value."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="15",
            name="Solar",
            current_a=-30.0,
            breaker_rating_a=30.0,
            device_type="pv",
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"15": circuit},
            main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("15").last_spike_alert is not None

    def test_spike_skips_circuit_with_none_current(self):
        """Circuits without current_a (non-V2) are skipped."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1",
            name="Kitchen",
            current_a=None,
            breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit},
            main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1") is None

    def test_spike_skips_circuit_with_none_rating(self):
        """Circuits without breaker_rating_a are skipped."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1",
            name="Kitchen",
            current_a=20.0,
            breaker_rating_a=None,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit},
            main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1") is None


class TestContinuousOverloadDetection:
    """Tests for sustained overload window tracking."""

    def test_continuous_window_starts_when_over_threshold(self):
        """Over-threshold reading starts the window timer."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{CONTINUOUS_THRESHOLD_PCT: 80}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1",
            name="Kitchen",
            current_a=16.1,  # 80.5% of 20A
            breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit},
            main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        state = monitor.get_circuit_state("1")
        assert state.over_threshold_since is not None

    def test_continuous_window_resets_when_below_threshold(self):
        """Dropping below threshold resets the window."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{CONTINUOUS_THRESHOLD_PCT: 80}
        ))
        # First reading: over threshold
        circuit_over = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=17.0, breaker_rating_a=20.0,
        )
        snapshot_over = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit_over}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot_over)
        assert monitor.get_circuit_state("1").over_threshold_since is not None

        # Second reading: below threshold
        circuit_under = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=15.0, breaker_rating_a=20.0,
        )
        snapshot_under = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit_under}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot_under)
        assert monitor.get_circuit_state("1").over_threshold_since is None

    def test_continuous_alert_fires_after_window_duration(self):
        """Alert fires when over threshold for the full window duration."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{CONTINUOUS_THRESHOLD_PCT: 80, WINDOW_DURATION_M: 15}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=17.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )

        # First snapshot sets the window start
        monitor.process_snapshot(snapshot)
        state = monitor.get_circuit_state("1")
        assert state.last_continuous_alert is None

        # Simulate time passing beyond window duration
        state.over_threshold_since = datetime.now(UTC) - timedelta(minutes=16)
        monitor.process_snapshot(snapshot)
        state = monitor.get_circuit_state("1")
        assert state.last_continuous_alert is not None

    def test_continuous_alert_does_not_fire_before_window(self):
        """Alert does not fire before the window duration elapses."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{CONTINUOUS_THRESHOLD_PCT: 80, WINDOW_DURATION_M: 15}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=17.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        # Immediately process again — window just started
        monitor.process_snapshot(snapshot)
        state = monitor.get_circuit_state("1")
        assert state.last_continuous_alert is None


class TestCooldown:
    """Tests for alert cooldown behavior."""

    def test_spike_suppressed_during_cooldown(self):
        """Second spike within cooldown is suppressed."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100, COOLDOWN_DURATION_M: 15}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )

        monitor.process_snapshot(snapshot)
        first_alert_time = monitor.get_circuit_state("1").last_spike_alert

        # Reset the hass.bus mock to track new calls
        hass.bus.async_fire.reset_mock()

        # Process again immediately — should be suppressed
        monitor.process_snapshot(snapshot)
        hass.bus.async_fire.assert_not_called()
        # Alert timestamp unchanged
        assert monitor.get_circuit_state("1").last_spike_alert == first_alert_time

    def test_spike_fires_again_after_cooldown(self):
        """Spike fires again after cooldown elapses."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100, COOLDOWN_DURATION_M: 15}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )

        monitor.process_snapshot(snapshot)
        # Push the alert timestamp back beyond cooldown
        state = monitor.get_circuit_state("1")
        old_alert_time = datetime.now(UTC) - timedelta(minutes=16)
        state.last_spike_alert = old_alert_time

        hass.bus.async_fire.reset_mock()
        monitor.process_snapshot(snapshot)
        # Should have fired again — new timestamp is strictly later than the backdated one
        assert monitor.get_circuit_state("1").last_spike_alert > old_alert_time


class TestMainsMonitoring:
    """Tests for panel mains leg monitoring."""

    def test_mains_spike_detected_on_upstream_l1(self):
        """Upstream L1 current exceeding main breaker rating fires spike."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=200,
            upstream_l1_current_a=200.0,
            upstream_l2_current_a=100.0,
        )
        monitor.process_snapshot(snapshot)
        state = monitor.get_mains_state("upstream_l1")
        assert state is not None
        assert state.last_spike_alert is not None

    def test_mains_skipped_when_no_breaker_rating(self):
        """Mains monitoring skipped when main_breaker_rating_a is None."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=None,
            upstream_l1_current_a=200.0,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_mains_state("upstream_l1") is None

    def test_mains_skipped_when_leg_current_is_none(self):
        """Individual mains leg skipped when its current reading is None."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=200,
            upstream_l1_current_a=None,
            upstream_l2_current_a=100.0,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_mains_state("upstream_l1") is None
        assert monitor.get_mains_state("upstream_l2") is not None

    def test_mains_continuous_overload_on_single_leg(self):
        """Continuous overload fires on one leg while other stays normal."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{CONTINUOUS_THRESHOLD_PCT: 80, WINDOW_DURATION_M: 15}
        ))
        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=200,
            upstream_l1_current_a=170.0,  # 85% — over threshold
            upstream_l2_current_a=100.0,  # 50% — under threshold
        )
        monitor.process_snapshot(snapshot)

        l1_state = monitor.get_mains_state("upstream_l1")
        l2_state = monitor.get_mains_state("upstream_l2")
        assert l1_state.over_threshold_since is not None
        assert l2_state.over_threshold_since is None


class TestPerCircuitOverrides:
    """Tests for per-circuit threshold overrides."""

    def test_circuit_override_takes_precedence(self):
        """Per-circuit override threshold used instead of global."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        # Override circuit 1 to spike at 90%
        monitor.set_circuit_override("1", {SPIKE_THRESHOLD_PCT: 90})

        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=18.0,  # 90% of 20A — hits override threshold
            breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1").last_spike_alert is not None

    def test_circuit_override_disabled_skips_monitoring(self):
        """Per-circuit monitoring_enabled=False skips that circuit."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.set_circuit_override("1", {"monitoring_enabled": False})

        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Well Pump",
            current_a=25.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1") is None

    def test_clear_override_reverts_to_global(self):
        """Clearing an override reverts to global defaults."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        monitor.set_circuit_override("1", {SPIKE_THRESHOLD_PCT: 50})
        monitor.clear_circuit_override("1")

        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=19.0,  # 95% — under global 100% threshold
            breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("1").last_spike_alert is None


@contextmanager
def _registry_holding(
    unique_id: str | None, config_entry_id: str = "panel_a"
) -> Iterator[None]:
    """Patch the entity registry to answer every lookup with one of this integration's entities.

    `None` is an id no entity has: a raw circuit id or leg name. Both the
    services, which choose the panel from the entity's own entry, and the
    monitor, which reads the entity's unique id, see the same registry.
    """
    registry = MagicMock()
    registry.async_get.return_value = (
        None
        if unique_id is None
        else MagicMock(unique_id=unique_id, platform=DOMAIN, config_entry_id=config_entry_id)
    )
    with (
        patch("custom_components.span_panel.current_monitor.er.async_get", return_value=registry),
        patch("custom_components.span_panel.services.er.async_get", return_value=registry),
    ):
        yield


_SERVICE = "span_panel.set_circuit_threshold"


def _panel_of(*circuit_ids: str) -> SpanPanelSnapshot:
    """Return a panel holding these circuits and nothing else of note."""
    return SpanPanelSnapshotFactory.create(
        circuits={cid: SpanCircuitSnapshotFactory.create(circuit_id=cid) for cid in circuit_ids}
    )


class TestCircuitEntityResolution:
    """A threshold set through a circuit's entity lands on the circuit the panel names."""

    def test_an_override_for_one_of_two_prefixed_ids_applies_to_that_circuit_only(self):
        """`c-1` is a prefix of `c-12`, and an override for `c-12` never reaches `c-1`."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(**{SPIKE_THRESHOLD_PCT: 100}))
        circuits = {
            cid: SpanCircuitSnapshotFactory.create(
                circuit_id=cid,
                name=cid,
                current_a=18.0,  # 90% of 20A — under the global threshold
                breaker_rating_a=20.0,
            )
            for cid in ("c-1", "c-12")
        }
        snapshot = SpanPanelSnapshotFactory.create(circuits=circuits, main_breaker_rating_a=200)
        monitor.process_snapshot(snapshot)

        with _registry_holding("span_nt-0000-test1_c-12_current"):
            circuit_id = monitor.resolve_entity_to_circuit_id(
                "sensor.c_12_current", snapshot, service=_SERVICE
            )
        assert circuit_id == "c-12"

        monitor.set_circuit_override(circuit_id, {SPIKE_THRESHOLD_PCT: 90})
        monitor.process_snapshot(snapshot)

        assert monitor.get_circuit_state("c-12").last_spike_alert is not None
        assert monitor.get_circuit_state("c-1").last_spike_alert is None

    def test_an_opaque_id_resolves_to_its_circuit(self):
        """A circuit id is not required to be 32 hex characters."""
        hass = _make_hass()
        monitor = _make_monitor(hass)

        with _registry_holding("span_nt-0000-test1_b-7_power"):
            assert (
                monitor.resolve_entity_to_circuit_id(
                    "sensor.b_7_power", _panel_of("b-7"), service=_SERVICE
                )
                == "b-7"
            )

    def test_with_no_known_ids_the_input_is_taken_as_a_circuit_id(self):
        """Nothing is guessed from the shape of the unique id."""
        hass = _make_hass()
        monitor = _make_monitor(hass)

        with _registry_holding("span_nt-0000-test1_0123456789abcdef0123456789abcdef_power"):
            assert monitor.resolve_entity_to_circuit_id(
                "sensor.kitchen_power", _panel_of(), service=_SERVICE
            ) == "sensor.kitchen_power"

    def test_a_departed_circuit_with_an_override_still_resolves(self):
        """An orphaned entity reaches the override stored for its circuit, so it can be cleared."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.set_circuit_override("b-7", {SPIKE_THRESHOLD_PCT: 90})

        with _registry_holding("span_nt-0000-test1_b-7_power"):
            circuit_id = monitor.resolve_entity_to_circuit_id(
                "sensor.b_7_power", _panel_of("c-1"), service=_SERVICE
            )
        assert circuit_id == "b-7"

        monitor.clear_circuit_override(circuit_id)
        assert "b-7" not in monitor._circuit_overrides

    def test_another_integrations_entity_is_not_matched(self):
        """A foreign unique_id with a segment equal to a circuit id names no circuit."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        registry = MagicMock()
        registry.async_get.return_value = MagicMock(
            unique_id="x_c-1_y", platform="template", config_entry_id=None
        )

        with patch(
            "custom_components.span_panel.current_monitor.er.async_get", return_value=registry
        ):
            assert monitor.resolve_entity_to_circuit_id(
                "sensor.some_template", _panel_of("c-1"), service=_SERVICE
            ) == "sensor.some_template"


def _monitoring_handlers(hass: MagicMock) -> dict[str, Any]:
    """Register the monitoring services on a mock hass and return the handlers by name.

    The handlers themselves: the writes' administrator check is Core's wrapper,
    which a mock hass cannot run, and `test_service_admin_rule` covers it.
    """
    handlers: dict[str, Any] = {}

    def _register(_domain: str, service: str, handler: Any, **_kwargs: Any) -> None:
        handlers[service] = handler

    def _register_admin(_hass: object, domain: str, service: str, handler: Any, **kwargs: Any) -> None:
        _register(domain, service, handler, **kwargs)

    hass.services.async_register = MagicMock(side_effect=_register)
    with patch(
        "custom_components.span_panel.services.async_register_admin_service",
        side_effect=_register_admin,
    ):
        _async_register_monitoring_services(hass)
    return handlers


def _panel_with_a_fresh_monitor(
    hass: MagicMock, entry_id: str, *circuit_ids: str
) -> tuple[MagicMock, CurrentMonitor, SpanPanelSnapshot]:
    """Return a loaded panel's entry and monitor as setup leaves them: holding, not judging.

    The coordinator holds the first refresh's snapshot, which is what a
    threshold service resolves against and what the monitor was built holding;
    the monitor judges a snapshot first on the next push. Every circuit and the
    upstream L1 leg draw 90% of their rating, under the global spike threshold
    of 100% and at an override of 90%.
    """
    snapshot = SpanPanelSnapshotFactory.create(
        circuits={
            cid: SpanCircuitSnapshotFactory.create(
                circuit_id=cid,
                name=cid,
                current_a=18.0,
                breaker_rating_a=20.0,
            )
            for cid in circuit_ids
        },
        main_breaker_rating_a=200,
        upstream_l1_current_a=180.0,
    )
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.options = _make_options(**{SPIKE_THRESHOLD_PCT: 100})
    ratings = PackageRatingManager(hass, entry)
    monitor = CurrentMonitor(hass, entry, ratings, snapshot)
    coordinator = MagicMock()
    coordinator.data = snapshot
    coordinator.package_rating_manager = ratings
    coordinator.current_monitor = monitor
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=f"{entry_id}-device",
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(snapshot),
        bess_binding=bess_binding_for(snapshot),
        setup_snapshot=snapshot,
    )
    return entry, monitor, snapshot


def _loaded(hass: MagicMock, *entries: MagicMock) -> None:
    """Make these the loaded entries, in this order: the first is the old default panel.

    They are the SPAN Panel entries Home Assistant holds too, so a call naming
    one finds it, and a call naming any other id names no panel.
    """
    for entry in entries:
        entry.domain = DOMAIN
    by_id = {entry.entry_id: entry for entry in entries}
    hass.config_entries.async_loaded_entries = MagicMock(return_value=list(entries))
    hass.config_entries.async_get_entry = MagicMock(side_effect=by_id.get)


def _call(**data: Any) -> MagicMock:
    call = MagicMock()
    call.data = data
    return call


class TestThresholdServicesBeforeTheFirstPush:
    """Before the first judgement after setup, a threshold still lands on its circuit."""

    async def test_a_threshold_set_before_the_first_push_applies_to_its_circuit(self):
        hass = _make_hass()
        entry, monitor, snapshot = _panel_with_a_fresh_monitor(hass, "panel_a", "c-1", "c-12")
        _loaded(hass, entry)
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test1_c-12_current"):
            await handlers["set_circuit_threshold"](
                _call(circuit_id="sensor.c_12_current", **{SPIKE_THRESHOLD_PCT: 90})
            )

        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("c-12").last_spike_alert is not None
        assert monitor.get_circuit_state("c-1").last_spike_alert is None

    async def test_a_threshold_cleared_before_the_first_push_is_cleared(self):
        hass = _make_hass()
        entry, monitor, snapshot = _panel_with_a_fresh_monitor(hass, "panel_a", "c-1", "c-12")
        _loaded(hass, entry)
        monitor.set_circuit_override("c-12", {SPIKE_THRESHOLD_PCT: 90})
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test1_c-12_current"):
            await handlers["clear_circuit_threshold"](_call(circuit_id="sensor.c_12_current"))

        monitor.process_snapshot(snapshot)
        assert monitor.get_circuit_state("c-12").last_spike_alert is None

    async def test_the_override_of_a_circuit_that_left_the_panel_is_cleared(self):
        """Its orphaned entity still names it, though the coordinator no longer publishes it."""
        hass = _make_hass()
        entry, monitor, _snapshot = _panel_with_a_fresh_monitor(hass, "panel_a", "c-1")
        _loaded(hass, entry)
        monitor.set_circuit_override("gone", {SPIKE_THRESHOLD_PCT: 90})
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test1_gone_current"):
            await handlers["clear_circuit_threshold"](_call(circuit_id="sensor.gone_current"))

        assert "gone" not in monitor._circuit_overrides

    async def test_an_entity_whose_panel_is_not_loaded_says_so(self):
        """Not that monitoring is off: nothing about monitoring was read.

        Said as every monitoring service says it, which the card waits on.
        """
        hass = _make_hass()
        entry, _monitor, _snapshot = _panel_with_a_fresh_monitor(hass, "panel_a", "c-1")
        _loaded(hass, entry)
        handlers = _monitoring_handlers(hass)

        with (
            _registry_holding("span_nt-0000-test2_c-1_current", config_entry_id="panel_b"),
            pytest.raises(ServiceValidationError) as raised,
        ):
            await handlers["clear_circuit_threshold"](_call(circuit_id="sensor.b_c_1_current"))

        assert raised.value.translation_key == "monitoring_panel_not_loaded"


def _drawing(current_a: float) -> SpanPanelSnapshot:
    """A panel whose one 20 A circuit draws `current_a`."""
    return SpanPanelSnapshotFactory.create(
        circuits={
            "c-1": SpanCircuitSnapshotFactory.create(
                circuit_id="c-1", name="c-1", current_a=current_a, breaker_rating_a=20.0
            )
        }
    )


class TestSwitchingMonitoringOn:
    """`set_global_monitoring` with `enabled` starts a monitor and judges the panel at once."""

    async def test_it_judges_the_snapshot_the_coordinator_holds_once_the_store_has_loaded(self):
        """A push that lands while the store loads is the snapshot judged, not the one before it."""
        hass = _make_hass()
        before, pushed = _drawing(5.0), _drawing(40.0)
        entry = MagicMock()
        entry.entry_id = "panel_a"
        entry.options = _make_options()
        coordinator = MagicMock()
        coordinator.data = before
        coordinator.package_rating_manager = PackageRatingManager(hass, entry)
        coordinator.current_monitor = None
        entry.runtime_data = SpanPanelRuntimeData(
            coordinator=coordinator,
            panel_device_id="panel_a-device",
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding_for(before),
            bess_binding=bess_binding_for(before),
            setup_snapshot=before,
        )
        _loaded(hass, entry)
        handlers = _monitoring_handlers(hass)
        start = CurrentMonitor.async_start

        async def start_while_the_panel_pushes(monitor: CurrentMonitor) -> None:
            await start(monitor)
            coordinator.data = pushed

        with patch.object(CurrentMonitor, "async_start", start_while_the_panel_pushes):
            await handlers["set_global_monitoring"](_call(enabled=True))

        state = coordinator.current_monitor.get_circuit_state("c-1")
        assert state is not None and state.last_current_a == 40.0


class TestThresholdServicesChooseTheEntitysOwnPanel:
    """With two panels, a threshold named by an entity lands on that entity's panel.

    Both panels publish a circuit `c-12`; a circuit id is panel-local, so landing
    on the wrong panel would quietly change the other panel's circuit.
    """

    def _two_panels(
        self, hass: MagicMock
    ) -> tuple[CurrentMonitor, CurrentMonitor, SpanPanelSnapshot, SpanPanelSnapshot]:
        entry_a, monitor_a, snapshot_a = _panel_with_a_fresh_monitor(hass, "panel_a", "c-12")
        entry_b, monitor_b, snapshot_b = _panel_with_a_fresh_monitor(hass, "panel_b", "c-12")
        _loaded(hass, entry_a, entry_b)
        return monitor_a, monitor_b, snapshot_a, snapshot_b

    async def test_an_automations_call_without_an_entry_lands_on_the_entitys_panel(self):
        hass = _make_hass()
        monitor_a, monitor_b, snapshot_a, snapshot_b = self._two_panels(hass)
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test2_c-12_current", config_entry_id="panel_b"):
            await handlers["set_circuit_threshold"](
                _call(circuit_id="sensor.b_c_12_current", **{SPIKE_THRESHOLD_PCT: 90})
            )

        monitor_a.process_snapshot(snapshot_a)
        monitor_b.process_snapshot(snapshot_b)
        assert monitor_b.get_circuit_state("c-12").last_spike_alert is not None
        assert monitor_a.get_circuit_state("c-12").last_spike_alert is None

    async def test_the_cards_call_naming_the_entitys_own_panel_is_unchanged(self):
        hass = _make_hass()
        monitor_a, monitor_b, snapshot_a, snapshot_b = self._two_panels(hass)
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test2_c-12_current", config_entry_id="panel_b"):
            await handlers["set_circuit_threshold"](
                _call(
                    circuit_id="sensor.b_c_12_current",
                    config_entry_id="panel_b",
                    **{SPIKE_THRESHOLD_PCT: 90},
                )
            )

        monitor_a.process_snapshot(snapshot_a)
        monitor_b.process_snapshot(snapshot_b)
        assert monitor_b.get_circuit_state("c-12").last_spike_alert is not None
        assert monitor_a.get_circuit_state("c-12").last_spike_alert is None

    @pytest.mark.parametrize(
        ("service", "target_field"),
        [
            ("set_circuit_threshold", "circuit_id"),
            ("clear_circuit_threshold", "circuit_id"),
            ("set_mains_threshold", "leg"),
            ("clear_mains_threshold", "leg"),
        ],
    )
    async def test_an_entry_that_is_not_the_entitys_panel_is_refused(
        self, service: str, target_field: str
    ):
        hass = _make_hass()
        monitor_a, monitor_b, snapshot_a, snapshot_b = self._two_panels(hass)
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test2_c-12_current", config_entry_id="panel_b"):
            with pytest.raises(ServiceValidationError) as raised:
                await handlers[service](
                    _call(**{target_field: "sensor.b_c_12_current", "config_entry_id": "panel_a"})
                )

        assert raised.value.translation_key == "monitoring_entity_on_another_panel"
        monitor_a.process_snapshot(snapshot_a)
        monitor_b.process_snapshot(snapshot_b)
        for monitor in (monitor_a, monitor_b):
            assert monitor.get_circuit_state("c-12").last_spike_alert is None
            assert monitor.get_mains_state("upstream_l1").last_spike_alert is None

    async def test_a_mains_threshold_without_an_entry_lands_on_the_entitys_panel(self):
        hass = _make_hass()
        monitor_a, monitor_b, snapshot_a, snapshot_b = self._two_panels(hass)
        handlers = _monitoring_handlers(hass)

        with _registry_holding("span_nt-0000-test2_upstream_l1_current", config_entry_id="panel_b"):
            await handlers["set_mains_threshold"](
                _call(leg="sensor.b_upstream_l1_current", **{SPIKE_THRESHOLD_PCT: 90})
            )

        monitor_a.process_snapshot(snapshot_a)
        monitor_b.process_snapshot(snapshot_b)
        assert monitor_b.get_mains_state("upstream_l1").last_spike_alert is not None
        assert monitor_a.get_mains_state("upstream_l1").last_spike_alert is None

    async def test_a_raw_circuit_id_goes_to_the_panel_the_call_names(self):
        """A raw id belongs to no entity, so the call's entry chooses the panel, as before."""
        hass = _make_hass()
        monitor_a, monitor_b, snapshot_a, snapshot_b = self._two_panels(hass)
        handlers = _monitoring_handlers(hass)

        with _registry_holding(None):
            await handlers["set_circuit_threshold"](
                _call(circuit_id="c-12", config_entry_id="panel_b", **{SPIKE_THRESHOLD_PCT: 90})
            )

        monitor_a.process_snapshot(snapshot_a)
        monitor_b.process_snapshot(snapshot_b)
        assert monitor_b.get_circuit_state("c-12").last_spike_alert is not None
        assert monitor_a.get_circuit_state("c-12").last_spike_alert is None


class TestPerMainsOverrides:
    """Tests for per-mains-leg threshold overrides."""

    def test_mains_override_takes_precedence(self):
        """Per-leg override threshold used instead of global."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        monitor.set_mains_override("upstream_l1", {SPIKE_THRESHOLD_PCT: 90})

        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=200,
            upstream_l1_current_a=180.0,  # 90% — hits override threshold
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_mains_state("upstream_l1").last_spike_alert is not None

    def test_mains_override_disabled_skips_leg(self):
        """Per-leg monitoring_enabled=False skips that leg."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.set_mains_override("upstream_l1", {"monitoring_enabled": False})

        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=200,
            upstream_l1_current_a=250.0,
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_mains_state("upstream_l1") is None

    def test_clear_mains_override_reverts_to_global(self):
        """Clearing a mains override reverts to global defaults."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{SPIKE_THRESHOLD_PCT: 100}
        ))
        monitor.set_mains_override("upstream_l1", {SPIKE_THRESHOLD_PCT: 50})
        monitor.clear_mains_override("upstream_l1")

        snapshot = SpanPanelSnapshotFactory.create(
            main_breaker_rating_a=200,
            upstream_l1_current_a=190.0,  # 95% — under global 100%
        )
        monitor.process_snapshot(snapshot)
        assert monitor.get_mains_state("upstream_l1").last_spike_alert is None


class TestStoragePersistence:
    """Tests for persisting overrides to HA storage."""

    @pytest.mark.asyncio
    async def test_save_and_load_circuit_overrides(self):
        """Circuit overrides survive save/load cycle."""
        hass = _make_hass()
        store_data = {}

        async def mock_save(data):
            store_data["saved"] = data

        async def mock_load():
            return store_data.get("saved")

        monitor = _make_monitor(hass)
        monitor._store = MagicMock()
        monitor._store.async_save = AsyncMock(side_effect=mock_save)
        monitor._store.async_load = AsyncMock(side_effect=mock_load)

        monitor.set_circuit_override("1", {SPIKE_THRESHOLD_PCT: 90})
        monitor.set_mains_override("upstream_l1", {SPIKE_THRESHOLD_PCT: 85})
        await monitor.async_save_overrides()

        # Create a new monitor and load
        monitor2 = _make_monitor(hass)
        monitor2._store = MagicMock()
        monitor2._store.async_load = AsyncMock(side_effect=mock_load)
        await monitor2.async_load_overrides()

        assert monitor2._circuit_overrides["1"][SPIKE_THRESHOLD_PCT] == 90
        assert monitor2._mains_overrides["upstream_l1"][SPIKE_THRESHOLD_PCT] == 85

    @pytest.mark.asyncio
    async def test_load_handles_no_existing_data(self):
        """Loading with no stored data leaves overrides empty."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor._store = MagicMock()
        monitor._store.async_load = AsyncMock(return_value=None)
        await monitor.async_load_overrides()
        assert monitor._circuit_overrides == {}
        assert monitor._mains_overrides == {}


class TestNotificationDispatch:
    """Tests for alert notification through all channels."""

    def test_spike_fires_event_bus(self):
        """Spike alert fires event on the HA event bus."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(**{NOTIFY_TARGETS: "event_bus"}))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            serial_number="ABC123",
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)

        hass.bus.async_fire.assert_called_once()
        call_args = hass.bus.async_fire.call_args
        assert call_args[0][0] == EVENT_CURRENT_ALERT
        event_data = call_args[0][1]
        assert event_data["alert_type"] == "spike"
        assert event_data["alert_id"] == "1"
        assert event_data["alert_name"] == "Kitchen"
        assert event_data["current_a"] == 20.0
        assert event_data["breaker_rating_a"] == 20.0
        assert event_data["monitoring_rating_a"] == 20.0
        assert event_data["monitoring_rating_user_set"] is False
        assert event_data["utilization_pct"] == 100.0
        assert event_data["panel_serial"] == "ABC123"

    def test_spike_does_not_fire_event_when_disabled(self):
        """No event fired when event_bus target is not in notify_targets."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(**{NOTIFY_TARGETS: ""}))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        hass.bus.async_fire.assert_not_called()

    def test_spike_calls_notify_service(self):
        """Spike alert calls configured notify service targets."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(
            **{NOTIFY_TARGETS: "notify.mobile_app_phone"}
        ))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)

        # Should have called the notify service for the target
        notify_calls = [
            c for c in hass.services.async_call.call_args_list
            if c[0][0] == "notify"
        ]
        assert len(notify_calls) == 1

    def test_no_notifications_during_startup(self):
        """Service calls are suppressed when HA is still starting."""
        hass = _make_hass()
        hass.state = CoreState.starting
        monitor = _make_monitor(hass, _make_options())
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)

        hass.services.async_call.assert_not_called()
        # Event bus should still fire
        hass.bus.async_fire.assert_called()

    def test_notification_message_format_spike(self):
        """Spike notification message includes current and rating."""
        title, message = format_notification(
            alert_type="spike",
            alert_name="Kitchen",
            entity_id="sensor.kitchen_current",
            current_a=22.1,
            monitoring_rating_a=20.0,
            threshold_pct=100,
            utilization_pct=110.5,
            window_duration_s=None,
            title_template="SPAN: {name} {alert_type}",
            message_template="{name} at {current_a}A ({utilization_pct}% of {breaker_rating_a}A rating)",
        )
        assert title == "SPAN: Kitchen spike"
        assert "22.1A" in message
        assert "110.5%" in message
        assert "20A" in message

    def test_notification_message_format_continuous(self):
        """Continuous notification message includes window duration."""
        title, message = format_notification(
            alert_type="continuous_overload",
            alert_name="Kitchen",
            entity_id="sensor.kitchen_current",
            current_a=18.4,
            monitoring_rating_a=20.0,
            threshold_pct=80,
            utilization_pct=92.0,
            window_duration_s=900,
            title_template="SPAN: {name} {alert_type}",
            message_template=(
                "{name} drawing {current_a}A ({utilization_pct}% of {breaker_rating_a}A rating) "
                "— continuous threshold of {threshold_pct}% exceeded over {window_m} min"
            ),
        )
        assert title == "SPAN: Kitchen continuous_overload"
        assert "18.4A" in message
        assert "92.0%" in message
        assert "80%" in message
        assert "15 min" in message

    def test_notification_custom_template_with_entity_id(self):
        """Custom templates produce expected output with entity_id placeholder."""
        title, message = format_notification(
            alert_type="spike",
            alert_name="Kitchen",
            entity_id="sensor.kitchen_current",
            current_a=22.1,
            monitoring_rating_a=20.0,
            threshold_pct=100,
            utilization_pct=110.5,
            window_duration_s=None,
            title_template="Alert: {entity_id}",
            message_template="{entity_id} is at {current_a}A",
        )
        assert title == "Alert: sensor.kitchen_current"
        assert message == "sensor.kitchen_current is at 22.1A"

    def test_notification_invalid_template_falls_back(self):
        """Invalid template placeholders fall back to defaults."""
        title, message = format_notification(
            alert_type="spike",
            alert_name="Kitchen",
            entity_id="sensor.kitchen_current",
            current_a=22.1,
            monitoring_rating_a=20.0,
            threshold_pct=100,
            utilization_pct=110.5,
            window_duration_s=None,
            title_template="{nonexistent_var}",
            message_template="{also_bad}",
        )
        assert "Kitchen" in title
        assert "22.1A" in message


class TestGlobalSettingsStorage:
    """Tests for global monitoring settings in storage."""

    def test_get_global_settings_returns_defaults_from_entry_options(self):
        """Returns values from entry.options when no stored globals exist."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        settings = monitor.get_global_settings()
        assert settings[CONTINUOUS_THRESHOLD_PCT] == DEFAULT_CONTINUOUS_THRESHOLD_PCT
        assert settings[SPIKE_THRESHOLD_PCT] == DEFAULT_SPIKE_THRESHOLD_PCT
        assert settings[WINDOW_DURATION_M] == DEFAULT_WINDOW_DURATION_M
        assert settings[COOLDOWN_DURATION_M] == DEFAULT_COOLDOWN_DURATION_M

    def test_get_global_settings_from_storage(self):
        """Returns stored values when available, ignoring entry.options."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor._global_settings = {
            CONTINUOUS_THRESHOLD_PCT: 70,
            SPIKE_THRESHOLD_PCT: 90,
        }
        settings = monitor.get_global_settings()
        assert settings[CONTINUOUS_THRESHOLD_PCT] == 70
        assert settings[SPIKE_THRESHOLD_PCT] == 90

    def test_get_global_settings_storage_defaults_missing_keys(self):
        """Stored globals with missing keys fall back to defaults."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor._global_settings = {
            CONTINUOUS_THRESHOLD_PCT: 70,
        }
        settings = monitor.get_global_settings()
        assert settings[CONTINUOUS_THRESHOLD_PCT] == 70
        assert settings[SPIKE_THRESHOLD_PCT] == DEFAULT_SPIKE_THRESHOLD_PCT

    def test_set_global_settings_persists(self):
        """set_global_settings updates internal state."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor.set_global_settings({
            CONTINUOUS_THRESHOLD_PCT: 75,
            SPIKE_THRESHOLD_PCT: 95,
        })
        assert monitor._global_settings[CONTINUOUS_THRESHOLD_PCT] == 75
        assert monitor._global_settings[SPIKE_THRESHOLD_PCT] == 95

    def test_set_global_settings_ignores_unknown_keys(self):
        """Unknown keys are not stored."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor.set_global_settings({"bogus_key": 42})
        assert "bogus_key" not in monitor._global_settings

    def test_set_global_settings_triggers_save(self):
        """set_global_settings schedules a storage save."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor.set_global_settings({CONTINUOUS_THRESHOLD_PCT: 75})
        hass.async_create_task.assert_called()

    def test_circuit_thresholds_use_global_settings(self):
        """Circuit thresholds read from global settings, not entry.options."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor._global_settings = {
            CONTINUOUS_THRESHOLD_PCT: 70,
            SPIKE_THRESHOLD_PCT: 85,
            WINDOW_DURATION_M: 10,
            COOLDOWN_DURATION_M: 20,
        }
        thresholds = monitor._resolve_circuit_thresholds("test_circuit")
        assert thresholds == (70, 85, 10, 20)

    def test_mains_thresholds_use_global_settings(self):
        """Mains thresholds read from global settings, not entry.options."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor._global_settings = {
            CONTINUOUS_THRESHOLD_PCT: 65,
            SPIKE_THRESHOLD_PCT: 88,
            WINDOW_DURATION_M: 12,
            COOLDOWN_DURATION_M: 25,
        }
        thresholds = monitor._resolve_mains_thresholds("upstream_l1")
        assert thresholds == (65, 88, 12, 25)

    def test_dispatch_alert_uses_global_settings(self):
        """Alert dispatch reads notification settings from global settings."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options())
        monitor._global_settings = {
            NOTIFY_TARGETS: "notify.test_target",
        }
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen",
            current_a=20.0, breaker_rating_a=20.0,
        )
        snapshot = SpanPanelSnapshotFactory.create(
            circuits={"1": circuit}, main_breaker_rating_a=200,
        )
        monitor.process_snapshot(snapshot)
        # Event bus should NOT fire because event_bus is not in notify_targets
        hass.bus.async_fire.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_and_load_global_settings(self):
        """Global settings survive save/load cycle."""
        hass = _make_hass()
        store_data: dict[str, Any] = {}

        async def mock_save(data: dict[str, Any]) -> None:
            store_data["saved"] = data

        async def mock_load() -> dict[str, Any] | None:
            return store_data.get("saved")

        monitor = _make_monitor(hass)
        monitor._store = MagicMock()
        monitor._store.async_save = AsyncMock(side_effect=mock_save)
        monitor._store.async_load = AsyncMock(side_effect=mock_load)

        monitor.set_global_settings({
            CONTINUOUS_THRESHOLD_PCT: 70,
            SPIKE_THRESHOLD_PCT: 90,
        })
        await monitor.async_save_overrides()

        # Create a new monitor and load
        monitor2 = _make_monitor(hass)
        monitor2._store = MagicMock()
        monitor2._store.async_load = AsyncMock(side_effect=mock_load)
        await monitor2.async_load_overrides()

        assert monitor2._global_settings[CONTINUOUS_THRESHOLD_PCT] == 70
        assert monitor2._global_settings[SPIKE_THRESHOLD_PCT] == 90

    @pytest.mark.asyncio
    async def test_load_without_global_key_leaves_empty(self):
        """Loading storage without a 'global' key leaves global_settings empty."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor._store = MagicMock()
        monitor._store.async_load = AsyncMock(return_value={
            "circuit_overrides": {},
            "mains_overrides": {},
        })
        await monitor.async_load_overrides()
        assert monitor._global_settings == {}


@pytest.fixture
def _no_registered_entities():
    """Key monitoring status by circuit id and leg name: no entity is registered."""
    registry = MagicMock()
    registry.async_get_entity_id.return_value = None
    with patch(
        "custom_components.span_panel.current_monitor.er.async_get", return_value=registry
    ):
        yield


@pytest.mark.usefixtures("_no_registered_entities")
class TestMonitoringStatusReportsOnlyMeasuredCurrent:
    """A point with no sample reports no current and no utilization, not 0 A and 0 %."""

    def test_a_circuit_without_a_current_reading_reports_none(self):
        """Listed so the tab can show it, but with nothing measured to show."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", name="Kitchen", current_a=None, breaker_rating_a=20.0
        )
        monitor.process_snapshot(
            SpanPanelSnapshotFactory.create(circuits={"1": circuit}, main_breaker_rating_a=200)
        )

        status = monitor.get_monitoring_status()["circuits"]["1"]

        assert status["last_current_a"] is None
        assert status["utilization_pct"] is None
        assert status["breaker_rating_a"] == 20.0

    def test_a_sampled_circuit_reports_its_current(self):
        """A measured zero is still a measurement."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        circuits = {
            "1": SpanCircuitSnapshotFactory.create(
                circuit_id="1", current_a=10.0, breaker_rating_a=20.0
            ),
            "2": SpanCircuitSnapshotFactory.create(
                circuit_id="2", current_a=0.0, breaker_rating_a=20.0
            ),
        }
        monitor.process_snapshot(
            SpanPanelSnapshotFactory.create(circuits=circuits, main_breaker_rating_a=200)
        )

        status = monitor.get_monitoring_status()["circuits"]

        assert status["1"]["last_current_a"] == 10.0
        assert status["1"]["utilization_pct"] == 50.0
        assert status["2"]["last_current_a"] == 0.0
        assert status["2"]["utilization_pct"] == 0.0

    def test_mains_without_a_sampled_leg_reports_none(self):
        """No upstream leg read means no mains current, not an idle main breaker."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.process_snapshot(
            SpanPanelSnapshotFactory.create(
                main_breaker_rating_a=200,
                upstream_l1_current_a=None,
                upstream_l2_current_a=None,
            )
        )

        mains = monitor.get_monitoring_status()["mains"]["upstream_l1"]

        assert mains["last_current_a"] is None
        assert mains["utilization_pct"] is None
        assert mains["breaker_rating_a"] == 200.0

    def test_mains_takes_the_peak_of_the_legs_that_were_sampled(self):
        """One unread leg does not drag the peak down to a fabricated 0 A."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.process_snapshot(
            SpanPanelSnapshotFactory.create(
                main_breaker_rating_a=200,
                upstream_l1_current_a=None,
                upstream_l2_current_a=-50.0,
            )
        )

        mains = monitor.get_monitoring_status()["mains"]["upstream_l1"]

        assert mains["last_current_a"] == 50.0
        assert mains["utilization_pct"] == 25.0

    def test_mains_takes_the_higher_leg_when_both_were_sampled(self):
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.process_snapshot(
            SpanPanelSnapshotFactory.create(
                main_breaker_rating_a=200,
                upstream_l1_current_a=80.0,
                upstream_l2_current_a=60.0,
            )
        )

        mains = monitor.get_monitoring_status()["mains"]["upstream_l1"]

        assert mains["last_current_a"] == 80.0
        assert mains["utilization_pct"] == 40.0

    def test_a_missing_sample_raises_no_alert(self):
        """Threshold checks only ever see a sample; an unread point is skipped."""
        hass = _make_hass()
        monitor = _make_monitor(hass, _make_options(**{SPIKE_THRESHOLD_PCT: 100}))
        circuit = SpanCircuitSnapshotFactory.create(
            circuit_id="1", current_a=None, breaker_rating_a=20.0
        )
        monitor.process_snapshot(
            SpanPanelSnapshotFactory.create(
                circuits={"1": circuit},
                main_breaker_rating_a=200,
                upstream_l1_current_a=None,
                upstream_l2_current_a=None,
            )
        )

        assert monitor.get_circuit_state("1") is None
        assert monitor.get_mains_state("upstream_l1") is None
        hass.bus.async_fire.assert_not_called()


def _over_threshold(current_a: float = 17.0) -> SpanPanelSnapshot:
    """One 20 A circuit over an 80 % continuous threshold, on a 100 A panel."""
    circuit = SpanCircuitSnapshotFactory.create(
        circuit_id="1", name="Kitchen", current_a=current_a, breaker_rating_a=20.0
    )
    return SpanPanelSnapshotFactory.create(
        circuits={"1": circuit},
        main_breaker_rating_a=100,
        upstream_l1_current_a=90.0,
        upstream_l2_current_a=None,
    )


def _windowed_monitor(hass: MagicMock) -> CurrentMonitor:
    """Return a monitor that alerts on a 15 minute window over 80 %, and never on a spike."""
    return _make_monitor(
        hass,
        _make_options(
            **{CONTINUOUS_THRESHOLD_PCT: 80, WINDOW_DURATION_M: 15, SPIKE_THRESHOLD_PCT: 500}
        ),
    )


def _continuous_alerts(hass: MagicMock) -> list[str]:
    """Return the alert types fired on the event bus for continuous overloads."""
    return [
        call.args[1]["alert_type"]
        for call in hass.bus.async_fire.call_args_list
        if call.args[0] == EVENT_CURRENT_ALERT and call.args[1]["alert_type"] != "spike"
    ]


@pytest.mark.usefixtures("_no_registered_entities")
class TestStatusWhileMonitoringIsOff:
    """A point whose monitoring is off reports no judgement; turning it back on resumes it."""

    def test_a_circuit_turned_off_reports_no_utilization_current_or_window(self):
        """Over threshold, then off: the frozen figures are gone, the alert history is kept."""
        hass = _make_hass()
        monitor = _windowed_monitor(hass)
        snapshot = _over_threshold()
        monitor.process_snapshot(snapshot)
        monitor.get_circuit_state("1").over_threshold_since = datetime.now(UTC) - timedelta(
            minutes=16
        )
        monitor.process_snapshot(snapshot)
        before = monitor.get_monitoring_status()["circuits"]["1"]
        assert before["utilization_pct"] == 85.0
        assert before["over_threshold_since"] is not None
        assert before["last_continuous_alert"] is not None

        monitor.set_circuit_override("1", {"monitoring_enabled": False})
        monitor.process_snapshot(snapshot)

        entry = monitor.get_monitoring_status()["circuits"]["1"]
        assert entry["monitoring_enabled"] is False
        assert entry["utilization_pct"] is None
        assert entry["last_current_a"] is None
        assert entry["over_threshold_since"] is None
        assert entry["last_continuous_alert"] == before["last_continuous_alert"]

    def test_turning_it_back_on_resumes_with_no_stale_window(self):
        """A window opened before it was turned off does not make the first sample after alert."""
        hass = _make_hass()
        monitor = _windowed_monitor(hass)
        snapshot = _over_threshold()
        monitor.process_snapshot(snapshot)
        monitor.get_circuit_state("1").over_threshold_since = datetime.now(UTC) - timedelta(
            minutes=16
        )

        monitor.set_circuit_override("1", {"monitoring_enabled": False})
        monitor.set_circuit_override("1", {"monitoring_enabled": True})
        monitor.process_snapshot(snapshot)

        entry = monitor.get_monitoring_status()["circuits"]["1"]
        assert entry["last_current_a"] == 17.0
        assert entry["utilization_pct"] == 85.0
        assert datetime.fromisoformat(entry["over_threshold_since"]) > datetime.now(
            UTC
        ) - timedelta(minutes=1)
        assert _continuous_alerts(hass) == []

    def test_a_shared_group_turned_off_reports_no_judgement(self):
        """Turning off either member turns off the group, and both rows read null."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        members = {
            cid: replace(
                SpanCircuitSnapshotFactory.create(
                    circuit_id=cid, tabs=[44], current_a=12.0, breaker_rating_a=15.0
                ),
                meter_shared_with=(peer,),
            )
            for cid, peer in (("circuit-52", "circuit-53"), ("circuit-53", "circuit-52"))
        }
        snapshot = SpanPanelSnapshotFactory.create(circuits=members, main_breaker_rating_a=100)
        monitor.process_snapshot(snapshot)

        monitor.set_circuit_override("circuit-53", {"monitoring_enabled": False})
        monitor.process_snapshot(snapshot)

        status = monitor.get_monitoring_status()["circuits"]
        for member in members:
            assert status[member]["monitoring_enabled"] is False
            assert status[member]["utilization_pct"] is None
            assert status[member]["last_current_a"] is None
            assert status[member]["over_threshold_since"] is None

        monitor.set_circuit_override("circuit-53", {"monitoring_enabled": True})
        monitor.process_snapshot(snapshot)

        status = monitor.get_monitoring_status()["circuits"]
        for member in members:
            assert status[member]["last_current_a"] == 12.0
            assert status[member]["utilization_pct"] == 40.0

    def test_the_mains_turned_off_reports_no_utilization_or_current(self):
        """The mains entry nulls its figures while off and resumes when back on."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        snapshot = _over_threshold(current_a=10.0)
        monitor.process_snapshot(snapshot)
        assert monitor.get_monitoring_status()["mains"]["upstream_l1"]["utilization_pct"] == 90.0

        monitor.set_mains_override("upstream_l1", {"monitoring_enabled": False})
        monitor.process_snapshot(snapshot)

        entry = monitor.get_monitoring_status()["mains"]["upstream_l1"]
        assert entry["monitoring_enabled"] is False
        assert entry["utilization_pct"] is None
        assert entry["last_current_a"] is None

        monitor.set_mains_override("upstream_l1", {"monitoring_enabled": True})
        monitor.process_snapshot(snapshot)

        entry = monitor.get_monitoring_status()["mains"]["upstream_l1"]
        assert entry["last_current_a"] == 90.0
        assert entry["utilization_pct"] == 90.0

    def test_the_mains_back_on_resumes_with_no_stale_window(self):
        """A mains window opened before monitoring was turned off does not alert on the first sample after."""
        hass = _make_hass()
        monitor = _windowed_monitor(hass)
        snapshot = _over_threshold(current_a=10.0)
        monitor.process_snapshot(snapshot)
        leg = monitor.get_mains_state("upstream_l1")
        assert leg is not None and leg.over_threshold_since is not None
        leg.over_threshold_since = datetime.now(UTC) - timedelta(minutes=16)

        monitor.set_mains_override("upstream_l1", {"monitoring_enabled": False})
        monitor.set_mains_override("upstream_l1", {"monitoring_enabled": True})
        monitor.process_snapshot(snapshot)

        assert _continuous_alerts(hass) == []

    async def test_the_report_does_not_depend_on_the_state_having_been_reset(self):
        """An override loaded from storage, with a figure already held, still reports null."""
        hass = _make_hass()
        monitor = _make_monitor(hass)
        monitor.process_snapshot(_over_threshold())
        monitor._store = MagicMock()
        monitor._store.async_load = AsyncMock(
            return_value={
                "circuit_overrides": {"1": {"monitoring_enabled": False}},
                "mains_overrides": {"upstream_l1": {"monitoring_enabled": False}},
            }
        )

        await monitor.async_load_overrides()

        status = monitor.get_monitoring_status()
        assert status["circuits"]["1"]["utilization_pct"] is None
        assert status["circuits"]["1"]["last_current_a"] is None
        assert status["circuits"]["1"]["over_threshold_since"] is None
        assert status["mains"]["upstream_l1"]["utilization_pct"] is None
        assert status["mains"]["upstream_l1"]["last_current_a"] is None
