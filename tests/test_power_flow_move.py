"""Battery Power and PV Power moved from the Battery and Solar cards to the panel's device.

Each test seeds the registry an installation of an earlier release holds for
the MAIN 32 capture -- its devices from `tests/fixtures/release_registries/`,
and the two power flows on their cards, registered as the platform registered
them -- and then runs the integration's real setup over the capture. What is
asserted is what a user, a dashboard or the recorder can observe: entity ids,
registry ids, unique ids, devices, displayed names, areas, the notice, history
and statistics.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path
from typing import Final
from unittest.mock import call, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, history, statistics
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.generated import languages
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    translation,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.power_flow_move import (
    BATTERY_POWER_FLOW,
    POWER_FLOWS,
    PV_POWER_FLOW,
    MovedPowerFlow,
    PowerFlow,
    UPGRADE_URL,
    PowerFlowsMoved,
    async_raise_power_flows_notice,
    power_flows_notice_issue_id,
)
from custom_components.span_panel.sensor_definitions import SpanPanelDataSensorEntityDescription
from custom_components.span_panel.util import bess_device_identifier, pv_device_identifier

from .captures_replay import (
    BESS_TYPE,
    RetainedTree,
    capture,
    devices_of_type,
    panel_device_id,
    snapshot,
    without_device,
    without_topics,
)
from .replayed_panel import PANEL_NAME, Panel, install_replay, replayed_panels
from .test_upgrade_walk import _record, _seed_devices, _text
from .test_websocket_solar import _topology

STEM: Final = "main32_r202639"
"""A MAIN 32 capture with a battery and a solar inverter: both power flows on their cards."""

RELEASE: Final = Path(__file__).parent / "fixtures" / "release_registries" / f"{STEM}.json"
COMPONENT: Final = Path(__file__).parent.parent / "custom_components" / "span_panel"

PV_TYPE: Final = "energy.ebus.device.pv"

CARD_NAMES: Final = {BATTERY_POWER_FLOW: "Battery", PV_POWER_FLOW: "Solar"}
"""The word each card's name adds after the panel's, as the cards are named."""

LABELS: Final = {BATTERY_POWER_FLOW: "Battery Power", PV_POWER_FLOW: "PV Power"}
"""Each flow's own English label."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the refresh timer the replayed panel's coordinator leaves scheduled at teardown."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    with replayed_panels(hass) as make:
        yield make


# ---------------------------------------------------------------------------
# The installation an earlier release left
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Shown:
    """One row as Home Assistant identifies and shows it."""

    entity_id: str
    registry_id: str
    unique_id: str
    friendly_name: str
    composed_name: str
    area_id: str | None


def seed_release(hass: HomeAssistant, panel: Panel, language: str = "en") -> dict[str, str]:
    """Register the release's devices and its two power flows on their cards; return `{identifier: device id}`.

    The two rows are registered as the release's platform registered them in
    `language`: a named entity, its label in that language, its
    `object_id_base` the label in the language of entity ids, and no suggested
    object id, so Home Assistant composes each id and name from the card, as it
    did.
    """
    devices, entities = _record(RELEASE)
    ids = _seed_devices(hass, panel.entry.entry_id, devices)
    registry = er.async_get(hass)
    for flow in POWER_FLOWS:
        row = entities[flow.unique_id(panel.serial)]
        assert row["original_name"] == label_in("en", flow.standard), "the release's label"
        created = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            flow.unique_id(panel.serial),
            config_entry=panel.entry,
            device_id=ids[_text(row, "device")],
            has_entity_name=True,
            object_id_base=label_in(id_language_of(language), flow.standard),
            original_name=label_in(language, flow.standard),
            translation_key=row["translation_key"],
            original_device_class=row["device_class"],
            unit_of_measurement=row["unit_of_measurement"],
        )
        if language == "en":
            assert created.entity_id == row["entity_id"], "the seed is not the release's row"
        assert created.device_id == ids[flow.card_identifier(panel.serial)]
    return ids


def id_language_of(language: str) -> str:
    """Return the language Home Assistant builds entity ids in where `language` is configured."""
    return language if language in languages.NATIVE_ENTITY_IDS else languages.DEFAULT_LANGUAGE


def label_in(language: str, description: SpanPanelDataSensorEntityDescription) -> str:
    """Return a sensor description's label in one language, read from its translation file."""
    path = COMPONENT / "translations" / f"{language}.json"
    sensors = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]
    label = sensors[description.translation_key]["name"]
    assert isinstance(label, str)
    return label


def row_of(hass: HomeAssistant, panel: Panel, flow: PowerFlow) -> er.RegistryEntry:
    """Return a power flow's registry row in this panel's entry."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, flow.unique_id(panel.serial))
    assert entity_id is not None
    row = registry.async_get(entity_id)
    assert row is not None and row.config_entry_id == panel.entry.entry_id
    return row


def shown_before(hass: HomeAssistant, panel: Panel) -> dict[PowerFlow, Shown]:
    """Return what each row shows before the setup: names as Home Assistant composes them, with no state yet."""
    shown: dict[PowerFlow, Shown] = {}
    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        shown[flow] = Shown(
            row.entity_id,
            row.id,
            row.unique_id,
            er.async_get_legacy_friendly_name(hass, row),
            er.async_get_full_entity_name(hass, row),
            er.async_get_effective_area_id(hass, row),
        )
    return shown


def shown_after(hass: HomeAssistant, panel: Panel) -> dict[PowerFlow, Shown]:
    """Return what each row shows once set up: the state's own `friendly_name`."""
    shown: dict[PowerFlow, Shown] = {}
    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        state = hass.states.get(row.entity_id)
        assert state is not None, f"{row.entity_id} wrote no state"
        friendly = state.attributes["friendly_name"]
        assert isinstance(friendly, str)
        shown[flow] = Shown(
            row.entity_id,
            row.id,
            row.unique_id,
            friendly,
            er.async_get_full_entity_name(hass, row),
            er.async_get_effective_area_id(hass, row),
        )
    return shown


@contextmanager
def registry_updates(hass: HomeAssistant) -> Iterator[list[er.EventEntityRegistryUpdatedData]]:
    """Record every entity registry update event while the block runs."""
    seen: list[er.EventEntityRegistryUpdatedData] = []

    @callback
    def _record_update(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        if event.data["action"] == "update":
            seen.append(event.data)

    unsubscribe = hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _record_update)
    try:
        yield seen
    finally:
        unsubscribe()


def changes_to(
    updates: list[er.EventEntityRegistryUpdatedData], entity_id: str
) -> list[Mapping[str, object]]:
    """Return the `changes` of every update event for one entity id."""
    found: list[Mapping[str, object]] = []
    for update in updates:
        if update["action"] == "update" and update["entity_id"] == entity_id:
            found.append(update["changes"])
    return found


def assert_identity_kept(
    hass: HomeAssistant,
    panel: Panel,
    before: Mapping[PowerFlow, Shown],
    updates: list[er.EventEntityRegistryUpdatedData],
) -> None:
    """Each row keeps its entity id, registry id and unique id, and no event renames or re-keys it."""
    for flow, shown in before.items():
        row = row_of(hass, panel, flow)
        assert (row.entity_id, row.id, row.unique_id) == (
            shown.entity_id,
            shown.registry_id,
            shown.unique_id,
        )
        assert row.device_id == panel.runtime.panel_device_id
    for update in updates:
        if update["action"] != "update":
            continue
        assert "old_entity_id" not in update, update
        assert not {"entity_id", "unique_id"} & set(update["changes"]), update


def notice(hass: HomeAssistant, panel: Panel) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, power_flows_notice_issue_id(panel.entry.entry_id)
    )


def listed(issue: ir.IssueEntry | None, placeholder: str) -> str:
    assert issue is not None, "no notice"
    placeholders = issue.translation_placeholders
    assert placeholders is not None
    return placeholders[placeholder]


# ---------------------------------------------------------------------------
# T1: the default upgrade
# ---------------------------------------------------------------------------


async def test_the_default_upgrade_keeps_every_id_name_and_area(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Neither device renamed or placed: ids, names and areas all as before, on the panel's device, with no notice."""
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-default")
    seed_release(hass, panel)
    before = shown_before(hass, panel)

    with registry_updates(hass) as updates:
        await panel.set_up(tree)

    assert_identity_kept(hass, panel, before, updates)
    after = shown_after(hass, panel)
    assert after == before
    assert before[BATTERY_POWER_FLOW].friendly_name == f"{PANEL_NAME} Battery Battery Power"
    assert before[PV_POWER_FLOW].friendly_name == f"{PANEL_NAME} Solar PV Power"
    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        assert row.translation_key == flow.card_named.translation_key
        assert row.name is None
    assert notice(hass, panel) is None


# ---------------------------------------------------------------------------
# T2: the area rule
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AreaCase:
    """Areas before the move, by name: the row's own, each card's and the panel's."""

    row: str | None
    card: str | None
    panel: str | None
    written: bool
    """Whether the move writes the row's own area."""
    moves_to_panel: bool
    """Whether the effective area becomes the panel's."""


AREA_CASES: Final = {
    "own-area": AreaCase(
        row="Garage", card="Utility", panel=None, written=False, moves_to_panel=False
    ),
    "card-and-panel-alike": AreaCase(
        row=None, card="Utility", panel="Utility", written=False, moves_to_panel=False
    ),
    "card-elsewhere": AreaCase(
        row=None, card="Garage", panel="Utility", written=True, moves_to_panel=False
    ),
    "card-in-none": AreaCase(
        row=None, card=None, panel="Utility", written=False, moves_to_panel=True
    ),
}


def place(
    hass: HomeAssistant, panel: Panel, ids: Mapping[str, str], case: AreaCase
) -> dict[str, str]:
    """Put the rows, both cards and the panel in the case's areas; return `{area name: area id}`."""
    areas = ar.async_get(hass)
    made = {name: areas.async_create(name).id for name in ("Garage", "Utility")}

    def area(name: str | None) -> str | None:
        return None if name is None else made[name]

    devices = dr.async_get(hass)
    devices.async_update_device(ids[panel.serial], area_id=area(case.panel))
    for flow in POWER_FLOWS:
        devices.async_update_device(
            ids[flow.card_identifier(panel.serial)], area_id=area(case.card)
        )
        er.async_get(hass).async_update_entity(
            row_of(hass, panel, flow).entity_id, area_id=area(case.row)
        )
    return made


@pytest.mark.parametrize("case", list(AREA_CASES), ids=list(AREA_CASES))
async def test_the_area_rule(hass: HomeAssistant, panels: Callable[..., Panel], case: str) -> None:
    """The four rows of the area rule, for both flows: the area written in one, the area changed and listed in another."""
    rule = AREA_CASES[case]
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-area-{case}")
    ids = seed_release(hass, panel)
    made = place(hass, panel, ids, rule)
    before = shown_before(hass, panel)

    with registry_updates(hass) as updates:
        await panel.set_up(tree)

    assert_identity_kept(hass, panel, before, updates)
    after = shown_after(hass, panel)
    for flow in POWER_FLOWS:
        expected = made[rule.panel] if rule.moves_to_panel and rule.panel else before[flow].area_id
        assert after[flow].area_id == expected
        written = [
            changes
            for changes in changes_to(updates, before[flow].entity_id)
            if "area_id" in changes
        ]
        assert bool(written) is rule.written, written
        own = rule.row if rule.row is not None else rule.card if rule.written else None
        assert row_of(hass, panel, flow).area_id == (None if own is None else made[own])
    issue = notice(hass, panel)
    if rule.moves_to_panel:
        for flow in POWER_FLOWS:
            assert f"{after[flow].composed_name}: — → Utility" in listed(issue, "areas")
    else:
        assert issue is None or listed(issue, "areas") == "—"
    if case == "card-and-panel-alike":
        assert issue is None


# ---------------------------------------------------------------------------
# T3: the name rule
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NameCase:
    """What the user changed before the move, and the names each flow shows before and after."""

    own_area: bool
    names: Mapping[PowerFlow, str | None]
    """The registry `name` the user gave each row."""
    card_names: Mapping[PowerFlow, str | None]
    """The name the user gave each card."""
    panel_name: str | None
    """The name the user gave the panel."""
    friendly: Mapping[PowerFlow, tuple[str, str]]
    """`friendly_name` before and after."""
    composed: Mapping[PowerFlow, tuple[str, str]]
    """The composed name before and after."""
    standard: bool
    """Whether the row keeps the standard label rather than the card-named one."""


NONE_SET: Final[Mapping[PowerFlow, str | None]] = dict.fromkeys(POWER_FLOWS)

NAME_CASES: Final = {
    "own-area": NameCase(
        own_area=True,
        names=NONE_SET,
        card_names=NONE_SET,
        panel_name=None,
        friendly={
            BATTERY_POWER_FLOW: ("Span Panel Battery Battery Power", "Span Panel Battery Power"),
            PV_POWER_FLOW: ("Span Panel Solar PV Power", "Span Panel PV Power"),
        },
        composed={
            BATTERY_POWER_FLOW: ("Battery Power", "Battery Power"),
            PV_POWER_FLOW: ("PV Power", "PV Power"),
        },
        standard=True,
    ),
    "user-name": NameCase(
        own_area=False,
        names={BATTERY_POWER_FLOW: "Home Flow", PV_POWER_FLOW: "Roof Flow"},
        card_names=NONE_SET,
        panel_name=None,
        friendly={
            BATTERY_POWER_FLOW: ("Span Panel Battery Home Flow", "Span Panel Home Flow"),
            PV_POWER_FLOW: ("Span Panel Solar Roof Flow", "Span Panel Roof Flow"),
        },
        composed={
            BATTERY_POWER_FLOW: ("Span Panel Battery Home Flow", "Span Panel Home Flow"),
            PV_POWER_FLOW: ("Span Panel Solar Roof Flow", "Span Panel Roof Flow"),
        },
        standard=False,
    ),
    "card-renamed": NameCase(
        own_area=False,
        names=NONE_SET,
        card_names={BATTERY_POWER_FLOW: "Storage Unit", PV_POWER_FLOW: "Rooftop Array"},
        panel_name=None,
        friendly={
            BATTERY_POWER_FLOW: ("Storage Unit Battery Power", "Span Panel Battery Battery Power"),
            PV_POWER_FLOW: ("Rooftop Array PV Power", "Span Panel Solar PV Power"),
        },
        composed={
            BATTERY_POWER_FLOW: ("Storage Unit Battery Power", "Span Panel Battery Battery Power"),
            PV_POWER_FLOW: ("Rooftop Array PV Power", "Span Panel Solar PV Power"),
        },
        standard=False,
    ),
    "panel-renamed": NameCase(
        own_area=False,
        names=NONE_SET,
        card_names=NONE_SET,
        panel_name="Main Panel",
        friendly={
            BATTERY_POWER_FLOW: (
                "Span Panel Battery Battery Power",
                "Main Panel Battery Battery Power",
            ),
            PV_POWER_FLOW: ("Span Panel Solar PV Power", "Main Panel Solar PV Power"),
        },
        composed={
            BATTERY_POWER_FLOW: (
                "Span Panel Battery Battery Power",
                "Main Panel Battery Battery Power",
            ),
            PV_POWER_FLOW: ("Span Panel Solar PV Power", "Main Panel Solar PV Power"),
        },
        standard=False,
    ),
}


@pytest.mark.parametrize("case", list(NAME_CASES), ids=list(NAME_CASES))
async def test_the_name_rule(hass: HomeAssistant, panels: Callable[..., Panel], case: str) -> None:
    """Each case of the name rule, for both flows: the names exactly, the registry `name` never written, each change listed."""
    rule = NAME_CASES[case]
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-name-{case}")
    ids = seed_release(hass, panel)
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    garage = ar.async_get(hass).async_create("Garage").id
    if rule.panel_name is not None:
        devices.async_update_device(ids[panel.serial], name_by_user=rule.panel_name)
    for flow in POWER_FLOWS:
        card_name = rule.card_names[flow]
        if card_name is not None:
            devices.async_update_device(
                ids[flow.card_identifier(panel.serial)], name_by_user=card_name
            )
        registry.async_update_entity(
            row_of(hass, panel, flow).entity_id,
            name=rule.names[flow],
            area_id=garage if rule.own_area else None,
        )
    before = shown_before(hass, panel)

    with registry_updates(hass) as updates:
        await panel.set_up(tree)

    assert_identity_kept(hass, panel, before, updates)
    after = shown_after(hass, panel)
    names = listed(notice(hass, panel), "names")
    for flow in POWER_FLOWS:
        assert (before[flow].friendly_name, after[flow].friendly_name) == rule.friendly[flow]
        assert (before[flow].composed_name, after[flow].composed_name) == rule.composed[flow]
        row = row_of(hass, panel, flow)
        assert row.name == rule.names[flow]
        assert row.translation_key == (
            flow.standard.translation_key if rule.standard else flow.card_named.translation_key
        )
        for changes in changes_to(updates, row.entity_id):
            assert "name" not in changes, changes
        for name_before, name_after in (rule.friendly[flow], rule.composed[flow]):
            if name_before != name_after:
                assert f"{name_before} → {name_after}" in names


# ---------------------------------------------------------------------------
# A row disabled before the move
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("disabled", ["with-its-card", "by-its-owner"])
async def test_a_row_disabled_with_its_card_is_enabled_and_listed_and_one_its_owner_disabled_stays(
    hass: HomeAssistant, panels: Callable[..., Panel], disabled: str
) -> None:
    """A row disabled with its card: Home Assistant enables it on the panel's device and reloads the entry once; the notice lists it.

    Nothing else changes: its ids, names and area are as before. A row its
    owner disabled stays disabled, nothing reloads, and nothing is listed.
    """
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-disabled-{disabled}")
    ids = seed_release(hass, panel)
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    for flow in POWER_FLOWS:
        if disabled == "with-its-card":
            devices.async_update_device(
                ids[flow.card_identifier(panel.serial)], disabled_by=dr.DeviceEntryDisabler.USER
            )
        else:
            registry.async_update_entity(
                row_of(hass, panel, flow).entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
    await hass.async_block_till_done()
    disabler = (
        er.RegistryEntryDisabler.DEVICE
        if disabled == "with-its-card"
        else er.RegistryEntryDisabler.USER
    )
    for flow in POWER_FLOWS:
        assert row_of(hass, panel, flow).disabled_by is disabler, "the premise"
    before = shown_before(hass, panel)

    with (
        registry_updates(hass) as updates,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await panel.set_up(tree)
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY - 1)
        )
        await hass.async_block_till_done()
        assert reload.call_args_list == []
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1)
        )
        await hass.async_block_till_done()

    assert_identity_kept(hass, panel, before, updates)
    issue = notice(hass, panel)
    if disabled == "by-its-owner":
        for flow in POWER_FLOWS:
            assert row_of(hass, panel, flow).disabled_by is er.RegistryEntryDisabler.USER
            assert hass.states.get(before[flow].entity_id) is None
        assert reload.call_args_list == []
        assert issue is None
        return

    assert shown_after(hass, panel) == before
    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        assert row.disabled_by is None
        enabled = [
            changes for changes in changes_to(updates, row.entity_id) if "disabled_by" in changes
        ]
        assert enabled == [
            {
                "device_id": before_device_id(hass, panel, flow),
                "disabled_by": er.RegistryEntryDisabler.DEVICE,
                "original_name": "Battery Power" if flow is BATTERY_POWER_FLOW else "PV Power",
                "translation_key": flow.standard.translation_key,
            }
        ], "one write enables it, the move's"
    assert reload.call_args_list == [call(panel.entry.entry_id)]
    assert listed(issue, "names") == "—"
    assert listed(issue, "areas") == "—"
    assert listed(issue, "enabled") == "\n".join(
        f"- {before[flow].composed_name}" for flow in POWER_FLOWS
    )


def before_device_id(hass: HomeAssistant, panel: Panel, flow: PowerFlow) -> str:
    """Return the id of the card a flow's row was on before the move."""
    card = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, flow.card_identifier(panel.serial)), panel.entry.entry_id
    )
    assert card is not None
    return card.id


# ---------------------------------------------------------------------------
# T4: history and statistics
# ---------------------------------------------------------------------------


async def test_history_and_statistics_carry_on_under_the_same_entity_id(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    freezer: FrozenDateTimeFactory,
) -> None:
    """States and a statistics period recorded before the move and after it are read back under one id."""
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-history")
    seed_release(hass, panel)
    rows = {flow: row_of(hass, panel, flow) for flow in POWER_FLOWS}
    entity_ids = [row.entity_id for row in rows.values()]
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)

    # The sensor integration loaded, so its statistics compile, as on the release.
    assert await async_setup_component(hass, "sensor", {})
    freezer.move_to(start + timedelta(minutes=1))
    for row in rows.values():
        hass.states.async_set(
            row.entity_id,
            "1200.0",
            {
                "friendly_name": er.async_get_legacy_friendly_name(hass, row),
                "device_class": "power",
                "state_class": "measurement",
                "unit_of_measurement": "W",
            },
        )
    await async_wait_recording_done(hass)
    freezer.move_to(start + timedelta(minutes=6))
    do_adhoc_statistics(hass, start=start)
    await async_wait_recording_done(hass)
    metadata_before = await recorder_mock.async_add_executor_job(statistics.get_metadata, hass)

    # The release's entity leaves the state machine as Home Assistant stops.
    for entity_id in entity_ids:
        hass.states.async_remove(entity_id)
    freezer.move_to(start + timedelta(minutes=7))
    await panel.set_up(tree)
    await async_wait_recording_done(hass)
    freezer.move_to(start + timedelta(minutes=11))
    do_adhoc_statistics(hass, start=start + timedelta(minutes=5))
    await async_wait_recording_done(hass)
    metadata_after = await recorder_mock.async_add_executor_job(statistics.get_metadata, hass)

    states = await recorder_mock.async_add_executor_job(
        history.get_significant_states, hass, start, None, entity_ids
    )
    periods = await recorder_mock.async_add_executor_job(
        statistics.statistics_during_period,
        hass,
        start,
        None,
        set(entity_ids),
        "5minute",
        None,
        {"mean"},
    )
    for flow, row in rows.items():
        assert row_of(hass, panel, flow).device_id == panel.runtime.panel_device_id
        recorded = states[row.entity_id]
        assert recorded[0].last_updated < start + timedelta(minutes=7) <= recorded[-1].last_updated
        assert metadata_after[row.entity_id] == metadata_before[row.entity_id]
        assert [period["start"] for period in periods[row.entity_id]] == [
            start.timestamp(),
            (start + timedelta(minutes=5)).timestamp(),
        ]
    suffixes = {flow.standard.translation_key for flow in POWER_FLOWS}
    for metadata in (metadata_before, metadata_after):
        assert {
            statistic_id
            for statistic_id in metadata
            if any(statistic_id.endswith(suffix) for suffix in suffixes)
        } == set(entity_ids)


# ---------------------------------------------------------------------------
# T5: once only
# ---------------------------------------------------------------------------


async def test_the_move_runs_once_and_a_dismissed_notice_stays_dismissed(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Later setups write neither row, and a notice the user ignored or deleted is not raised again."""
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-once")
    seed_release(hass, panel)
    garage = ar.async_get(hass).async_create("Garage").id
    for flow in POWER_FLOWS:
        er.async_get(hass).async_update_entity(row_of(hass, panel, flow).entity_id, area_id=garage)
    await panel.set_up(tree)
    issue_id = power_flows_notice_issue_id(panel.entry.entry_id)
    raised = notice(hass, panel)
    assert raised is not None

    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
    with registry_updates(hass) as updates:
        await panel.restart_on(tree)
        await panel.restart_on(tree)

    rows = [row_of(hass, panel, flow) for flow in POWER_FLOWS]
    assert not [
        update for update in updates if update["entity_id"] in {row.entity_id for row in rows}
    ]
    ignored = notice(hass, panel)
    assert ignored is not None and ignored.dismissed_version is not None
    assert ignored.data == raised.data

    ir.async_delete_issue(hass, DOMAIN, issue_id)
    await panel.restart_on(tree)
    assert notice(hass, panel) is None
    for flow, row in zip(POWER_FLOWS, rows, strict=True):
        assert row_of(hass, panel, flow).translation_key == flow.standard.translation_key
        assert row.device_id == panel.runtime.panel_device_id


async def test_a_card_named_row_stays_card_named_across_setups(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-marker")
    seed_release(hass, panel)
    await panel.set_up(tree)

    with registry_updates(hass) as updates:
        await panel.restart_on(tree)
        await panel.restart_on(tree)

    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        assert row.translation_key == flow.card_named.translation_key
        assert not changes_to(updates, row.entity_id)


# ---------------------------------------------------------------------------
# T6: a new installation
# ---------------------------------------------------------------------------


async def test_a_new_installation_puts_both_on_the_panels_device_under_the_standard_label(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-new")
    await panel.set_up(tree)

    expected = {
        BATTERY_POWER_FLOW: "sensor.span_panel_battery_power",
        PV_POWER_FLOW: "sensor.span_panel_pv_power",
    }
    for flow, entity_id in expected.items():
        row = row_of(hass, panel, flow)
        assert row.entity_id == entity_id
        assert row.device_id == panel.runtime.panel_device_id
        assert row.translation_key == flow.standard.translation_key
        assert row.original_name == LABELS[flow]
    assert notice(hass, panel) is None


# ---------------------------------------------------------------------------
# T8: a row not built at the move
# ---------------------------------------------------------------------------


def without_battery_or_solar(tree: RetainedTree) -> RetainedTree:
    """Return the capture with its battery, its inverter and both of their power flows gone."""
    panel = panel_device_id(tree)
    gone = without_device(tree, devices_of_type(tree, BESS_TYPE)[0])
    gone = without_device(gone, devices_of_type(gone, PV_TYPE)[0])
    return without_topics(gone, panel, "power-flows/battery", "power-flows/pv")


def card_named_label(language: str, flow: PowerFlow) -> str:
    """Return the card-named label in one language, read from its translation file."""
    return label_in(language, flow.card_named)


@pytest.mark.parametrize(
    ("language", "label_language", "id_language"),
    [("en", "en", "en"), ("fr", "fr", "fr"), ("ja", "ja", "en"), ("de", "en", "en")],
    ids=["en", "native-ids", "english-ids", "untranslated"],
)
async def test_a_row_not_built_at_the_move_is_named_as_its_add_names_it(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    language: str,
    label_language: str,
    id_language: str,
) -> None:
    """The move writes the card-named label and id base itself; the add that follows, the unit back, changes neither.

    The label in the configured language, and the id base in the language Home
    Assistant builds entity ids in: that language where it allows native ids,
    else English. A language this integration has no translation for reads
    English, as Home Assistant fills every missing string from it.
    """
    hass.config.language = language
    tree = capture(STEM).tree()
    gone = without_battery_or_solar(tree)
    assert snapshot(gone).power_flow_pv is None and not snapshot(gone).pv_inverters
    assert not snapshot(gone).battery.present
    panel = panels(gone, monitored=False, entry_id=f"entry-unbuilt-{language}")
    seed_release(hass, panel)
    before = shown_before(hass, panel)

    with registry_updates(hass) as moved:
        await panel.set_up(gone)

    assert_identity_kept(hass, panel, before, moved)
    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        state = hass.states.get(row.entity_id)
        assert state is None or state.state == "unavailable"
        assert (row.translation_key, row.original_name, row.object_id_base) == (
            flow.card_named.translation_key,
            card_named_label(label_language, flow),
            card_named_label(id_language, flow),
        )

    with registry_updates(hass) as added:
        await panel.restart_on(tree)

    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        for changes in changes_to(added, row.entity_id):
            assert not {"original_name", "object_id_base", "translation_key"} & set(changes), (
                changes
            )
        state = hass.states.get(row.entity_id)
        assert state is not None
        assert (
            state.attributes["friendly_name"]
            == f"{PANEL_NAME} {card_named_label(label_language, flow)}"
        )
    if language == "en":
        assert {flow: shown.friendly_name for flow, shown in before.items()} == {
            flow: f"{PANEL_NAME} {card_named_label(label_language, flow)}" for flow in POWER_FLOWS
        }


# ---------------------------------------------------------------------------
# T9: two panels
# ---------------------------------------------------------------------------


async def test_each_panel_moves_only_its_own_rows(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Each entry moves its own rows; the panel without a battery or solar writes nothing and raises no notice.

    The plain panel is set up first, alone, as the first entry of the domain
    to load sets up every entry already added.
    """
    plain_tree = capture("r202639-a").tree()
    assert not snapshot(plain_tree).battery.present and snapshot(plain_tree).power_flow_pv is None
    plain = panels(plain_tree, monitored=False, entry_id="entry-plain")
    await plain.set_up(plain_tree)
    plain_rows = {
        row.entity_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), plain.entry.entry_id)
    }
    tree = capture(STEM).tree()
    with_flows = panels(tree, monitored=False, entry_id="entry-with-flows")
    seed_release(hass, with_flows)
    before = shown_before(hass, with_flows)

    with registry_updates(hass) as updates:
        await with_flows.set_up(tree)
        await plain.restart_on(plain_tree)

    for flow in POWER_FLOWS:
        assert row_of(hass, with_flows, flow).device_id == with_flows.runtime.panel_device_id
        assert (
            er.async_get(hass).async_get_entity_id("sensor", DOMAIN, flow.unique_id(plain.serial))
            is None
        )
    assert not [update for update in updates if update["entity_id"] in plain_rows]
    moved = {shown.entity_id for shown in before.values()}
    assert {update["entity_id"] for update in updates if update["entity_id"] in moved} == moved
    assert notice(hass, plain) is None
    assert notice(hass, with_flows) is None


# ---------------------------------------------------------------------------
# T10: every language
# ---------------------------------------------------------------------------


def test_every_language_names_the_card_before_its_own_label() -> None:
    """The cards' names were never translated, so each language's card-named label is the English card word before its own label."""
    translations = sorted((COMPONENT / "translations").glob("*.json"))
    assert translations
    for path in [COMPONENT / "strings.json", *translations]:
        sensors = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]
        for flow in POWER_FLOWS:
            assert (
                sensors[flow.card_named.translation_key]["name"]
                == f"{CARD_NAMES[flow]} {sensors[flow.standard.translation_key]['name']}"
            ), path.name
    icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))["entity"]["sensor"]
    for flow in POWER_FLOWS:
        assert icons[flow.card_named.translation_key] == icons[flow.standard.translation_key]


def test_the_card_named_description_differs_only_in_its_translation_key() -> None:
    """So the recorder, the energy settings and every attribute see the same sensor."""
    for flow in POWER_FLOWS:
        assert flow.card_named.translation_key != flow.standard.translation_key
        assert flow.card_named == type(flow.standard)(
            **{
                **{
                    field: getattr(flow.standard, field)
                    for field in flow.standard.__dataclass_fields__
                },
                "translation_key": flow.card_named.translation_key,
            }
        )


# ---------------------------------------------------------------------------
# T11: Recreate offers nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "fr", "ja"], ids=["en", "native-ids", "english-ids"])
async def test_recreate_offers_no_new_entity_id_after_the_default_move(
    hass: HomeAssistant, panels: Callable[..., Panel], language: str
) -> None:
    """In English, in a language with entity ids of its own and in one without, Recreate offers each row its own id.

    Before the move the card's name composed with the label; after it the
    panel's name composes with the card-named label, which slugs alike.
    """
    hass.config.language = language
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-recreate-{language}")
    seed_release(hass, panel, language)
    before = shown_before(hass, panel)
    await panel.set_up(tree)

    registry = er.async_get(hass)
    for flow in POWER_FLOWS:
        row = row_of(hass, panel, flow)
        assert row.entity_id == before[flow].entity_id
        assert row.object_id_base == card_named_label(id_language_of(language), flow)
        assert registry.async_regenerate_entity_id(row) == row.entity_id
    if language == "fr":
        assert before[BATTERY_POWER_FLOW].entity_id == (
            "sensor.span_panel_battery_puissance_de_la_batterie"
        )


# ---------------------------------------------------------------------------
# T12: the topology
# ---------------------------------------------------------------------------


async def test_the_topology_after_the_move(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The panel's entities as before; the Battery card carries the site flow in its block; neither card lists a moved row."""
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-topology")
    ids = seed_release(hass, panel)
    before = shown_before(hass, panel)
    await panel.set_up(tree)

    result = await _topology(hass, panel.entry)

    panel_entities = result["panel_entities"]
    assert isinstance(panel_entities, dict)
    assert panel_entities["battery_power"] == before[BATTERY_POWER_FLOW].entity_id
    assert panel_entities["pv_power"] == before[PV_POWER_FLOW].entity_id
    sub_devices = result["sub_devices"]
    assert isinstance(sub_devices, dict)
    battery = sub_devices[ids[bess_device_identifier(panel.serial)]]
    solar = sub_devices[ids[pv_device_identifier(panel.serial)]]
    assert isinstance(battery, dict) and isinstance(solar, dict)
    assert battery["battery"] == {"site_power_entity_id": before[BATTERY_POWER_FLOW].entity_id}
    assert solar["solar"]["site_power_entity_id"] == before[PV_POWER_FLOW].entity_id
    moved = {shown.entity_id for shown in before.values()}
    for record in (battery, solar):
        entities = record["entities"]
        assert isinstance(entities, dict)
        assert not moved & set(entities)
    assert not [
        record
        for device_id, record in sub_devices.items()
        if device_id != ids[bess_device_identifier(panel.serial)]
        and isinstance(record, dict)
        and "battery" in record
    ]


# ---------------------------------------------------------------------------
# T13: solar seen only in the panel's flow
# ---------------------------------------------------------------------------


async def test_a_flow_only_panel_has_pv_power_on_its_device_and_no_solar_device(
    hass: HomeAssistant,
) -> None:
    tree = capture("r202639-f").tree()
    published = tree[panel_device_id(tree)]["power-flows/pv"]
    entry = await install_replay(hass, tree, "r202639-f")
    serial = str(entry.unique_id)

    assert (
        dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, pv_device_identifier(serial)), entry.entry_id
        )
        is None
    )
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, PV_POWER_FLOW.unique_id(serial))
    assert entity_id == "sensor.span_panel_pv_power"
    row = registry.async_get(entity_id)
    assert row is not None and row.device_id == entry.runtime_data.panel_device_id
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == pytest.approx(-float(published))


# ---------------------------------------------------------------------------
# T14: the additions notice
# ---------------------------------------------------------------------------


async def test_the_moved_rows_are_not_announced_as_new(
    hass: HomeAssistant, panels: Callable[..., Panel], hass_storage: dict[str, object]
) -> None:
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id="entry-announced")
    seed_release(hass, panel)
    before = shown_before(hass, panel)
    _devices, entities = _record(RELEASE)
    hass_storage[f"{DOMAIN}.announced.{panel.entry.entry_id}"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.announced.{panel.entry.entry_id}",
        "data": {"announced_unique_ids": sorted(entities)},
    }

    await panel.set_up(tree)

    announced = dict(hass.data.get("persistent_notification", {})).get(
        f"{DOMAIN}_new_entities_{panel.entry.entry_id}"
    )
    message = "" if announced is None else str(announced["message"])
    for flow, shown in before.items():
        assert shown.entity_id not in message
        assert f"{CARD_NAMES[flow]} {LABELS[flow]}" not in message
        assert LABELS[flow] not in message


async def test_a_moved_row_removed_before_the_notice_is_raised_is_not_listed(
    hass: HomeAssistant,
) -> None:
    """A row removed while the platforms were set up, by its owner or anything else, shows nothing, so nothing is listed."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-removed", unique_id="sp3-removed")
    entry.add_to_hass(hass)

    async_raise_power_flows_notice(
        hass,
        entry,
        PowerFlowsMoved(
            (
                MovedPowerFlow(
                    "sensor.span_panel_battery_battery_power", "Old Name", "Old Name", None, None
                ),
            ),
            {"battery_power": "Battery Power", "pv_power": "PV Power"},
        ),
    )

    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, power_flows_notice_issue_id(entry.entry_id))
        is None
    )


# ---------------------------------------------------------------------------
# The notice in the configured language
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "es", "fr", "ja", "pt"])
async def test_the_notice_names_both_entities_by_their_labels_in_the_configured_language(
    hass: HomeAssistant, panels: Callable[..., Panel], language: str
) -> None:
    """Its title and text name Battery Power and PV Power as the configured language labels them.

    The panel is in an area and the cards in none, so both rows join the
    panel's area and the notice is raised.
    """
    hass.config.language = language
    tree = capture(STEM).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-notice-{language}")
    ids = seed_release(hass, panel, language)
    place(hass, panel, ids, AREA_CASES["card-in-none"])

    await panel.set_up(tree)

    issue = notice(hass, panel)
    labels = {flow.placeholder: label_in(language, flow.standard) for flow in POWER_FLOWS}
    for placeholder, label in labels.items():
        assert listed(issue, placeholder) == label
    assert issue is not None and issue.translation_placeholders is not None
    strings = await translation.async_get_translations(hass, language, "issues", {DOMAIN})
    prefix = f"component.{DOMAIN}.issues.{issue.translation_key}"
    for part in ("title", "description"):
        shown = strings[f"{prefix}.{part}"].format(**issue.translation_placeholders)
        for label in labels.values():
            assert label in shown, part
        if language != "en":
            assert "Battery Power" not in shown, part
            assert "PV Power" not in shown, part
    description = strings[f"{prefix}.description"].format(**issue.translation_placeholders)
    assert f"]({UPGRADE_URL})" in description
    assert "http" not in strings[f"{prefix}.description"], "a URL in a translation fails hassfest"
    page = UPGRADE_URL.rsplit("/blob/main/", 1)[1]
    assert (COMPONENT.parent.parent / page).is_file(), "the link names a page in the repository"
