"""Control switches."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import logging
from typing import Any, ClassVar, Final

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from span_panel_api import SpanPanelSnapshot

from .adoption import AdoptedSwitch, create_adopted_switches
from .const import DOMAIN, USE_CIRCUIT_NUMBERS, CircuitRelayState
from .control_gate import (
    ControlLock,
    ControlLockExtraStoredData,
    ControlMode,
    ControlPolicy,
)
from .coordinator import SpanPanelCoordinator
from .entity import SpanPanelEntity
from .helpers import (
    build_switch_unique_id_for_entry,
    circuit_device_name,
    circuit_has_a_breaker_switch,
    construct_circuit_identifier_from_tabs,
    construct_shared_with_attributes,
    construct_tabs_attribute,
    construct_voltage_attribute,
    remove_withdrawn_controls,
)
from .naming import release_registry_name_written_by_older_release
from .runtime import SpanPanelConfigEntry

_LOGGER: logging.Logger = logging.getLogger(__name__)

PARALLEL_UPDATES = 1

# Sentinel value to distinguish "never synced" from "circuit name is None"
_NAME_UNSET: object = object()

BREAKER_LABEL: Final = "Breaker"
"""A breaker switch's name: its label alone, since its circuit's device says which breaker."""

# Keys from a Breaker switch's extra_state_attributes that we omit from the
# recorder (SpanPanelCircuitsSwitch). The circuit's `tabs` and `voltage` change only
# when the circuit is recommissioned or the panel rewired, while `relay_state_target`
# beside them changes whenever the relay is commanded, and each such change would
# otherwise copy them into a new attribute row. They stay on the live entity for the
# UI and automations, as they do on the circuit's power sensor.
_BREAKER_SWITCH_UNRECORDED_ATTRIBUTES: frozenset[str] = frozenset({"tabs", "voltage"})


class SpanPanelCircuitsSwitch(SpanPanelEntity, SwitchEntity):
    """Represent a switch entity."""

    # Core takes the nearest class's `_unrecorded_attributes` rather than merging
    # the hierarchy's, so the parent's set is carried in explicitly.
    _unrecorded_attributes = (
        SpanPanelEntity._unrecorded_attributes | _BREAKER_SWITCH_UNRECORDED_ATTRIBUTES
    )

    # Read in entity code rather than through a description: this platform
    # has no entity description at all. `relay_state` is the switch's own
    # state (`_update_is_on`); `name` and `tabs` name its circuit's device and
    # build its id base (`__init__`); `poles` is what the `voltage` attribute
    # is inferred from where the circuit declares no nominal voltage.
    _residual_field_paths: ClassVar[tuple[str, ...]] = (
        "circuit.relay_state",
        "circuit.name",
        "circuit.tabs",
        "circuit.poles",
    )

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        snapshot: SpanPanelSnapshot,
        circuit_id: str,
        device_name: str,
    ) -> None:
        """Initialize the values.

        `snapshot` is the one this setup decided from (`setup_snapshot`), as it
        is for every circuit entity, and the one the listener that keeps circuit
        id bases current works a base out from. Its device's name, its id base
        and the name a rename is watched against are read from the circuit
        there, so a circuit renamed on the panel since reaches all three on the
        reload its first update asks for. Its state is read from the
        coordinator's current data, as every update delivers it.
        """
        circuit = snapshot.circuits.get(circuit_id)
        if not circuit:
            raise ValueError(f"Circuit {circuit_id} not found")

        self._circuit_id: str = circuit_id
        self._device_name = device_name
        self._attr_unique_id = self._construct_switch_unique_id(coordinator, snapshot, circuit_id)

        # On the circuit's own device, which carries the circuit's name. A
        # charger's feed circuit's switch is no exception: its sensors are on
        # the charger's device, but the switch was never there.
        self._attr_device_info = self._build_circuit_device_info(
            coordinator, snapshot, circuit, circuit_id
        )

        # Check if entity already exists in registry
        entity_registry = er.async_get(coordinator.hass)
        existing_entity_id = entity_registry.async_get_entity_id(
            "switch", DOMAIN, self._attr_unique_id
        )

        # One name path, in both naming modes: the label, carried as
        # `original_name`. The device says which circuit, and that field ranks
        # below the object-id base below, so what is displayed can no longer
        # decide what "Recreate entity IDs" proposes.
        self._attr_name = BREAKER_LABEL

        # The id itself is Home Assistant's to compose. This entity supplies only
        # its base -- the suffix "breaker", read back from the id it has -- and
        # leaves `entity_id` unset so Core assembles the rest from the user's
        # `entity_id_parts`. The suffix is named outright rather than mapped:
        # `get_user_friendly_suffix` has no entry for a switch at all.
        #
        # The identifier is the name the id was built from before the circuit
        # had a device: its tabs in circuit-numbers mode, otherwise the name
        # its device has, the unnamed circuit's fallback included. That is
        # one rule, and `circuit_device_name` owns it.
        use_circuit_numbers = coordinator.config_entry.options.get(USE_CIRCUIT_NUMBERS, False)
        id_identifier = (
            construct_circuit_identifier_from_tabs(circuit.tabs, circuit_id)
            if use_circuit_numbers
            else circuit_device_name(circuit, circuit_id)
        )
        self._span_id_base_source = self._circuit_id_base_source(
            coordinator,
            snapshot,
            circuit,
            circuit_id,
            domain="switch",
            unique_id=self._attr_unique_id,
            id_identifier=id_identifier,
            suffix="breaker",
        )

        # The one exception is a switch being created in circuit-numbers mode,
        # which is given its circuit number as its id, once. Core keeps the
        # preset only until the entity is next added, and composes from the
        # base above from then on.
        creation_entity_id = self._circuit_number_entity_id(
            coordinator,
            snapshot,
            circuit_id,
            domain="switch",
            unique_id=self._attr_unique_id,
            id_identifier=id_identifier,
            suffix="breaker",
        )
        if creation_entity_id is not None:
            self.entity_id = creation_entity_id

        # Circuit-numbers mode used to deliver the panel's name by writing the
        # registry's `name`. That field is the user's override, and Home Assistant
        # reads it ahead of `suggested_object_id` when generating an entity id, so
        # occupying it made "Recreate entity IDs" propose a friendly-name id for a
        # circuit-numbered entity. The name travels as `original_name` now, so all
        # that is left is to let go of what the old scheme wrote -- and only that:
        # any other name is the user's.
        if existing_entity_id:
            release_registry_name_written_by_older_release(
                entity_registry, existing_entity_id, circuit.name, (BREAKER_LABEL,)
            )

        super().__init__(coordinator)

        self._update_is_on()

        # Store initial circuit name for change detection in auto-sync
        if not existing_entity_id:
            self._previous_circuit_name: str | None | object = _NAME_UNSET
            _LOGGER.info("Switch entity not in registry, will sync on first update")
        else:
            self._previous_circuit_name = circuit.name
            _LOGGER.info(
                "Switch entity exists in registry, previous name set to '%s'",
                circuit.name,
            )

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator.

        The circuit's name is watched here: it lives on the circuit's device,
        which only adding the entity again renames, so a rename earns a reload.
        Whether the panel still lets this circuit be operated -- the answer that
        decided this entity exists -- is watched by
        `SpanPanelCoordinator._check_settability_change` instead, because the
        opposite edge happens on circuits that have no entity here to see it.
        """
        snapshot: SpanPanelSnapshot = self.coordinator.data
        circuit = snapshot.circuits.get(self._circuit_id)
        if circuit:
            current_circuit_name = circuit.name

            # One path for both modes, whether or not the user has named this
            # entity: their name is the entity's own and the reload leaves it
            # alone, while the circuit's name is the device's, which a skipped
            # reload would leave on the old one.
            if self._previous_circuit_name is _NAME_UNSET:
                _LOGGER.info(
                    "First update: syncing circuit device name to panel name '%s' for switch, requesting reload",
                    current_circuit_name,
                )
                self._previous_circuit_name = current_circuit_name
                self.coordinator.request_reload()
            elif current_circuit_name != self._previous_circuit_name:
                _LOGGER.info(
                    "Auto-sync detected circuit name change from '%s' to '%s' for "
                    "switch, requesting integration reload",
                    self._previous_circuit_name,
                    current_circuit_name,
                )
                self._previous_circuit_name = current_circuit_name
                self.coordinator.request_reload()

        self._update_is_on()
        super()._handle_coordinator_update()

    @property
    def available(self) -> bool:
        """Return entity availability.

        Switches become unavailable when panel is offline since they can't control circuits.
        """
        if not self._transport_available:
            return False
        if self.coordinator.panel_offline:
            return False
        return super().available

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return panel position attributes for this circuit."""
        circuit = self.coordinator.data.circuits.get(self._circuit_id)
        if not circuit:
            return None

        attributes: dict[str, Any] = {}

        tabs_result = construct_tabs_attribute(circuit)
        if tabs_result is not None:
            attributes["tabs"] = tabs_result

        voltage = construct_voltage_attribute(circuit)
        if voltage is not None:
            attributes["voltage"] = voltage

        if circuit.relay_state_target is not None:
            attributes["relay_state_target"] = circuit.relay_state_target

        attributes.update(construct_shared_with_attributes(self.coordinator.data, circuit))
        return attributes or None

    def _update_is_on(self) -> None:
        """Update the is_on state based on the circuit state.

        Uses the panel's ``relay_state_target`` (from Homie ``$target``) to
        show the desired state while a relay command is pending. When the
        target differs from the actual relay state, the panel has not yet
        confirmed the command and we display the target to prevent UI bounce.
        """
        snapshot: SpanPanelSnapshot = self.coordinator.data
        circuit = snapshot.circuits.get(self._circuit_id)
        if not circuit:
            self._attr_is_on = None
            return

        actual_is_on = circuit.relay_state == CircuitRelayState.CLOSED.name

        # When the panel publishes a $target that differs from the confirmed
        # relay state, a command is pending — show the target to avoid bounce.
        if (
            circuit.relay_state_target is not None
            and circuit.relay_state_target != circuit.relay_state
        ):
            self._attr_is_on = circuit.relay_state_target == CircuitRelayState.CLOSED.name
        else:
            self._attr_is_on = actual_is_on

    def turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        self.hass.create_task(self.async_turn_on(**kwargs))

    def turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        self.hass.create_task(self.async_turn_off(**kwargs))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await self._async_set_relay("CLOSED", is_on=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        await self._async_set_relay("OPEN", is_on=False)

    async def _async_set_relay(self, state: str, *, is_on: bool) -> None:
        """Operate the relay and show the result honestly.

        The optimistic write is deliberately *after* the publish, not before. A
        gate refusal or a debounce rejection raises out of the awaited call, and
        setting the state first would leave the switch showing a position the
        relay never took — with no coordinator update coming to correct it,
        because nothing on the panel changed.

        `FAILED` is the only outcome that means the command will never be
        delivered. `ACCEPTED` and `UNCONFIRMED` were both handed to the broker
        and may already have been acted on; `UNCONFIRMED` most often means the
        relay was already in the requested position. Neither is a failure and
        neither should discard the requested state.

        Both ways the command can fail to happen -- a refusal that never resolved an
        address, and a `FAILED` outcome that resolved one and was never handed
        over -- are raised by `_async_control`, which every control in this
        integration shares.

        The circuit is named as its own device is shown, the user's name for it
        included.
        """
        client = self.coordinator.client
        await self._async_control(
            client.set_circuit_relay(self._circuit_id, state),
            command=f"a relay command for {self.entity_id}",
            failed_key="circuit_relay_failed",
            not_delivered_key="circuit_relay_not_delivered",
            placeholders={"circuit": self._displayed_device_name()},
        )

        self._attr_is_on = is_on
        self.async_write_ha_state()

    def _construct_switch_unique_id(
        self,
        coordinator: SpanPanelCoordinator,
        snapshot: SpanPanelSnapshot,
        circuit_id: str,
    ) -> str:
        """Construct unique ID for switch entities."""
        return build_switch_unique_id_for_entry(
            coordinator, snapshot, circuit_id, self._device_name
        )


class SpanPanelControlLockSwitch(SpanPanelEntity, SwitchEntity, RestoreEntity):
    """Arms and disarms this panel's control lock.

    Not a control over the panel — it never publishes anything — so it is
    deliberately outside `_async_guarded_control` and is never seen by the
    interceptor. It is the thing the interceptor consults.

    The asymmetry is the whole design. Arming is permitted for anyone, including
    a contextless caller, because making a household safer should not require
    admin. Disarming requires an administrator, and is refused for a contextless
    caller regardless of `allow_contextless_control`: an automation that can
    unlock the panel is not a lock.

    **It is also the lock's memory.** `ControlLock` is a plain object rebuilt by
    every `async_setup_entry`, and an entry is reloaded by every options save,
    every credential rotation, every circuit rename that asks for one and every
    restart. The entity is the only participant Home Assistant persists, so it
    restores the armed state on the way in and writes the pending auto-relock
    deadline on the way out. The lock stays the single source of truth: the
    restored answer is written *into* it, never kept alongside it, so the
    interceptor and the switch cannot disagree.
    """

    _attr_entity_category: EntityCategory | None = EntityCategory.CONFIG
    _attr_translation_key: str | None = "control_lock"

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        lock: ControlLock,
        policy: ControlPolicy,
    ) -> None:
        """Bind the entity to this entry's single lock object."""
        super().__init__(coordinator)
        snapshot: SpanPanelSnapshot = coordinator.data
        self._lock = lock
        self._policy = policy
        self._relock_timer: CALLBACK_TYPE | None = None
        # The panel's device, described by the one builder every panel entity
        # uses. Home Assistant writes whichever description it registers last
        # over the device, field by field, so one that left out the host here
        # cleared the panel's Visit link whenever this switch came last.
        self._attr_device_info = self._build_device_info(coordinator, snapshot)
        self._attr_unique_id = f"span_{snapshot.serial_number}_control_lock"

    async def async_added_to_hass(self) -> None:
        """Reopen the lock if that is where the last run left it.

        Core writes this entity's state immediately after this returns, so the
        restored answer reaches the UI without an explicit write here.
        """
        await super().async_added_to_hass()
        self.async_on_remove(self._async_cancel_relock_timer)

        # The lock arrives armed (`ControlLock.__init__`), so only a previous
        # run that had opened it has anything to say. No previous run at all is
        # the case the option text describes — "0 keeps the lock armed until
        # someone disarms it" is only true if enabling the feature arms it. A
        # restored `unknown`/`unavailable` says the last run never got far
        # enough to be trusted, and armed is the safe reading of a lock whose
        # state is in doubt.
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state == STATE_OFF:
            self._lock.resume_disarm(await self._async_restored_relock_seconds())
        self._async_schedule_relock_write()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the lock and its countdown across an edit to this switch's id.

        Defined so that Core changes this switch's id in place: this class
        defines `async_added_to_hass`, and Core removes and adds again an entity
        whose class defines an add hook unless that class or a subclass of it
        defines this method (`SpanPanelEntity.async_entity_id_changed`).

        Nothing is needed beyond the base class's. The armed state lives in
        `ControlLock`, which is the entry's, so in place it is not read back
        from the last run. The scheduled relock write calls back into this
        switch, which writes under whatever id it has by then, so it falls due
        at the deadline it always had. Core moves the restore-state tracking to
        the new id, so the next run restores the lock from it.
        """
        super().async_entity_id_changed(old_entity_id)

    async def _async_restored_relock_seconds(self) -> float | None:
        """Return what is left of the previous run's auto-relock window.

        None means no window is pending. A value at or below zero means the
        window closed while Home Assistant was down; `ControlLock.resume_disarm`
        turns that into an armed lock.
        """
        extra = await self.async_get_last_extra_data()
        stored = None if extra is None else ControlLockExtraStoredData.from_dict(extra.as_dict())
        if stored is None or stored.relock_at is None:
            # Either the previous run had no deadline to record, or its record
            # is unreadable — a store written before this release, say.
            timeout = self._policy.lock_timeout_minutes
            if timeout is None or timeout <= 0:
                # The entry asks for no countdown at all, so a disarm lasts
                # until someone arms it. That is what the option promises and
                # the restore has nothing to add to it.
                return None
            # This entry does auto-relock, and how much of the window was left
            # is exactly what could not be read. Granting a fresh one would hand
            # back more open time than the previous run had, on evidence that
            # says nothing — and a restart is not consent to operate the panel.
            # Treated as closed, which arms the lock and costs a user one click.
            return 0.0
        return (stored.relock_at - datetime.now(tz=UTC)).total_seconds()

    @property
    def extra_restore_state_data(self) -> ControlLockExtraStoredData:
        """Record the pending auto-relock as an instant rather than a duration."""
        remaining = self._lock.relock_in_seconds
        return ControlLockExtraStoredData(
            relock_at=(
                None if remaining is None else datetime.now(tz=UTC) + timedelta(seconds=remaining)
            )
        )

    @callback
    def _async_cancel_relock_timer(self) -> None:
        """Drop any scheduled write, so a reload leaves no timer behind."""
        if self._relock_timer is not None:
            self._relock_timer()
            self._relock_timer = None

    @callback
    def _async_schedule_relock_write(self) -> None:
        """Show the auto-relock at the moment it falls due, not at the next read.

        `ControlLock.armed` settles a lapsed deadline lazily, which keeps the
        gate correct but leaves the switch reading off until something happens
        to look at it — and nothing looks at a switch on a schedule. The panel
        was locked and the UI said it was not, for as long as that took.
        """
        self._async_cancel_relock_timer()
        remaining = self._lock.relock_in_seconds
        if remaining is None:
            return
        self._relock_timer = async_call_later(self.hass, remaining, self._async_relock_reached)

    @callback
    def _async_relock_reached(self, _now: datetime) -> None:
        """Arm at the deadline and say so.

        Arms explicitly rather than leaving it to the read behind `is_on`: this
        timer is the mechanism, and the lazy settle in `ControlLock.armed` is
        the backstop for an event loop that was suspended past the deadline.
        """
        self._relock_timer = None
        self._lock.arm()
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """A dead transport does not take this switch with it.

        The base class turns every entity unavailable once the transport is
        gone, and it is right to: those entities all report something read from
        the panel, and holding a value from before the transport died is exactly
        what that probe is for. This one reports nothing from the panel. Arming
        is local — it writes to `ControlLock`, which the interceptor consults
        before it publishes anything — so it is answerable whether or not the
        panel is reachable, and it is worth answering: the moment a transport
        dies is a plausible moment to want the lock shut before it comes back.

        The asymmetry only runs one way, and safely. Arming works with no panel
        at all; disarming works too, and buys nothing, because every control it
        would open is unavailable anyway and the gate is not the thing that is
        broken.

        Unconditional, so nothing in `super().available` is consulted, and each
        of the three things it would have asked is answered here: the transport
        probe is the one this overrides; the unresolved-field probe never fires
        on an entity that declares no `field_path`, as this one does not; and
        `CoordinatorEntity`'s `last_update_success` is a fact about the last
        snapshot fetch, which this entity does not read and does not need.
        """
        return True

    @property
    def is_on(self) -> bool:
        """Armed reads as on, matching an alarm panel rather than a door."""
        return self._lock.armed

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Arm the lock. Anyone may do this, including an automation."""
        self._lock.arm()
        self._async_cancel_relock_timer()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disarm the lock, for an administrator only."""
        context = self._context
        user_id = context.user_id if context is not None else None
        if user_id is None:
            raise ServiceValidationError(
                "The SPAN panel control lock can only be disarmed by a logged-in "
                "administrator, not by an automation or script.",
                translation_domain=DOMAIN,
                translation_key="control_lock_disarm_requires_user",
            )
        user = await self.hass.auth.async_get_user(user_id)
        if user is None or not user.is_admin:
            raise ServiceValidationError(
                "Only a Home Assistant administrator can disarm the SPAN panel control lock.",
                translation_domain=DOMAIN,
                translation_key="control_lock_disarm_requires_admin",
            )

        timeout = self._policy.lock_timeout_minutes
        self._lock.disarm(timeout if timeout is not None else 0)
        self._async_schedule_relock_write()
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SpanPanelConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensor platform."""

    coordinator = config_entry.runtime_data.coordinator
    policy = config_entry.runtime_data.control_policy
    snapshot: SpanPanelSnapshot = config_entry.runtime_data.setup_snapshot

    # Under `disabled` no control entity is created, the control lock's
    # included, and their registry entries are kept. Choosing Nobody is the
    # user's decision about every control, reversed by the user, and the README
    # promises it deletes nothing. A control the panel withdraws is the panel's
    # decision about one circuit, and is removed below. Either way Core restores
    # a returning control's entity id, name and area, so keeping these entries
    # is a promise, not a safeguard.
    if policy.mode is ControlMode.DISABLED:
        return

    # Get device name from config entry data
    _device_name = config_entry.data.get("device_name", config_entry.title)

    entities: list[SpanPanelCircuitsSwitch | AdoptedSwitch | SpanPanelControlLockSwitch] = []

    if policy.lock_enabled:
        entities.append(
            SpanPanelControlLockSwitch(
                coordinator,
                config_entry.runtime_data.control_lock,
                policy,
            )
        )

    remove_withdrawn_controls(
        er.async_get(hass),
        config_entry.entry_id,
        "switch",
        snapshot.circuits,
        circuit_has_a_breaker_switch,
        lambda circuit_id: build_switch_unique_id_for_entry(
            coordinator, snapshot, circuit_id, _device_name
        ),
    )

    for circuit_id, circuit_data in snapshot.circuits.items():
        if not circuit_has_a_breaker_switch(circuit_data):
            continue
        entities.append(SpanPanelCircuitsSwitch(coordinator, snapshot, circuit_id, _device_name))

    # Settable properties on devices this integration models nothing for.
    # Disabled and diagnostic like every adopted entity: the panel authorises the
    # write, and the user decides whether the control is one they want.
    entities.extend(
        create_adopted_switches(
            coordinator,
            coordinator.data,
            dr.async_get(hass),
            config_entry_id=config_entry.entry_id,
            panel_device_id=config_entry.runtime_data.panel_device_id,
            overlay=config_entry.runtime_data.curation,
        )
    )

    async_add_entities(entities)
