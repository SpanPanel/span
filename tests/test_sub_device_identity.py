"""A sub-device card's hardware identity follows what the panel publishes, and setup never undoes it.

A card's manufacturer, model, serial number and versions reached the registry
only when a platform added its entities, from setup's snapshot. A MID whose
`info` values land a few messages after the readiness gate opens kept
"Unknown" and "Microgrid Interconnect Device" until a reload happened to read
them. Each snapshot is now followed, under the rules `sub_device_identity`
states: only a device this entry already has, only the identity rows, only a
value the panel publishes, and only when it changed.

Setup obeys the same rule (`util.resolve_sub_device_info`): a card the entry
already has gets only what the panel publishes, so a restart whose snapshot
was taken before the identity was replayed writes nothing over it. The
fallbacks are written only when a card is created. Both writers share the
rule `card_identity` states, including its one clear: a changed serial is
another unit, whose unpublished rows are cleared rather than kept.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import cast
from unittest.mock import MagicMock, patch

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import SpanMqttClient, SpanPanelSnapshot
from span_panel_api.protocol import SpanPanelClientProtocol

from custom_components.span_panel import SpanPanelRuntimeData
from custom_components.span_panel.bess_binding import BessBinding
from custom_components.span_panel.card_identity import (
    battery_identity,
    evse_identity,
    mid_identity,
    pv_identity,
)
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.coordinator import SpanPanelCoordinator
from custom_components.span_panel.curation import CurationOverlay
from custom_components.span_panel.pv_binding import PvBinding
from custom_components.span_panel.util import (
    SubDeviceInfo,
    bess_device_identifier,
    bess_device_info,
    bess_unit_device_identifier,
    bess_unit_device_info,
    evse_device_identifier,
    evse_device_info,
    mid_device_identifier,
    mid_device_info,
    pv_device_identifier,
    pv_device_info,
    pv_inverter_device_identifier,
    pv_inverter_device_info,
    resolve_sub_device_info,
)

from .adapter_fixtures import (
    SECOND_SOLAR_CIRCUIT,
    SOLAR_CIRCUIT,
    pv_inverters_tree,
    schema_one_snapshot,
    schema_one_tree,
)
from .captures_replay import RetainedTree, with_battery_like
from .factories import bess_binding_for, pv_binding_for
from .helpers import PANEL_NAME, UNSET, register_panel_device
from .replayed_panel import Panel as ReplayedPanel, replayed_panels

MID_DEVICE = "bess-mid"
"""The capture's MID, which it declares as a child of the BESS."""

BESS_DEVICE = "bess"
"""The capture's battery."""

CHARGERS = ("evse", "evse-2")
"""The capture's two chargers."""

PV_DEVICE = "pv"
"""The capture's inverter."""

IDENTITY_TOPICS = (
    "info/vendor-name",
    "info/model",
    "info/serial-number",
    "info/hardware-version",
    "info/firmware-version",
)
"""The `info` properties a card's identity rows are read from."""

IDENTITY_ROWS = frozenset({"manufacturer", "model", "serial_number", "hw_version", "sw_version"})
"""The keyword arguments an identity write passes, and the only ones."""

SECOND_BATTERY = "bess-2"
"""A battery added beside the capture's, which gets its own card."""

SECOND_BATTERY_SERIAL = "EXAMPLE-BESS-40T-002"
"""The serial the second battery publishes, late, moving its key from its device id."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a replayed setup."""
    return True


@pytest.fixture(name="panels")
def panels_fixture(hass: HomeAssistant) -> Iterator[Callable[..., ReplayedPanel]]:
    """Make entries whose setups connect to the tree they serve."""
    with replayed_panels(hass) as make:
        yield make


def _published_late(
    device_id: str, *topics: str, tree: RetainedTree | None = None
) -> SpanPanelSnapshot:
    """Return the capture with `topics` still declared on `device_id` but not yet valued.

    What a snapshot taken between a device's `$description` and its `info`
    values carries, as the broker's retained replay can hand one over.
    """
    return schema_one_snapshot(_late_tree(tree or schema_one_tree(), {device_id: topics}))


def _late_tree(tree: RetainedTree, late: dict[str, tuple[str, ...]]) -> RetainedTree:
    """Return `tree` with each device's `late` topics declared and not yet valued."""
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    for device_id, topics in late.items():
        for topic in topics:
            del result[device_id][topic]
    return result


class _Panel:
    """A running entry for one panel: its coordinator, runtime data and registry."""

    def __init__(
        self,
        hass: HomeAssistant,
        setup_snapshot: SpanPanelSnapshot,
        *,
        bess_binding: BessBinding | None = None,
        pv_binding: PvBinding | None = None,
    ) -> None:
        self.hass = hass
        self.setup_snapshot = setup_snapshot
        self.entry = MockConfigEntry(
            domain=DOMAIN,
            data={"device_name": PANEL_NAME},
            options={},
            title=PANEL_NAME,
            unique_id=setup_snapshot.serial_number,
        )
        self.entry.add_to_hass(hass)
        client = MagicMock(spec=SpanPanelClientProtocol)
        client.field_metadata = None
        self.coordinator = SpanPanelCoordinator(hass, cast(SpanMqttClient, client), self.entry)
        self.panel_device_id = register_panel_device(hass, self.entry, setup_snapshot.serial_number)
        self.runtime = SpanPanelRuntimeData(
            coordinator=self.coordinator,
            panel_device_id=self.panel_device_id,
            curation=CurationOverlay.empty(),
            pv_binding=pv_binding or pv_binding_for(setup_snapshot),
            bess_binding=bess_binding or bess_binding_for(setup_snapshot),
            setup_snapshot=setup_snapshot,
        )
        self.entry.runtime_data = self.runtime
        self.registry = dr.async_get(hass)

    def register(self, card: SubDeviceInfo) -> dr.DeviceEntry:
        """Register a card as a platform adding its entities does."""
        return self.registry.async_get_or_create_from_info(
            config_entry_id=self.entry.entry_id,
            device_info=resolve_sub_device_info(self.hass, self.entry.entry_id, card),
        )

    def mid_card(self) -> dr.DeviceEntry:
        mid = self.setup_snapshot.mid
        assert mid is not None, "the capture's MID is the premise"
        return self.register(
            mid_device_info(
                self.setup_snapshot.serial_number,
                mid,
                PANEL_NAME,
                panel_device_id=self.panel_device_id,
            )
        )

    def battery_card(self) -> dr.DeviceEntry:
        return self.register(
            bess_device_info(
                self.setup_snapshot.serial_number,
                self.runtime.bess_binding.source(self.setup_snapshot),
                PANEL_NAME,
                panel_device_id=self.panel_device_id,
            )
        )

    def own_battery_card(self, key: str) -> dr.DeviceEntry:
        return self.register(
            bess_unit_device_info(
                self.setup_snapshot.serial_number,
                key,
                self.setup_snapshot.batteries[key],
                PANEL_NAME,
                key,
                panel_device_id=self.panel_device_id,
            )
        )

    def solar_card(self) -> dr.DeviceEntry:
        return self.register(
            pv_device_info(
                self.setup_snapshot.serial_number,
                self.runtime.pv_binding.source(self.setup_snapshot),
                PANEL_NAME,
                panel_device_id=self.panel_device_id,
            )
        )

    def own_inverter_card(self, key: str) -> dr.DeviceEntry:
        return self.register(
            pv_inverter_device_info(
                self.setup_snapshot.serial_number,
                key,
                self.setup_snapshot.pv_inverters[key],
                PANEL_NAME,
                key,
                panel_device_id=self.panel_device_id,
            )
        )

    def every_card(self) -> list[dr.DeviceEntry]:
        """Register every sub-device card the capture's setup builds."""
        snapshot = self.setup_snapshot
        cards = [self.mid_card(), self.battery_card()]
        cards.extend(
            self.register(
                evse_device_info(
                    snapshot.serial_number,
                    evse,
                    PANEL_NAME,
                    evse.node_id,
                    panel_device_id=self.panel_device_id,
                )
            )
            for evse in snapshot.evse.values()
        )
        cards.append(self.solar_card())
        return cards

    def device_ids(self) -> set[str]:
        """Return the id of every device this entry has."""
        return {
            device.id
            for device in dr.async_entries_for_config_entry(self.registry, self.entry.entry_id)
        }

    def device(self, device_id: str) -> dr.DeviceEntry:
        device = self.registry.async_get(device_id)
        assert device is not None
        return device

    async def push(self, snapshot: SpanPanelSnapshot) -> _Pushed:
        """Push `snapshot` as the MQTT stream does, and return what it asked of the entry and registry."""
        with (
            patch.object(self.coordinator, "request_reload") as request_reload,
            patch.object(
                self.registry,
                "async_update_device",
                wraps=self.registry.async_update_device,
            ) as update_device,
        ):
            await self.coordinator._on_snapshot_push(snapshot)
            await self.hass.async_block_till_done()
        return _Pushed(request_reload, update_device)


@dataclass(frozen=True, slots=True)
class _Pushed:
    """What one pushed snapshot asked for."""

    request_reload: MagicMock
    """The coordinator's reload request, stood in."""

    update_device: MagicMock
    """The device registry's update, wrapped so it still writes."""


async def test_a_late_mid_identity_reaches_its_card_without_a_reload(hass: HomeAssistant) -> None:
    """The card setup created with fallbacks takes the published identity on the next snapshot.

    No reload is asked for, the device keeps its id, identifiers and name, and
    the name the user gave it survives.
    """
    late = _published_late(MID_DEVICE, *IDENTITY_TOPICS)
    assert late.mid is not None
    assert late.mid.model is None and late.mid.serial_number is None
    panel = _Panel(hass, late)
    card = panel.mid_card()
    assert card.model == "Microgrid Interconnect Device"
    assert card.manufacturer == "Unknown"
    panel.registry.async_update_device(card.id, name_by_user="Interconnect by the garage")
    devices_before = panel.device_ids()

    still_late = await panel.push(late)
    published = await panel.push(schema_one_snapshot())

    still_late.update_device.assert_not_called()
    published.update_device.assert_called_once()
    write = published.update_device.call_args
    assert write.args == (card.id,)
    assert write.kwargs.keys() == IDENTITY_ROWS
    healed = panel.device(card.id)
    assert healed.manufacturer == "Span"
    assert healed.model == "SPAN MID"
    assert healed.serial_number == "EXAMPLE-BESS-40T-001-mid"
    assert healed.hw_version == "rev1"
    assert healed.sw_version == "example-mid/v0.1.0"
    assert healed.identifiers == card.identifiers
    assert healed.name == card.name
    assert healed.name_by_user == "Interconnect by the garage"
    assert panel.device_ids() == devices_before
    published.request_reload.assert_not_called()
    assert panel.coordinator._reload_requested is False


async def test_a_late_battery_firmware_version_reaches_the_battery_card(
    hass: HomeAssistant,
) -> None:
    """The battery card follows the battery its binding reads, as the MID card follows the MID."""
    late = _published_late(BESS_DEVICE, "info/firmware-version")
    panel = _Panel(hass, late)
    card = panel.battery_card()
    assert card.sw_version is None

    await panel.push(schema_one_snapshot())

    assert panel.device(card.id).sw_version == "example-bess/v0.1.0"


async def test_every_card_follows_a_late_firmware_version(hass: HomeAssistant) -> None:
    """The battery, the MID, both chargers and the Solar card are each found by the identifier setup used."""
    tree = schema_one_tree()
    for device_id in (BESS_DEVICE, MID_DEVICE, *CHARGERS, PV_DEVICE):
        del tree[device_id]["info/firmware-version"]
    panel = _Panel(hass, schema_one_snapshot(tree))
    cards = panel.every_card()
    assert [card.sw_version for card in cards] == [None] * 5

    pushed = await panel.push(schema_one_snapshot())

    assert pushed.update_device.call_count == 5
    published = {
        "example-bess/v0.1.0",
        "example-mid/v0.1.0",
        "example/v0.1.0",
        "example-pv/v0.1.0",
    }
    assert {panel.device(card.id).sw_version for card in cards} == published


def _own_cards_tree() -> RetainedTree:
    """Return the capture with two batteries and two inverters, every identity published.

    The second battery and the second inverter each publish a firmware version
    of their own, so a version written to the wrong card shows.
    """
    tree = with_battery_like(
        pv_inverters_tree(), BESS_DEVICE, device_id=SECOND_BATTERY, serial=SECOND_BATTERY_SERIAL
    )
    tree[SECOND_BATTERY]["info/firmware-version"] = "example-bess-2/v0.2.0"
    second_inverter = next(
        device_id
        for device_id, topics in tree.items()
        if topics.get("info/vendor-name") == "Second Vendor"
    )
    tree[second_inverter]["info/firmware-version"] = "example-pv-2/v0.2.0"
    return tree


async def test_own_cards_follow_their_own_battery_and_inverter(hass: HomeAssistant) -> None:
    """Each own card is written from its own battery or inverter, and no other card is.

    Two batteries, the capture's bound to the battery card and a second on its
    own card, and two inverters, the first bound to the Solar card and the
    second on its own card. Setup's snapshot has neither second device's
    firmware version, and the second battery's serial not yet either, so it is
    keyed by its device id. The next snapshot publishes them: the serial moves
    the battery's key, and its card, registered under the old key, is still
    found and written, through `battery_for`. The bound cards keep what they
    had, so nothing was written across.
    """
    full = _own_cards_tree()
    second_inverter_device = next(
        device_id
        for device_id, topics in full.items()
        if topics.get("info/vendor-name") == "Second Vendor"
    )
    setup = schema_one_snapshot(
        _late_tree(
            full,
            {
                SECOND_BATTERY: ("info/serial-number", "info/firmware-version"),
                second_inverter_device: ("info/firmware-version",),
            },
        )
    )
    assert set(setup.batteries) == {"EXAMPLE-BESS-40T-001", SECOND_BATTERY}
    assert set(setup.pv_inverters) == {SOLAR_CIRCUIT, SECOND_SOLAR_CIRCUIT}
    bess_binding = BessBinding("battery", "EXAMPLE-BESS-40T-001", BESS_DEVICE)
    pv_binding = PvBinding(
        "inverter",
        SOLAR_CIRCUIT,
        SOLAR_CIRCUIT,
        frozenset(),
        solar_link=False,
        inverter_links=frozenset(),
    )
    assert bess_binding.has_own_card(SECOND_BATTERY)
    assert pv_binding.has_own_card(SECOND_SOLAR_CIRCUIT)
    assert not pv_binding.has_own_card(SOLAR_CIRCUIT)
    panel = _Panel(hass, setup, bess_binding=bess_binding, pv_binding=pv_binding)
    battery_card = panel.battery_card()
    own_battery = panel.own_battery_card(SECOND_BATTERY)
    solar_card = panel.solar_card()
    own_inverter = panel.own_inverter_card(SECOND_SOLAR_CIRCUIT)
    assert own_battery.sw_version is None and own_battery.serial_number is None
    assert own_inverter.sw_version is None
    serial = setup.serial_number
    assert own_battery.identifiers == {
        (DOMAIN, bess_unit_device_identifier(serial, SECOND_BATTERY))
    }
    assert own_inverter.identifiers == {
        (DOMAIN, pv_inverter_device_identifier(serial, SECOND_SOLAR_CIRCUIT))
    }

    published = schema_one_snapshot(full)
    assert SECOND_BATTERY_SERIAL in published.batteries, "the late serial moves the key"
    assert SECOND_BATTERY not in published.batteries
    pushed = await panel.push(published)

    battery = panel.device(own_battery.id)
    assert battery.sw_version == "example-bess-2/v0.2.0"
    assert battery.serial_number == SECOND_BATTERY_SERIAL
    assert panel.device(own_inverter.id).sw_version == "example-pv-2/v0.2.0"
    assert panel.device(battery_card.id).sw_version == battery_card.sw_version
    assert panel.device(battery_card.id).serial_number == battery_card.serial_number
    assert panel.device(solar_card.id).sw_version == solar_card.sw_version
    written = {call.args[0] for call in pushed.update_device.call_args_list}
    assert written == {own_battery.id, own_inverter.id}


async def test_an_unchanged_snapshot_writes_nothing(hass: HomeAssistant) -> None:
    """Every card already holds what the panel publishes, so no snapshot asks the registry to write."""
    snapshot = schema_one_snapshot()
    panel = _Panel(hass, snapshot)
    cards = panel.every_card()
    assert len(cards) == 5, "the MID, the battery, two chargers and the Solar card"

    first = await panel.push(snapshot)
    second = await panel.push(schema_one_snapshot())

    first.update_device.assert_not_called()
    second.update_device.assert_not_called()


async def test_a_value_the_panel_stops_publishing_leaves_the_published_one(
    hass: HomeAssistant,
) -> None:
    """An unpublished value is unknown: it neither writes a fallback over a real value nor clears it."""
    panel = _Panel(hass, schema_one_snapshot())
    card = panel.mid_card()

    pushed = await panel.push(_published_late(MID_DEVICE, *IDENTITY_TOPICS))

    pushed.update_device.assert_not_called()
    kept = panel.device(card.id)
    assert kept.manufacturer == "Span"
    assert kept.model == "SPAN MID"
    assert kept.serial_number == "EXAMPLE-BESS-40T-001-mid"
    assert kept.hw_version == "rev1"
    assert kept.sw_version == "example-mid/v0.1.0"


async def test_a_card_setup_did_not_build_is_not_created(hass: HomeAssistant) -> None:
    """Only a device the entry already has is written; a sub-device comes only from setup."""
    panel = _Panel(hass, schema_one_snapshot())
    devices_before = panel.device_ids()

    await panel.push(schema_one_snapshot())

    assert panel.device_ids() == devices_before


async def test_a_card_registered_again_from_a_late_identity_is_not_written(
    hass: HomeAssistant,
) -> None:
    """A card the entry has keeps its identity when its entities are added from a late snapshot.

    What every platform does at a restart or reload: build the card from
    setup's snapshot and register it. The MID's identity is not yet replayed
    in that snapshot, so no row is published, and the registry is asked to
    write nothing at all.
    """
    panel = _Panel(hass, schema_one_snapshot())
    card = panel.mid_card()
    late = _published_late(MID_DEVICE, *IDENTITY_TOPICS)
    assert late.mid is not None

    with patch.object(
        panel.registry, "async_update_device", wraps=panel.registry.async_update_device
    ) as update_device:
        again = panel.registry.async_get_or_create_from_info(
            config_entry_id=panel.entry.entry_id,
            device_info=resolve_sub_device_info(
                hass,
                panel.entry.entry_id,
                mid_device_info(
                    late.serial_number, late.mid, PANEL_NAME, panel_device_id=panel.panel_device_id
                ),
            ),
        )

    update_device.assert_not_called()
    assert again.id == card.id
    assert again.modified_at == card.modified_at
    for row in IDENTITY_ROWS:
        assert getattr(again, row) == getattr(card, row), row


MID_SERIAL = "EXAMPLE-BESS-40T-001-mid"
"""The serial the capture's MID publishes."""

REPLACEMENT_MID_SERIAL = "EXAMPLE-BESS-40T-001-mid-2"
"""The serial of another MID, put in where the capture's was."""

_STORED_MID = {
    "manufacturer": "Span",
    "model": "SPAN MID",
    "serial_number": MID_SERIAL,
    "hw_version": "rev1",
    "sw_version": "example-mid/v0.1.0",
}
"""The MID card as the fully published capture stores it."""


def _mid_publishing(serial: str | None, **values: str | None) -> SpanPanelSnapshot:
    """Return the capture with its MID publishing `serial` and `values` by topic name; None leaves a topic unvalued."""
    tree = schema_one_tree()
    mid = tree[MID_DEVICE]
    for topic, value in {"serial-number": serial, **values}.items():
        key = f"info/{topic}"
        if value is None:
            del mid[key]
        else:
            mid[key] = value
    return schema_one_snapshot(tree)


@pytest.mark.parametrize(
    ("pushed", "expected"),
    [
        pytest.param(
            {"serial": MID_SERIAL, "firmware-version": None},
            _STORED_MID,
            id="same-serial-late-firmware-kept",
        ),
        pytest.param(
            {"serial": None, "firmware-version": None, "model": None},
            _STORED_MID,
            id="no-serial-kept",
        ),
        pytest.param(
            {"serial": f" {MID_SERIAL} ", "firmware-version": None},
            _STORED_MID,
            id="same-serial-with-whitespace-kept",
        ),
        pytest.param(
            {"serial": REPLACEMENT_MID_SERIAL, "firmware-version": None},
            {**_STORED_MID, "serial_number": REPLACEMENT_MID_SERIAL, "sw_version": None},
            id="another-serial-unpublished-firmware-cleared",
        ),
        pytest.param(
            {
                "serial": REPLACEMENT_MID_SERIAL,
                "firmware-version": "example-mid/v0.2.0",
                "hardware-version": None,
            },
            {
                **_STORED_MID,
                "serial_number": REPLACEMENT_MID_SERIAL,
                "sw_version": "example-mid/v0.2.0",
                "hw_version": None,
            },
            id="another-serial-published-firmware-written",
        ),
    ],
)
async def test_a_changed_serial_is_another_unit_and_nothing_else_is(
    hass: HomeAssistant, pushed: dict[str, str | None], expected: dict[str, str | None]
) -> None:
    """While the serial is the same or unpublished, an unpublished row is kept; a new serial replaces every row.

    A different serial is a different unit, so the card takes the new unit's
    identity whole: what it publishes is written, and what it does not is
    cleared rather than left as the old unit's. Without a published serial
    there is nothing to say the unit changed, so the card is kept.
    """
    panel = _Panel(hass, schema_one_snapshot())
    card = panel.mid_card()
    assert {row: getattr(card, row) for row in IDENTITY_ROWS} == _STORED_MID
    serial = pushed.pop("serial")

    await panel.push(_mid_publishing(serial, **pushed))

    after = panel.device(card.id)
    assert {row: getattr(after, row) for row in IDENTITY_ROWS} == expected
    assert after.name == card.name


async def test_a_serial_published_late_is_not_another_unit(hass: HomeAssistant) -> None:
    """A card created before its serial was published takes the serial, and keeps the rest.

    No serial was stored, so a serial arriving is a late value, not a change of
    unit: a row it does not publish this time is kept, not cleared.
    """
    panel = _Panel(hass, _published_late(MID_DEVICE, "info/serial-number"))
    card = panel.mid_card()
    assert card.serial_number is None
    assert card.sw_version == "example-mid/v0.1.0"

    await panel.push(_mid_publishing(MID_SERIAL, **{"firmware-version": None}))

    after = panel.device(card.id)
    assert after.serial_number == MID_SERIAL
    assert after.sw_version == "example-mid/v0.1.0"


async def test_a_serial_is_stored_and_compared_without_surrounding_whitespace(
    hass: HomeAssistant,
) -> None:
    """A card is created with the serial stripped, and one stored with whitespace is the same unit.

    The library passes a serial through as published. A card registered by a
    release that stored it as published, spaces included, takes the stripped
    serial from the next snapshot and keeps every row it does not publish.
    """
    panel = _Panel(hass, _mid_publishing(f"  {MID_SERIAL}\t"))
    card = panel.mid_card()
    assert card.serial_number == MID_SERIAL

    dr.async_get(hass).async_update_device(card.id, serial_number=f"{MID_SERIAL} ")
    await panel.push(_mid_publishing(MID_SERIAL, **{"firmware-version": None}))

    after = panel.device(card.id)
    assert after.serial_number == MID_SERIAL
    assert after.sw_version == "example-mid/v0.1.0"


async def test_setup_registers_a_replaced_battery_as_the_new_unit(hass: HomeAssistant) -> None:
    """A battery replaced under the same device id is registered with the new unit's identity alone.

    Setup reads the battery card through the same binding, by device id, and
    finds a battery with another serial and no firmware version yet. The card
    takes the new serial and model, and the old unit's firmware is cleared, not
    kept; a battery whose serial is unchanged keeps it (the late-identity tests).
    """
    panel = _Panel(hass, schema_one_snapshot())
    card = panel.battery_card()
    assert card.sw_version == "example-bess/v0.1.0"
    tree = schema_one_tree()
    tree[BESS_DEVICE]["info/serial-number"] = "EXAMPLE-BESS-40T-009"
    tree[BESS_DEVICE]["info/model"] = "Example Replacement"
    del tree[BESS_DEVICE]["info/firmware-version"]
    replaced = schema_one_snapshot(tree)

    again = panel.register(
        bess_device_info(
            replaced.serial_number,
            panel.runtime.bess_binding.source(replaced),
            PANEL_NAME,
            panel_device_id=panel.panel_device_id,
        )
    )

    assert again.id == card.id
    assert again.serial_number == "EXAMPLE-BESS-40T-009"
    assert again.model == "Example Replacement"
    assert again.sw_version is None
    assert again.manufacturer == card.manufacturer
    assert again.name == card.name


async def test_a_row_the_card_does_not_show_is_kept_for_another_unit(hass: HomeAssistant) -> None:
    """A replaced unit clears the rows its card shows and does not publish, never a row the card does not show.

    The battery card shows no hardware revision, so whatever the registry
    stores there is not the panel's to clear, even once a changed serial says
    the card describes another unit.
    """
    panel = _Panel(hass, schema_one_snapshot())
    card = panel.battery_card()
    panel.registry.async_update_device(card.id, hw_version="rev-stored")
    tree = schema_one_tree()
    tree[BESS_DEVICE]["info/serial-number"] = "EXAMPLE-BESS-40T-009"
    del tree[BESS_DEVICE]["info/firmware-version"]

    await panel.push(schema_one_snapshot(tree))

    after = panel.device(card.id)
    assert after.serial_number == "EXAMPLE-BESS-40T-009"
    assert after.sw_version is None
    assert after.hw_version == "rev-stored"


def _sub_device_identifiers(snapshot: SpanPanelSnapshot) -> dict[str, tuple[str, str]]:
    """Return the identifier of every card the capture's setup builds, by what it describes.

    A charger's card is keyed by the key the library gives it, its serial.
    """
    serial = snapshot.serial_number
    return {
        BESS_DEVICE: (DOMAIN, bess_device_identifier(serial)),
        MID_DEVICE: (DOMAIN, mid_device_identifier(serial)),
        **{
            f"charger {key}": (DOMAIN, evse_device_identifier(serial, key)) for key in snapshot.evse
        },
        PV_DEVICE: (DOMAIN, pv_device_identifier(serial)),
    }


#: The identity each card's device withholds in the late tree. A battery's or a
#: charger's serial is its key, so withholding it would re-key the card
#: (`bess_binding`, `charger_cards`) rather than leave its identity unpublished. A charger's model also names its card
#: (`util.evse_display_name`), so withholding it checks that name too.
_LATE_AT_RESTART: dict[str, tuple[str, ...]] = {
    BESS_DEVICE: ("info/vendor-name", "info/model", "info/firmware-version"),
    MID_DEVICE: IDENTITY_TOPICS,
    **dict.fromkeys(CHARGERS, ("info/vendor-name", "info/model", "info/firmware-version")),
    PV_DEVICE: ("info/vendor-name", "info/model", "info/firmware-version"),
}


async def test_a_restart_on_a_late_identity_writes_nothing_to_any_card(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """Setup's `DeviceInfo` never writes a fallback or a clear over a card the entry has.

    The entry is set up over the fully published capture, then restarted over
    the same panel with every card's identity not yet replayed, which is what
    a broker whose retained `info` values land after the readiness gate hands a
    restart. Every platform registers its entities' cards again from that
    snapshot, and the follower reads it on the first push. No card is written,
    and each keeps the identity the first session stored, and its name: a
    charger whose model is not replayed keeps the name built from it rather
    than taking "EV Charger". No entity id moves, and no name the user gave a
    card is touched.
    """
    full = schema_one_tree()
    panel = panels(full)
    await panel.set_up(full)
    registry = dr.async_get(hass)
    identifiers = _sub_device_identifiers(panel.snapshot)
    assert len(identifiers) == 5, "the battery, the MID, two chargers and the Solar card"
    stored: dict[str, dr.DeviceEntry] = {}
    for device_id, identifier in identifiers.items():
        device = registry.async_get_device_by_identifier(identifier, panel.entry.entry_id)
        assert device is not None, f"setup built no card for {device_id}"
        assert isinstance(device.manufacturer, str) and device.manufacturer != "Unknown"
        stored[device_id] = device
    entities = er.async_get(hass)
    entity_ids_before = {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(entities, panel.entry.entry_id)
    }
    updates: list[str] = []

    @callback
    def _record(event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        if event.data["action"] == "update":
            updates.append(event.data["device_id"])

    unsubscribe = hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _record)
    try:
        await panel.restart_on(_late_tree(full, _LATE_AT_RESTART))
    finally:
        unsubscribe()

    restarted_from = panel.runtime.setup_snapshot.mid
    assert restarted_from is not None and restarted_from.model is None, "the premise: a late MID"
    card_ids = {device.id for device in stored.values()}
    assert not card_ids & set(updates), "a card was written at the restart"
    for device_id, before in stored.items():
        after = registry.async_get(before.id)
        assert after is not None
        for row in IDENTITY_ROWS:
            assert getattr(after, row) == getattr(before, row), (device_id, row)
        assert after.name == before.name, device_id
        assert after.name_by_user == before.name_by_user is None, device_id
    restarted_from_charger = next(iter(panel.runtime.setup_snapshot.evse.values()))
    assert restarted_from_charger.model is None, "the premise: a late charger model"
    entity_ids_after = {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(entities, panel.entry.entry_id)
    }
    assert entity_ids_after == entity_ids_before


async def test_a_card_first_created_from_a_late_identity_gets_the_fallbacks(
    hass: HomeAssistant, panels: Callable[..., ReplayedPanel]
) -> None:
    """A new card still shows a manufacturer and a model when the panel has published neither.

    A charger's name, built from its model, is built from the fallback too.
    """
    late = _late_tree(schema_one_tree(), _LATE_AT_RESTART)
    panel = panels(late)
    await panel.set_up(late)
    registry = dr.async_get(hass)
    fallbacks = {
        BESS_DEVICE: ("Unknown", "Battery Storage"),
        MID_DEVICE: ("Unknown", "Microgrid Interconnect Device"),
        PV_DEVICE: ("Unknown", "Solar Inverter"),
    }

    identifiers = _sub_device_identifiers(panel.snapshot)
    chargers = [label for label in identifiers if label.startswith("charger ")]
    assert len(chargers) == 2

    for device_id, (manufacturer, model) in fallbacks.items():
        device = registry.async_get_device_by_identifier(
            identifiers[device_id], panel.entry.entry_id
        )
        assert device is not None, device_id
        assert (device.manufacturer, device.model) == (manufacturer, model), device_id
    for charger in chargers:
        device = registry.async_get_device_by_identifier(identifiers[charger], panel.entry.entry_id)
        assert device is not None, charger
        assert (device.manufacturer, device.model) == ("SPAN", "SPAN Drive"), charger
        assert device.name is not None and "EV Charger" in device.name, charger
        assert device.sw_version is None, charger


def test_each_card_follows_exactly_the_values_its_builder_shows() -> None:
    """A card's builder and its follower read the same value for every row, on a fully published panel.

    Both read a card's rows through the readers in `card_identity`, which say
    what each card shows: the Solar and inverter cards no serial, only the
    MID's a hardware revision. What can still drift is what a builder hands its
    reader, and what `SubDeviceInfo` makes of it. They must agree row for row
    and value for value, or a setup and the next snapshot would write different
    values and the card would flip at every reload.
    """
    snapshot = schema_one_snapshot()
    assert snapshot.mid is not None
    evse = next(iter(snapshot.evse.values()))
    battery = snapshot.battery
    pv = snapshot.pv
    serial = snapshot.serial_number

    pairs = {
        "battery card": (
            bess_device_info(serial, battery, PANEL_NAME, panel_device_id="p"),
            battery_identity(battery),
        ),
        "battery's own card": (
            bess_unit_device_info(serial, "k", battery, PANEL_NAME, "s", panel_device_id="p"),
            battery_identity(battery),
        ),
        "MID": (
            mid_device_info(serial, snapshot.mid, PANEL_NAME, panel_device_id="p"),
            mid_identity(snapshot.mid),
        ),
        "charger": (
            evse_device_info(serial, evse, PANEL_NAME, panel_device_id="p"),
            evse_identity(evse),
        ),
        "Solar card": (
            pv_device_info(serial, pv, PANEL_NAME, panel_device_id="p"),
            pv_identity(pv),
        ),
        "inverter's own card": (
            pv_inverter_device_info(serial, "k", pv, PANEL_NAME, panel_device_id="p"),
            pv_identity(pv),
        ),
    }

    for card, (info, identity) in pairs.items():
        for row in IDENTITY_ROWS:
            shown = getattr(info.device_info(None), row)
            if row not in identity:
                assert shown is UNSET, (card, row)
                continue
            followed = identity[row]
            assert isinstance(followed, str) and followed, (
                f"the capture publishes no {row} for the {card}, so the comparison proves nothing"
            )
            assert shown == followed, (card, row)
