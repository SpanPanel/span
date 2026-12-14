"""WebSocket commands for curating adopted entities.

Separate from `websocket.py` because the two answer different questions about
the same panel. That module reports the *curated* topology -- circuits, tabs,
sub-devices, the entity ids a dashboard renders from -- and its readers are
dashboards. This one reports what the panel publishes that nobody has modelled
yet, and its reader is an editor: every row carries the choices the user may
assert, computed from the wire declaration through Core's own maps, so the card
never offers an option the curate command would refuse.

**Nothing here writes registry state, and that is a boundary rather than an
omission.** Enabling, naming, icons, areas and display units are registry acts
the user makes through Core's own websocket commands, which already ask for
admin and already carry the undo. This module owns exactly the metadata Core has
nowhere to put -- a state class, a device class and prominence for an entity
built from a vendor declaration -- and `curation.py` owns whether an assertion
is admissible.

This module must not import `websocket.py`: registration runs the other way, so
the dependency has one direction and no cycle can appear as further commands
join the ones here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from homeassistant.components import websocket_api
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import probatio as vol

from .adoption import (
    adopted_curation_key,
    adopted_device_label,
    adopted_unique_id,
    classify,
    humanised,
    resolve_identifier,
)
from .const import DOMAIN
from .curation import (
    PROMOTED,
    CurationError,
    CurationOverlay,
    CurationRecord,
    RowContext,
    allowed_device_classes,
    allowed_state_classes,
    async_save_record,
    record_as_dict,
    validate_record,
)
from .entry_reloads import async_request_reload
from .extension import adoptable, extension_curation_key, resolve_platform
from .runtime import SpanPanelRuntimeData, loaded_runtime_data
from .util import device_display_name
from .websocket_panel import resolve_panel_device

if TYPE_CHECKING:
    from span_panel_api import SpanPanelSnapshot

    from .bess_binding import BessBinding
    from .pv_binding import PvBinding


@dataclass(frozen=True, slots=True)
class _AdoptableRow:
    """One curatable row: what it is on the wire, and where it renders.

    One derivation of what is curatable, rather than one per command. The key a
    row carries is what the store is keyed on and what the editor hands back
    when the user asserts something, so a second derivation of the same set
    would let the editor offer a row the store cannot resolve.
    """

    key: str
    """The curation-store key -- scope-prefixed and injective, per `curation.py`."""

    path: str
    """The `{node}/{property}` wire address, as the capability catalogs spell it."""

    context: RowContext
    """The declaration, as far as validation and the allowed-choice helpers need it."""

    unique_id: str
    """The id this row's entity carries, whether or not that entity exists yet."""

    device_identifier: str
    """The registry identifier of the card this row renders on.

    The grouping key rather than `device_registry_id`, because the registry id is
    absent for a device adopted since the last setup and two such devices must
    not collapse into one group.
    """

    device_registry_id: str | None
    """The card's registry id, or None while the card is still to be created."""

    device_label: str
    """What that card is called, for a group heading the user can recognise."""

    name: str
    """The entity's own name, in the same wire vocabulary the entity carries."""

    settable: bool
    """Whether the panel accepts a write. Declaration fact, reported for triage."""

    adopted_device: bool
    """Whether the card is one adoption minted, rather than a curated device."""


_STATE_CLASS_VALUES: Final = [cls.value for cls in SensorStateClass]
"""Every state class, without regard to a row -- the schema has no row to regard.

Which choices a *particular* row admits is `allowed_state_classes`' answer and
`validate_record`'s to enforce, because both need the declaration. This is only
the alphabet, so a value Core has never heard of never reaches either.
"""

_DEVICE_CLASS_VALUES: Final = sorted(
    {cls.value for cls in SensorDeviceClass} | {cls.value for cls in BinarySensorDeviceClass}
)
"""Both platforms' device classes, unioned for the same reason: no row here yet.

A binary row's classes and a sensor row's are disjoint vocabularies, and which
one applies is decided from `RowContext.platform` in `curation`. Sorted so the
schema's own error message names the values in a stable order.
"""


@websocket_api.websocket_command(
    {
        vol.Required("type"): "span_panel/adopted/list",
        vol.Required("device_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_adopted_list(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return every curatable row on this panel, grouped by the device it renders on.

    Admin users pass the HA device registry ID for the **main SPAN panel**, the
    same contract `handle_panel_topology` has: one panel is one entry, and the
    rows come from that entry's snapshot and overlay together.

    Read-only. The response is the editor's whole input -- the stored record, the
    admissible choices, and the names of any stored fields the current
    declaration no longer supports.
    """
    resolved = _resolve_panel_entry(hass, connection, msg)
    if resolved is None:
        return
    entry, runtime_data, snapshot = resolved

    entity_registry = er.async_get(hass)
    devices: list[dict[str, Any]] = []
    # Each device's row list, held here as the same object its group carries, so
    # one pass both opens the group and fills it.
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in _rows(
        hass,
        snapshot,
        entry.entry_id,
        pv_binding=runtime_data.pv_binding,
        bess_binding=runtime_data.bess_binding,
    ):
        rows = grouped.get(row.device_identifier)
        if rows is None:
            rows = []
            grouped[row.device_identifier] = rows
            devices.append(
                {
                    "device_id": row.device_registry_id,
                    "name": row.device_label,
                    "adopted_device": row.adopted_device,
                    "rows": rows,
                }
            )
        rows.append(_row_payload(row, runtime_data.curation, entity_registry))

    connection.send_result(msg["id"], {"devices": devices})


def _row_payload(
    row: _AdoptableRow,
    overlay: CurationOverlay,
    entity_registry: er.EntityRegistry,
) -> dict[str, Any]:
    """Return the wire record for one row: its declaration, its record, its choices.

    **The record is reported as stored, not as it would be applied.** Entity
    construction reads the same record through `for_row`, which drops what the
    current declaration no longer supports -- that is right for an entity and
    wrong for an editor, because a silently sanitised record shows the user an
    assertion they never made and hides that theirs was dropped. So the stored
    fields go out verbatim, beside `stale_fields` naming the ones the wire has
    outgrown.
    """
    record = overlay.record_for(row.key)
    return {
        "key": row.key,
        "path": row.path,
        "platform": row.context.platform.value,
        "entity_id": entity_registry.async_get_entity_id(
            row.context.platform.value, DOMAIN, row.unique_id
        ),
        "datatype": row.context.datatype,
        "unit": row.context.unit,
        "settable": row.settable,
        "name": row.name,
        "curation": {} if record is None else record_as_dict(record),
        "allowed_device_classes": allowed_device_classes(row.context),
        "allowed_state_classes": allowed_state_classes(row.context),
        "stale_fields": list(overlay.stale_fields(row.key, row.context)),
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "span_panel/adopted/curate",
        vol.Required("device_id"): str,
        vol.Required("key"): vol.All(
            str, vol.Length(min=1, max=256), vol.Match(r"^[A-Za-z0-9_./-]+$")
        ),
        vol.Required("record"): vol.Schema(
            {
                vol.Optional("state_class"): vol.In(_STATE_CLASS_VALUES),
                vol.Optional("device_class"): vol.In(_DEVICE_CLASS_VALUES),
                vol.Optional("entity_category"): PROMOTED,
            }
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_adopted_curate(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Store one row's asserted metadata, or clear it, and rebuild the entity that reads it.

    Admin users pass the panel's device registry id -- the same handle
    `adopted/list` takes -- and a `key` that command reported. The rows are
    derived again here rather than the key being trusted: the store is keyed on
    wire addresses, so a key nothing publishes would be held forever, read by no
    entity and shown on no list.

    An empty `record` clears the row. Anything else is validated against the
    row's *current* declaration, and a refusal carries `curation`'s own code
    unchanged, so the editor renders the refusal it can explain rather than a
    generic one. What the schema can decide without the declaration -- enum
    membership, the one storable category, the key's shape -- is decided there,
    so only questions that need the wire reach this far.

    **A save's side effects are exactly three: the store, a reload, the reply.**
    Nothing here writes registry state, per this module's boundary. The reload is
    the half that is easy to miss: an entity description is fixed at
    construction, so a record reaches its entity only by that entity being built
    again -- and being built *with* it, because a state class that arrives after
    the first state is written is a statistics reset rather than a metadata
    change.
    """
    resolved = _resolve_panel_entry(hass, connection, msg)
    if resolved is None:
        return
    entry, runtime_data, snapshot = resolved

    key: str = msg["key"]
    candidates = _rows(
        hass,
        snapshot,
        entry.entry_id,
        pv_binding=runtime_data.pv_binding,
        bess_binding=runtime_data.bess_binding,
    )
    row = {candidate.key: candidate for candidate in candidates}.get(key)
    if row is None:
        connection.send_error(msg["id"], "unknown_key", f"No curatable row is keyed {key!r}")
        return

    previous = runtime_data.curation.record_for(key)
    record: CurationRecord | None = None
    if msg["record"]:
        try:
            record = validate_record(msg["record"], row.context)
        except CurationError as err:
            connection.send_error(msg["id"], err.code, str(err))
            return

    await async_save_record(hass, entry, key, record)
    # Asked for once the save is on disk, and started after this handler has
    # replied, never inside it.
    async_request_reload(hass, entry.entry_id)
    connection.send_result(
        msg["id"],
        {
            "record": {} if record is None else record_as_dict(record),
            "warnings": _warnings(record, previous),
        },
    )


def _warnings(record: CurationRecord | None, previous: CurationRecord | None) -> list[str]:
    """Name the consequences of a save that the saved record does not show on its face.

    Advisory rather than refusals -- the write has happened and the user asked
    for it -- and both are about the recorder rather than the entity, which is
    exactly why the record cannot show them.

    The first fires on what a save *leaves*, not on how it was spelled. A record
    narrowed to its other fields drops the state class exactly as clearing the
    whole record does, so a warning scoped to the clear would let the identical
    consequence go unsaid on the route a user is more likely to take. Losing a
    state class stops long-term statistics being compiled for the entity, and
    core raises its own `state_class_removed` repair against the ones already
    collected (`sensor/recorder.py`).

    Asserting `total_increasing` reinterprets the reading rather than describing
    it: the recorder reads a drop of more than a tenth as a meter reset and
    starts a new cycle, so a reading that legitimately falls manufactures
    consumption. It cannot co-fire with the first, which requires the save to
    have left no state class at all.
    """
    if record is None or record.state_class is None:
        if previous is not None and previous.state_class is not None:
            return ["statistics_removed"]
        return []
    if record.state_class is SensorStateClass.TOTAL_INCREASING:
        return ["total_increasing"]
    return []


def _rows(
    hass: HomeAssistant,
    snapshot: SpanPanelSnapshot,
    config_entry_id: str,
    *,
    pv_binding: PvBinding,
    bess_binding: BessBinding,
) -> list[_AdoptableRow]:
    """Every row on this panel a user may curate, in a deterministic order.

    Both halves of vendor extensibility, resolved through the same functions the
    entity builders use rather than beside them: `resolve_identifier` and
    `classify` for a device nobody modelled, `adoptable` and `resolve_platform`
    for a vendor property on a device this integration does model. A second
    derivation here would let the editor disagree with the entities it edits --
    offering a state class for a row that is really a control, or a key the
    curate command cannot resolve.

    `adoptable` is what decides which extension rows exist at all, so the cap and
    the wait-for-the-card deferral apply here exactly as they do to the entities:
    a row it declines has no entity, no card to group under and no name to show.

    Adopted declarations are sorted by `path` for the same reason `_create`
    sorts them, and the sort does the same job here: `adopted_unique_id` is
    deliberately non-injective, so two wire addresses can flatten onto one id,
    and the lexically first path claims it. **The other is skipped rather than
    listed**, mirroring `_create`, because a listed loser is not merely a row
    with no entity: `entity_id` resolves by (platform, unique_id), so it would
    report the *winner's* entity beside its own curation key -- inviting a record
    saved against an entity that will never read it, under a live entity_id
    saying it will. The skip is silent; `_create` already warns, naming both
    addresses, and a second line per list request would say nothing new.

    Claimed per platform, which is the scope the registry keys on: an entity is
    unique by (domain, integration, unique_id), so the same id under `sensor` and
    under `switch` is two entities and not a collision. `_create` runs once per
    platform and gets that scoping for free; one pass over every platform has to
    say so.

    Extension rows are sorted for a weaker version of the ordering reason:
    `adoptable` returns the already-registered rows first, so an unsorted list
    would reshuffle the card the moment a new row's entity appeared. They need no
    claim -- `extension_unique_id` carries the wire path verbatim and is
    injective by construction.
    """
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    rows: list[_AdoptableRow] = []
    claimed: set[tuple[Platform, str]] = set()

    for device in snapshot.adopted_devices:
        identifier = resolve_identifier(
            device_registry, snapshot.serial_number, device, config_entry_id=config_entry_id
        )
        card = device_registry.async_get_device_by_identifier((DOMAIN, identifier), config_entry_id)
        for declaration in sorted(device.properties, key=lambda row: row.path):
            platform = classify(declaration)
            unique_id = adopted_unique_id(identifier, declaration)
            if (platform, unique_id) in claimed:
                continue
            claimed.add((platform, unique_id))
            rows.append(
                _AdoptableRow(
                    key=adopted_curation_key(identifier, declaration),
                    path=declaration.path,
                    context=RowContext(
                        platform=platform,
                        datatype=declaration.datatype,
                        unit=declaration.unit,
                    ),
                    unique_id=unique_id,
                    device_identifier=identifier,
                    device_registry_id=None if card is None else card.id,
                    device_label=_device_label(card, adopted_device_label(device)),
                    name=humanised(declaration.property_id),
                    settable=declaration.settable,
                    adopted_device=True,
                )
            )

    for adopted in sorted(
        adoptable(
            snapshot,
            device_registry,
            entity_registry,
            config_entry_id=config_entry_id,
            pv_binding=pv_binding,
            bess_binding=bess_binding,
        ),
        key=lambda adopted: (adopted.device_identifier, adopted.row.path),
    ):
        extension, unique_id, identifier = adopted.row, adopted.unique_id, adopted.device_identifier
        key = extension_curation_key(adopted.subject, extension.path)
        card = device_registry.async_get_device_by_identifier((DOMAIN, identifier), config_entry_id)
        if key is None or card is None:
            # Neither happens: `adoptable` declines a subject with no scope, which
            # is exactly what `extension_curation_key` declines, and it declines a
            # card the registry does not hold. Both branches are the type system
            # holding those contracts to one answer rather than cases to handle.
            continue
        rows.append(
            _AdoptableRow(
                key=key,
                path=extension.path,
                context=RowContext(
                    platform=resolve_platform(entity_registry, unique_id, extension.datatype),
                    datatype=extension.datatype,
                    unit=extension.unit,
                ),
                unique_id=unique_id,
                device_identifier=identifier,
                device_registry_id=card.id,
                device_label=_device_label(card, identifier),
                name=f"{humanised(extension.node_id)} {humanised(extension.property_id)}",
                settable=extension.settable,
                adopted_device=False,
            )
        )

    return rows


def _device_label(card: dr.DeviceEntry | None, fallback: str) -> str:
    """Return what this card is called, preferring what the user renamed it to.

    A group heading has to be the name the user sees in their device list, or the
    editor is grouping rows under a device they cannot find. The fallback is for
    a card that does not exist yet -- an adopted device that arrived since the
    last setup -- where the wire's own label is the only name there is.
    """
    if card is None:
        return fallback
    return device_display_name(card) or fallback


def _resolve_panel_entry(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> tuple[ConfigEntry, SpanPanelRuntimeData, SpanPanelSnapshot] | None:
    """Resolve the panel device id in a request to the entry, its runtime data and its snapshot.

    Sends the refusal itself and answers None, so a handler's first line is the
    whole of its validation. The device is resolved by `resolve_panel_device`,
    the one function every command shares, so its refusals and their codes are
    topology's by construction rather than by keeping two copies in step.

    Runtime state is reached through `loaded_runtime_data`, per AGENTS.md's
    runtime-data guard: core deletes `runtime_data` on unload, and what is there
    on a loaded entry is whatever the owning integration put there.
    """
    resolved = resolve_panel_device(hass, connection, msg)
    if resolved is None:
        return None
    _panel_device, entry = resolved

    if entry.state is not ConfigEntryState.LOADED:
        connection.send_error(msg["id"], "not_loaded", "SPAN Panel integration is not loaded")
        return None

    runtime_data = loaded_runtime_data(entry)
    if runtime_data is None:
        connection.send_error(msg["id"], "not_loaded", "SPAN Panel integration is not loaded")
        return None

    return entry, runtime_data, runtime_data.coordinator.data
