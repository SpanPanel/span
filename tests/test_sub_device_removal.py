"""Deleting a sub-device's card: refused while the panel publishes its unit, and lasting once the unit has gone.

Each card is deleted as the device page deletes it, through Home Assistant's
`config/device_registry/remove` command, which asks the integration first. The
replayed tests run real setups (`replayed_panels`): the battery card's over the
MAIN 32 capture `test_bess_binding` derives a second battery from, the
chargers' and the microgrid interconnect's (`bess-mid`, the battery's child)
over the reference capture. The Solar card's tests run the platforms over
snapshots, as `test_pv_inverters` does.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Final
from unittest.mock import MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import WebSocketGenerator
from span_panel_api import AdoptedDevice

from custom_components.span_panel import async_remove_config_entry_device
from custom_components.span_panel.adoption import (
    adopted_identifier,
    async_register_adopted_devices,
)
from custom_components.span_panel.bess_binding import own_card_battery
from custom_components.span_panel.charger_cards import card_charger
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.curation import CurationOverlay
from custom_components.span_panel.id_builder import build_panel_unique_id
from custom_components.span_panel.runtime import SpanPanelRuntimeData
from custom_components.span_panel.sensor_definitions import (
    BATTERY_POWER_FLOW_SENSOR,
    BATTERY_POWER_SENSOR,
    PV_POWER_FLOW_SENSOR,
    PV_POWER_SENSOR,
)
from custom_components.span_panel.util import (
    EMPTY_BATTERY,
    EMPTY_EVSE,
    bess_device_identifier,
    bess_unit_device_identifier,
    evse_device_identifier,
    mid_device_identifier,
    pv_device_identifier,
    pv_inverter_device_identifier,
)

from .adapter_fixtures import (
    FIRST_PV,
    SECOND_PV,
    SECOND_SOLAR_CIRCUIT,
    SOLAR_CIRCUIT,
    pv_inverters_tree,
    schema_one_snapshot,
    schema_one_tree,
)
from .captures_replay import (
    RetainedTree,
    snapshot as snapshot_of,
    without_device,
)
from .factories import SpanPanelSnapshotFactory, bess_binding_for, pv_binding_for
from .helpers import add_panel_entry, register_panel_device
from .replayed_panel import Panel, replayed_panels
from .test_bess_binding import (
    SECOND_SERIAL,
    legacy_device,
    one_battery,
    second_device,
    two_batteries,
    with_serial_unpublished,
)
from .test_pv_inverters import _setup as set_up_platforms, _unload as unload_platforms

MID: Final = "bess-mid"
"""The capture's microgrid interconnect, a child of its battery."""

SECOND_CHARGER: Final = "evse-2"
SECOND_CHARGER_SERIAL: Final = "SIM-EVSE-example-40t-001-2"
"""The capture's second charger, by its device id and by the serial that keys it."""

FIRST_CHARGER_SERIAL: Final = "SIM-EVSE-example-40t-001"


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a replayed setup."""
    return True


@pytest.fixture(name="panels")
def panels_fixture(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make entries whose setups connect to the tree they serve."""
    with replayed_panels(hass) as make:
        yield make


@pytest.fixture(name="delete")
async def delete_fixture(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> Callable[[dr.DeviceEntry], Awaitable[bool]]:
    """Delete a device as its device page does, answering whether Home Assistant removed it."""
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)

    async def delete(device: dr.DeviceEntry) -> bool:
        await client.send_json_auto_id(
            {"type": "config/device_registry/remove", "device_id": device.id}
        )
        reply = await client.receive_json()
        await hass.async_block_till_done()
        success = reply["success"]
        assert isinstance(success, bool)
        return success

    return delete


async def delete_from(hass: HomeAssistant, entry: MockConfigEntry, device: dr.DeviceEntry) -> bool:
    """Delete a device of an entry these tests set up by hand, as `config/device_registry/remove` does.

    Home Assistant answers that command only for an entry it set up itself, so
    this asks the integration and removes the device as the command would.
    """
    if not await async_remove_config_entry_device(hass, entry, device):
        return False
    dr.async_get(hass).async_remove_device(device.id)
    await hass.async_block_till_done()
    return True


def card(hass: HomeAssistant, entry_id: str, identifier: str) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, identifier), entry_id)


def present(hass: HomeAssistant, entry_id: str, identifier: str) -> dr.DeviceEntry:
    found = card(hass, entry_id, identifier)
    assert found is not None, f"no device {identifier}"
    return found


def entity_ids(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """Return `{unique id: entity id}` of every entity the entry registers, disabled ones included."""
    return {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }


def on_card(hass: HomeAssistant, device: dr.DeviceEntry) -> dict[str, str]:
    """Return `{unique id: entity id}` of every entity on one device, disabled ones included."""
    return {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_device(er.async_get(hass), device.id, True)
    }


def devices(hass: HomeAssistant, entry_id: str) -> set[str]:
    return {device.id for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)}


def stored(hass_storage: dict[str, object], name: str, entry_id: str) -> dict[str, object]:
    record = hass_storage[f"{DOMAIN}.{name}.{entry_id}"]
    assert isinstance(record, dict)
    data = record["data"]
    assert isinstance(data, dict)
    return data


def assert_rest_untouched(
    hass: HomeAssistant,
    entry_id: str,
    before: dict[str, str],
    deleted: dict[str, str],
    devices_before: set[str],
    deleted_device: str,
) -> None:
    """Every other entity keeps its id, none comes back for the deleted card, and no other device changes."""
    now = entity_ids(hass, entry_id)
    assert {uid: eid for uid, eid in before.items() if uid not in deleted} == {
        uid: eid for uid, eid in now.items() if uid in before and uid not in deleted
    }, "another entity changed its id"
    assert not set(deleted) & set(now), "the deleted card's entities came back"
    assert devices(hass, entry_id) == devices_before - {deleted_device}
    assert not [eid for eid in now.values() if eid.endswith("_2")]


# ---------- The battery card ----------


def without_bound_battery(one: RetainedTree) -> RetainedTree:
    """Two batteries, then the one the battery card is bound to gone: what replacing it publishes."""
    return without_device(two_batteries(one), legacy_device(one))


async def _departed_battery_card(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> tuple[Panel, RetainedTree]:
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two_batteries(one))
    replaced = without_bound_battery(one)
    await panel.restart_on(replaced)
    assert panel.runtime.bess_binding.mode == "battery", "the premise: the card stays bound"
    return panel, replaced


async def test_a_replaced_battery_card_is_deleted_and_battery_power_flow_stays_on_the_panel(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
    hass_storage: dict[str, object],
) -> None:
    """The bound battery replaced, another published: the card reads no battery, so it goes and stays gone.

    Its Battery Power goes with it. Battery Power Flow, the site's battery
    flow, is on the panel's device: the deletion leaves it, and its entity id,
    where they are. The record is kept, so the card returns with the battery
    it is bound to.
    """
    panel, replaced = await _departed_battery_card(hass, panels)
    entry_id = panel.entry.entry_id
    battery_card = present(hass, entry_id, bess_device_identifier(panel.serial))
    deleted = on_card(hass, battery_card)
    assert build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key) in deleted
    site = build_panel_unique_id(panel.serial, BATTERY_POWER_FLOW_SENSOR.key)
    assert site not in deleted
    before = entity_ids(hass, entry_id)
    devices_before = devices(hass, entry_id)
    record = stored(hass_storage, "bess_binding", entry_id)

    assert await delete(battery_card) is True

    await panel.restart_on(replaced)
    assert card(hass, entry_id, bess_device_identifier(panel.serial)) is None
    assert_rest_untouched(hass, entry_id, before, deleted, devices_before, battery_card.id)
    battery_power = er.async_get(hass).async_get(before[site])
    assert battery_power is not None
    assert battery_power.device_id == panel.runtime.panel_device_id
    assert stored(hass_storage, "bess_binding", entry_id) == record


async def test_deleting_the_battery_card_once_no_battery_is_published_lasts(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
) -> None:
    """The battery gone: its card goes and stays gone; it returns with its device and entity ids."""
    one = one_battery()
    none = without_device(one, legacy_device(one))
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(none)
    entry_id = panel.entry.entry_id
    battery_card = present(hass, entry_id, bess_device_identifier(panel.serial))
    deleted = on_card(hass, battery_card)
    before = entity_ids(hass, entry_id)
    devices_before = devices(hass, entry_id)

    assert await delete(battery_card) is True

    await panel.restart_on(none)
    assert card(hass, entry_id, bess_device_identifier(panel.serial)) is None
    assert_rest_untouched(hass, entry_id, before, deleted, devices_before, battery_card.id)

    await panel.restart_on(one)
    returned = present(hass, entry_id, bess_device_identifier(panel.serial))
    assert returned.id == battery_card.id
    assert on_card(hass, returned) == deleted


async def test_a_battery_card_or_own_card_reading_a_published_battery_is_not_deleted(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
) -> None:
    """Both batteries published: neither card can be deleted, and nothing is recorded."""
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two_batteries(one))
    entry_id = panel.entry.entry_id
    battery_card = present(hass, entry_id, bess_device_identifier(panel.serial))
    own = present(hass, entry_id, bess_unit_device_identifier(panel.serial, SECOND_SERIAL))
    before = entity_ids(hass, entry_id)

    assert await delete(battery_card) is False
    assert await delete(own) is False

    assert present(hass, entry_id, bess_device_identifier(panel.serial)).id == battery_card.id
    assert entity_ids(hass, entry_id) == before
    await panel.restart_on(two_batteries(one))
    assert panel.runtime.bess_binding.mode == "battery"


async def test_deleting_a_departed_battery_s_own_card_drops_its_record(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
    hass_storage: dict[str, object],
) -> None:
    """The second battery gone: its card goes, its record with it, and the battery card is untouched.

    Returning under the same key, it is built under the same identifier and
    unique ids, so Home Assistant brings back the deleted device and its
    entity ids.
    """
    one = one_battery()
    two = two_batteries(one)
    panel = panels(one)
    await panel.set_up(one)
    await panel.restart_on(two)
    await panel.restart_on(one)
    entry_id = panel.entry.entry_id
    own = present(hass, entry_id, bess_unit_device_identifier(panel.serial, SECOND_SERIAL))
    deleted = on_card(hass, own)
    before = entity_ids(hass, entry_id)
    devices_before = devices(hass, entry_id)
    own_cards = stored(hass_storage, "bess_binding", entry_id)["own_cards"]
    assert isinstance(own_cards, dict) and SECOND_SERIAL in own_cards.values()

    assert await delete(own) is True

    own_cards = stored(hass_storage, "bess_binding", entry_id)["own_cards"]
    assert isinstance(own_cards, dict) and SECOND_SERIAL not in own_cards.values()
    await panel.restart_on(one)
    assert card(hass, entry_id, bess_unit_device_identifier(panel.serial, SECOND_SERIAL)) is None
    assert_rest_untouched(hass, entry_id, before, deleted, devices_before, own.id)

    await panel.restart_on(two)
    returned = present(hass, entry_id, bess_unit_device_identifier(panel.serial, SECOND_SERIAL))
    assert returned.id == own.id
    assert on_card(hass, returned) == deleted


# ---------- A charger's card ----------


async def test_deleting_a_departed_charger_s_card_lasts_and_drops_its_record(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
    hass_storage: dict[str, object],
) -> None:
    """The second charger gone: its card goes, its record with it, and the other charger's card is untouched.

    Returning under the same key, Home Assistant brings back the deleted
    device and its entity ids.
    """
    full = schema_one_tree()
    gone = without_device(full, SECOND_CHARGER)
    panel = panels(full)
    await panel.set_up(full)
    await panel.restart_on(gone)
    entry_id = panel.entry.entry_id
    departed = present(hass, entry_id, evse_device_identifier(panel.serial, SECOND_CHARGER_SERIAL))
    deleted = on_card(hass, departed)
    before = entity_ids(hass, entry_id)
    devices_before = devices(hass, entry_id)
    other = present(hass, entry_id, evse_device_identifier(panel.serial, FIRST_CHARGER_SERIAL))
    other_rows = on_card(hass, other)

    assert await delete(departed) is True

    cards = stored(hass_storage, "charger_cards", entry_id)["cards"]
    assert isinstance(cards, dict) and SECOND_CHARGER not in cards
    await panel.restart_on(gone)
    assert card(hass, entry_id, evse_device_identifier(panel.serial, SECOND_CHARGER_SERIAL)) is None
    assert (
        on_card(
            hass,
            present(hass, entry_id, evse_device_identifier(panel.serial, FIRST_CHARGER_SERIAL)),
        )
        == other_rows
    )
    assert_rest_untouched(hass, entry_id, before, deleted, devices_before, departed.id)

    await panel.restart_on(full)
    returned = present(hass, entry_id, evse_device_identifier(panel.serial, SECOND_CHARGER_SERIAL))
    assert returned.id == departed.id
    # The feeding circuit's entities join the card again too, placed by the circuit's rule.
    assert deleted.items() <= on_card(hass, returned).items()


async def test_a_published_charger_s_card_is_not_deleted(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
    hass_storage: dict[str, object],
) -> None:
    """Refused, and its record kept."""
    full = schema_one_tree()
    panel = panels(full)
    await panel.set_up(full)
    entry_id = panel.entry.entry_id
    charger = present(hass, entry_id, evse_device_identifier(panel.serial, SECOND_CHARGER_SERIAL))
    before = stored(hass_storage, "charger_cards", entry_id)

    assert await delete(charger) is False

    assert (
        present(hass, entry_id, evse_device_identifier(panel.serial, SECOND_CHARGER_SERIAL)).id
        == charger.id
    )
    assert stored(hass_storage, "charger_cards", entry_id) == before


# ---------- The microgrid interconnect's card ----------


async def test_the_interconnect_s_card_is_deleted_only_once_it_has_gone(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    delete: Callable[[dr.DeviceEntry], Awaitable[bool]],
) -> None:
    """Refused while published; deleted once gone, and not built again; brought back with its ids when it returns."""
    full = schema_one_tree()
    gone = without_device(full, MID)
    panel = panels(full)
    await panel.set_up(full)
    entry_id = panel.entry.entry_id
    interconnect = present(hass, entry_id, mid_device_identifier(panel.serial))

    assert await delete(interconnect) is False

    await panel.restart_on(gone)
    deleted = on_card(hass, interconnect)
    before = entity_ids(hass, entry_id)
    devices_before = devices(hass, entry_id)
    assert await delete(present(hass, entry_id, mid_device_identifier(panel.serial))) is True
    await panel.restart_on(gone)
    assert card(hass, entry_id, mid_device_identifier(panel.serial)) is None
    assert_rest_untouched(hass, entry_id, before, deleted, devices_before, interconnect.id)

    await panel.restart_on(full)
    returned = present(hass, entry_id, mid_device_identifier(panel.serial))
    assert returned.id == interconnect.id
    assert on_card(hass, returned) == deleted


# ---------- The Solar card and an inverter's card ----------


def replaced_inverter() -> RetainedTree:
    """Return the bound inverter gone and another fed by another circuit: what replacing it publishes."""
    tree = pv_inverters_tree()
    del tree[FIRST_PV]
    for topic in ("feeds-device-id", "feeds-device-status", "feeds-device-type"):
        tree[SOLAR_CIRCUIT].pop(f"connection/{topic}", None)
    return tree


def solar_in_the_flow_only() -> RetainedTree:
    """Return the capture with no inverter and no solar circuit, its solar only in `power-flows/pv`."""
    tree = replaced_inverter()
    del tree[SECOND_PV]
    for topic in ("feeds-device-id", "feeds-device-status", "feeds-device-type"):
        tree[SECOND_SOLAR_CIRCUIT].pop(f"connection/{topic}", None)
    assert any("power-flows/pv" in topics for topics in tree.values()), "the premise: the flow"
    return tree


def without_solar() -> RetainedTree:
    """Return the capture with no inverter, no solar circuit and no `power-flows/pv`: a panel with no solar."""
    tree = solar_in_the_flow_only()
    for topics in tree.values():
        topics.pop("power-flows/pv", None)
    return tree


async def test_a_replaced_solar_card_is_deleted_and_pv_power_flow_stays_on_the_panel(
    hass: HomeAssistant, hass_storage: dict[str, object]
) -> None:
    """The bound inverter replaced, another published: the card reads no source, so it goes and stays gone.

    Its PV Power goes with it. PV Power Flow, the site's solar, is on the
    panel's device: the deletion leaves it, and its entity id, where they are.
    """
    first = schema_one_snapshot(pv_inverters_tree(second=False))
    entry = add_panel_entry(hass, "entry-pv-replaced", first.serial_number)
    serial = first.serial_number
    await unload_platforms(await set_up_platforms(hass, entry, first))
    replaced = schema_one_snapshot(replaced_inverter())
    platforms = await set_up_platforms(hass, entry, replaced)
    assert entry.runtime_data.pv_binding.bound_key == SOLAR_CIRCUIT, "the premise: still bound"
    solar = present(hass, entry.entry_id, pv_device_identifier(serial))
    deleted = on_card(hass, solar)
    assert build_panel_unique_id(serial, PV_POWER_SENSOR.key) in deleted
    site = build_panel_unique_id(serial, PV_POWER_FLOW_SENSOR.key)
    assert site not in deleted
    before = entity_ids(hass, entry.entry_id)
    devices_before = devices(hass, entry.entry_id)
    record = stored(hass_storage, "pv_binding", entry.entry_id)

    assert await delete_from(hass, entry, solar) is True

    await unload_platforms(platforms)
    await set_up_platforms(hass, entry, replaced)
    assert card(hass, entry.entry_id, pv_device_identifier(serial)) is None
    assert_rest_untouched(hass, entry.entry_id, before, deleted, devices_before, solar.id)
    pv_power = er.async_get(hass).async_get(before[site])
    assert pv_power is not None
    assert pv_power.device_id == entry.runtime_data.panel_device_id
    assert stored(hass_storage, "pv_binding", entry.entry_id) == record


async def test_deleting_the_solar_card_once_no_solar_is_published_lasts(
    hass: HomeAssistant,
) -> None:
    """The solar gone: the Solar card goes and stays gone; it returns with its device and entity ids."""
    first = schema_one_snapshot(pv_inverters_tree(second=False))
    entry = add_panel_entry(hass, "entry-pv-gone", first.serial_number)
    serial = first.serial_number
    await unload_platforms(await set_up_platforms(hass, entry, first))
    gone = schema_one_snapshot(without_solar())
    platforms = await set_up_platforms(hass, entry, gone)
    solar = present(hass, entry.entry_id, pv_device_identifier(serial))
    deleted = on_card(hass, solar)
    before = entity_ids(hass, entry.entry_id)
    devices_before = devices(hass, entry.entry_id)

    assert await delete_from(hass, entry, solar) is True

    await unload_platforms(platforms)
    platforms = await set_up_platforms(hass, entry, gone)
    assert card(hass, entry.entry_id, pv_device_identifier(serial)) is None
    assert_rest_untouched(hass, entry.entry_id, before, deleted, devices_before, solar.id)

    await unload_platforms(platforms)
    await set_up_platforms(hass, entry, first)
    returned = present(hass, entry.entry_id, pv_device_identifier(serial))
    assert returned.id == solar.id
    assert on_card(hass, returned) == deleted


async def test_a_solar_card_or_inverter_card_reading_published_solar_is_not_deleted(
    hass: HomeAssistant, hass_storage: dict[str, object]
) -> None:
    """Both inverters published: neither card can be deleted, and nothing is recorded."""
    first = schema_one_snapshot(pv_inverters_tree(second=False))
    entry = add_panel_entry(hass, "entry-pv-live", first.serial_number)
    serial = first.serial_number
    await unload_platforms(await set_up_platforms(hass, entry, first))
    await set_up_platforms(hass, entry, schema_one_snapshot(pv_inverters_tree()))
    record = stored(hass_storage, "pv_binding", entry.entry_id)

    assert (
        await delete_from(hass, entry, present(hass, entry.entry_id, pv_device_identifier(serial)))
        is False
    )
    second = pv_inverter_device_identifier(serial, SECOND_SOLAR_CIRCUIT)
    assert await delete_from(hass, entry, present(hass, entry.entry_id, second)) is False

    assert stored(hass_storage, "pv_binding", entry.entry_id) == record


async def test_a_solar_card_reading_the_flow_alone_is_deleted_only_once_the_flow_has_gone(
    hass: HomeAssistant,
) -> None:
    """Solar only in `power-flows/pv`: the unbound card reads it, as PV Power, so it stays while the flow does.

    No source is published, so nothing binds the card, and it reads the
    panel's solar together. Its deletion is refused while the panel publishes
    the flow, and allowed once it does not.
    """
    flow_only = schema_one_snapshot(solar_in_the_flow_only())
    entry = add_panel_entry(hass, "entry-pv-flow-only", flow_only.serial_number)
    serial = flow_only.serial_number
    platforms = await set_up_platforms(hass, entry, flow_only)
    assert entry.runtime_data.pv_binding.mode == "undecided", "the premise: nothing to bind"
    solar = present(hass, entry.entry_id, pv_device_identifier(serial))
    assert build_panel_unique_id(serial, PV_POWER_SENSOR.key) in on_card(hass, solar)

    assert await delete_from(hass, entry, solar) is False

    await unload_platforms(platforms)
    await set_up_platforms(hass, entry, schema_one_snapshot(without_solar()))
    assert await delete_from(hass, entry, solar) is True


# ---------- An adopted device ----------


async def test_an_adopted_device_is_deleted_only_once_it_has_gone(hass: HomeAssistant) -> None:
    """Under either spelling it was registered by, a device the panel publishes is refused."""
    generator = AdoptedDevice(
        device_id="generator-1",
        device_type="energy.ebus.device.generator",
        name="Backup Generator",
        model="GEN-9000",
        serial_number="GEN-SERIAL-1",
        properties=(),
    )
    base = SpanPanelSnapshotFactory.create_complete(serial_number="sp3-adopted-001")
    published = replace(base, adopted_devices=(generator,))
    entry = add_panel_entry(hass, "entry-adopted", base.serial_number)
    coordinator = MagicMock()
    coordinator.data = published
    panel_device_id = register_panel_device(hass, entry, base.serial_number)
    entry.runtime_data = SpanPanelRuntimeData(
        coordinator=coordinator,
        panel_device_id=panel_device_id,
        curation=CurationOverlay.empty(),
        pv_binding=pv_binding_for(published),
        bess_binding=bess_binding_for(published),
        setup_snapshot=published,
    )
    async_register_adopted_devices(hass, entry.entry_id, published, panel_device_id=panel_device_id)
    by_serial = present(
        hass, entry.entry_id, adopted_identifier(base.serial_number, "GEN-SERIAL-1")
    )
    by_id = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, adopted_identifier(base.serial_number, "generator-1"))},
    )

    assert await async_remove_config_entry_device(hass, entry, by_serial) is False
    assert await async_remove_config_entry_device(hass, entry, by_id) is False

    coordinator.data = base
    assert await async_remove_config_entry_device(hass, entry, by_serial) is True


# ---------- The rules, on snapshots ----------


def test_a_card_whose_unit_s_key_moved_still_reads_it_so_it_is_not_deleted() -> None:
    """Found by the device id recorded for the card, as the card reads it in the running session."""
    one = one_battery()
    late = snapshot_of(with_serial_unpublished(two_batteries(one), second_device(one)))
    assert SECOND_SERIAL not in late.batteries, "the premise: the battery's key moved"
    recorded = {second_device(one): SECOND_SERIAL}
    assert own_card_battery(late, SECOND_SERIAL, recorded) is late.batteries[second_device(one)]
    assert own_card_battery(late, SECOND_SERIAL, {}) is EMPTY_BATTERY

    tree = schema_one_tree()
    tree[SECOND_CHARGER].pop("info/serial-number")
    chargers = schema_one_snapshot(tree)
    assert SECOND_CHARGER_SERIAL not in chargers.evse
    cards = {SECOND_CHARGER: SECOND_CHARGER_SERIAL}
    assert card_charger(chargers, SECOND_CHARGER_SERIAL, cards) is chargers.evse[SECOND_CHARGER]
    assert card_charger(chargers, SECOND_CHARGER_SERIAL, {}) is EMPTY_EVSE
