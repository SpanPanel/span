"""Utility functions for the Span integration."""

from dataclasses import dataclass
import logging
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import (
    AnyDeviceEntry,
    ChildDeviceEntry,
    ChildDeviceInfo,
    DeviceEntry,
    DeviceInfo,
    DeviceRegistry,
    async_get as async_get_device_registry,
)
from span_panel_api import (
    SpanBatterySnapshot,
    SpanCircuitSnapshot,
    SpanEvseSnapshot,
    SpanMidSnapshot,
    SpanPanelSnapshot,
    SpanPVSnapshot,
)

from .card_identity import (
    CardIdentity,
    battery_identity,
    evse_identity,
    mid_identity,
    pv_identity,
    rows_for_existing,
    rows_for_new,
)
from .const import DOMAIN
from .helpers import circuit_device_name
from .id_builder import build_circuit_device_identifier, circuit_id_from_device_identifier
from .naming import is_blank_name

_LOGGER = logging.getLogger(__name__)

# Every SPAN sub-device hangs off the panel and says so with `via_device_id` --
# the panel's *registry* id, not its identifiers. Identifiers are unique only
# within a config entry, so linking by them is ambiguous by construction; Home
# Assistant deprecated `via_device` for that reason and stops honouring it in
# 2027.8. The id is resolved once during setup and carried on the entry's
# runtime data, because a sub-device is only ever built after the panel device
# exists -- which is what lets the builders below take a plain `str` and leaves
# no caller with an absence to handle.

# A sub-device's registry identifier is `{panel serial}_{kind}`, with EVSE
# carrying its key after the kind because a panel can have several. PV takes
# both shapes: `{panel serial}_pv` for the panel's solar card, and
# `{panel serial}_pv_{inverter key}` for each inverter on a panel with more than
# one. So does the battery: `{panel serial}_bess` for the panel's battery card,
# and `{panel serial}_bess_{battery key}` for each battery that card does not
# read. The kind is always the token directly after the panel's identifier, and
# whatever follows it is a key, read whole: a charger's key is its serial and a
# battery's usually its vendor's, free text that can spell any kind's token.
#
# Named here, beside the builders that construct them, because the topology
# WebSocket command has to read the grammar back. It used to restate it, and the
# MID shipped classifying as "unknown" for exactly that reason: a third kind was
# added to the writing end and not to the reading one. `classify_sub_device_identifier`
# is the reading end, so the two cannot drift again.
SUB_DEVICE_BESS: Final = "bess"
SUB_DEVICE_MID: Final = "mid"
SUB_DEVICE_EVSE: Final = "evse"
SUB_DEVICE_PV: Final = "pv"

BOOLEAN_DATATYPE: Final = "boolean"
ENUM_DATATYPE: Final = "enum"
NUMERIC_DATATYPES: Final = frozenset({"float", "integer"})
"""The wire datatypes an eBus `$datatype` declares, as far as this integration reads them.

Here rather than in `adoption.py`, where they were first written, because three
modules now decide something from a declared datatype and only one of them is
about adopting a device: `extension.py` picks a platform from it, and
`curation.py` refuses a state class off a row that is not numeric. `util.py` is
the module all three already import from, so this is the one home that does not
make a reader of one feature import the other.
"""


def declares_a_number(datatype: str, unit: str | None) -> bool:
    """Say whether a declaration describes a row whose value is a number.

    Either half is enough. The declared `$datatype` is the truth of it; a
    declared unit is taken as saying the same thing, because a publisher that
    omits a `$datatype` still declares `W`, and a property carrying a unit is a
    number whatever else it says.

    The unit alone used to answer this, as a proxy, and read a bare count -- an
    `integer` with no unit -- as text. Here rather than in each caller because
    two of them decide different things from the same question and must not
    answer it differently: `adoption` and `extension` parse a published value
    with it, and `curation` offers the device classes that go behind that value.
    A row whose reading is a float and whose only offered device class is `enum`
    is the incoherence this being one function prevents.
    """
    return unit is not None or datatype in NUMERIC_DATATYPES


ADOPTED_IDENTIFIER_TOKEN: Final = "adopted"
"""The infix marking a sub-device identifier as adopted rather than curated.

An adopted device is `{panel serial}_adopted_{anchor}`, where the anchor is
whatever the device was first seen under. Kept here beside the curated kinds
because the two namespaces share the panel's prefix and have to be readable
apart: the token after it says which, and `classify_sub_device_identifier`
names no kind for this one, whatever the anchor spells. A vendor device whose
id ends in `pv` once classified as the solar sub-device under a suffix rule
that had never heard of adoption.
"""


def classify_sub_device_identifier(identifier: str, panel_identifier: str) -> str | None:
    """Return the kind of sub-device an identifier names on this panel, or None if it names none.

    None rather than an "unknown" string: the caller knows whether it is looking
    at something that must be a sub-device, and a sentinel that reads like a kind
    is what let an unclassified device render as a device with no type.

    **Anchored on the panel's identifier**, as `pv_device_ref` is: the kind is
    the token directly after `{panel_identifier}_`, and every card is read back
    through the one builder of its identifier. What follows the kind is a key
    and is never read for a kind. That is the only reading that stays right
    whatever a key holds: a charger's key is its serial and a battery's usually
    its vendor's, and either can contain `_bess_`, `_evse_`, `_pv_` or
    `_adopted_`. An adopted device's `{panel serial}_adopted_{anchor}`, a
    circuit's `{panel serial}_circuit_{circuit id}`, the panel's own identifier
    and another panel's cards name no kind.
    """
    if identifier == bess_device_identifier(panel_identifier) or (
        battery_key_of_device_identifier(panel_identifier, identifier) is not None
    ):
        return SUB_DEVICE_BESS
    if identifier == mid_device_identifier(panel_identifier):
        return SUB_DEVICE_MID
    if charger_key_of_device_identifier(panel_identifier, identifier) is not None:
        return SUB_DEVICE_EVSE
    if pv_device_ref(identifier, panel_identifier) is not None:
        return SUB_DEVICE_PV
    return None


def _key_after(prefix: str, identifier: str) -> str | None:
    """Return what follows `prefix` in `identifier`, whole, where it starts with it and that is not empty."""
    if not identifier.startswith(prefix):
        return None
    return identifier[len(prefix) :] or None


@dataclass(frozen=True, slots=True)
class PvDeviceRef:
    """Which PV card an identifier names: the Solar card, or one inverter's. There is no third kind."""

    inverter_key: str | None
    """The `pv_inverters` key of an inverter's own card; `None` for the Solar card."""


def pv_device_ref(identifier: str, panel_identifier: str) -> PvDeviceRef | None:
    """Read a PV identifier back, the reading end of `pv_device_info` and `pv_inverter_device_info`.

    Anchored on this panel's own prefix, as `classify_sub_device_identifier`
    is for every kind, and which asks here for PV: a charger whose key contains
    `_pv_`, an adopted device, or another panel's card cannot be mistaken for
    one of these. Each card is read back through the module's one builder of
    its identifier: the Solar card's by `is_pv_device_identifier`, an
    inverter's by `inverter_key_of_device_identifier`.
    """
    if is_pv_device_identifier(panel_identifier, identifier):
        return PvDeviceRef(None)
    key = inverter_key_of_device_identifier(panel_identifier, identifier)
    return PvDeviceRef(key) if key is not None else None


def snapshot_to_device_info(
    snapshot: SpanPanelSnapshot,
    device_name: str,
    host: str | None = None,
) -> DeviceInfo:
    """Convert a SpanPanelSnapshot to a Home Assistant device info object.

    Manufacturer, model and hardware revision come from the enclosure's own
    `info` node where it publishes them, and fall back to the strings this
    integration has always shown where it does not.

    **The fallbacks are the point, not a courtesy.** A panel that omits one of
    the three must keep the card it has rather than losing a row. `hw_version`
    has no such string to fall back to and so is simply absent where the panel
    publishes none. It is passed as None rather than left unset: `DeviceInfo`
    keeps a None, leaving out only a field never set, and the registry writes
    it, so a revision the panel stops reporting is cleared rather than left
    standing. That None is the difference between "this panel does not report
    a revision" and "this panel reports a blank one".
    """
    configuration_url = f"http://{host}" if host else None

    return DeviceInfo(
        identifiers={(DOMAIN, snapshot.serial_number)},
        manufacturer=snapshot.vendor_name or "Span",
        # The published designation is the panel's own model code (`MAIN_40`),
        # which is also what `panel_size` is derived from. Showing it beats
        # "SPAN Panel" on a card whose whole job is saying which hardware this
        # is -- and the generic string remains for anything that publishes none.
        model=snapshot.model or "SPAN Panel",
        name=device_name,
        sw_version=snapshot.firmware_version,
        hw_version=snapshot.hardware_version,
        configuration_url=configuration_url,
    )


def bess_device_identifier(panel_identifier: str) -> str:
    """Return the registry identifier of the panel's battery card: `{panel serial}_bess`.

    The one builder of it: the card's `DeviceInfo` (`bess_device_info`) and an
    extension that joins the card (`extension.extension_device_identifier`)
    ask here. `classify_sub_device_identifier` reads its kind back by
    comparing an identifier with what this builds for the panel.
    """
    return f"{panel_identifier}_{SUB_DEVICE_BESS}"


def mid_device_identifier(panel_identifier: str) -> str:
    """Return the registry identifier of the panel's microgrid interconnect card: `{panel serial}_mid`.

    The one builder of it, for `mid_device_info` and for an extension that joins
    the card (`extension.extension_device_identifier`).
    `classify_sub_device_identifier` reads its kind back by comparing an
    identifier with what this builds for the panel.
    """
    return f"{panel_identifier}_{SUB_DEVICE_MID}"


def evse_device_identifier(panel_identifier: str, node_id: str) -> str:
    """Return the registry identifier of a charger's card: `{panel serial}_evse_{node id}`.

    The one builder of it, for `evse_device_info` and for an extension that
    joins the card (`extension.extension_device_identifier`), whose subject's
    instance key is the charger's node id, its serial where it publishes one.
    `classify_sub_device_identifier` reads its kind back by the prefix
    `_charger_identifier_prefix` gives, and nothing after it.
    """
    return f"{_charger_identifier_prefix(panel_identifier)}{node_id}"


def _charger_identifier_prefix(panel_identifier: str) -> str:
    """Return what every charger card's identifier on this panel starts with: `{panel serial}_evse_`."""
    return f"{panel_identifier}_{SUB_DEVICE_EVSE}_"


def charger_key_of_device_identifier(panel_identifier: str, identifier: str) -> str | None:
    """Return the charger key a charger's card's identifier carries on this panel, or None.

    The reading end of `evse_device_identifier`, as
    `battery_key_of_device_identifier` is of a battery's card: it answers only
    for an identifier of exactly that form, with this panel's identifier as
    given and a non-empty key, and returns the key whole, reading nothing in
    it.
    """
    return _key_after(_charger_identifier_prefix(panel_identifier), identifier)


@dataclass(frozen=True, slots=True)
class SubDeviceInfo:
    """A sub-device card as setup's snapshot describes it, before the registry is consulted.

    What every sub-device builder below returns, and not a `DeviceInfo`: which
    identity rows may be written depends on whether the entry already has the
    card and what it stores (`card_identity`), so `resolve_sub_device_info`
    makes it one, and no card can reach the registry any other way.
    """

    identifier: tuple[str, str]
    """The card's registry identifier."""

    name: str
    """The name the card is registered under: the integration's default, never the user's."""

    name_from_fallback: bool
    """Whether `name` was built from a fallback for a value the panel has not published.

    Such a name is written only when the card is created. A card that exists
    keeps the name it stores, so a value replayed late does not rename it for
    the length of a session.
    """

    via_device_id: str
    """The panel device's registry id, which the card hangs off."""

    identity: CardIdentity
    """The identity rows the card shows, as the panel publishes them."""

    fallback_manufacturer: str
    """The manufacturer a card is created with when the panel has published none."""

    fallback_model: str
    """The model a card is created with when the panel has published none."""

    def device_info(self, stored: DeviceEntry | None) -> DeviceInfo:
        """Return the `DeviceInfo` for this card, given the device the entry stores for it, if any.

        Identity rows by `card_identity`'s rule: for a new card, what the panel
        publishes with the fallbacks; for a stored one, only what may be
        written over what it stores. Core leaves every field it is not given
        alone, the name of a stored card built from a fallback included.
        """
        rows = (
            rows_for_new(self.identity, self.fallback_manufacturer, self.fallback_model)
            if stored is None
            else rows_for_existing(self.identity, stored.serial_number)
        )
        info = DeviceInfo(identifiers={self.identifier}, via_device_id=self.via_device_id, **rows)
        if stored is None or not self.name_from_fallback:
            info.name = self.name
        return info


def resolve_sub_device_info(
    hass: HomeAssistant, config_entry_id: str, card: SubDeviceInfo
) -> DeviceInfo:
    """Return the `DeviceInfo` a card's entities carry, decided against what the registry stores.

    Looked up within this entry, as Core looks the device up when an entity
    registers it. Every entity of a card asks before any of them is added, so
    a new card's entities all carry the same values and the card is written
    once. A published value that arrives later reaches the card through
    `sub_device_identity`, under the same rule.
    """
    registry = async_get_device_registry(hass)
    return card.device_info(
        registry.async_get_device_by_identifier(card.identifier, config_entry_id)
    )


def bess_device_info(
    panel_identifier: str,
    battery: SpanBatterySnapshot,
    panel_name: str,
    *,
    panel_device_id: str,
) -> SubDeviceInfo:
    """Create the battery card, describing the battery its entities read, linked to the parent panel.

    Two panel-shaped arguments doing different jobs: `panel_identifier` is the
    serial this sub-device namespaces its own identity under, `panel_device_id`
    is the registry id it links to.
    """
    return SubDeviceInfo(
        identifier=(DOMAIN, bess_device_identifier(panel_identifier)),
        name=f"{panel_name} Battery",
        name_from_fallback=False,
        via_device_id=panel_device_id,
        identity=battery_identity(battery),
        fallback_manufacturer="Unknown",
        fallback_model="Battery Storage",
    )


EMPTY_BATTERY: Final = SpanBatterySnapshot()
"""Stand-in for a battery that has left the snapshot, as `EMPTY_PV` is for an inverter.

Every field `None`, so each entity reading it shows unknown, never 0.
"""


def bess_unit_device_identifier(panel_identifier: str, key: str) -> str:
    """Return the registry identifier of a battery's own card: `{panel serial}_bess_{battery key}`.

    The one builder of it: the card's `DeviceInfo` (`bess_unit_device_info`)
    and an extension that joins the card (`extension.extension_device_identifier`)
    ask here, and `battery_key_of_device_identifier` reads it back. `key` is the
    battery's `batteries` key at the setup that registers the card, taken whole.
    """
    return f"{_battery_unit_identifier_prefix(panel_identifier)}{key}"


def _battery_unit_identifier_prefix(panel_identifier: str) -> str:
    """Return what every battery's own card's identifier on this panel starts with: `{panel serial}_bess_`."""
    return f"{bess_device_identifier(panel_identifier)}_"


def battery_key_of_device_identifier(panel_identifier: str, identifier: str) -> str | None:
    """Return the battery key a battery's own card's identifier carries on this panel, or None.

    The reading end of `bess_unit_device_identifier`, sharing its spelling, as
    `inverter_key_of_device_identifier` is of an inverter's. It answers only
    for an identifier of exactly that form, with this panel's identifier as
    given and a non-empty key, and returns the key whole.

    Nothing in the key is read. A serial holding `_adopted_`, `_evse_` or
    `_pv_` is still a battery's key, because the kind is the token after the
    panel's identifier; and an adopted device or a charger whose serial holds
    `_bess_` is never a battery's card, because its kind token comes first. A
    key holding `/` is carried whole too, into the card's extension scope,
    `bess_{key}`: the readers of an extension unique id or a curation key
    split it from the right, where the node and the property, Homie ids, hold
    no `/` (`diagnostics._curation_shown`), or take the scope up to the first
    `/` only to find a circuit id's scope (`curation.async_rekey_scopes`).
    """
    return _key_after(_battery_unit_identifier_prefix(panel_identifier), identifier)


def bess_unit_device_info(
    panel_identifier: str,
    key: str,
    battery: SpanBatterySnapshot,
    panel_name: str,
    display_suffix: str,
    *,
    panel_device_id: str,
) -> SubDeviceInfo:
    """Create the card of a battery the battery card does not read; see `bess_binding`.

    Keyed by `key`, the battery's `batteries` key, and described as
    `bess_device_info` describes the battery card's battery, serial included:
    a battery publishes its serial, and the key is usually that serial. Named
    `{panel name} Battery ({suffix})`, the suffix from
    `helpers.resolve_battery_display_suffixes`, which keeps every battery's
    apart. Linked to the panel rather than to the battery card, as every SPAN
    sub-device is.
    """
    return SubDeviceInfo(
        identifier=(DOMAIN, bess_unit_device_identifier(panel_identifier, key)),
        name=f"{panel_name} Battery ({display_suffix})",
        name_from_fallback=False,
        via_device_id=panel_device_id,
        identity=battery_identity(battery),
        fallback_manufacturer="Unknown",
        fallback_model="Battery Storage",
    )


def mid_device_info(
    panel_identifier: str,
    mid: SpanMidSnapshot,
    panel_name: str,
    *,
    panel_device_id: str,
) -> SubDeviceInfo:
    """Create the card of the Microgrid Interconnect Device.

    v1.0 publishes the MID as a device of its own and puts the `grid` capability on it
    rather than on the enclosure — "the enclosure device itself does not publish them" —
    so islanding decisions belong to hardware with its own identity. Registering it here
    keeps the integration's model in step with the library's rather than folding a
    device's properties onto the panel.

    Linked to the panel, matching BESS and EVSE, even though the wire tree makes the
    MID a child of the BESS. Home Assistant's device graph is about what a user navigates,
    and every SPAN sub-device hangs off the panel there; mirroring the Homie parentage
    would put the MID one level deeper than its siblings for no reader's benefit.
    """
    return SubDeviceInfo(
        identifier=(DOMAIN, mid_device_identifier(panel_identifier)),
        name=f"{panel_name} Microgrid Interconnect",
        name_from_fallback=False,
        via_device_id=panel_device_id,
        identity=mid_identity(mid),
        fallback_manufacturer="Unknown",
        fallback_model="Microgrid Interconnect Device",
    )


EMPTY_EVSE: Final = SpanEvseSnapshot(node_id="", feed_circuit_id="")
"""Stand-in for a charger that has left the snapshot mid-session.

One instance rather than one per platform: the binary sensor, the number and the
sensor each carried their own, and a fallback that differs between platforms is
one charger rendering three ways. Safe to share because `SpanEvseSnapshot` is
frozen -- every field below the two ids is the `None` the library gives an
unpublished property, so a charger that has gone away reads exactly like one that
never published, which is what the builder below already handles.
"""


def charger_for(snapshot: SpanPanelSnapshot, key: str, device_id: str | None) -> SpanEvseSnapshot:
    """Return the charger a card built under `key` reads now, found by its wire device id where its key moved.

    A charger is keyed by its serial where it publishes one and by its device
    id otherwise (the library's harmonised key), so the key moves when a serial
    arrives after the card was built, is withheld from a snapshot after it was
    published, or changes because another unit was put in under the same
    device id. Then, as `bess_binding.battery_for` finds a battery:

    1. The charger the key still names, while it does: a serial outlives a
       change of device id, so a panel that renumbers its chargers leaves the
       card on its charger.
    2. Else the charger under `device_id`: a serial that arrived or was
       withheld, or a replacement under the same device id. The card follows
       it; `charger_cards` re-keys the card at the next setup, and the
       changed-serial rule (`card_identity`) gives it a replacement's identity.
    3. Else none: the charger left.

    `device_id` is None where the card was built from a snapshot that carried
    none, and then only the key finds the charger.
    """
    keyed = snapshot.evse.get(key)
    if keyed is not None:
        return keyed
    if device_id is None:
        return EMPTY_EVSE
    at_device = next(
        (charger for charger in snapshot.evse.values() if charger.device_id == device_id), None
    )
    return at_device if at_device is not None else EMPTY_EVSE


def evse_display_name(
    evse: SpanEvseSnapshot,
    panel_name: str,
    display_suffix: str | None = None,
) -> str:
    """Return the name a charger's device card is registered under.

    It is what the device list shows until the user renames the charger there.
    The errors its controls raise name the card as Home Assistant shows it
    (`SpanPanelEntity._displayed_device_name`) rather than by this. Separate
    from the builder below because those controls keep it as `_charger_name`,
    to name the charger in the log line of each command they send
    (`command=`). The wire calls a charger by its node id, which is what the
    panel needs and what nobody reading a message can act on, so nothing
    user-facing names it by that.
    """
    base_name = evse.model or "EV Charger"
    name = f"{base_name} ({display_suffix})" if display_suffix else base_name
    return f"{panel_name} {name}"


def evse_device_info(
    panel_identifier: str,
    evse: SpanEvseSnapshot,
    panel_name: str,
    display_suffix: str | None = None,
    *,
    panel_device_id: str,
) -> SubDeviceInfo:
    """Create the card of an EVSE sub-device linked to the parent panel."""
    return SubDeviceInfo(
        identifier=(DOMAIN, evse_device_identifier(panel_identifier, evse.node_id)),
        name=evse_display_name(evse, panel_name, display_suffix),
        name_from_fallback=not evse.model,
        via_device_id=panel_device_id,
        identity=evse_identity(evse),
        fallback_manufacturer="SPAN",
        fallback_model="SPAN Drive",
    )


def pv_device_info(
    panel_identifier: str,
    pv: SpanPVSnapshot,
    panel_name: str,
    *,
    panel_device_id: str,
) -> SubDeviceInfo:
    """Create the Solar card, for the solar inverter, linked to the parent panel.

    The last DER to get a card of its own. Its vendor, model and nameplate
    capacity have been readable all along and were shown as three diagnostic
    sensors on the *panel's* card, beside the panel's own manufacturer and model,
    which reads as if the enclosure were an Enphase inverter. The firmware
    version the library also reads reached nothing at all, because a version has
    no home but a device card.

    **The identifier deliberately does not mention the inverter's serial.**
    `info/serial-number` is declared by every PV `$description` and published by
    no producer today, so an identifier preferring it would be `<panel>_pv` on
    every panel now and `<panel>_<serial>` on the first panel whose firmware
    starts publishing one -- and a device identifier is what a consumer keys its
    registry on, so that day would read as the inverter being replaced rather
    than as a value arriving. `{panel serial}_pv` answers the only question an
    identifier has to answer, "which panel's inverter", on a panel with one.
    The card describes what its PV entities read: the inverter they are bound
    to, or the inverters together, and is built while `pv_binding` says
    (`solar_card_reads_a_source`). The serial is not on the card either, for
    the same reason it is not in the identifier: nothing in this integration
    should start depending on it before a producer publishes one.

    **No area is seeded**, so an upgraded installation has to assign this card to
    an area the way it assigned the battery's and the chargers'. Two routes were
    considered. `DeviceInfo`'s `suggested_area` seeds an area only when Core
    creates the device. It is not deprecated: what Core deprecated, and removed
    in 2026.11, is the `suggested_area` a stored `DeviceEntry` carried. An explicit
    `device_registry.async_update_device(area_id=...)` after setup cannot tell an
    area a user deliberately cleared from one never assigned -- the registry
    records `None` for both -- so it would silently re-assign the card on every
    reload. Doing nothing also keeps every sub-device the same: the BESS, the MID
    and each charger seed no area either.
    """
    return SubDeviceInfo(
        identifier=(DOMAIN, pv_device_identifier(panel_identifier)),
        name=f"{panel_name} Solar",
        name_from_fallback=False,
        via_device_id=panel_device_id,
        identity=pv_identity(pv),
        fallback_manufacturer="Unknown",
        fallback_model="Solar Inverter",
    )


EMPTY_PV: Final = SpanPVSnapshot()
"""Stand-in for an inverter that has left the snapshot, as `EMPTY_EVSE` is for a charger."""


def pv_device_identifier(panel_identifier: str) -> str:
    """Return the registry identifier of the panel's Solar card: `{panel serial}_pv`.

    The one builder of it: the card's `DeviceInfo` (`pv_device_info`) and an
    extension that joins the card (`extension.extension_device_identifier`)
    ask here, and `is_pv_device_identifier` reads it back. Each inverter's
    card, on a panel with several, is this identifier with its key after it
    (`pv_inverter_device_identifier`).
    """
    return f"{panel_identifier}_{SUB_DEVICE_PV}"


def is_pv_device_identifier(panel_identifier: str, identifier: str) -> bool:
    """Whether `identifier` is this panel's Solar card's, the reading end of `pv_device_identifier`."""
    return identifier == pv_device_identifier(panel_identifier)


def _pv_inverter_identifier_prefix(panel_identifier: str) -> str:
    """Return what every inverter card's identifier on this panel starts with: `{panel serial}_pv_`."""
    return f"{pv_device_identifier(panel_identifier)}_"


def pv_inverter_device_identifier(panel_identifier: str, inverter_key: str) -> str:
    """Return the registry identifier of an inverter's own card: `{panel serial}_pv_{inverter key}`.

    The one builder of it: the card's `DeviceInfo`, an extension that joins
    the card (`extension.extension_device_identifier`) and the device-id
    migration all ask here, and `inverter_key_of_device_identifier` reads it
    back. Where `inverter_key` is the feeding circuit's id, the migration
    builds this for the circuit's old id and its new one to re-key the card
    in place.
    """
    return f"{_pv_inverter_identifier_prefix(panel_identifier)}{inverter_key}"


def inverter_key_of_device_identifier(panel_identifier: str, identifier: str) -> str | None:
    """Return the inverter key an inverter card's identifier carries on this panel, or None.

    The reading end of `pv_inverter_device_identifier`, sharing its spelling.
    It answers only for an identifier of exactly that form, with this panel's
    identifier as given and a non-empty key, and returns the key whole.
    """
    return _key_after(_pv_inverter_identifier_prefix(panel_identifier), identifier)


def pv_inverter_device_info(
    panel_identifier: str,
    inverter_key: str,
    pv: SpanPVSnapshot,
    panel_name: str,
    display_suffix: str | None = None,
    *,
    panel_device_id: str,
) -> SubDeviceInfo:
    """Create the card of an inverter the Solar card does not read.

    Keyed by `inverter_key`, the library's `pv_inverters` key, for the reason
    `pv_device_info` gives for leaving the serial out of its own identifier:
    the feeding circuit's id is what stays put across firmware, and an inverter
    no circuit feeds has only its device id. Linked to the panel rather than to
    the solar card, as every SPAN sub-device is.

    Named after the circuit that feeds it, as a charger is, unless that circuit
    is called exactly "Solar Inverter": the name already says so, and repeating
    it as the suffix only doubles it. Only an exact match is dropped, because
    `resolve_pv_display_suffixes` keeps suffixes distinct by exact comparison,
    and dropping a near match could leave two inverters with one name. No
    serial on the card, for the reason `pv_device_info` gives.
    """
    label = "Solar Inverter"
    name = f"{panel_name} {label}"
    if display_suffix and display_suffix != label:
        name = f"{name} ({display_suffix})"
    return SubDeviceInfo(
        identifier=(DOMAIN, pv_inverter_device_identifier(panel_identifier, inverter_key)),
        name=name,
        name_from_fallback=False,
        via_device_id=panel_device_id,
        identity=pv_identity(pv),
        fallback_manufacturer="Unknown",
        fallback_model=label,
    )


def circuit_device_info(
    serial: str,
    circuit: SpanCircuitSnapshot,
    circuit_id: str,
    *,
    panel_device_id: str,
) -> ChildDeviceInfo:
    """Create ChildDeviceInfo for a circuit's own device, a child of the panel device.

    A child device rather than a sub-device. A circuit is a part of the panel,
    not hardware with an identity of its own, so it links to the panel with
    `parent_device_id` and carries no manufacturer, model or serial, which
    `ChildDeviceInfo` has no field for. The parent is the panel device's
    registry id, as `via_device_id` is for a sub-device.

    `serial` is the panel's serial as its own device identifier carries it, and
    `circuit_id` the snapshot's circuit key. Named by `circuit_device_name`.
    """
    return ChildDeviceInfo(
        identifiers={(DOMAIN, build_circuit_device_identifier(serial, circuit_id))},
        name=circuit_device_name(circuit, circuit_id),
        parent_device_id=panel_device_id,
    )


def circuit_device(
    device_registry: DeviceRegistry,
    serial: str,
    circuit_id: str,
    *,
    config_entry_id: str,
) -> ChildDeviceEntry | None:
    """Return a circuit's own device, or None where the registry holds none for it.

    Looked up by the identifier `circuit_device_info` registers it under, within
    the entry that owns the panel. A circuit has no device until its first
    entity is added, and a charger's feed circuit has none at all where it has
    neither a breaker switch nor a priority select.
    """
    return device_registry.async_get_child_device_by_identifier(
        (DOMAIN, build_circuit_device_identifier(serial, circuit_id)), config_entry_id
    )


def circuit_id_of_device(serial: str, device: ChildDeviceEntry) -> str | None:
    """Return the circuit a child device is the device of, on the panel with this serial, or None.

    The reading end of `circuit_device_info`. A child device is a circuit's
    only when an identifier of this integration's says so for this panel, so
    another panel's circuit device and a child device of any other kind answer
    None, whatever they are called and whatever they hang off.
    """
    for domain, identifier in device.identifiers:
        if domain != DOMAIN:
            continue
        circuit_id = circuit_id_from_device_identifier(serial, identifier)
        if circuit_id is not None:
            return circuit_id
    return None


def device_display_name(device: AnyDeviceEntry) -> str | None:
    """Return the name Home Assistant shows for a device: the user's, else the integration's.

    A rename in Home Assistant is stored in `name_by_user`, and `name` stays the
    name the integration registered the device under. Core shows the user's
    wherever there is one, so anything that names a device to a person asks
    here rather than reading `name` -- which is how the card's title kept a
    panel's default name after the user renamed it.

    A user's name that is blank, empty or spaces alone (`is_blank_name`), is
    no name: Home Assistant takes any string as one, and it would show the
    person nothing, so the integration's name is shown instead.

    Empty or None only for a device with neither, which each caller answers in
    its own way. A circuit's entities are named by `effective_circuit_device_name`
    instead, which falls back to the name the device is about to be given
    rather than the one the registry holds. What Core composes an entity ID
    from is `core_composed_device_name`, which keeps a blank user's name.
    """
    user_name = device.name_by_user
    if user_name is not None and not is_blank_name(user_name):
        return user_name
    return device.name


def core_composed_device_name(device: AnyDeviceEntry) -> str | None:
    """Return the device name Core composes an entity ID from: the user's, else the integration's.

    Core's own rule (`entity_registry`'s `name_by_user or name`), spaces alone
    included, so an ID worked out here is the one Core would compose. Not a
    name to show a person: that is `device_display_name`.
    """
    return device.name_by_user or device.name


def effective_circuit_device_name(
    device_registry: DeviceRegistry,
    serial: str,
    circuit: SpanCircuitSnapshot,
    circuit_id: str,
    *,
    config_entry_id: str,
) -> str:
    """Return the name Home Assistant composes a circuit's entity ids and names from.

    Core reads a device's `name_by_user` ahead of its `name`, so a name the user
    gave the circuit's device in Home Assistant is the answer wherever there is
    one, whatever the panel calls the circuit.

    Otherwise it is the name `circuit_device_info` gives the device now, not the
    name the registry holds for it. A circuit entity is built before it is
    added, and adding it writes that name over the registry's, so the
    registry's is the circuit's name from before the rename on the panel that
    this reload follows. An id read against the old name is answered for a
    device that no longer carries it.
    """
    device = circuit_device(device_registry, serial, circuit_id, config_entry_id=config_entry_id)
    if device is not None and device.name_by_user:
        return device.name_by_user
    return circuit_device_name(circuit, circuit_id)


def circuit_display_name(
    device_registry: DeviceRegistry,
    serial: str,
    circuit: SpanCircuitSnapshot,
    circuit_id: str,
    *,
    config_entry_id: str,
) -> str:
    """Return a circuit's name as Home Assistant shows it, wherever the integration names the circuit.

    A current alert's name is this one, in its text, the `alert_name` of its
    event and its log line, so a person and an automation find the circuit
    under the name Home Assistant shows.

    Its own device's name (`device_display_name`): the user's where they renamed
    the device, else the name it is registered under. Read from the registry
    each time it is asked, so a rename made since setup is the name the next
    alert carries. Unlike `effective_circuit_device_name`, a registered
    device's `name` is read rather than the one it is about to be given:
    between a rename on the panel and the reload that renames the device, Home
    Assistant still shows the old one.

    A circuit with no device takes the name `circuit_device_info` would give it
    (`circuit_device_name`). A charger's feed circuit has none where it has
    neither a breaker switch nor a priority select, and on the first setup after
    an upgrade from a release before circuits had devices, the monitor judges
    pushes before they are registered.

    A circuit's device is always registered under a name, and Home Assistant
    offers a user no way to clear it.
    """
    device = circuit_device(device_registry, serial, circuit_id, config_entry_id=config_entry_id)
    if device is None:
        return circuit_device_name(circuit, circuit_id)
    if not (name := device_display_name(device)):
        raise RuntimeError(f"The device of circuit {circuit_id} has no name to show")
    return name
