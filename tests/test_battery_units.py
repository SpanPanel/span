"""Each battery the battery card does not read gets a card and entities of its own.

The `{serial}_bess` card reads the battery `bess_binding` binds it to, or the
batteries together. Every other battery gets the card `{serial}_bess_{key}`,
keyed by its `batteries` key, with the battery card's state of charge,
metadata, telemetry and link. The panel's own battery power flow stays on the
`{serial}_bess` card alone: it is a site figure. A card follows its battery by
device id: where the battery's key moves -- a serial published late, or
another unit under the same device id -- the next setup re-keys the card in
place, its device and entity ids kept.

The scenarios run the integration's real setup over a replayed capture with a
second battery derived beside the captured one (`with_second_battery`), as
`test_bess_binding` does. The second battery's serial and values are
synthetic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
import json
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.typing import WebSocketGenerator
from span_panel_api import ExtensionSubject, SpanBatterySnapshot, SpanPanelSnapshot

from custom_components.span_panel.adoption import adopted_identifier
from custom_components.span_panel.bess_binding import (
    UNDECIDED_BESS_BINDING,
    BessBinding,
    async_forget_bess_binding,
    own_card_unique_ids,
)
from custom_components.span_panel.const import BESS_CONNECTED_KEY, DOMAIN
from custom_components.span_panel.curation import CurationRecord, async_save_record
from custom_components.span_panel.diagnostics import async_get_config_entry_diagnostics
from custom_components.span_panel.diagnostics_masking import MASKED_SERIAL
from custom_components.span_panel.entity_resolver import resolve_circuit_id
from custom_components.span_panel.extension import (
    battery_subject,
    extension_curation_key,
    extension_device_identifier,
    extension_unique_id,
)
from custom_components.span_panel.frontend import async_get_favorites
from custom_components.span_panel.helpers import identity_digest, resolve_battery_display_suffixes
from custom_components.span_panel.id_builder import (
    build_bess_unique_id,
    build_bess_unit_unique_id,
    build_binary_sensor_unique_id,
    build_circuit_unique_id,
    build_panel_unique_id,
)
from custom_components.span_panel.sensor_definitions import (
    BESS_METADATA_SENSORS,
    BESS_TELEMETRY_SENSORS,
    BESS_UNIT_POWER_SENSOR,
)
from custom_components.span_panel.util import (
    SUB_DEVICE_BESS,
    battery_key_of_device_identifier,
    bess_device_identifier,
    bess_unit_device_identifier,
    classify_sub_device_identifier,
    evse_device_identifier,
)

from .captures_replay import (
    CAPTURES,
    RetainedTree,
    renamed_devices,
    snapshot as snapshot_of,
    unfed_hosted_circuit,
    with_circuit_feeding,
    with_second_battery,
    without_device,
    without_topics,
)
from .replayed_panel import Panel, install_replay, replayed_panels
from .test_bess_binding import (
    NEWCOMER_SERIAL,
    SECOND_SERIAL,
    assert_departure_reads_nothing,
    legacy_device,
    legacy_serial,
    one_battery,
    renumbered,
    second_device,
    stored_own_cards,
    two_batteries,
    with_serial_unpublished,
    without_serial,
)

UNIT_DESCRIPTIONS: Final = (
    "battery_level",
    "vendor",
    "model",
    "part_number",
    "serial_number",
    "firmware_version",
    "nameplate_capacity",
    "soe_kwh",
    "meter_power",
    "communication_state",
)
"""Every sensor an own card carries where its battery publishes telemetry, by description key."""

BATTERY_POWER: Final = "batteryPowerW"

BESS_TYPE: Final = "energy.ebus.device.bess"

VENDOR_NODE: Final = "acme-pack"
VENDOR_PATH: Final = (VENDOR_NODE, "cell-temperature")

OTHER_INTEGRATION: Final = "another_integration"
"""The domain of an identifier another integration put on one of this entry's devices."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def device(hass: HomeAssistant, panel: Panel, identifier: str) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, identifier), panel.entry.entry_id
    )


def own_card(hass: HomeAssistant, panel: Panel, key: str) -> dr.DeviceEntry:
    found = device(hass, panel, bess_unit_device_identifier(panel.serial, key))
    assert found is not None, f"no card of its own for battery {key}"
    return found


def legacy_card_device(hass: HomeAssistant, panel: Panel) -> dr.DeviceEntry:
    found = device(hass, panel, bess_device_identifier(panel.serial))
    assert found is not None, "no battery card"
    return found


def own_cards(hass: HomeAssistant, entry_id: str) -> set[str]:
    """Return the battery key of every own battery card the entry registers."""
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry is not None and entry.unique_id is not None
    serial = entry.unique_id
    return {
        key
        for entry in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
        for domain, identifier in entry.identifiers
        if domain == DOMAIN
        and (key := battery_key_of_device_identifier(serial, identifier)) is not None
    }


def entities_on(hass: HomeAssistant, card: dr.DeviceEntry) -> dict[str, er.RegistryEntry]:
    return {
        entity.unique_id: entity
        for entity in er.async_entries_for_device(er.async_get(hass), card.id, True)
    }


def state_of(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state.state


def unit_ids(serial: str, key: str, descriptions: tuple[str, ...]) -> set[str]:
    return {build_bess_unit_unique_id(serial, key, description) for description in descriptions}


def with_vendor_reading(tree: RetainedTree, device_id: str, value: str) -> RetainedTree:
    """`tree` with this battery declaring and publishing one vendor reading, a property no capability names."""
    result = {other: dict(topics) for other, topics in tree.items()}
    parsed = json.loads(result[device_id]["$description"])
    node, prop = VENDOR_PATH
    parsed["nodes"][node] = {
        "name": node,
        "type": "energy.ebus.capability.vendor.acme.pack",
        "properties": {prop: {"name": "Cell temperature", "datatype": "float", "unit": "°C"}},
    }
    result[device_id]["$description"] = json.dumps(parsed)
    result[device_id][f"{node}/{prop}"] = value
    return result


def fed_by_a_circuit(tree: RetainedTree, device_id: str) -> tuple[RetainedTree, str]:
    """Return the tree with a hosted circuit feeding battery `device_id`, and that circuit's id.

    Fed as a panel states it, on the circuit (`connection/feeds-device-*`),
    which every circuit of the capture already declares. The circuit is the
    one in the lowest breaker space, so the choice does not depend on order.
    """
    replayed = snapshot_of(tree)
    circuit_id = min(
        (cid for cid, circuit in replayed.circuits.items() if circuit.tabs),
        key=lambda cid: min(replayed.circuits[cid].tabs),
    )
    result = {other: dict(topics) for other, topics in tree.items()}
    result[circuit_id]["connection/feeds-device-id"] = device_id
    result[circuit_id]["connection/feeds-device-status"] = "OK"
    result[circuit_id]["connection/feeds-device-type"] = BESS_TYPE
    return result, circuit_id


def circuit_keyed_second_battery() -> tuple[RetainedTree, RetainedTree, str]:
    """One battery, and the same panel with a second one no serial names, keyed by its feeding circuit."""
    one = one_battery()
    fed, circuit_id = fed_by_a_circuit(
        without_serial(two_batteries(one), second_device(one)), second_device(one)
    )
    assert circuit_id in snapshot_of(fed).batteries, "the second battery is not keyed by it"
    return one, fed, circuit_id


# ---------------------------------------------------------------------------
# A second battery
# ---------------------------------------------------------------------------


async def test_a_second_battery_gets_its_own_device_and_entities(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """At the setup that sees it: its card, linked to the panel, and the battery card's entities, read from it."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)

    await panel.restart_on(two)

    legacy = legacy_card_device(hass, panel)
    card = own_card(hass, panel, SECOND_SERIAL)
    assert (card.name, card.manufacturer, card.model, card.serial_number, card.sw_version) == (
        f"{legacy.name} (Synthetic One)",
        "Synthetic Storage",
        "Synthetic One",
        SECOND_SERIAL,
        "1.0.0",
    )
    assert card.via_device_id == panel.runtime.panel_device_id
    assert own_cards(hass, panel.entry.entry_id) == {SECOND_SERIAL}

    on_card = entities_on(hass, card)
    link = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "bess_connected")
    assert set(on_card) == unit_ids(panel.serial, SECOND_SERIAL, UNIT_DESCRIPTIONS) | {link}
    assert build_panel_unique_id(panel.serial, BATTERY_POWER) not in on_card, "a site figure"
    assert on_card[link].domain == "binary_sensor"

    def reading(description: str) -> str:
        unique_id = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, description)
        return state_of(hass, on_card[unique_id].entity_id)

    assert {
        description: reading(description)
        for description in ("battery_level", "vendor", "model", "soe_kwh", "meter_power")
    } == {
        "battery_level": "50.0",
        "vendor": "Synthetic Storage",
        "model": "Synthetic One",
        "soe_kwh": "40.5",
        "meter_power": "-1200.0",
    }
    # Nothing reports the second battery's link, so it is unknown, never off.
    assert state_of(hass, on_card[link].entity_id) == "unknown"
    # Off by default, as on the battery card.
    communication = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "communication_state")
    assert on_card[communication].disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # The card follows its battery in the running session.
    moved = {other: dict(topics) for other, topics in two.items()}
    moved[second_device(one)]["soc/soc"] = "60.0"
    await panel.push(moved)
    assert reading("battery_level") == "60.0"


async def test_an_own_card_has_only_the_telemetry_its_battery_publishes(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Gated as the battery card gates its own: a reading the battery does not publish is no entity."""
    one = one_battery()
    two = without_topics(two_batteries(one), second_device(one), "status/communication-state")
    panel = panels(one)
    await panel.set_up(one)

    await panel.restart_on(two)

    on_card = entities_on(hass, own_card(hass, panel, SECOND_SERIAL))
    assert build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "meter_power") in on_card
    assert (
        build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "communication_state")
        not in on_card
    )


async def test_an_own_card_s_link_reads_unknown_while_the_panel_is_offline(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Neither the last reading held nor off while the broker is lost, and the battery's own once it is back."""
    one, fed, circuit_id = circuit_keyed_second_battery()
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(fed)
    link = panel.entity_id(
        "binary_sensor", build_bess_unit_unique_id(panel.serial, circuit_id, BESS_CONNECTED_KEY)
    )
    # Its feeding circuit reports the link, so there is a reading to hold.
    assert state_of(hass, link) == "on"

    await panel.report_connection(False)
    assert panel.runtime.coordinator.panel_offline is True
    assert state_of(hass, link) == "unknown"

    await panel.report_connection(True)
    assert panel.runtime.coordinator.panel_offline is False
    assert state_of(hass, link) == "on"


async def test_an_upgrade_with_two_batteries_gives_the_other_its_own_card(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The battery card binds to the battery it showed; only the other gets a card."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.unload()
    # The release before this one kept no record.
    await async_forget_bess_binding(hass, panel.entry)

    await panel.set_up(two)

    assert own_cards(hass, panel.entry.entry_id) == {SECOND_SERIAL}
    soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "battery_level")
    )
    assert state_of(hass, soc) == "50.0"


async def test_own_card_names_are_distinct_under_every_suffix_collision(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Two batteries of one model and no feeding circuit: numbered in key order, not named alike."""
    one = one_battery()
    same = with_second_battery(one, device_id=second_device(one), serial=SECOND_SERIAL)
    panel = panels(same)

    await panel.set_up(same)

    legacy = legacy_card_device(hass, panel)
    assert own_cards(hass, panel.entry.entry_id) == {SECOND_SERIAL, legacy_serial(one)}
    assert legacy_serial(one) > SECOND_SERIAL
    names = [own_card(hass, panel, key).name for key in (SECOND_SERIAL, legacy_serial(one))]
    assert names == [f"{legacy.name} (1)", f"{legacy.name} (2)"]


def _with_batteries(
    snapshot: SpanPanelSnapshot, **batteries: SpanBatterySnapshot
) -> SpanPanelSnapshot:
    return replace(snapshot, batteries=batteries)


def _circuits(snapshot: SpanPanelSnapshot) -> tuple[str, str]:
    """Two circuits of the capture with distinct names, each in breaker spaces."""
    named = [
        circuit_id
        for circuit_id, circuit in snapshot.circuits.items()
        if circuit.name and circuit.tabs and not circuit.measures_outside_panel
    ]
    first, second = named[0], named[1]
    assert snapshot.circuits[first].name != snapshot.circuits[second].name
    return first, second


def test_battery_suffixes_follow_the_feeding_circuit_then_the_model_then_an_ordinal() -> None:
    base = snapshot_of(one_battery())
    first, _ = _circuits(base)
    first_name = base.circuits[first].name

    fed_and_unfed = _with_batteries(
        base,
        a=SpanBatterySnapshot(feed_circuit_id=first, model="Synthetic One"),
        b=SpanBatterySnapshot(model="Synthetic Two"),
        c=SpanBatterySnapshot(),
    )
    assert resolve_battery_display_suffixes(fed_and_unfed, use_circuit_numbers=False) == {
        "a": first_name,
        "b": "Synthetic Two",
        "c": "1",
    }

    numbers = resolve_battery_display_suffixes(fed_and_unfed, use_circuit_numbers=True)
    assert numbers["a"].startswith("Circuit ")
    assert numbers["a"] != first_name

    # One lone battery still has a suffix, should a card of its own need one.
    lone = _with_batteries(base, a=SpanBatterySnapshot())
    assert resolve_battery_display_suffixes(lone, use_circuit_numbers=False) == {"a": "1"}


def test_battery_suffixes_that_collide_fall_back_until_distinct() -> None:
    base = snapshot_of(one_battery())
    first, second = _circuits(base)
    renamed = replace(
        base,
        circuits={
            **base.circuits,
            second: replace(base.circuits[second], name=base.circuits[first].name),
        },
    )

    same_circuit_name = _with_batteries(
        renamed,
        a=SpanBatterySnapshot(feed_circuit_id=first),
        b=SpanBatterySnapshot(feed_circuit_id=second),
    )
    by_positions = resolve_battery_display_suffixes(same_circuit_name, use_circuit_numbers=False)
    assert by_positions == resolve_battery_display_suffixes(
        same_circuit_name, use_circuit_numbers=True
    )
    assert len(set(by_positions.values())) == 2

    same_model = _with_batteries(
        base,
        b=SpanBatterySnapshot(model="Synthetic One"),
        a=SpanBatterySnapshot(model="Synthetic One"),
        c=SpanBatterySnapshot(model="Synthetic Two"),
    )
    assert resolve_battery_display_suffixes(same_model, use_circuit_numbers=False) == {
        "a": "1",
        "b": "2",
        "c": "Synthetic Two",
    }

    # An ordinal never repeats a suffix another battery holds.
    numbered_model = _with_batteries(
        base,
        a=SpanBatterySnapshot(),
        b=SpanBatterySnapshot(model="1"),
    )
    assert resolve_battery_display_suffixes(numbered_model, use_circuit_numbers=False) == {
        "a": "2",
        "b": "1",
    }


def test_same_model_batteries_are_numbered_by_device_id_not_by_key() -> None:
    """A battery keeps its number when its key moves; without a device id, the key orders it."""
    base = snapshot_of(one_battery())
    model = "Synthetic One"
    before = _with_batteries(
        base,
        a=SpanBatterySnapshot(model=model, device_id="sp3-000000-001-b"),
        b=SpanBatterySnapshot(model=model, device_id="sp3-000000-001-a"),
    )
    assert resolve_battery_display_suffixes(before, use_circuit_numbers=False) == {
        "a": "2",
        "b": "1",
    }
    moved = _with_batteries(
        base,
        z=SpanBatterySnapshot(model=model, device_id="sp3-000000-001-b"),
        b=SpanBatterySnapshot(model=model, device_id="sp3-000000-001-a"),
    )
    assert resolve_battery_display_suffixes(moved, use_circuit_numbers=False) == {
        "z": "2",
        "b": "1",
    }


LATE_SERIAL: Final = "zz000000000002yy"
"""A second battery's serial that sorts after the first's, so a key order would renumber both."""


def _late_serial(one: RetainedTree) -> tuple[RetainedTree, RetainedTree]:
    """Return the second battery keyed by its device id, then by a serial it publishes late."""
    after = with_second_battery(one, device_id=second_device(one), serial=LATE_SERIAL)
    return with_serial_unpublished(after, second_device(one)), after


def _replaced(one: RetainedTree) -> tuple[RetainedTree, RetainedTree]:
    """Return a second battery of the first's model, then another unit under its device id whose serial sorts after the first's."""
    two = with_second_battery(one, device_id=second_device(one), serial=SECOND_SERIAL)
    return two, replaced(two, second_device(one), LATE_SERIAL)


@pytest.mark.parametrize("trees", [_late_serial, _replaced], ids=["late-serial", "replaced"])
async def test_same_model_batteries_keep_their_numbers_when_a_key_moves(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    trees: Callable[[RetainedTree], tuple[RetainedTree, RetainedTree]],
) -> None:
    """Two batteries of one model, each with a card of its own: each card keeps its `(1)` or `(2)`.

    The second battery's key moves past the first's, which a numbering in key
    order would answer by swapping the two names.
    """
    one = one_battery()
    before, after = trees(one)
    panel = panels(before)
    await panel.set_up(before)
    cards = [own_card(hass, panel, key) for key in own_cards(hass, panel.entry.entry_id)]
    names = {card.id: card.name for card in cards}
    assert sorted(name[-3:] for name in names.values() if name is not None) == ["(1)", "(2)"]

    await panel.restart_on(after)

    assert own_cards(hass, panel.entry.entry_id) == {legacy_serial(one), LATE_SERIAL}
    registry = dr.async_get(hass)
    assert {card_id: _name(registry, card_id) for card_id in names} == names


def _name(registry: dr.DeviceRegistry, device_id: str) -> str | None:
    device = registry.async_get(device_id)
    assert device is not None
    return device.name


async def test_unbound_setups_give_every_battery_its_own_card_and_the_card_the_aggregate(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A first setup that sees two batteries: each has a card, and the battery card reads them together."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(two)

    await panel.set_up(two)

    assert own_cards(hass, panel.entry.entry_id) == {SECOND_SERIAL, legacy_serial(one)}
    together = panel.entity_id(
        "sensor", build_panel_unique_id(panel.serial, "storage_battery_percentage")
    )
    assert state_of(hass, together) == "75.0"
    legacy_soc = snapshot_of(one).batteries[legacy_serial(one)].soe_percentage
    readings = {
        key: state_of(
            hass,
            panel.entity_id(
                "sensor", build_bess_unit_unique_id(panel.serial, key, "battery_level")
            ),
        )
        for key in (SECOND_SERIAL, legacy_serial(one))
    }
    assert readings == {SECOND_SERIAL: "50.0", legacy_serial(one): str(legacy_soc)}


# ---------------------------------------------------------------------------
# Batteries leaving, and a key that moves
# ---------------------------------------------------------------------------


async def test_a_departed_battery_leaves_its_own_card_unavailable(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Every reading goes unknown and then unavailable, never 0; the other cards are untouched and no device is removed.

    The update carrying the departure writes every reading as unknown. The
    battery leaving changes the devices the panel declares, so the entry then
    reloads, and the setup after it builds nothing for the battery: its card
    and entities stay registered, with nothing to provide them.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    card = own_card(hass, panel, SECOND_SERIAL)
    legacy = legacy_card_device(hass, panel)
    legacy_before = {
        uid: state_of(hass, entity.entity_id)
        for uid, entity in entities_on(hass, legacy).items()
        if not entity.disabled_by
    }
    devices_before = {
        d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    }
    watched = [
        entity.entity_id for entity in entities_on(hass, card).values() if not entity.disabled_by
    ]

    await assert_departure_reads_nothing(hass, panel, one, watched)

    readings = {
        uid: state_of(hass, entity.entity_id)
        for uid, entity in entities_on(hass, card).items()
        if not entity.disabled_by
    }
    assert readings
    assert set(readings.values()) == {"unavailable"}
    assert {
        uid: state_of(hass, entity.entity_id)
        for uid, entity in entities_on(hass, legacy).items()
        if not entity.disabled_by
    } == legacy_before
    assert {
        d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    } == devices_before


async def test_the_bound_battery_leaving_changes_no_own_card(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The battery card's entities read unknown (`test_bess_binding`); the other battery's card reads on."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    card = own_card(hass, panel, SECOND_SERIAL)
    before = {
        uid: state_of(hass, entity.entity_id)
        for uid, entity in entities_on(hass, card).items()
        if not entity.disabled_by
    }

    devices = {
        device.id
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    }

    await panel.push(without_device(two, legacy_device(one)))

    assert {
        uid: state_of(hass, entity.entity_id)
        for uid, entity in entities_on(hass, card).items()
        if not entity.disabled_by
    } == before
    # No device is deleted: the battery card and this one both stay.
    assert {
        device.id
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    } == devices


REPLACEMENT_SERIAL: Final = "aa000000000003yy"
"""A second battery's replacement: another serial under the panel-assigned device id the first had."""


def replaced(tree: RetainedTree, device_id: str, serial: str) -> RetainedTree:
    """`tree` with battery `device_id` replaced by another unit: its serial and readings, under the same device id."""
    result = {other: dict(topics) for other, topics in tree.items()}
    result[device_id].update(
        {"info/serial-number": serial, "soc/soc": "20.0", "info/firmware-version": "2.0.0"}
    )
    return result


def card_rows(hass: HomeAssistant, card: dr.DeviceEntry) -> dict[str, str]:
    """`{entity id: unique id}` of every row on a card, disabled ones included."""
    return {entity.entity_id: entity.unique_id for entity in entities_on(hass, card).values()}


def rekeyed_rows(rows: dict[str, str], old_key: str, new_key: str) -> dict[str, str]:
    """`rows` with each unique id built for battery `old_key` built for `new_key` instead, entity ids kept."""
    return {
        entity_id: unique_id.replace(f"_bess_{old_key}_", f"_bess_{new_key}_").replace(
            f"_bess_{old_key}/", f"_bess_{new_key}/"
        )
        for entity_id, unique_id in rows.items()
    }


def vendor_curation_key(key: str) -> str:
    curation_key = extension_curation_key(
        ExtensionSubject(kind="battery", instance_key=key), "/".join(VENDOR_PATH)
    )
    assert curation_key is not None
    return curation_key


async def test_a_moved_key_reads_on_and_keeps_its_card_at_the_next_setup(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A serial the second battery publishes late moves its key from its device id to the serial.

    The serial is declared from the start, so publishing it is a value and
    reloads nothing. The card keeps reading the battery in the running session,
    found by its device id. The next setup re-keys the card to the new key in
    place: the same device, the same entity ids, every unique id and the
    vendor reading's curation record under the new key.
    """
    one = one_battery()
    two = with_vendor_reading(two_batteries(one), second_device(one), "12.5")
    unserialled = with_serial_unpublished(two, second_device(one))
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(unserialled)
    # A card is registered by the setup that creates it; its vendor readings join it at the next.
    await panel.restart_on(unserialled)
    old_key = second_device(one)
    assert own_cards(hass, panel.entry.entry_id) == {old_key}
    old_card = own_card(hass, panel, old_key)
    await async_save_record(
        hass, panel.entry, vendor_curation_key(old_key), CurationRecord(promote=True)
    )
    before = card_rows(hass, old_card)
    assert any("/" in unique_id for unique_id in before.values()), "the vendor reading's row"
    old_soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, old_key, "battery_level")
    )
    assert state_of(hass, old_soc) == "50.0"

    serialled = {other: dict(topics) for other, topics in two.items()}
    serialled[second_device(one)]["soc/soc"] = "55.0"
    await panel.push(serialled)
    assert state_of(hass, old_soc) == "55.0"

    await panel.restart_on(serialled)

    assert own_cards(hass, panel.entry.entry_id) == {SECOND_SERIAL}
    card = own_card(hass, panel, SECOND_SERIAL)
    assert card.id == old_card.id
    assert card_rows(hass, card) == rekeyed_rows(before, old_key, SECOND_SERIAL)
    assert old_key not in "".join(card_rows(hass, card).values())
    new_soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "battery_level")
    )
    assert new_soc == old_soc
    assert state_of(hass, new_soc) == "55.0"
    curated = panel.runtime.curation.as_dicts()
    assert vendor_curation_key(SECOND_SERIAL) in curated
    assert vendor_curation_key(old_key) not in curated
    assert await stored_own_cards(hass, panel) == {second_device(one): SECOND_SERIAL}


async def test_a_replaced_battery_keeps_its_card_and_entities(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Another unit under the same device id, with another serial: the card is re-keyed to it, its entity ids and history kept.

    The card then describes the new unit.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    old_card = own_card(hass, panel, SECOND_SERIAL)
    before = card_rows(hass, old_card)
    soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "battery_level")
    )
    assert state_of(hass, soc) == "50.0"
    devices_before = {
        d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    }

    await panel.restart_on(replaced(two, second_device(one), REPLACEMENT_SERIAL))

    assert own_cards(hass, panel.entry.entry_id) == {REPLACEMENT_SERIAL}
    card = own_card(hass, panel, REPLACEMENT_SERIAL)
    assert card.id == old_card.id
    assert (card.serial_number, card.sw_version) == (REPLACEMENT_SERIAL, "2.0.0")
    assert card_rows(hass, card) == rekeyed_rows(before, SECOND_SERIAL, REPLACEMENT_SERIAL)
    assert state_of(hass, soc) == "20.0"
    assert {
        d.id for d in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    } == devices_before


async def test_a_renumbered_device_id_under_the_same_serial_only_rewrites_the_record(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The panel gives the battery another device id; its key, the serial, stays, and so does everything on its card.

    The record follows the new device id, so a replacement under it later is
    still the same card's.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    old_card = own_card(hass, panel, SECOND_SERIAL)
    before = card_rows(hass, old_card)
    renumbered_id = f"{second_device(one)}-renumbered"
    renumbered = renamed_devices(two, {second_device(one): renumbered_id})
    assert snapshot_of(renumbered).batteries[SECOND_SERIAL].device_id == renumbered_id

    await panel.restart_on(renumbered)

    assert await stored_own_cards(hass, panel) == {renumbered_id: SECOND_SERIAL}
    assert own_card(hass, panel, SECOND_SERIAL).id == old_card.id
    assert card_rows(hass, old_card) == before

    await panel.restart_on(replaced(renumbered, renumbered_id, REPLACEMENT_SERIAL))

    assert own_card(hass, panel, REPLACEMENT_SERIAL).id == old_card.id
    assert card_rows(hass, old_card) == rekeyed_rows(before, SECOND_SERIAL, REPLACEMENT_SERIAL)


async def test_a_re_key_whose_target_is_held_moves_nothing_and_sets_up(
    hass: HomeAssistant, panels: Callable[..., Panel], caplog: pytest.LogCaptureFixture
) -> None:
    """A unique id the moved card would take is already registered: nothing of the card moves, setup goes on, and it is logged.

    The battery's entities are then built on a card under its new key, the
    held row among them, beside the old card.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    old_card = own_card(hass, panel, SECOND_SERIAL)
    before = card_rows(hass, old_card)
    held = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        build_bess_unit_unique_id(panel.serial, REPLACEMENT_SERIAL, "battery_level"),
        suggested_object_id="synthetic_held_battery_level",
    )

    await panel.restart_on(replaced(two, second_device(one), REPLACEMENT_SERIAL))

    assert own_card(hass, panel, SECOND_SERIAL).id == old_card.id
    assert card_rows(hass, old_card) == before
    assert "is not re-keyed" in caplog.text
    assert held.entity_id in caplog.text
    new_card = own_card(hass, panel, REPLACEMENT_SERIAL)
    assert new_card.id != old_card.id
    assert held.entity_id in card_rows(hass, new_card)
    assert state_of(hass, held.entity_id) == "20.0"
    assert await stored_own_cards(hass, panel) == {second_device(one): REPLACEMENT_SERIAL}


async def test_a_renumbering_moves_no_card_off_its_battery(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A battery with a card moves to another device id and a newcomer takes its old one: the card stays with its battery.

    Its serial still names it, so its device, entity ids and readings stay;
    the newcomer gets a card of its own, and the record follows each battery.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    card = own_card(hass, panel, SECOND_SERIAL)
    before = card_rows(hass, card)
    soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "battery_level")
    )
    assert state_of(hass, soc) == "50.0"

    await panel.restart_on(renumbered(two, second_device(one), NEWCOMER_SERIAL))

    assert own_card(hass, panel, SECOND_SERIAL).id == card.id
    assert card_rows(hass, card) == before
    assert state_of(hass, soc) == "50.0"
    newcomer = own_card(hass, panel, NEWCOMER_SERIAL)
    assert newcomer.id != card.id
    newcomer_soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, NEWCOMER_SERIAL, "battery_level")
    )
    assert state_of(hass, newcomer_soc) == "20.0"
    assert await stored_own_cards(hass, panel) == {
        f"{second_device(one)}-renumbered": SECOND_SERIAL,
        second_device(one): NEWCOMER_SERIAL,
    }


def serials_swapped(tree: RetainedTree, first: str, second: str) -> RetainedTree:
    """`tree` with batteries `first` and `second` each publishing the other's serial."""
    result = {other: dict(topics) for other, topics in tree.items()}
    serial = "info/serial-number"
    result[first][serial], result[second][serial] = tree[second][serial], tree[first][serial]
    return result


async def test_two_batteries_whose_keys_swap_move_nothing_and_set_up(
    hass: HomeAssistant, panels: Callable[..., Panel], caplog: pytest.LogCaptureFixture
) -> None:
    """Each card's key still names a battery, now under the other's device id: neither card moves, and nothing is logged.

    Each card follows its serial, so it reads the battery now publishing it,
    and can gain a row that battery reports; no row it had changes.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(two)
    await panel.set_up(two)
    first_serial = legacy_serial(one)
    first_card, second_card = (own_card(hass, panel, key) for key in (first_serial, SECOND_SERIAL))
    before = {card.id: card_rows(hass, card) for card in (first_card, second_card)}

    await panel.restart_on(serials_swapped(two, legacy_device(one), second_device(one)))

    assert "is not re-keyed" not in caplog.text
    for card in (first_card, second_card):
        after = card_rows(hass, card)
        assert {entity_id: after.get(entity_id) for entity_id in before[card.id]} == before[card.id]
    assert own_card(hass, panel, first_serial).id == first_card.id
    assert await stored_own_cards(hass, panel) == {
        legacy_device(one): SECOND_SERIAL,
        second_device(one): first_serial,
    }


async def test_a_card_held_by_a_departed_battery_s_card_is_not_taken(
    hass: HomeAssistant, panels: Callable[..., Panel], caplog: pytest.LogCaptureFixture
) -> None:
    """A departed battery's unit returns under another battery's device id: that card does not move onto the card still held for it.

    The departed battery's card reads its unit again, by its serial, and can
    gain a row that unit reports; the card of the battery that was under the
    device id is left, and logged. No row either had changes.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(two)
    await panel.set_up(two)
    first_serial = legacy_serial(one)
    first_card, second_card = (own_card(hass, panel, key) for key in (first_serial, SECOND_SERIAL))
    before = {card.id: card_rows(hass, card) for card in (first_card, second_card)}
    await panel.restart_on(one)

    moved_in = {other: dict(topics) for other, topics in one.items()}
    moved_in[legacy_device(one)].update({"info/serial-number": SECOND_SERIAL, "soc/soc": "20.0"})
    await panel.restart_on(moved_in)

    assert "is not re-keyed" in caplog.text
    for card in (first_card, second_card):
        after = card_rows(hass, card)
        assert {entity_id: after.get(entity_id) for entity_id in before[card.id]} == before[card.id]
    soc = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "battery_level")
    )
    assert state_of(hass, soc) == "20.0"


async def test_a_departed_battery_s_card_is_found_when_it_returns_under_a_new_key(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The record keeps a departed battery's card, so a replacement that arrives later under its device id takes it."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    old_card = own_card(hass, panel, SECOND_SERIAL)
    before = card_rows(hass, old_card)

    await panel.restart_on(one)
    assert await stored_own_cards(hass, panel) == {second_device(one): SECOND_SERIAL}
    await panel.restart_on(replaced(two, second_device(one), REPLACEMENT_SERIAL))

    assert own_card(hass, panel, REPLACEMENT_SERIAL).id == old_card.id
    assert card_rows(hass, old_card) == rekeyed_rows(before, SECOND_SERIAL, REPLACEMENT_SERIAL)


# ---------------------------------------------------------------------------
# Identifiers
# ---------------------------------------------------------------------------


def _battery_card_ids(serial: str) -> set[str]:
    """Every unique id the battery card's own entities can carry in the `span_{serial}_bess_` family."""
    return {
        *(
            build_bess_unique_id(serial, description.key)
            for description in (*BESS_METADATA_SENSORS, *BESS_TELEMETRY_SENSORS)
        ),
        build_binary_sensor_unique_id(serial, BESS_CONNECTED_KEY),
    }


async def test_no_own_card_id_can_be_a_battery_card_id(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """An own card's `span_{serial}_bess_{key}_{d}` never equals a battery card id, whatever the key.

    A battery card id is `span_{serial}_bess_{s}` for a fixed set of `s`,
    `connected` (from `bess_connected`) among them. One equals an own card's id
    exactly when `s` is `{key}_{d}` for a key that is not empty, so the test is
    whether any `s` ends in `_` and an own card's description key. The set is
    checked to be complete against what a battery card registers.
    """
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    family = f"span_{panel.serial}_bess_"
    registered = {
        unique_id
        for unique_id in entities_on(hass, legacy_card_device(hass, panel))
        if unique_id.startswith(family)
    }
    card_ids = _battery_card_ids(panel.serial)
    assert registered and registered <= card_ids

    suffixes = {unique_id.removeprefix(family) for unique_id in card_ids}
    assert "connected" in suffixes
    unit_keys = {key for _domain, key in own_card_unique_ids(panel.serial, "k")}
    assert [
        (suffix, key) for suffix in suffixes for key in unit_keys if suffix.endswith(f"_{key}")
    ] == []


def fed_and_unmetered(tree: RetainedTree) -> RetainedTree:
    """`two_batteries(tree)` with the second battery fed by a circuit and its meter publishing no power."""
    two = two_batteries(tree)
    fed = with_circuit_feeding(two, unfed_hosted_circuit(two), second_device(tree))
    fed[second_device(tree)].pop("meter/active-power")
    return fed


async def test_the_migration_builds_every_id_an_own_card_carries(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """`own_card_unique_ids` is the closed set the platforms build an own card from, telemetry included.

    Battery Power and Meter Power never stand on one card, so the set is
    covered by two: a battery with its own meter, and one a circuit feeds
    with none.
    """
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    built = own_card_unique_ids(panel.serial, SECOND_SERIAL)
    power = built["sensor", BESS_UNIT_POWER_SENSOR.key]

    await panel.restart_on(two_batteries(one))
    on_card = entities_on(hass, own_card(hass, panel, SECOND_SERIAL))
    assert set(on_card) == set(built.values()) - {power}, "its own meter: no Battery Power"

    await panel.restart_on(fed_and_unmetered(one))
    on_card = entities_on(hass, own_card(hass, panel, SECOND_SERIAL))
    assert set(on_card) == set(built.values())
    kinds = {(on_card[unique_id].domain, key) for (_domain, key), unique_id in built.items()}
    assert kinds == set(built)


def test_a_battery_unit_identifier_classifies_as_a_battery() -> None:
    """The key is opaque: a serial holding another kind's token is still a battery's."""
    for key in ("TG-12_ab", "x_evse_y", "x_pv_y", "x_pv", "x_mid", "x_bess", "x_adopted_y", "a/b"):
        identifier = bess_unit_device_identifier("serial", key)
        assert identifier == f"serial_{SUB_DEVICE_BESS}_{key}"
        assert classify_sub_device_identifier(identifier, "serial") == SUB_DEVICE_BESS
        assert battery_key_of_device_identifier("serial", identifier) == key

    # The battery card's own identifier carries no key.
    assert (
        classify_sub_device_identifier(bess_device_identifier("serial"), "serial")
        == SUB_DEVICE_BESS
    )
    assert battery_key_of_device_identifier("serial", bess_device_identifier("serial")) is None
    assert battery_key_of_device_identifier("serial", "serial_bess_") is None
    # An adopted device is not a battery card, whatever its anchor holds.
    adopted = adopted_identifier("serial", "vendor_bess_thing")
    assert classify_sub_device_identifier(adopted, "serial") is None
    assert battery_key_of_device_identifier("serial", adopted) is None
    # Nor is a charger, whatever its serial holds.
    charger = evse_device_identifier("serial", "DRV_bess_7")
    assert battery_key_of_device_identifier("serial", charger) is None
    # Nor another panel's battery card.
    other_panel = bess_unit_device_identifier("other", "k")
    assert battery_key_of_device_identifier("serial", other_panel) is None


async def test_one_battery_creates_no_unit_card_on_any_capture(hass: HomeAssistant) -> None:
    """Every capture publishes one battery at most, so no capture registers a card of its own for one."""
    for item in CAPTURES:
        entry = await install_replay(hass, item.tree(), item.name)
        assert own_cards(hass, entry.entry_id) == set(), item.name
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Vendor readings, the topology and diagnostics
# ---------------------------------------------------------------------------


async def test_a_keyed_battery_extension_row_lands_on_its_own_card(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Each battery's vendor reading sits on the card that reads that battery, under its own id."""
    one = with_vendor_reading(one_battery(), legacy_device(one_battery()), "31.4")
    two = with_vendor_reading(two_batteries(one), second_device(one), "12.5")
    panel = panels(one)
    # A card is registered by the setup that creates it; its vendor readings join it at the next.
    await panel.set_up(one)
    await panel.restart_on(one)
    node, prop = VENDOR_PATH
    legacy_row = extension_unique_id(panel.serial, ExtensionSubject(kind="battery"), node, prop)
    assert legacy_row is not None
    legacy_entity = panel.entity_id("sensor", legacy_row)

    await panel.restart_on(two)
    await panel.restart_on(two)

    own_row = extension_unique_id(
        panel.serial, ExtensionSubject(kind="battery", instance_key=SECOND_SERIAL), node, prop
    )
    assert own_row is not None
    assert own_row != legacy_row
    own_entity = panel.entity_id("sensor", own_row)
    assert panel.entity_id("sensor", legacy_row) == legacy_entity
    registry = er.async_get(hass)
    placed = {
        unique_id: registry.async_get(entity_id)
        for unique_id, entity_id in ((legacy_row, legacy_entity), (own_row, own_entity))
    }
    assert {unique_id: entry.device_id for unique_id, entry in placed.items() if entry} == {
        legacy_row: legacy_card_device(hass, panel).id,
        own_row: own_card(hass, panel, SECOND_SERIAL).id,
    }

    for entity_id in (legacy_entity, own_entity):
        registry.async_update_entity(entity_id, disabled_by=None)
    await panel.restart_on(two)
    assert (state_of(hass, legacy_entity), state_of(hass, own_entity)) == ("31.4", "12.5")


def test_a_battery_row_is_placed_where_its_battery_s_entities_are() -> None:
    """The bound battery's rows keep the battery card's subject; every other battery's take its own card's."""
    base = snapshot_of(one_battery())
    one = _with_batteries(base, first=SpanBatterySnapshot(device_id="d1"))
    two = _with_batteries(
        base, first=SpanBatterySnapshot(device_id="d1"), second=SpanBatterySnapshot(device_id="d2")
    )
    bound = BessBinding("battery", "first", "d1")
    unbound = BessBinding("unbound", None, None)
    keyless = ExtensionSubject(kind="battery")

    def keyed(key: str) -> ExtensionSubject:
        return ExtensionSubject(kind="battery", instance_key=key)

    # One battery: the library leaves its subject keyless.
    assert battery_subject(keyless, bound, one) == keyless
    assert battery_subject(keyless, unbound, one) == keyed("first")
    # Several: the library keys each.
    assert battery_subject(keyed("first"), bound, two) == keyless
    assert battery_subject(keyed("second"), bound, two) == keyed("second")
    assert battery_subject(keyed("first"), unbound, two) == keyed("first")
    # A keyed row nothing has decided waits for a later setup.
    assert battery_subject(keyed("first"), UNDECIDED_BESS_BINDING, two) is None
    # Any other subject is not this function's.
    panel = ExtensionSubject(kind="panel")
    assert battery_subject(panel, bound, two) is panel

    assert extension_device_identifier("serial", keyless) == bess_device_identifier("serial")
    assert extension_device_identifier("serial", keyed("second")) == bess_unit_device_identifier(
        "serial", "second"
    )
    assert extension_curation_key(keyed("second"), "n/p") == "bess_second/n/p"
    assert extension_curation_key(keyless, "n/p") == "bess/n/p"


async def test_the_topology_lists_each_battery_card_as_a_battery(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    one = one_battery()
    two = two_batteries(one)
    panel = panels(two)
    await panel.set_up(two)

    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "span_panel/panel_topology", "device_id": panel.runtime.panel_device_id}
    )
    response = await client.receive_json()
    assert response["success"], response

    cards = {
        legacy_card_device(hass, panel).id,
        *(own_card(hass, panel, key).id for key in (SECOND_SERIAL, legacy_serial(one))),
    }
    sub_devices = response["result"]["sub_devices"]
    assert {device_id: sub_devices[device_id]["type"] for device_id in cards} == dict.fromkeys(
        cards, SUB_DEVICE_BESS
    )


async def test_diagnostics_show_no_battery_serial(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Own cards carry their key in their unique ids and curation keys; diagnostics digest it."""
    one = with_vendor_reading(one_battery(), legacy_device(one_battery()), "31.4")
    two = with_vendor_reading(two_batteries(one), second_device(one), "12.5")
    panel = panels(two)
    await panel.set_up(two)
    node, prop = VENDOR_PATH
    for key in (SECOND_SERIAL, legacy_serial(one)):
        curation_key = extension_curation_key(
            ExtensionSubject(kind="battery", instance_key=key), "/".join(VENDOR_PATH)
        )
        assert curation_key is not None
        await async_save_record(hass, panel.entry, curation_key, CurationRecord(promote=True))
    await panel.restart_on(two)
    assert own_cards(hass, panel.entry.entry_id) == {SECOND_SERIAL, legacy_serial(one)}
    rows = {
        extension_unique_id(
            panel.serial, ExtensionSubject(kind="battery", instance_key=key), node, prop
        )
        for key in (SECOND_SERIAL, legacy_serial(one))
    }
    assert {
        row
        for row in rows
        if row is not None and er.async_get(hass).async_get_entity_id("sensor", DOMAIN, row)
    } == rows

    diagnostics = await async_get_config_entry_diagnostics(hass, panel.entry)
    payload = json.dumps(diagnostics)

    for serial in (SECOND_SERIAL, legacy_serial(one)):
        assert serial.lower() not in payload.lower()
    # Masked, not dropped: every own card's entities and curation records are still there.
    assert len(diagnostics["adopted_curation"]) == 2
    own_rows = [row for row in diagnostics["entities"] if "_bess_" in row["unique_id"]]
    assert len(own_rows) >= 2 * len(UNIT_DESCRIPTIONS)


async def test_diagnostics_read_no_other_integration_s_identifier_as_a_card(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Only this integration's identifiers say which card a device is.

    Core keeps any integration's identifiers on a device this entry owns: a
    device split in 2026.8 from one several config entries shared keeps a copy
    of all of theirs until this integration registers it again, which it never
    does for a card it no longer builds, and any integration can add one.
    Here the identifier merged onto the battery card spells, under the other
    integration's domain, what reads as the own card of a battery keyed
    `connected`. Read as this integration's, it would show the battery card's
    link sensor as that battery's.
    """
    two = two_batteries(one_battery())
    panel = panels(two)
    await panel.set_up(two)
    card = legacy_card_device(hass, panel)
    dr.async_get(hass).async_update_device(
        card.id,
        new_identifiers={
            *card.identifiers,
            (OTHER_INTEGRATION, bess_unit_device_identifier(panel.serial, "connected")),
        },
    )
    link = build_binary_sensor_unique_id(panel.serial, BESS_CONNECTED_KEY)

    diagnostics = await async_get_config_entry_diagnostics(hass, panel.entry)

    shown = {row["entity_id"]: row["unique_id"] for row in diagnostics["entities"]}
    assert shown[panel.entity_id("binary_sensor", link)] == link.replace(
        panel.serial, MASKED_SERIAL
    )


async def test_diagnostics_name_the_one_battery_an_unbound_card_reads(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Unbound at a first setup with two batteries, the card stays unbound when one departs, and reads the other.

    The stored record wins over the battery count, so the card reads
    `snapshot.battery`, which is the one battery left; diagnostics name it by
    its masked key rather than as no battery or the batteries together.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(two)
    await panel.set_up(two)
    await panel.restart_on(without_device(two, second_device(one)))
    remaining = legacy_serial(one)
    assert panel.runtime.bess_binding == BessBinding("unbound", None, None)
    assert list(panel.snapshot.batteries) == [remaining]

    diagnostics = await async_get_config_entry_diagnostics(hass, panel.entry)

    block = diagnostics["battery"]
    assert block["card_reads"] == identity_digest(remaining)
    assert block["bound_key"] is None
    assert block["soe_percentage"] == panel.snapshot.batteries[remaining].soe_percentage


async def test_a_circuit_keyed_battery_s_card_takes_nothing_of_its_circuit(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_ws_client: WebSocketGenerator
) -> None:
    """Its card's ids carry the circuit's id, but name the battery: not the circuit's power, favorite or target."""
    one, fed, circuit_id = circuit_keyed_second_battery()
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(fed)

    card = own_card(hass, panel, circuit_id)
    meter_power = panel.entity_id(
        "sensor", build_bess_unit_unique_id(panel.serial, circuit_id, "meter_power")
    )
    circuit_power = panel.entity_id(
        "sensor", build_circuit_unique_id(panel.serial, circuit_id, "instantPowerW")
    )

    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "span_panel/panel_topology", "device_id": panel.runtime.panel_device_id}
    )
    response = await client.receive_json()
    assert response["success"], response
    roles = response["result"]["circuits"][circuit_id]["entities"]
    assert roles["power"] == circuit_power
    assert meter_power not in roles.values()
    assert response["result"]["sub_devices"][card.id]["type"] == SUB_DEVICE_BESS

    assert (
        resolve_circuit_id(hass, meter_power, panel.runtime.coordinator.data, service="s")
        != circuit_id
    )

    await panel.call("add_favorite", entity_id=meter_power)
    favorites = (await async_get_favorites(hass))[panel.runtime.panel_device_id]
    assert favorites == {"circuits": [], "sub_devices": [card.id]}
