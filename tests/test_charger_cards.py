"""A charger keeps one card, and its entities their ids, when its key moves between its device id and its serial.

The library keys a charger by its serial where it publishes one and by its wire
device id otherwise, and the card and its entities are identified by that key.
These tests run real setups over the reference capture (`replayed_panels`) with
a charger's serial withheld or published, and check that the card is the same
device with the same entity ids, re-keyed in place, and that nothing is created
under `_2`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import json
import logging
from typing import Final
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from span_panel_api import PublishOutcome, PublishState, SpanEvseSnapshot, SpanPanelSnapshot

from custom_components.span_panel.charger_cards import (
    cards_after,
    cards_with_upgrade_seed,
    charger_card_moves,
    charger_card_unique_ids,
    read_cards,
)
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.util import EMPTY_EVSE, charger_for, evse_device_identifier

from .adapter_fixtures import schema_one_snapshot, schema_one_tree
from .captures_replay import RetainedTree, description
from .replayed_panel import Panel as ReplayedPanel, replayed_panels

CHARGER: Final = "evse"
"""The capture's first charger, by its device id."""

CHARGER_SERIAL: Final = "SIM-EVSE-example-40t-001"
"""The serial it publishes, which keys it when published."""

REPLACEMENT_SERIAL: Final = "SIM-EVSE-REPLACEMENT"
"""Another unit's serial, put in under the charger's device id."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a replayed setup."""
    return True


@pytest.fixture(name="panels")
def panels_fixture(hass: HomeAssistant) -> Iterator[Callable[..., ReplayedPanel]]:
    """Make entries whose setups connect to the tree they serve."""
    with replayed_panels(hass) as make:
        yield make


def _without_serial(tree: RetainedTree, device_id: str = CHARGER) -> RetainedTree:
    """Return `tree` with `device_id`'s serial declared and not valued, as a late replay leaves it."""
    result = {other: dict(topics) for other, topics in tree.items()}
    del result[device_id]["info/serial-number"]
    return result


def _with_serial(tree: RetainedTree, serial: str, device_id: str = CHARGER) -> RetainedTree:
    """Return `tree` with `device_id` publishing `serial`."""
    result = {other: dict(topics) for other, topics in tree.items()}
    result[device_id]["info/serial-number"] = serial
    return result


def _with_settable_lock(tree: RetainedTree, device_id: str = CHARGER) -> RetainedTree:
    """Return `tree` with `device_id`'s connector lock declared settable, which no capture's is."""
    result = {other: dict(topics) for other, topics in tree.items()}
    parsed = dict(description(result, device_id))
    nodes = parsed["nodes"]
    assert isinstance(nodes, dict)
    switch = nodes["switch"]
    assert isinstance(switch, dict)
    properties = switch["properties"]
    assert isinstance(properties, dict)
    properties["lock-state"] = {**properties["lock-state"], "settable": True}
    result[device_id]["$description"] = json.dumps(parsed)
    return result


def _charger(snapshot: SpanPanelSnapshot, key: str) -> SpanEvseSnapshot:
    charger = snapshot.evse.get(key)
    assert charger is not None, (
        f"the snapshot has no charger under {key!r}: {sorted(snapshot.evse)}"
    )
    return charger


# ---------- The lookup and the moves, on snapshots ----------


def test_a_charger_is_found_across_a_move_between_its_device_id_and_its_serial() -> None:
    """By its key while the key holds; by its device id where the key moved between the two."""
    late = schema_one_snapshot(_without_serial(schema_one_tree()))
    full = schema_one_snapshot()
    assert _charger(late, CHARGER).device_id == CHARGER
    assert _charger(full, CHARGER_SERIAL).device_id == CHARGER

    assert charger_for(full, CHARGER_SERIAL, CHARGER) is _charger(full, CHARGER_SERIAL)
    assert charger_for(full, CHARGER, CHARGER) is _charger(full, CHARGER_SERIAL), "serial arrived"
    assert charger_for(late, CHARGER_SERIAL, CHARGER) is _charger(late, CHARGER), "serial vanished"
    assert charger_for(full, CHARGER, None) is EMPTY_EVSE, "no device id, only the key finds it"


def test_a_charger_replaced_under_the_same_device_id_is_followed() -> None:
    """Another serial under the same device id is followed by the device id, as a battery is, and the card moves to it."""
    replaced = schema_one_snapshot(_with_serial(schema_one_tree(), REPLACEMENT_SERIAL))

    assert charger_for(replaced, CHARGER_SERIAL, CHARGER) is _charger(replaced, REPLACEMENT_SERIAL)
    assert charger_card_moves(replaced, {CHARGER: CHARGER_SERIAL}) == {
        CHARGER_SERIAL: REPLACEMENT_SERIAL
    }
    assert charger_for(replaced, CHARGER_SERIAL, "evse-gone") is EMPTY_EVSE, "another device id"


def test_a_card_moves_both_ways_and_a_departed_charger_keeps_its_record() -> None:
    """The move follows the key both ways; a charger no longer published moves nothing and stays recorded."""
    late = schema_one_snapshot(_without_serial(schema_one_tree()))
    full = schema_one_snapshot()

    assert charger_card_moves(full, {CHARGER: CHARGER}) == {CHARGER: CHARGER_SERIAL}
    assert charger_card_moves(late, {CHARGER: CHARGER_SERIAL}) == {CHARGER_SERIAL: CHARGER}
    assert charger_card_moves(full, {CHARGER: CHARGER_SERIAL}) == {}

    departed = {"evse-gone": "SIM-EVSE-GONE"}
    assert charger_card_moves(full, departed) == {}
    after = cards_after(full, departed)
    assert after["evse-gone"] == "SIM-EVSE-GONE"
    assert after[CHARGER] == CHARGER_SERIAL


def test_an_upgrade_records_a_card_built_under_the_device_id_while_the_serial_was_late() -> None:
    """With no record, a card the entry has under the device id of a charger now keyed by serial is recorded so."""
    full = schema_one_snapshot()
    held = {evse_device_identifier(full.serial_number, CHARGER)}

    seeded = cards_with_upgrade_seed(full, {}, held.__contains__)

    assert seeded == {CHARGER: CHARGER}
    assert cards_with_upgrade_seed(full, {}, lambda _identifier: False) == {}
    assert cards_with_upgrade_seed(full, {CHARGER: CHARGER_SERIAL}, held.__contains__) == {
        CHARGER: CHARGER_SERIAL
    }


# ---------- The record as read from its file ----------


@pytest.mark.parametrize(
    ("stored", "read"),
    [
        pytest.param(None, {}, id="no file"),
        pytest.param({"cards": {CHARGER: CHARGER_SERIAL}}, {CHARGER: CHARGER_SERIAL}, id="written"),
        pytest.param(["cards"], {}, id="not a mapping"),
        pytest.param({"cards": [CHARGER, CHARGER_SERIAL]}, {}, id="cards not a mapping"),
        pytest.param({}, {}, id="no cards"),
        pytest.param(
            {"cards": {CHARGER: CHARGER_SERIAL, "evse-2": None, "evse-3": 3}},
            {CHARGER: CHARGER_SERIAL},
            id="a key not text",
        ),
    ],
)
def test_the_record_reads_only_what_this_module_writes(
    stored: object, read: dict[str, str]
) -> None:
    """The file is JSON on disk that the owner or a restored backup may have changed: what is not the written shape reads as no card."""
    assert read_cards(stored) == read


# ---------- Real setups ----------


def _charger_devices(hass: HomeAssistant, entry_id: str) -> list[dr.DeviceEntry]:
    return [
        device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
        if any("_evse_" in identifier for _domain, identifier in device.identifiers)
    ]


def _card(hass: HomeAssistant, panel: ReplayedPanel, key: str) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, evse_device_identifier(panel.serial, key)), panel.entry.entry_id
    )


def _entity_ids_by_registry_id(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    return {
        row.id: row.entity_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }


async def _assert_the_card_moved(
    hass: HomeAssistant, panel: ReplayedPanel, start: RetainedTree, then: RetainedTree
) -> None:
    """Set up over `start`, restart over `then`, and check the charger's card moved in place."""
    await panel.set_up(start)
    old_key = next(
        key for key, charger in panel.snapshot.evse.items() if charger.device_id == CHARGER
    )
    card = _card(hass, panel, old_key)
    assert card is not None
    chargers_before = len(_charger_devices(hass, panel.entry.entry_id))
    entity_ids_before = _entity_ids_by_registry_id(hass, panel.entry.entry_id)

    await panel.restart_on(then)

    new_key = next(
        key for key, charger in panel.snapshot.evse.items() if charger.device_id == CHARGER
    )
    assert new_key != old_key, "the premise: the charger's key moved"
    moved = _card(hass, panel, new_key)
    assert moved is not None and moved.id == card.id, "the card is the same device, re-keyed"
    assert _card(hass, panel, old_key) is None
    assert len(_charger_devices(hass, panel.entry.entry_id)) == chargers_before
    assert _entity_ids_by_registry_id(hass, panel.entry.entry_id) == entity_ids_before, (
        "an entity was added, removed or renamed"
    )
    entities = er.async_get(hass)
    for (domain, _key), unique_id in charger_card_unique_ids(panel.serial, new_key).items():
        if (entity_id := entities.async_get_entity_id(domain, DOMAIN, unique_id)) is not None:
            row = entities.async_get(entity_id)
            assert row is not None and row.device_id == card.id
    assert not any(
        entity_id.endswith("_2")
        for entity_id in _entity_ids_by_registry_id(hass, panel.entry.entry_id).values()
    )


async def test_a_serial_that_arrives_after_setup_keeps_the_card_and_its_entity_ids(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """Keyed by its device id at the first setup and by its serial at the next: one card, the same ids."""
    late = _without_serial(schema_one_tree())
    await _assert_the_card_moved(hass, panels(late), late, schema_one_tree())


async def test_a_serial_withheld_at_a_restart_keeps_the_card_and_its_entity_ids(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """Keyed by its serial and then, at a restart that read it before the serial was replayed, by its device id."""
    full = schema_one_tree()
    await _assert_the_card_moved(hass, panels(full), full, _without_serial(full))


async def test_an_upgrade_moves_a_card_an_earlier_release_built_under_the_device_id(
    hass: HomeAssistant,
    panels: Callable[..., ReplayedPanel],
    hass_storage: dict[str, object],
) -> None:
    """With no record, a charger's card built under its device id still moves when the serial keys it."""
    late = _without_serial(schema_one_tree())
    panel = panels(late)
    await panel.set_up(late)
    card = _card(hass, panel, CHARGER)
    assert card is not None
    entity_ids_before = _entity_ids_by_registry_id(hass, panel.entry.entry_id)
    await panel.unload()
    hass_storage.pop(f"{DOMAIN}.charger_cards.{panel.entry.entry_id}")

    await panel.set_up(schema_one_tree())

    moved = _card(hass, panel, CHARGER_SERIAL)
    assert moved is not None and moved.id == card.id
    assert _entity_ids_by_registry_id(hass, panel.entry.entry_id) == entity_ids_before


async def test_a_record_file_of_another_shape_sets_up_and_is_written_again(
    hass: HomeAssistant,
    panels: Callable[..., ReplayedPanel],
    hass_storage: dict[str, object],
) -> None:
    """A record changed by hand into another shape costs nothing: setup loads, and writes the record as it reads the cards."""
    full = schema_one_tree()
    panel = panels(full)
    key = f"{DOMAIN}.charger_cards.{panel.entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"cards": [CHARGER, CHARGER_SERIAL]},
    }

    await panel.set_up(full)

    assert _card(hass, panel, CHARGER_SERIAL) is not None
    written = hass_storage[key]
    assert isinstance(written, dict)
    data = written["data"]
    assert isinstance(data, dict)
    assert data["cards"][CHARGER] == CHARGER_SERIAL


async def test_a_card_whose_target_is_held_moves_nothing_and_sets_up(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel], caplog: pytest.LogCaptureFixture
) -> None:
    """An entry that already holds both cards, as an earlier release left it, moves neither and sets up."""
    late = _without_serial(schema_one_tree())
    panel = panels(late)
    await panel.set_up(late)
    card = _card(hass, panel, CHARGER)
    assert card is not None
    holder = dr.async_get(hass).async_get_or_create(
        config_entry_id=panel.entry.entry_id,
        identifiers={(DOMAIN, evse_device_identifier(panel.serial, CHARGER_SERIAL))},
        name="An earlier release's second card",
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.span_panel.device_id_rekey"):
        await panel.restart_on(schema_one_tree())

    assert _card(hass, panel, CHARGER) is not None and _card(hass, panel, CHARGER).id == card.id
    assert _card(hass, panel, CHARGER_SERIAL) is not None
    assert _card(hass, panel, CHARGER_SERIAL).id == holder.id
    assert any(
        "a charger's key changed" in record.getMessage() and holder.name in record.getMessage()
        for record in caplog.records
    )


async def test_a_charger_replaced_under_the_same_device_id_keeps_its_card_and_entity_ids(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """Another unit under the same device id keeps the card and its entity ids, and the card takes the new unit's serial."""
    full = schema_one_tree()
    panel = panels(full)
    await _assert_the_card_moved(hass, panel, full, _with_serial(full, REPLACEMENT_SERIAL))

    card = _card(hass, panel, REPLACEMENT_SERIAL)
    assert card is not None and card.serial_number == REPLACEMENT_SERIAL


async def test_a_serial_that_arrives_mid_session_leaves_the_card_reading_and_controllable(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """Before the next setup re-keys the card, its entities read the charger by device id and address its new key."""
    late = _without_serial(schema_one_tree())
    panel = panels(late)
    await panel.set_up(late)
    card = _card(hass, panel, CHARGER)
    assert card is not None and card.serial_number is None
    entities = er.async_get(hass)
    status = entities.async_get_entity_id(
        "sensor", DOMAIN, charger_card_unique_ids(panel.serial, CHARGER)[("sensor", "evse_status")]
    )
    limit = entities.async_get_entity_id(
        "number",
        DOMAIN,
        charger_card_unique_ids(panel.serial, CHARGER)[("number", "evse_charge_current_limit")],
    )
    charging = entities.async_get_entity_id(
        "binary_sensor",
        DOMAIN,
        charger_card_unique_ids(panel.serial, CHARGER)[("binary_sensor", "evse_charging")],
    )
    assert status is not None and limit is not None and charging is not None

    await panel.push(schema_one_tree())

    assert CHARGER_SERIAL in panel.snapshot.evse and CHARGER not in panel.snapshot.evse
    # The capture's charger is charging; one not found would read neither.
    status_state = hass.states.get(status)
    assert status_state is not None and status_state.state == "charging"
    charging_state = hass.states.get(charging)
    assert charging_state is not None and charging_state.state == "on"
    card_now = dr.async_get(hass).async_get(card.id)
    assert card_now is not None and card_now.serial_number == CHARGER_SERIAL

    client = panel.runtime.coordinator.client
    confirmed = PublishOutcome(state=PublishState.CONFIRMED, topic="charge-limit", value="16")
    with patch.object(
        client, "set_evse_charge_limit", AsyncMock(return_value=confirmed), create=True
    ) as set_limit:
        limit_state = hass.states.get(limit)
        assert limit_state is not None and limit_state.state != "unavailable"
        await hass.services.async_call(
            "number", "set_value", {"entity_id": limit, "value": 16}, blocking=True
        )
    assert set_limit.await_args is not None
    assert set_limit.await_args.args[0] == CHARGER_SERIAL


def test_every_charger_entity_unique_id_is_one_the_re_key_builds() -> None:
    """The closed set `charger_card_unique_ids` builds covers every charger-keyed entity a setup registers.

    Checked against the platforms' own builders through a setup below; here,
    that the set has one id per domain and key and that each carries the key.
    """
    ids = charger_card_unique_ids("panel-serial", "key-1")
    assert len(set(ids.values())) == len(ids)
    assert all("_evse_key-1_" in unique_id for unique_id in ids.values())


async def test_a_setup_registers_no_charger_keyed_entity_the_re_key_would_miss(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """Every entity a full setup registers under a charger's key is in `charger_card_unique_ids`."""
    full = schema_one_tree()
    panel = panels(full)
    await panel.set_up(full)
    built: set[str] = set()
    for key in panel.snapshot.evse:
        built.update(charger_card_unique_ids(panel.serial, key).values())
    keyed = {
        row.unique_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), panel.entry.entry_id)
        if any(f"_evse_{key}_" in row.unique_id for key in panel.snapshot.evse)
    }

    assert keyed, "the premise: the capture's chargers have entities"
    assert keyed <= built, sorted(keyed - built)


async def test_the_lock_addresses_the_charger_s_key_through_a_serial_and_the_re_key(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """The connector lock commands the charger's key as it is now: mid-session, and after the restart re-keys it, under one entity id."""
    late = _with_settable_lock(_without_serial(schema_one_tree()))
    full = _with_settable_lock(schema_one_tree())
    panel = panels(late)
    await panel.set_up(late)
    assert _charger(panel.snapshot, CHARGER).lock_control is not None, "the premise: settable"
    entities = er.async_get(hass)
    unique_ids = charger_card_unique_ids(panel.serial, CHARGER)
    lock_id = entities.async_get_entity_id("lock", DOMAIN, unique_ids[("lock", "lock")])
    assert lock_id is not None
    card = _card(hass, panel, CHARGER)
    assert card is not None
    confirmed = PublishOutcome(state=PublishState.CONFIRMED, topic="lock-state", value="LOCKED")

    async def lock_addresses() -> str:
        client = panel.runtime.coordinator.client
        with patch.object(
            client, "set_evse_lock", AsyncMock(return_value=confirmed), create=True
        ) as set_lock:
            state = hass.states.get(lock_id)
            assert state is not None and state.state != "unavailable"
            await hass.services.async_call("lock", "lock", {"entity_id": lock_id}, blocking=True)
        assert set_lock.await_args is not None
        assert set_lock.await_args.args[1] is True
        key = set_lock.await_args.args[0]
        assert isinstance(key, str)
        return key

    assert await lock_addresses() == CHARGER

    await panel.push(full)
    assert await lock_addresses() == CHARGER_SERIAL, "mid-session, before the re-key"

    await panel.restart_on(full)
    rekeyed = charger_card_unique_ids(panel.serial, CHARGER_SERIAL)[("lock", "lock")]
    assert entities.async_get_entity_id("lock", DOMAIN, rekeyed) == lock_id
    row = entities.async_get(lock_id)
    assert row is not None and row.device_id == card.id
    assert await lock_addresses() == CHARGER_SERIAL, "after the re-key"
