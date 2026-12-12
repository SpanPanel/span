"""Entities for devices the panel publishes and this integration models nothing for.

The panel is a hub for whatever plugs into it, and the eBus schema is explicitly
vendor-extensible. A device type this integration has never modelled therefore
arrives as an expected event rather than a hypothetical one -- and until now it
arrived as nothing at all: no device, no entity, no sign it was there.

**This module's unit is a device. A property on a device already modelled is
`extension.py`'s**, and the split is where the two costs differ. On a device type
nobody has modelled, no better identity is coming, so a disabled diagnostic
entity is strictly better than the silence -- and a settable property becomes a
real control, because there is no curated control beside it for a generic write
path to undercut. On a curated device, curation is plausibly coming and its
controls do real work, so `extension.py` mints a terminal identity in plain wire
vocabulary and surfaces even a settable property as a reading.

**This module never decides that something enters long-term statistics.** It
spells no `state_class` anywhere -- an AST guard in `tests/test_adoption.py`
asserts the token is absent from the syntax, not merely from the paths a test
happens to construct. Three reasons, and the third is the one that shapes the
module: `state_class` is not declared on the wire and is not derivable from one
(`feedthroughEnergyProducedWh` is `TOTAL` beside `mainMeterEnergyProducedWh` as
`TOTAL_INCREASING` -- same unit, same device class); a wrong one writes corrupt
statistics that fixing the producer does not repair; and enrolling a property
nobody asked for into long-term statistics is a permanent write to every
install's recorder database.

**The owner of the device may still assert one, and that is a different act.**
A user curating a row is not guessing about their own hardware, and their
assertion arrives here as a `CurationRecord` that `curation.sensor_description`
turns into a description -- which is how a curated row gets a state class
without this module naming the thing it must not infer. Nothing is asserted by
default: an uncurated row is exactly the entity it was before curation existed.

**These entities declare no field paths.** `snapshot.adopted_devices` is outside
the curated field-path vocabulary by construction: it carries no metadata row, so
the producible gate has nothing to check it against and `residual_field_paths()`
must not collect it. That is why this module is absent from that walk's import
list, and why the classes below declare no `_residual_field_paths`.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from math import isfinite
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from span_panel_api import AdoptedDevice, AdoptedProperty, SpanPanelSnapshot

from .const import DOMAIN
from .curation import (
    CurationOverlay,
    CurationRecord,
    RowContext,
    binary_sensor_device_class,
    entity_category_for,
    sensor_description,
)
from .entity import SpanPanelEntity
from .id_builder import get_user_friendly_suffix
from .util import (
    ADOPTED_IDENTIFIER_TOKEN,
    BOOLEAN_DATATYPE,
    ENUM_DATATYPE,
    NUMERIC_DATATYPES,
    declares_a_number,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceRegistry

    from .coordinator import SpanPanelCoordinator

_LOGGER = logging.getLogger(__name__)

MAX_STATE_LENGTH: Final = 255
"""Home Assistant's hard limit on a state string.

The same number core spells `MAX_LENGTH_STATE_STATE`, and the same number its own
error message quotes back at you.

Lives in this module rather than in `extension.py` because both halves of vendor
extensibility need it and this is the half the other imports from. It arrived in
extension only, which is exactly how adoption came to be missing it.
"""


def clamp_state(published: str, wire_path: str) -> str:
    """Return a published string short enough for Home Assistant to store as a state.

    **Truncated rather than passed through, and truncated rather than refused.**
    A vendor string is unbounded on the wire and core refuses one over
    `MAX_STATE_LENGTH`: `hass.states.async_set` raises `InvalidStateError`, and
    the entity platform's own setter logs an error and substitutes `unknown`. So
    passing it through does not deliver a long reading, it delivers *no* reading
    plus one error line per update, forever, for a value nobody chose to enable.
    The first 255 characters are strictly more than that.

    Applied only where the value reaches the state machine as text. A declared
    numeric is parsed to a float first and cannot be long, and this must not
    touch it: clamping the digits of a number would silently change its value
    rather than shorten a label.

    One function for both halves of vendor extensibility. `9567cb9` added this to
    `extension.py` and left `adoption.py` -- the module with the *unbounded*
    device vocabulary -- writing raw strings.
    """
    if len(published) <= MAX_STATE_LENGTH:
        return published
    _LOGGER.debug(
        "%s published %d characters; truncated to %d",
        wire_path,
        len(published),
        MAX_STATE_LENGTH,
    )
    return published[:MAX_STATE_LENGTH]


DEVICE_CLASS_BY_UNIT: Mapping[str, SensorDeviceClass] = MappingProxyType(
    {
        "W": SensorDeviceClass.POWER,
        "kW": SensorDeviceClass.POWER,
        "Wh": SensorDeviceClass.ENERGY,
        "kWh": SensorDeviceClass.ENERGY,
        "V": SensorDeviceClass.VOLTAGE,
        "A": SensorDeviceClass.CURRENT,
        "Hz": SensorDeviceClass.FREQUENCY,
        "VA": SensorDeviceClass.APPARENT_POWER,
        "var": SensorDeviceClass.REACTIVE_POWER,
        "°C": SensorDeviceClass.TEMPERATURE,
        "°F": SensorDeviceClass.TEMPERATURE,
        "s": SensorDeviceClass.DURATION,
    }
)
"""Units this integration is willing to claim a device class for, enumerated.

Enumerated rather than inferred, and the omissions are the point. `%` is absent
because its uses in this vocabulary are not one class -- a state of charge, a
confidence, a duty cycle -- and guessing `BATTERY` for all of them mislabels the
rest. A unit outside this map yields **no** device class rather than a guess: an
unlabelled reading is honest, a mislabelled one is not.

Note what is *not* here: a `state_class`. A device class is a display decision
and a wrong one is fixed by a line in the next release. A state class writes
long-term statistics, and a wrong one is not repaired by fixing it afterwards.
"""


def classify(declaration: AdoptedProperty) -> Platform:
    """Return the platform a declared property surfaces on.

    Driven by the declaration, in the order the declaration constrains it:

    | Declaration | Platform |
    | --- | --- |
    | `boolean`, settable | `SWITCH` |
    | `boolean` | `BINARY_SENSOR` |
    | `enum`, settable, with a `format` | `SELECT` |
    | numeric, settable, with a `format` **stating a range** | `NUMBER` |
    | anything else | `SENSOR` |

    **A settable property with no usable value domain falls back to a reading,
    and that is not caution.** A select with no option list and a number with no
    bounds are not safer controls; they are broken ones. `format` is where Homie
    carries the domain, so its absence is the absence of the thing a control
    needs.

    A numeric `format` that *is* present and states no range this integration can
    read -- `"0-100"`, `"auto"` -- falls the same way, and for the same reason
    rather than for safety: the bounds are what make a number a number, so a
    declaration that carries none leaves nothing to build a control out of
    except invented bounds. Homie 5 permits no such spelling, so this needs a
    non-compliant publisher; what makes it worth a branch is that the parse used
    to raise, and it raised inside `async_setup_entry`, where one vendor device
    took down every number on the panel including the curated EVSE limits.

    Disabled-by-default is what gates a control, not read-only. Enabling an
    entity is a deliberate act and commanding it is a second one, the panel
    authorises the write regardless of what is created here, and this
    integration already ships switches that open and close breakers.
    """
    settable_with_domain = declaration.settable and bool(declaration.format)
    if declaration.datatype == BOOLEAN_DATATYPE:
        return Platform.SWITCH if declaration.settable else Platform.BINARY_SENSOR
    if declaration.datatype == ENUM_DATATYPE and settable_with_domain:
        return Platform.SELECT
    if declaration.datatype in NUMERIC_DATATYPES and settable_with_domain:
        if parse_number_format(declaration.format) is not None:
            return Platform.NUMBER
        _LOGGER.debug(
            "Adopted %s/%s declares format %r, which states no range this integration can "
            "read; surfacing the property as a reading rather than as a control",
            declaration.node_id,
            declaration.property_id,
            declaration.format,
        )
    return Platform.SENSOR


CONTROL_PLATFORMS: Final = frozenset({Platform.SWITCH, Platform.SELECT, Platform.NUMBER})
"""The platforms `classify` names that write back to the panel.

Built, since 2026-08-20. The write goes through `set_adopted_property`, whose
authorisation is a snapshot lookup rather than its arguments: it resolves the
property against the current `adopted_devices` and publishes to the topic that
property carries. A device the adapter models produces no adopted record, so it
cannot be addressed that way however the arguments are spelled -- which is what
keeps this from becoming a generic write around `set_circuit_relay`,
`set_circuit_priority` and `set_evse_charge_limit`.

That mattered: two of those do real work on the way out. The islanding assertion
translates its value, and the charge ceiling refuses one above what the charger
was commissioned for.
"""


def adopted_anchor(device: AdoptedDevice) -> str:
    """Return the identity this device would be adopted under, before any freezing.

    The serial when the device publishes one, because the specification is
    explicit that consumers correlate representations of a physical device by
    `info/serial-number` and never by device id -- ids are opaque, and a proxied
    id is `{proxier-id}-{proxied-id}`, so the same hardware carries different
    ids under different enclosures by design.

    The wire id otherwise, as this panel's local handle.

    This is only the *candidate*. What an install actually uses is frozen at
    first sighting; see `resolve_identifier`.
    """
    return device.serial_number or device.device_id


def adopted_identifier(panel_serial: str, anchor: str) -> str:
    """Return a registry identifier for one adopted device."""
    return f"{panel_serial}_{ADOPTED_IDENTIFIER_TOKEN}_{anchor}"


def published_adopted_identifiers(snapshot: SpanPanelSnapshot) -> frozenset[str]:
    """Return every identifier a device the panel publishes now can be registered under: by its device id and by its serial.

    The candidates `resolve_identifier` chooses between, so a card registered
    under either spelling is found.
    """
    return frozenset(
        adopted_identifier(snapshot.serial_number, candidate)
        for device in snapshot.adopted_devices
        for candidate in (device.device_id, device.serial_number)
        if candidate is not None
    )


def resolve_identifier(
    registry: DeviceRegistry,
    panel_serial: str,
    device: AdoptedDevice,
    *,
    config_entry_id: str,
) -> str:
    """Return the identifier this install already uses for this device, or a new one.

    **An adopted device freezes its identity anchor at first sighting.** Both
    candidate spellings are looked up before either is minted, because both
    drift in practice and each covers the other's case:

    - a serial arriving *after* adoption would move the device from its wire id
      onto the serial, and
    - a producer that derives its wire id from a serial moves the id itself when
      the serial appears -- which is why this repository holds PV's
      `info/serial-number` unvalued, since publishing it moves the PV device
      from `<panel>-pv-1` to `<panel>-<serial>`.

    Either move is a device *replacement* to the registry, taking the device's
    entities and their history with it. Whatever was seen first is what is kept;
    a better anchor arriving later is recorded on the card and changes nothing.

    The registry is the memory, so this needs no new persistence: a device that
    exists was adopted before, and one that does not is being adopted now.

    That memory is read within `config_entry_id`, never across every entry.
    Identifiers are unique inside a config entry and nowhere else, so the unscoped
    question can be answered by a device another entry owns -- and this panel's
    device would then be frozen onto a stranger's identifier, permanently, since
    the freeze is by design irreversible. Home Assistant deprecated the unscoped
    lookup for that ambiguity and stops answering it in 2027.8.
    """
    for candidate in (device.device_id, device.serial_number):
        if candidate is None:
            continue
        identifier = adopted_identifier(panel_serial, candidate)
        if (
            registry.async_get_device_by_identifier((DOMAIN, identifier), config_entry_id)
            is not None
        ):
            return identifier
    return adopted_identifier(panel_serial, adopted_anchor(device))


def adopted_unique_id(identifier: str, declaration: AdoptedProperty) -> str:
    """Return the unique id for one adopted property, in this integration's grammar.

    `span_{serial}_adopted_{anchor}_{suffix}` -- the same
    `span_{serial}_{scope}_{suffix}` shape every curated id has, built through the
    same suffix helper. Uniform on purpose: a reader that parses an id by
    its `_` segments, as `match_circuit_id` does, must not meet a second
    grammar. An earlier version lower-cased and de-hyphenated the whole
    string, which mangled the panel serial itself -- `span_sp3_242424_001_...`
    where every other id in the integration says `span_sp3-242424-001_...`.

    Only the node and property are de-hyphenated, because they are the segment
    that has to end up snake_case like a curated suffix. The serial and the
    anchor keep their hyphens, exactly as a curated id keeps the serial's.

    **Uniform grammar, and still not the id curation will mint.** Two of the three
    segments change when a device type stops being unmodelled: the scope becomes
    that type's sub-device kind rather than `adopted_{anchor}`, and the suffix
    becomes a human-chosen description key rather than a wire address. Those are
    the change itself, not a formatting difference, which is why promotion needs
    to take over the existing id rather than expecting to reproduce it.

    **This grammar is not injective, deliberately and permanently.** Flattening
    the hyphens is what makes the suffix read like a curated one, and it is also
    what collapses `battery-2` + `cell-temperature` and `battery` +
    `2-cell-temperature` onto one id. `extension_unique_id` carries the wire path
    verbatim and is injective by construction, and that is the encoding a *new*
    identity namespace should use -- but adopting it here would move every
    adopted id an install already holds, which strands the entities keyed on them
    with nothing to migrate them back. So the collision is handled where the
    entities are built (`_create`) rather than removed here: the lexically first
    wire path keeps the id and the other is skipped with both paths named.
    Changing the encoding is a follow-on for whatever namespace comes next, and
    it needs a maintainer's ruling rather than a fix.
    """
    wire_path = f"{declaration.node_id}.{declaration.property_id}".replace("-", "_")
    return f"span_{identifier.lower()}_{get_user_friendly_suffix(wire_path)}"


def adopted_curation_key(identifier: str, declaration: AdoptedProperty) -> str:
    """Return the curation-store key for one adopted property.

    The frozen registry identifier plus the `{node}/{property}` path, hyphens
    preserved -- injective where `adopted_unique_id` deliberately is not,
    because nothing here flattens. Scope-prefixed because `path` alone is
    unique only within one device.
    """
    return f"{identifier}/{declaration.path}"


def adopted_device_info(
    identifier: str,
    device: AdoptedDevice,
    *,
    panel_device_id: str,
) -> DeviceInfo:
    """Device card for an adopted device, from its `info` node.

    The same reading `bess_device_info` has done since v1.0, applied to a device
    nobody modelled. `info` describes the thing rather than reporting a reading,
    so it lands here and never as entities -- a panel publishing its own build
    metadata should not arrive as a handful of string sensors.

    `name` falls back to the wire vocabulary because there is nothing better: an
    adopted device has no translation key until somebody curates it, which is
    the main thing curating it is for.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, identifier)},
        name=adopted_device_label(device),
        manufacturer=device.vendor_name or "Unknown",
        model=device.model or _type_name(device.device_type),
        serial_number=device.serial_number,
        sw_version=device.software_version,
        hw_version=device.hardware_version,
        via_device_id=panel_device_id,
    )


def adopted_device_label(device: AdoptedDevice) -> str:
    """Return the name this device's card is registered under, taken from the wire.

    It is what the device list shows until the user renames the device there.
    Whatever names the device to a person names the card as Home Assistant
    shows it instead (`util.device_display_name`): the errors its controls
    raise, and the curation editor's heading, which falls back to this for a
    device that has no card yet. An error naming a device the user cannot find
    in their device list is an error they cannot act on.

    Never empty: the device's own name where it publishes one, else the last
    non-empty segment of its `$type`, else its wire id. The type comes from a
    publisher this integration does not model and can be malformed. The
    library skips a device declaring none, but one ending in a dot has nothing
    after it, and an empty name is worse than none: Core names a new card
    after the panel's entry, a device that is not the panel, and blanks it on
    the next load, leaving the user nothing to find it by.
    """
    return device.name or _type_name(device.device_type) or device.device_id


def _type_name(device_type: str) -> str | None:
    """Return the last non-empty segment of a dotted `$type`, humanised, or None where it has none."""
    segment = next((part for part in reversed(device_type.split(".")) if part), None)
    return None if segment is None else humanised(segment)


def humanised(wire_token: str) -> str:
    """`backup-generator` -> `Backup Generator`, for a name with no translation.

    Deliberately plain. An adopted entity renders from wire vocabulary until it
    is promoted, and dressing that up would disguise which entities are curated
    and which are waiting to be.
    """
    return wire_token.replace("-", " ").replace("_", " ").title()


def async_register_adopted_devices(
    hass: HomeAssistant,
    entry_id: str,
    snapshot: SpanPanelSnapshot,
    *,
    panel_device_id: str,
) -> None:
    """Create a device-registry entry for every adopted device, before any entity.

    Registered explicitly rather than left to fall out of entity creation, and the
    reason is a device that has no entities to fall out of. A vendor device that
    publishes only an `info` node -- advertising what it is before it publishes
    any reading -- resolves entirely to the device card by the node rule, so it
    creates no entity, so nothing ever registers its device on the way. It used
    to produce *nothing at all*: no device, no entity, and no notice. Which is the
    silence adoption exists to end, reached by a different route.

    It also fixes the identity freeze in one place. `resolve_identifier` reads the
    registry to decide which spelling this install already uses, so running it
    here -- once, before the platforms -- means every entity created afterwards
    resolves against a device that already exists and cannot disagree.

    Called before the platforms are forwarded, for the same reason the panel's own
    registration is: a sub-device's `via_device_id` has to name a device that
    exists.
    """
    registry = dr.async_get(hass)
    for device in snapshot.adopted_devices:
        identifier = resolve_identifier(
            registry, snapshot.serial_number, device, config_entry_id=entry_id
        )
        registry.async_get_or_create_from_info(
            config_entry_id=entry_id,
            device_info=adopted_device_info(identifier, device, panel_device_id=panel_device_id),
        )
        _LOGGER.debug("Registered adopted device %s as %s", device.device_type, identifier)


class AdoptedEntity(SpanPanelEntity):
    """Base for an entity built from a declaration rather than from a description.

    Disabled without exception, and diagnostic unless the owner of the device
    said otherwise. Adoption's job is to make a device reachable, not to put it
    on somebody's dashboard: the user decides what is worth enabling, having
    seen the device exists. A curated row is that decision already made, so
    `entity_category_for` lets it out of diagnostics -- and leaves it disabled
    all the same, because enabling is still their act.
    """

    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        identifier: str,
        device: AdoptedDevice,
        declaration: AdoptedProperty,
        *,
        panel_device_id: str,
        record: CurationRecord | None = None,
    ) -> None:
        """Bind this entity to one property of one adopted device."""
        super().__init__(coordinator)
        self._device_wire_id = device.device_id
        self._declaration_path = declaration.path
        self._attr_unique_id = adopted_unique_id(identifier, declaration)
        self._attr_name = humanised(declaration.property_id)
        self._attr_device_info = adopted_device_info(
            identifier, device, panel_device_id=panel_device_id
        )
        self._attr_entity_category = entity_category_for(record)

    def _published(self) -> str | None:
        """Return this property's current value, or None when the panel publishes none.

        Read back out of the snapshot each time rather than captured at
        construction: the device is matched by its wire id, so a device that
        leaves the tree and returns keeps reporting through the same entity.
        """
        snapshot: SpanPanelSnapshot = self.coordinator.data
        for device in snapshot.adopted_devices:
            if device.device_id != self._device_wire_id:
                continue
            for declaration in device.properties:
                if declaration.path == self._declaration_path:
                    return declaration.value
        return None


class AdoptedSensor(AdoptedEntity, SensorEntity):
    """A reading from an adopted device, described by its declaration and its record."""

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        identifier: str,
        device: AdoptedDevice,
        declaration: AdoptedProperty,
        *,
        panel_device_id: str,
        record: CurationRecord | None = None,
    ) -> None:
        """Take the unit and device class from what the panel declared.

        The description is built in `curation` rather than here, which is what
        lets a curated row carry the one piece of metadata this module may not
        name and still leaves an uncurated row with exactly what it had.
        """
        super().__init__(
            coordinator,
            identifier,
            device,
            declaration,
            panel_device_id=panel_device_id,
            record=record,
        )
        self.entity_description = sensor_description(
            declaration.path,
            declaration.unit,
            DEVICE_CLASS_BY_UNIT.get(declaration.unit or ""),
            record,
        )
        self._numeric = declares_a_number(declaration.datatype, declaration.unit)

    @property
    def native_value(self) -> str | float | None:
        """Return the published value, parsed to a number where the declaration says it is one.

        The declared `$datatype` is what says so, and a declared unit is taken as
        saying so too. The unit alone used to decide it, as a proxy: a property
        carrying `W` is a number whatever else it says. But a bare count declares
        no unit and is numeric all the same, and the proxy read one as text --
        harmless while an uncurated reading asserted nothing about itself, and
        not harmless once the owner of the device could put a `measurement` on
        exactly that row and have the recorder handed a string under it.

        The union rather than the datatype alone, because a publisher that omits
        a `$datatype` still declares a unit, and nothing that parses today may
        stop parsing.

        A declared numeric that arrives unparseable is reported as `None` rather
        than as its raw text: putting a string behind a unit and a device class
        would be a worse lie than reporting nothing.

        Anything else is text, and text off a vendor device is unbounded, so it
        goes through `clamp_state` -- see there for why truncating beats letting
        core refuse it.
        """
        raw = self._published()
        if raw is None:
            return None
        if not self._numeric:
            return clamp_state(raw, f"Adopted {self._declaration_path}")
        try:
            return float(raw)
        except ValueError:
            _LOGGER.debug(
                "Adopted %s published %r, which is not a number", self._declaration_path, raw
            )
            return None


class AdoptedBinarySensor(AdoptedEntity, BinarySensorEntity):
    """A declared `boolean` from an adopted device that the panel does not accept writes to."""

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        identifier: str,
        device: AdoptedDevice,
        declaration: AdoptedProperty,
        *,
        panel_device_id: str,
        record: CurationRecord | None = None,
    ) -> None:
        """Take the device class from the record, because there is nothing to default from.

        A sensor's device class can be read off the declared unit; a boolean
        declares no unit, so `door` and `problem` and `running` are
        indistinguishable on the wire. An uncurated binary sensor therefore has
        no device class at all, and the user's assertion is the only one there
        can be.
        """
        super().__init__(
            coordinator,
            identifier,
            device,
            declaration,
            panel_device_id=panel_device_id,
            record=record,
        )
        self._attr_device_class = binary_sensor_device_class(record)

    @property
    def is_on(self) -> bool | None:
        """Homie spells a boolean `true`/`false`; anything else is not an answer."""
        return homie_boolean(self._published())


class AdoptedControl(AdoptedEntity):
    """Base for an adopted entity that writes back to the panel.

    The write is refused by the library unless the property is still there and
    still settable, so nothing here re-checks it: a control for a device that has
    left the tree raises rather than publishing into a topic nothing subscribes
    to, and that is the correct outcome to surface.
    """

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        identifier: str,
        device: AdoptedDevice,
        declaration: AdoptedProperty,
        *,
        panel_device_id: str,
        record: CurationRecord | None = None,
    ) -> None:
        """Remember the wire address this control publishes to.

        The record reaches a control carrying prominence and nothing else --
        `sanitise` refuses a state class or a device class on a row that is not
        a sensor -- so it is passed straight through rather than filtered again
        here.
        """
        super().__init__(
            coordinator,
            identifier,
            device,
            declaration,
            panel_device_id=panel_device_id,
            record=record,
        )
        self._node_id = declaration.node_id
        self._property_id = declaration.property_id

    async def _publish(self, value: str) -> None:
        """Write one value and refresh, reporting both ways it can fail to happen.

        Through the same `_async_control` every curated control uses, and for the
        same reason: a refusal (the device left the tree, the property stopped
        being settable) never published anything, and a `FAILED` outcome was
        never handed to the broker and will not arrive later. Either one leaves
        the panel as it was, so returning normally would tell the person who
        operated this control that their device changed when it did not.

        The messages name the property and the device rather than the circuit or
        the charger the curated keys name, because that is the whole identity an
        adopted device has: this integration models nothing about it beyond its
        declaration. The property is named in the wire vocabulary, which is what
        the user will find in the panel's own tree. The device is named as their
        device list names it, which after a rename is not the wire's name -- see
        `SpanPanelEntity._displayed_device_name`.

        No `hasattr` guard, unlike the curated controls. Those ask because a
        transport may not implement an optional protocol at all; this entity only
        exists because a v1.0 tree reported an adopted device, and that is the
        same transport that carries the write.
        """
        await self._async_control(
            self.coordinator.client.set_adopted_property(
                self._device_wire_id, self._node_id, self._property_id, value
            ),
            command=f"a write to {self._node_id}/{self._property_id} on {self._device_wire_id}",
            failed_key="adopted_control_failed",
            not_delivered_key="adopted_control_not_delivered",
            placeholders={
                "property": f"{self._node_id}/{self._property_id}",
                "device": self._displayed_device_name(),
            },
        )
        await self.coordinator.async_request_refresh()


class AdoptedSwitch(AdoptedControl, SwitchEntity):
    """A declared `boolean` the panel accepts writes to."""

    @property
    def is_on(self) -> bool | None:
        """Homie spells a boolean `true`/`false`; anything else is not an answer."""
        return homie_boolean(self._published())

    async def async_turn_on(self, **kwargs: object) -> None:
        """Publish the vocabulary Homie defines for a boolean, not HA's."""
        await self._publish("true")

    async def async_turn_off(self, **kwargs: object) -> None:
        """Publish the vocabulary Homie defines for a boolean, not HA's."""
        await self._publish("false")


class AdoptedSelect(AdoptedControl, SelectEntity):
    """A declared `enum` the panel accepts writes to, with its declared options."""

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        identifier: str,
        device: AdoptedDevice,
        declaration: AdoptedProperty,
        *,
        panel_device_id: str,
        record: CurationRecord | None = None,
    ) -> None:
        """Take the option list from the declaration, which is the whole domain."""
        super().__init__(
            coordinator,
            identifier,
            device,
            declaration,
            panel_device_id=panel_device_id,
            record=record,
        )
        self._attr_options = parse_enum_format(declaration.format)

    @property
    def current_option(self) -> str | None:
        """The published value, but only when it is one of the declared options.

        A value outside the declared set is reported as unknown rather than as a
        selection. Home Assistant rejects a `current_option` outside `options`,
        and quietly widening the list to admit whatever arrived would hide a
        panel disagreeing with its own declaration.
        """
        published = self._published()
        return published if published in self._attr_options else None

    async def async_select_option(self, option: str) -> None:
        """Publish the option verbatim -- it came from the panel's own list."""
        await self._publish(option)


class AdoptedNumber(AdoptedControl, NumberEntity):
    """A declared numeric the panel accepts writes to, with its declared bounds."""

    def __init__(
        self,
        coordinator: SpanPanelCoordinator,
        identifier: str,
        device: AdoptedDevice,
        declaration: AdoptedProperty,
        *,
        panel_device_id: str,
        record: CurationRecord | None = None,
    ) -> None:
        """Take the bounds from the declaration, which is what makes this a number.

        A declaration `parse_number_format` reads no range from never reaches
        here -- `classify` routes it to a sensor -- so this raises rather than
        substituting anything. There is no defensible substitute: bounds
        invented here would offer the user a 0-100 control the panel never
        declared, and a caller that got past `classify` has a bug worth hearing
        about. `number.async_setup_entry` bounds what hearing about it can cost
        by adding the curated controls first.
        """
        bounds = parse_number_format(declaration.format)
        if bounds is None:
            raise ValueError(
                f"{declaration.node_id}/{declaration.property_id} declares format "
                f"{declaration.format!r}, which states no range; a numeric property "
                "whose format cannot be read is classified as a sensor"
            )
        super().__init__(
            coordinator,
            identifier,
            device,
            declaration,
            panel_device_id=panel_device_id,
            record=record,
        )
        self._attr_native_min_value, self._attr_native_max_value, self._attr_native_step = bounds
        self._attr_native_unit_of_measurement = declaration.unit
        self._integral = declaration.datatype == "integer"

    @property
    def native_value(self) -> float | None:
        """The published value as a number, or None when it is not one."""
        published = self._published()
        if published is None:
            return None
        try:
            return float(published)
        except ValueError:
            _LOGGER.debug(
                "Adopted %s published %r, which is not a number", self._declaration_path, published
            )
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Publish the value in the datatype the property declares.

        An `integer` property gets an integer literal. Publishing `5.0` where the
        declaration says `integer` is a payload outside the declared datatype,
        and this library has no business sending one.
        """
        await self._publish(str(int(value)) if self._integral else str(value))


def homie_boolean(published: str | None) -> bool | None:
    """Return Homie's `true`/`false`, with anything else meaning no answer."""
    if published is None:
        return None
    lowered = published.strip().lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    return None


def parse_enum_format(declared: str | None) -> list[str]:
    """Return the options a Homie `enum` `$format` lists.

    Comma-separated, per Homie 5. An empty result means the declaration carried
    no usable domain, which `classify` has already used to route the property to
    a sensor -- so this never returns empty for a property that reached a select.
    """
    if not declared:
        return []
    return [option.strip() for option in declared.split(",") if option.strip()]


def parse_number_format(declared: str | None) -> tuple[float, float, float] | None:
    """Return the `min:max:step` a Homie numeric `$format` states, or None for no range.

    Step defaults to 1 when the declaration gives only a range, and either bound
    may be left empty, both of which Homie permits.

    **None is the answer for anything else, and this function never raises.**
    It is the one place that decides whether a declared numeric domain is
    readable, which is why `classify` asks it rather than testing the string
    itself -- the platform decision and the bounds a `NUMBER` is built from then
    cannot disagree. It used to raise `ValueError` straight out of `float()`,
    which reached `number.async_setup_entry` and failed the whole platform, so a
    single non-compliant publisher on a device nobody modelled cost the user
    every number on the panel, curated EVSE charge limits included.

    Non-finite bounds are refused alongside the unparseable ones: `float()`
    accepts `"nan"` and `"inf"`, and neither is a bound a value can be clamped
    to or a figure the frontend can be handed.

    So are a reversed range and a step of zero or less, for the same reason and
    not for a different one: they parse, and they are still not a domain. A
    `NumberEntity` with `min > max` admits no value at all, and a step of `0`
    divides by zero in the frontend's own slider arithmetic while a negative one
    counts the wrong way. The rule is `minimum <= maximum and step > 0`;
    `minimum == maximum` is left alone, because a single-valued domain is a
    degenerate control rather than a broken one and refusing it would move a
    property nobody has complained about.
    """
    if not declared:
        return None
    parts = declared.split(":")
    try:
        minimum = float(parts[0]) if parts[0] else 0.0
        maximum = float(parts[1]) if len(parts) > 1 and parts[1] else 100.0
        step = float(parts[2]) if len(parts) > 2 and parts[2] else 1.0
    except ValueError:
        return None
    bounds = (minimum, maximum, step)
    if not all(isfinite(bound) for bound in bounds):
        return None
    return bounds if minimum <= maximum and step > 0 else None


def adopted_control_count(snapshot: SpanPanelSnapshot) -> int:
    """How many adopted properties this panel exposes as controls rather than readings.

    Reported in diagnostics beside the device list. A control on a device nobody
    modelled is the highest-consequence thing adoption creates, so the count is
    worth having in the one artefact that reaches a maintainer.
    """
    return sum(
        1
        for device in snapshot.adopted_devices
        for declaration in device.properties
        if classify(declaration) in CONTROL_PLATFORMS
    )


def create_adopted_sensors(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    registry: DeviceRegistry,
    *,
    config_entry_id: str,
    panel_device_id: str,
    overlay: CurationOverlay,
) -> list[AdoptedSensor]:
    """Every adopted property that is not a declared boolean.

    Everything `classify` routes to `SENSOR`: every property that is not a
    declared boolean and not a settable one with a usable value domain.
    """
    return _create(
        AdoptedSensor,
        coordinator,
        snapshot,
        registry,
        Platform.SENSOR,
        config_entry_id=config_entry_id,
        panel_device_id=panel_device_id,
        overlay=overlay,
    )


def create_adopted_binary_sensors(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    registry: DeviceRegistry,
    *,
    config_entry_id: str,
    panel_device_id: str,
    overlay: CurationOverlay,
) -> list[AdoptedBinarySensor]:
    """Every adopted property declared `boolean` that the panel accepts no write to."""
    return _create(
        AdoptedBinarySensor,
        coordinator,
        snapshot,
        registry,
        Platform.BINARY_SENSOR,
        config_entry_id=config_entry_id,
        panel_device_id=panel_device_id,
        overlay=overlay,
    )


def create_adopted_switches(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    registry: DeviceRegistry,
    *,
    config_entry_id: str,
    panel_device_id: str,
    overlay: CurationOverlay,
) -> list[AdoptedSwitch]:
    """Every adopted property declared `boolean` and settable."""
    return _create(
        AdoptedSwitch,
        coordinator,
        snapshot,
        registry,
        Platform.SWITCH,
        config_entry_id=config_entry_id,
        panel_device_id=panel_device_id,
        overlay=overlay,
    )


def create_adopted_selects(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    registry: DeviceRegistry,
    *,
    config_entry_id: str,
    panel_device_id: str,
    overlay: CurationOverlay,
) -> list[AdoptedSelect]:
    """Every adopted `enum` that is settable and declares its option list."""
    return _create(
        AdoptedSelect,
        coordinator,
        snapshot,
        registry,
        Platform.SELECT,
        config_entry_id=config_entry_id,
        panel_device_id=panel_device_id,
        overlay=overlay,
    )


def create_adopted_numbers(
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    registry: DeviceRegistry,
    *,
    config_entry_id: str,
    panel_device_id: str,
    overlay: CurationOverlay,
) -> list[AdoptedNumber]:
    """Every adopted numeric that is settable and declares its bounds."""
    return _create(
        AdoptedNumber,
        coordinator,
        snapshot,
        registry,
        Platform.NUMBER,
        config_entry_id=config_entry_id,
        panel_device_id=panel_device_id,
        overlay=overlay,
    )


def _create[AdoptedT: AdoptedEntity](
    entity_class: type[AdoptedT],
    coordinator: SpanPanelCoordinator,
    snapshot: SpanPanelSnapshot,
    registry: DeviceRegistry,
    platform: Platform,
    *,
    config_entry_id: str,
    panel_device_id: str,
    overlay: CurationOverlay,
) -> list[AdoptedT]:
    """Build one platform's share of the adopted properties, one entity per id.

    One partition function rather than five bodies, so `classify` stays the only
    place a property's platform is decided. Five bodies would each restate the
    predicate, and a property could then reach two platforms or none.

    **One id is claimed by one property, and which one does not depend on the
    wire.** `adopted_unique_id` is not injective -- see its docstring for why that
    cannot be fixed by changing the encoding -- so two wire addresses can arrive
    at one id. Handing both to Home Assistant registers the first and drops the
    second *permanently*, with one core log line naming a `unique_id` the user
    cannot map back to anything on the wire. Skipping it here costs the same
    entity and names both addresses, so the case is reportable by whoever meets
    it.

    Claimed per platform, which is the scope the registry keys on: an entity is
    unique by (domain, integration, unique_id), so the same id under `sensor` and
    under `binary_sensor` is not a collision and must not be treated as one.

    **The winner is the lexically first wire path, not the first one published.**
    Adapter emission order tracks the wire, so a firmware update that declared
    the properties in the other order would have moved the id from one property
    to the other -- which is a *standing entity changing what it reads* with no
    id change to make it visible, and nothing here to migrate it back. Sorting on
    `path` makes the survivor a function of the declarations alone. Registry
    preference, which is how the extension cap resolves its equivalent problem,
    is not available: both properties resolve to the same `unique_id`, so the
    registry row cannot say which of them put it there.

    The sort covers a whole device rather than only the colliding pair, because a
    rule that only applied on collision would still depend on arrival order to
    decide which pair collided first.

    **The curated record is read through `for_row`, never off the overlay.** The
    store keeps whatever the user asserted when they asserted it, and the
    declaration it was asserted against can have moved since. `for_row` measures
    the record against the declaration in hand and drops what no longer fits;
    the raw record would reach `SensorDeviceClass(...)` unchecked and raise
    inside `async_setup_entry`, which is the whole platform for one stale row.
    """
    built: list[AdoptedT] = []
    claimed: dict[str, str] = {}
    for device, identifier in _adopted(snapshot, registry, config_entry_id):
        for declaration in sorted(device.properties, key=lambda row: row.path):
            if classify(declaration) is not platform:
                continue
            unique_id = adopted_unique_id(identifier, declaration)
            first_claim = claimed.get(unique_id)
            if first_claim is not None:
                _LOGGER.warning(
                    "Adopted %s on %s resolves to the same entity id as %s, which sorts "
                    "first; %s is not surfaced. Both wire addresses flatten to %s. Attach "
                    "this integration's diagnostics to an issue if you need the second one",
                    declaration.path,
                    device.device_id,
                    first_claim,
                    declaration.path,
                    unique_id,
                )
                continue
            claimed[unique_id] = declaration.path
            record = overlay.for_row(
                adopted_curation_key(identifier, declaration),
                RowContext(platform=platform, datatype=declaration.datatype, unit=declaration.unit),
            )
            built.append(
                entity_class(
                    coordinator,
                    identifier,
                    device,
                    declaration,
                    panel_device_id=panel_device_id,
                    record=record,
                )
            )
    return built


def _adopted(
    snapshot: SpanPanelSnapshot, registry: DeviceRegistry, config_entry_id: str
) -> list[tuple[AdoptedDevice, str]]:
    """Each adopted device paired with the identifier this install uses for it."""
    return [
        (
            device,
            resolve_identifier(
                registry, snapshot.serial_number, device, config_entry_id=config_entry_id
            ),
        )
        for device in snapshot.adopted_devices
    ]
