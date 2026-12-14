"""The battery card keeps reading the battery it always read, through real setups.

A panel that publishes a second battery, or already published two when this
release was installed, must not change a single value on the existing
`{serial}_bess` card. Every case here runs the integration's real setup over a
replayed capture with a second battery derived beside the captured one
(`with_second_battery`), whose serial sorts before the captured battery's, so the
battery the card showed is the second by key. The second battery's serial and
values are synthetic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import json
from typing import Final
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.span_panel import async_remove_entry
from custom_components.span_panel.bess_binding import (
    StoredBessBinding,
    async_forget_bess_binding,
    read_own_cards,
    read_record,
    store_for,
)
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.entry_reloads import async_request_rebuild
from custom_components.span_panel.id_builder import (
    build_bess_unique_id,
    build_binary_sensor_unique_id,
    build_panel_unique_id,
)
from custom_components.span_panel.util import bess_device_identifier, bess_unit_device_identifier

from .captures_replay import (
    BESS_TYPE,
    RetainedTree,
    capture,
    description,
    devices_of_type,
    panel_device_id,
    renamed_devices,
    with_battery_like,
    with_second_battery,
    without_device,
)
from .replayed_panel import Panel, replayed_panels, states_written

TREE: Final = "main32_r202639"
"""A capture with one battery, fed through the upstream lugs, publishing telemetry."""

SECOND_SERIAL: Final = "aa000000000002yy"
"""Sorts before the captured battery's serial, so the battery the card showed is second by key."""

STATE_OF_CHARGE: Final = "storage_battery_percentage"
BATTERY_POWER: Final = "batteryPowerW"
"""Battery Power's description key: the battery card's power, which the panel measures rather than the battery publishes."""

BATTERY_POWER_FLOW: Final = "battery_power_flow"
"""Battery Power Flow's description key: the site's battery flow, on the panel's device."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def one_battery() -> RetainedTree:
    return capture(TREE).tree()


def legacy_device(tree: RetainedTree) -> str:
    """Return the captured battery's device id: the first battery in tree order."""
    return devices_of_type(tree, BESS_TYPE)[0]


def legacy_serial(tree: RetainedTree) -> str:
    return tree[legacy_device(tree)]["info/serial-number"]


def second_device(tree: RetainedTree) -> str:
    return f"{panel_device_id(tree)}-{SECOND_SERIAL}"


def two_batteries(tree: RetainedTree) -> RetainedTree:
    """`tree` with a second battery whose every reading differs from the first's, so the two are told apart.

    Taken together they read differently again: the state of charge of both is
    75 %, their link unknown, and neither power nor communication state is
    reported for them together.
    """
    two = with_second_battery(tree, device_id=second_device(tree), serial=SECOND_SERIAL)
    two[second_device(tree)].update(
        {
            "info/vendor-name": "Synthetic Storage",
            "info/model": "Synthetic One",
            "info/part-number": "SYN-0001",
            "info/firmware-version": "1.0.0",
            "soc/soc": "50.0",
            "soc/soe": "40.5",
            "meter/active-power": "-1200.0",
            "status/communication-state": "DEGRADED",
        }
    )
    return two


def without_serial(tree: RetainedTree, device_id: str) -> RetainedTree:
    """`tree` with this battery declaring no serial, so its key is its device id until it does."""
    result = {other: dict(topics) for other, topics in tree.items()}
    parsed = dict(description(result, device_id))
    nodes = parsed["nodes"]
    assert isinstance(nodes, dict)
    info = nodes["info"]
    assert isinstance(info, dict)
    properties = info["properties"]
    assert isinstance(properties, dict)
    properties.pop("serial-number")
    result[device_id]["$description"] = json.dumps(parsed)
    result[device_id].pop("info/serial-number")
    return result


def with_serial_unpublished(tree: RetainedTree, device_id: str) -> RetainedTree:
    """`tree` with this battery declaring its serial and publishing none yet, so its key is its device id until it does.

    Publishing it later is a value, not a declaration: the panel's declared
    structure stays the same, so nothing reloads, unlike a serial declared
    late (`without_serial`).
    """
    result = {other: dict(topics) for other, topics in tree.items()}
    result[device_id].pop("info/serial-number")
    return result


def legacy_card(hass: HomeAssistant, panel: Panel) -> dict[str, tuple[str, dict[str, object]]]:
    """`{unique_id: (state, attributes)}` of every live entity on the `{serial}_bess` card."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, bess_device_identifier(panel.serial)), panel.entry.entry_id
    )
    assert device is not None, "no battery card"
    card: dict[str, tuple[str, dict[str, object]]] = {}
    for entity in er.async_entries_for_device(er.async_get(hass), device.id):
        state = hass.states.get(entity.entity_id)
        if state is not None:
            card[entity.unique_id] = (state.state, dict(state.attributes))
    return card


def legacy_card_device_id(hass: HomeAssistant, panel: Panel) -> str:
    """Return the registry id of the `{serial}_bess` card."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, bess_device_identifier(panel.serial)), panel.entry.entry_id
    )
    assert device is not None, "no battery card"
    return device.id


def card_device(hass: HomeAssistant, panel: Panel) -> tuple[str | None, ...]:
    """Return what the `{serial}_bess` device says of the battery it describes."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, bess_device_identifier(panel.serial)), panel.entry.entry_id
    )
    assert device is not None, "no battery card"
    return (device.name, device.manufacturer, device.model, device.serial_number, device.sw_version)


def card_descriptions(hass: HomeAssistant, panel: Panel) -> set[tuple[object, ...]]:
    """Return what each live entity on the `{serial}_bess` card says of its device, whichever platform built it."""
    identifier = (DOMAIN, bess_device_identifier(panel.serial))
    described: set[tuple[object, ...]] = set()
    for platform in async_get_platforms(hass, DOMAIN):
        for entity in platform.entities.values():
            info = entity.device_info
            if (
                isinstance(info, dr.DeviceInfo)
                and isinstance(info.identifiers, set)
                and identifier in info.identifiers
            ):
                described.add((info.manufacturer, info.model, info.serial_number, info.sw_version))
    return described


def card_entity(panel: Panel, domain: str, unique_id: str) -> str:
    return panel.entity_id(domain, unique_id)


def state_of(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state.state


async def assert_departure_reads_nothing(
    hass: HomeAssistant, panel: Panel, tree: RetainedTree, entity_ids: Sequence[str]
) -> None:
    """Publish a battery's departure and assert its readings are written as nothing, never as a value such as 0.

    In two steps, so the running session is observed on its own. The update
    carrying the departure leaves every reading `unknown` and asks for one
    reload: the battery leaving changes the devices the panel declares. Then
    that reload runs, as `entry_reloads` runs it, and every state written
    across both steps is `unknown` or `unavailable`.
    """
    asked: list[str] = []
    clients = len(panel.clients)

    with states_written(hass, entity_ids) as written:
        with patch(
            "custom_components.span_panel.coordinator.async_request_rebuild",
            side_effect=lambda _hass, entry_id: asked.append(entry_id),
        ):
            await panel.push(tree)
        in_session = {entity_id: state_of(hass, entity_id) for entity_id in entity_ids}
        async_request_rebuild(hass, panel.entry.entry_id)
        await hass.async_block_till_done()

    assert asked == [panel.entry.entry_id]
    assert in_session == dict.fromkeys(entity_ids, "unknown")
    assert len(panel.clients) == clients + 1
    assert {state for _, state in written} <= {"unknown", "unavailable"}, written


async def stored(hass: HomeAssistant, panel: Panel) -> StoredBessBinding | None:
    """Return the binding the store records."""
    return read_record(await store_for(hass, panel.entry).async_load())


async def stored_own_cards(hass: HomeAssistant, panel: Panel) -> dict[str, str]:
    """Return the own cards the store records, `{battery device id: key}`."""
    return read_own_cards(await store_for(hass, panel.entry).async_load())


def own_card_id(hass: HomeAssistant, panel: Panel, key: str) -> str:
    """Return the registry id of battery `key`'s own card."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, bess_unit_device_identifier(panel.serial, key)), panel.entry.entry_id
    )
    assert device is not None, f"no card of its own for battery {key}"
    return device.id


def devices(hass: HomeAssistant, panel: Panel) -> set[str]:
    return {
        device.id
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), panel.entry.entry_id)
    }


async def test_upgrade_with_two_batteries_binds_the_card_to_the_one_it_showed(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The registry holds the card and no record exists yet, as after installing this release.

    The card binds to the battery it showed, though that battery is the second
    by key, and every value on it stays as it was.
    """
    one = one_battery()
    two = two_batteries(one)
    assert legacy_serial(one) > SECOND_SERIAL, "the battery the card showed is second by key"
    panel = panels(one)
    await panel.set_up(one)
    before = legacy_card(hass, panel)
    device_before = card_device(hass, panel)
    await panel.unload()
    # The release before this one kept no record.
    await async_forget_bess_binding(hass, panel.entry)

    await panel.set_up(two)

    assert await stored(hass, panel) == {
        "battery_key": legacy_serial(one),
        "device_id": legacy_device(one),
    }
    assert legacy_card(hass, panel) == before
    assert card_device(hass, panel) == device_before
    assert card_descriptions(hass, panel) == {
        ("Tesla", "Powerwall 2 AC", legacy_serial(one), one[legacy_device(one)]["info/firmware-version"])
    }


async def test_a_first_setup_with_two_batteries_leaves_the_card_unbound(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """No card showed either battery, so it reads them together."""
    two = two_batteries(one_battery())
    panel = panels(two)

    await panel.set_up(two)

    assert await stored(hass, panel) == {"battery_key": None, "device_id": None}
    soc = card_entity(panel, "sensor", build_panel_unique_id(panel.serial, STATE_OF_CHARGE))
    assert state_of(hass, soc) == "75.0"


async def test_a_second_battery_appearing_changes_no_legacy_card_value(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Neither when it is published to the running session nor at the next setup."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    before = legacy_card(hass, panel)
    device_before = card_device(hass, panel)
    device_ids = devices(hass, panel)

    await panel.push(two)
    assert legacy_card(hass, panel) == before

    await panel.restart_on(two)
    assert legacy_card(hass, panel) == before
    assert card_device(hass, panel) == device_before
    # Nothing removed; the one device added is the second battery's own card.
    added = devices(hass, panel) - device_ids
    assert device_ids <= devices(hass, panel)
    assert added == {own_card_id(hass, panel, SECOND_SERIAL)}


async def test_the_legacy_card_telemetry_follows_the_bound_battery(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Meter power and communication state are created and read from the bound battery, not the two together."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    communication = card_entity(
        panel, "sensor", build_bess_unique_id(panel.serial, "communication_state")
    )
    er.async_get(hass).async_update_entity(communication, disabled_by=None)

    await panel.restart_on(two)

    power = card_entity(panel, "sensor", build_bess_unique_id(panel.serial, "meter_power"))
    assert state_of(hass, power) == "0.0"
    assert state_of(hass, communication) == "ok"


async def test_bess_connected_follows_the_bound_battery(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The lugs report the bound battery's link; nothing reports the second's, so the two together are unknown."""
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    connected = card_entity(
        panel, "binary_sensor", build_binary_sensor_unique_id(panel.serial, "bess_connected")
    )
    assert state_of(hass, connected) == "on"

    await panel.push(two)
    assert state_of(hass, connected) == "on"

    await panel.restart_on(two)
    assert state_of(hass, connected) == "on"


async def test_a_departed_bound_battery_reads_nothing(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Every reading of the battery on its card goes unknown, then unavailable, never 0, and no device is removed.

    The update carrying the departure writes every reading as unknown, and then
    the entry reloads, the battery leaving having changed the devices the panel
    declares. The setup after it keeps the record bound to the battery, and
    builds no card for it, as a departed battery's own card is not built: every
    entity on the card is unavailable, Battery Power included. Battery Power
    is the panel's measurement of the battery rather than a reading the battery
    publishes, so it is not watched in the session; Battery Power Flow, the
    site's flow on the panel's device, reads on.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.push(two)
    before = legacy_card(hass, panel)
    device_ids = devices(hass, panel)
    card_power = build_panel_unique_id(panel.serial, BATTERY_POWER)
    assert card_power in before
    site = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, build_panel_unique_id(panel.serial, BATTERY_POWER_FLOW)
    )
    assert site is not None
    site_before = state_of(hass, site)
    watched = [
        entity.entity_id
        for entity in er.async_entries_for_device(
            er.async_get(hass), legacy_card_device_id(hass, panel)
        )
        if entity.unique_id in before and entity.unique_id != card_power
    ]
    assert len(watched) == len(before) - 1

    await assert_departure_reads_nothing(
        hass, panel, without_device(two, legacy_device(one)), watched
    )

    after = legacy_card(hass, panel)
    assert after.keys() == before.keys()
    assert {state for state, _ in after.values()} == {"unavailable"}
    assert state_of(hass, site) == site_before, "the site's battery flow reads no battery"
    assert devices(hass, panel) == device_ids


async def test_a_moved_key_keeps_the_card_on_its_battery(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A serial published late moves the bound battery's key from its device id to the serial.

    The serial is declared from the start, so publishing it is a value and
    reloads nothing. The card keeps reading the battery in the running session,
    found by its device id, and the next setup records the new key. Only the
    serial sensor changes: unknown until the serial is published, it reads the
    serial from then on.
    """
    one = one_battery()
    legacy = legacy_device(one)
    unserialled = with_serial_unpublished(one, legacy)
    panel = panels(unserialled)
    await panel.set_up(unserialled)
    assert await stored(hass, panel) == {"battery_key": legacy, "device_id": legacy}
    await panel.push(two_batteries(unserialled))
    serial_sensor = build_bess_unique_id(panel.serial, "serial_number")
    before = legacy_card(hass, panel)
    assert before[serial_sensor][0] == "unknown"
    unchanged = {key: value for key, value in before.items() if key != serial_sensor}

    clients = len(panel.clients)
    await panel.push(two_batteries(one))
    assert len(panel.clients) == clients, "a serial published late is a value, and reloads nothing"
    published = legacy_card(hass, panel)
    assert published.pop(serial_sensor)[0] == legacy_serial(one)
    assert published == unchanged

    await panel.restart_on(two_batteries(one))
    assert await stored(hass, panel) == {"battery_key": legacy_serial(one), "device_id": legacy}
    restarted = legacy_card(hass, panel)
    assert restarted.pop(serial_sensor)[0] == legacy_serial(one)
    assert restarted == {key: value for key, value in before.items() if key != serial_sensor}


async def test_removing_the_entry_forgets_the_record(
    hass: HomeAssistant, hass_storage: dict[str, object]
) -> None:
    """Driven through the removal hook, so the wiring is what is proved."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, entry_id="entry-bess-forget", unique_id="sp3-001")
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.bess_binding.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"battery_key": SECOND_SERIAL, "device_id": None},
    }

    await async_remove_entry(hass, entry)

    assert key not in hass_storage


NEWCOMER_SERIAL: Final = "kk000000000003yy"
"""A battery the panel adds under a device id another battery had."""


def renumbered(tree: RetainedTree, device_id: str, newcomer_serial: str) -> RetainedTree:
    """Return `tree` with battery `device_id` under another device id, and a new battery under the one it had.

    What a panel that renumbers its batteries, as adding one can, publishes:
    the battery keeps its serial and readings, and the newcomer, a copy of it
    with another serial, reads differently.
    """
    moved_to = f"{device_id}-renumbered"
    result = with_battery_like(
        renamed_devices(tree, {device_id: moved_to}),
        moved_to,
        device_id=device_id,
        serial=newcomer_serial,
    )
    result[device_id].update({"soc/soc": "20.0", "soc/soe": "4.0"})
    return result


async def test_a_renumbering_leaves_the_battery_card_on_its_battery(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The bound battery moves to another device id and a newcomer takes its old one: the card reads on its battery.

    Its serial still names it, so the key decides; the newcomer, under the
    device id the record holds, is another battery and gets a card of its own.
    """
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    before = legacy_card(hass, panel)
    soc = card_entity(panel, "sensor", build_panel_unique_id(panel.serial, STATE_OF_CHARGE))
    reading = state_of(hass, soc)
    assert reading != "20.0"
    serial_sensor = build_bess_unique_id(panel.serial, "serial_number")

    await panel.restart_on(renumbered(one, legacy_device(one), NEWCOMER_SERIAL))

    after = legacy_card(hass, panel)
    assert after.keys() == before.keys()
    assert after[serial_sensor][0] == legacy_serial(one)
    assert state_of(hass, soc) == reading
    assert own_card_id(hass, panel, NEWCOMER_SERIAL)


async def test_the_card_s_record_follows_a_renumbered_battery_so_a_newcomer_never_takes_the_card(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Renumbered, the bound battery keeps the card; the record then names its new device id.

    So when it later departs, the newcomer under its old device id is not
    what the card reads, and has a card of its own.
    """
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    serial_sensor = build_bess_unique_id(panel.serial, "serial_number")
    soc = card_entity(panel, "sensor", build_panel_unique_id(panel.serial, STATE_OF_CHARGE))
    old_device = legacy_device(one)
    moved_to = f"{old_device}-renumbered"
    after = renumbered(one, old_device, NEWCOMER_SERIAL)

    await panel.restart_on(after)
    assert legacy_card(hass, panel)[serial_sensor][0] == legacy_serial(one)

    await panel.restart_on(after)
    assert await stored(hass, panel) == {"battery_key": legacy_serial(one), "device_id": moved_to}

    await panel.restart_on(without_device(after, moved_to))

    assert legacy_card(hass, panel)[serial_sensor][0] != NEWCOMER_SERIAL
    assert state_of(hass, soc) != "20.0"
    assert own_card_id(hass, panel, NEWCOMER_SERIAL)
