"""Battery Power and PV Power on the panel's device, where the panel publishes them.

`battery_power` and `pv_power` are the panel's own power-flow totals: the eBus
`power-flows` node is a property of the distribution enclosure, the panel, and
each battery publishes its own power beside them. Battery Power was on the
Battery card from 2.0.8, and PV Power on the Solar card from 2.1.0, to
2.4.0b1, so the cards were built whenever the panel had any battery or any
solar, and deleting a card took the panel's reading with it. Now both are always on the panel's device, and each card is
built only while the unit it reads is published.

## The move

At every setup, before the platforms are forwarded, a row still on its card's
device is moved to the panel's device (`async_move_power_flows_to_panel`). It
is decided from the registry as it stands, so it needs no record and does
nothing once the rows are moved. A row not built at this setup, its battery or
solar gone, is moved too: left on the card, it would go with the card when the
card is deleted.

- **Area.** An entity with no area of its own is in its device's area. Where
  the row has none and the card's area differs from the panel's, the card's is
  written as the row's own, so the entity stays where it was. Where the card
  has none and the panel has one, nothing can keep the entity out of the
  panel's area, and the change is listed in the notice.
- **Name.** A row with no area of its own showed the card's name in front of
  its label, "Span Panel Battery Battery Power". On the panel's device it takes
  the card-named label, "Battery Battery Power", so the name shown stays
  "Span Panel Battery Battery Power" while neither device was renamed. A row
  with an area of its own showed its label alone and keeps the standard one. A
  new install uses the standard label on the panel's device. The row's
  `translation_key` is the marker the platforms read back
  (`power_flow_description`), and Home Assistant writes it again from the
  entity at every add, so it keeps itself. The registry `name` is never
  written.
- **Ids.** No entity id or unique id changes, so history and statistics carry
  on under the same entity id.
- **Disabled with its card.** A row disabled because its card was disabled
  (`disabled_by` `DEVICE`) is enabled by Home Assistant itself: a change of
  device makes it derive `disabled_by` again from the panel's device, and its
  disabled-entity handler then reloads the entry once, 30 seconds later. The
  move leaves `disabled_by` to Home Assistant, and the notice lists the row so
  its owner can disable it again. A row its owner disabled (`USER`) stays
  disabled and is not listed.

What the move writes for a card-named row, the label and the id base, is what
the platform's add writes for the entity a moment later; written here, a row
not built at this setup has them too.

## The notice

Raised after the platforms are set up, as the conversion notice is
(`conversion_repairs`): persistent, not fixable, severity `WARNING`, one per
entry and linked to it, raised only when there is a line to list. It lists
each moved row whose displayed name or area differs from before the move,
and each one enabled again because it had been disabled with its card. A later
run's lines follow the lines an earlier notice kept. It names the two entities
by their labels in the configured language, the ones the move read.

## Deleting a card before the move

A card that still holds its row has not been through the move: no setup has
reached it since the upgrade, as where the first one failed. Deleting the card
would take the panel's reading with it, so it is refused until a setup moves
the row (`power_flow_on_device`), whether or not the entry is loaded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, TypedDict

from homeassistant.core import HomeAssistant, callback
from homeassistant.generated import languages
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    translation,
)

from .const import DOMAIN
from .entity_resolver import entity_id_in_entry
from .entry_issues import EntryIssue, async_create_entry_issue
from .id_builder import build_panel_unique_id
from .notice_text import (
    area_name,
    distinct,
    lines_kept,
    markdown_list,
    one_line,
    panel_name,
)
from .runtime import SpanPanelConfigEntry
from .sensor_definitions import (
    BATTERY_POWER_FROM_BATTERY_CARD_SENSOR,
    BATTERY_POWER_SENSOR,
    PV_POWER_FROM_SOLAR_CARD_SENSOR,
    PV_POWER_SENSOR,
    SpanPanelDataSensorEntityDescription,
)
from .util import bess_device_identifier, pv_device_identifier

_TRANSLATION_KEY: Final = "power_flows_moved"

UPGRADE_URL: Final = "https://github.com/SpanPanel/span/blob/main/power-flows-upgrade.md"
"""The upgrade page the notice links to, passed as a placeholder: Home Assistant refuses a URL in a translation."""

_NAMES: Final = "names"
_AREAS: Final = "areas"
_ENABLED: Final = "enabled"
"""The notice's lists: each placeholder's name, and the key its lines are kept under in the issue's data."""


class _AreaKept(TypedDict, total=False):
    """The card's area, for a moved row whose card was in another area than the panel's device, so the row stays where it was.

    Absent otherwise, and the row takes the panel's device's area, as a row
    with none of its own does. Passed to `async_update_entity` as keyword
    arguments, which leaves an area it is not given alone.
    """

    area_id: str


@dataclass(frozen=True, slots=True)
class PowerFlow:
    """One of the panel's power-flow totals that a card carried, and the card it moves off."""

    standard: SpanPanelDataSensorEntityDescription
    card_named: SpanPanelDataSensorEntityDescription
    card_identifier: Callable[[str], str]
    """The card's registry identifier, from the panel's serial."""
    placeholder: str
    """The notice's placeholder for the entity's label."""

    def unique_id(self, serial: str) -> str:
        """Return the sensor's unique id, which the move leaves as it is."""
        return build_panel_unique_id(serial, self.standard.key)


BATTERY_POWER_FLOW: Final = PowerFlow(
    BATTERY_POWER_SENSOR,
    BATTERY_POWER_FROM_BATTERY_CARD_SENSOR,
    bess_device_identifier,
    placeholder="battery_power",
)
PV_POWER_FLOW: Final = PowerFlow(
    PV_POWER_SENSOR, PV_POWER_FROM_SOLAR_CARD_SENSOR, pv_device_identifier, placeholder="pv_power"
)
POWER_FLOWS: Final = (BATTERY_POWER_FLOW, PV_POWER_FLOW)


@dataclass(frozen=True, slots=True)
class MovedPowerFlow:
    """A row the move put on the panel's device, as Home Assistant showed it before."""

    entity_id: str
    composed_name: str
    """`async_get_full_entity_name` before the move."""
    friendly_name: str
    """`async_get_legacy_friendly_name`, the state's `friendly_name`, before the move."""
    area_id: str | None
    """The effective area before the move."""
    disabled_by: er.RegistryEntryDisabler | None
    """`disabled_by` before the move."""


@dataclass(frozen=True, slots=True)
class PowerFlowsMoved:
    """What one setup's move did: each row it moved, and the labels the notice names them by."""

    rows: tuple[MovedPowerFlow, ...]
    labels: Mapping[str, str]
    """Each flow's own label in the configured language, by its notice placeholder."""


@callback
def power_flow_description(
    registry: er.EntityRegistry, entry_id: str, serial: str, flow: PowerFlow
) -> SpanPanelDataSensorEntityDescription:
    """Return the description to build the sensor from: card-named where the move made its row so."""
    entity_id = entity_id_in_entry(registry, entry_id, "sensor", flow.unique_id(serial))
    row = registry.async_get(entity_id) if entity_id is not None else None
    if row is not None and row.translation_key == flow.card_named.translation_key:
        return flow.card_named
    return flow.standard


def _row_on_its_card(
    hass: HomeAssistant, entry_id: str, serial: str, flow: PowerFlow
) -> tuple[er.RegistryEntry, dr.DeviceEntry] | None:
    """Return a flow's row in this entry and the card it is on, if it is still on its card."""
    registry = er.async_get(hass)
    entity_id = entity_id_in_entry(registry, entry_id, "sensor", flow.unique_id(serial))
    row = registry.async_get(entity_id) if entity_id is not None else None
    card = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, flow.card_identifier(serial)), entry_id
    )
    if row is None or card is None or row.device_id != card.id:
        return None
    return row, card


@callback
def power_flow_on_device(hass: HomeAssistant, entry: SpanPanelConfigEntry, device_id: str) -> bool:
    """Return whether the device is a card that still holds this entry's Battery Power or PV Power.

    Answered from the registry alone, so it holds while the entry is not
    loaded: the entry's unique id is the panel's serial, which setup requires.
    """
    serial = entry.unique_id
    return serial is not None and any(
        on_card is not None and on_card[1].id == device_id
        for on_card in (
            _row_on_its_card(hass, entry.entry_id, serial, flow) for flow in POWER_FLOWS
        )
    )


async def async_move_power_flows_to_panel(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, serial: str, panel_device_id: str
) -> PowerFlowsMoved | None:
    """Move each power-flow row still on its card to the panel's device; None where none is on its card.

    Call it once the panel's device is registered and before the platforms are
    forwarded. A row already on the panel's device, or on any device but its
    card, is left exactly as it is.
    """
    on_cards = [
        (flow, *on_card)
        for flow in POWER_FLOWS
        if (on_card := _row_on_its_card(hass, entry.entry_id, serial, flow)) is not None
    ]
    if not on_cards:
        return None
    registry = er.async_get(hass)
    panel = dr.async_get(hass).async_get(panel_device_id)
    if panel is None:
        # Setup registers it a moment earlier (`ensure_device_registered`).
        raise LookupError(f"The panel's device {panel_device_id} is not registered")
    panel_area = dr.async_get_effective_area_id(hass, panel)
    labels, id_bases = await _async_load_labels(hass)
    moved: list[MovedPowerFlow] = []
    for flow, row, card in on_cards:
        moved.append(
            MovedPowerFlow(
                entity_id=row.entity_id,
                composed_name=er.async_get_full_entity_name(hass, row),
                friendly_name=er.async_get_legacy_friendly_name(hass, row),
                area_id=er.async_get_effective_area_id(hass, row),
                disabled_by=row.disabled_by,
            )
        )
        if row.area_id is not None:
            # Its label alone was shown, and stays the standard one.
            registry.async_update_entity(row.entity_id, device_id=panel_device_id)
            continue
        card_area = dr.async_get_effective_area_id(hass, card)
        area: _AreaKept = (
            {"area_id": card_area} if card_area is not None and card_area != panel_area else {}
        )
        name_key = _name_key(flow.card_named)
        registry.async_update_entity(
            row.entity_id,
            device_id=panel_device_id,
            translation_key=flow.card_named.translation_key,
            original_name=labels[name_key],
            **area,
        )
        registry.async_get_or_create(
            "sensor", DOMAIN, row.unique_id, object_id_base=id_bases[name_key]
        )
    return PowerFlowsMoved(
        rows=tuple(moved),
        labels={flow.placeholder: labels[_name_key(flow.standard)] for flow in POWER_FLOWS},
    )


async def _async_load_labels(hass: HomeAssistant) -> tuple[dict[str, str], dict[str, str]]:
    """Return this integration's entity labels in the configured language, and in the language of entity ids.

    Chosen as Home Assistant's entity platform chooses them, so a label written
    here is the one the platform's add writes.
    """
    language = hass.config.language
    labels = await translation.async_get_translations(hass, language, "entity", {DOMAIN})
    id_language = (
        language if language in languages.NATIVE_ENTITY_IDS else languages.DEFAULT_LANGUAGE
    )
    if id_language == language:
        return labels, labels
    return labels, await translation.async_get_translations(hass, id_language, "entity", {DOMAIN})


def _name_key(description: SpanPanelDataSensorEntityDescription) -> str:
    """Return the translation key of a sensor description's label."""
    return f"component.{DOMAIN}.entity.sensor.{description.translation_key}.name"


def power_flows_notice_issue_id(entry_id: str) -> str:
    """Issue id for one entry's notice of the moved power flows."""
    return EntryIssue.POWER_FLOWS_MOVED.issue_id(entry_id)


@callback
def async_raise_power_flows_notice(
    hass: HomeAssistant, entry: SpanPanelConfigEntry, moved: PowerFlowsMoved | None
) -> None:
    """Raise the notice for each moved row whose displayed name or area changed, or that was enabled again, if any.

    Call it once the platforms are set up, so each name after the move is the
    one Home Assistant composes for the row as the platforms left it.
    """
    if moved is None:
        return
    registry = er.async_get(hass)
    areas = ar.async_get(hass)
    names: list[str] = []
    area_changes: list[str] = []
    enabled: list[str] = []
    for before in moved.rows:
        row = registry.async_get(before.entity_id)
        if row is None:
            continue
        composed = er.async_get_full_entity_name(hass, row)
        friendly = er.async_get_legacy_friendly_name(hass, row)
        names.extend(
            one_line(f"{name_before} → {name_after}")
            for name_before, name_after in (
                (before.composed_name, composed),
                (before.friendly_name, friendly),
            )
            if name_after != name_before
        )
        shown = composed or row.entity_id
        area_after = er.async_get_effective_area_id(hass, row)
        if area_after != before.area_id:
            area_changes.append(
                one_line(
                    f"{shown}: {area_name(areas, before.area_id)} → {area_name(areas, area_after)}"
                )
            )
        if before.disabled_by is er.RegistryEntryDisabler.DEVICE and row.disabled_by is None:
            enabled.append(one_line(shown))
    names = distinct(names)
    if not (names or area_changes or enabled):
        return

    issue_id = power_flows_notice_issue_id(entry.entry_id)
    earlier = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    lists = {
        _NAMES: [*lines_kept(earlier, _NAMES), *names],
        _AREAS: [*lines_kept(earlier, _AREAS), *area_changes],
        _ENABLED: [*lines_kept(earlier, _ENABLED), *enabled],
    }
    ir.async_delete_issue(hass, DOMAIN, issue_id)
    async_create_entry_issue(
        hass,
        entry,
        EntryIssue.POWER_FLOWS_MOVED,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=_TRANSLATION_KEY,
        translation_placeholders={
            "panel": panel_name(hass, entry),
            "upgrade_url": UPGRADE_URL,
            **moved.labels,
            **{listed: markdown_list(lines) for listed, lines in lists.items()},
        },
        data={
            "entry_id": entry.entry_id,
            **{listed: "\n".join(lines) for listed, lines in lists.items()},
        },
    )
