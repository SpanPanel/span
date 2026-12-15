"""The v1 solar entities move onto the circuit the Solar card reads, chosen without reading circuit typing.

Release 1 summed two panel tabs into four virtual solar sensors. The v3 -> v4
config migration latches `solar_migration_pending`, because only the panel can
say which circuit those tabs became, and the first setup that sees the panel
moves the four rows' unique ids onto that circuit's sensors, so their entity
ids, history and statistics carry over.

The circuit used to be the one circuit typed `pv`, and a second such circuit
turned the move into a refusal. A circuit is typed `pv` when it feeds an
inverter, so one inverter fed by two circuits refused. The circuit is now the
one the PV binding is bound to, else the feeding circuit of the one inverter a
circuit feeds. Every test runs the integration's real setup over a reference
capture, or a tree derived from one in memory.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import json
from typing import Final

from homeassistant.components.persistent_notification import async_dismiss
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.span_panel.const import CONF_API_VERSION, DOMAIN
from custom_components.span_panel.id_builder import build_circuit_unique_id
from custom_components.span_panel.migrations import (
    CURRENT_CONFIG_MINOR_VERSION,
    CURRENT_CONFIG_VERSION,
    async_migrate_entry,
)
from custom_components.span_panel.naming import panel_label
from custom_components.span_panel.notices import read_translations

from .captures_replay import RetainedTree, capture, description, devices_of_type, snapshot
from .replayed_panel import Panel, replayed_panels

PENDING: Final = "solar_migration_pending"

ONE_INVERTER: Final = "main32_r202639"
"""A capture whose one inverter a circuit feeds: the shape every successful migration had."""

PV_TYPE: Final = "energy.ebus.device.pv"

ROLES: Final = "r202639-a"
"""A capture that publishes circuit roles and no inverter."""

SOLAR_ROLE_CIRCUIT: Final = "circuit-4"
"""The circuit of `ROLES` a test has say it feeds SOLAR."""

SECOND_INVERTER: Final = "synthetic-second-inverter"

V1_ROWS: Final[Mapping[str, str]] = {
    "_solar_current_power": "instantPowerW",
    "_solar_produced_energy": "producedEnergyWh",
    "_solar_consumed_energy": "consumedEnergyWh",
    "_solar_net_energy": "netEnergyWh",
}
"""Each v1 solar row's unique-id suffix, and the circuit sensor it becomes."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


# ---------------------------------------------------------------------------
# Trees
# ---------------------------------------------------------------------------


def one_inverter() -> RetainedTree:
    return capture(ONE_INVERTER).tree()


def feeding_circuit(tree: RetainedTree) -> str:
    """Return the circuit feeding the capture's one inverter."""
    (inverter,) = snapshot(tree).pv_inverters.values()
    assert inverter.feed_circuit_id is not None
    return inverter.feed_circuit_id


def other_circuit(tree: RetainedTree) -> str:
    """Return a circuit feeding nothing, whose id sorts after the feeding circuit's.

    So where both feed one inverter, the inverter stays keyed by the circuit
    that fed it alone: the library keys it by the lowest feeding id.
    """
    feed = feeding_circuit(tree)
    other = max(snapshot(tree).circuits)
    assert other > feed
    return other


def _feeds(tree: RetainedTree, circuit: str, inverter: str) -> None:
    """Have `circuit` publish that it feeds `inverter`, as the capture's feeding circuit does."""
    tree[circuit].update(
        {
            "connection/feeds-device-id": inverter,
            "connection/feeds-device-status": "OK",
            "connection/feeds-device-type": PV_TYPE,
        }
    )


def with_second_inverter(tree: RetainedTree, *, fed_by: str | None) -> RetainedTree:
    """`tree` with a copy of its inverter published beside it, fed by `fed_by` or by no circuit."""
    (first,) = devices_of_type(tree, PV_TYPE)
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    copied = dict(description(tree, first))
    copied["name"] = SECOND_INVERTER
    result[SECOND_INVERTER] = {**tree[first], "$description": json.dumps(copied)}
    parent = copied["parent"]
    assert isinstance(parent, str)
    listed = dict(description(result, parent))
    children = listed["children"]
    assert isinstance(children, list)
    listed["children"] = [*children, SECOND_INVERTER]
    result[parent]["$description"] = json.dumps(listed)
    if fed_by is not None:
        _feeds(result, fed_by, SECOND_INVERTER)
    return result


def fed_twice(tree: RetainedTree) -> RetainedTree:
    """`tree` with its one inverter fed by a second circuit as well, which types both circuits `pv`."""
    (inverter,) = devices_of_type(tree, PV_TYPE)
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    _feeds(result, other_circuit(tree), inverter)
    return result


# ---------------------------------------------------------------------------
# An entry with v1 solar rows, and what became of them
# ---------------------------------------------------------------------------


def pending(
    hass: HomeAssistant, make: Callable[..., Panel], tree: RetainedTree
) -> tuple[Panel, dict[str, str]]:
    """Return a panel whose entry the v3 -> v4 migration left with its four v1 solar rows to move.

    With the panel, `{suffix: entity_id}` of the rows.
    """
    panel = make(tree, monitored=False, entry_id="entry-solar-migration")
    return panel, latch(hass, panel)


def latch(hass: HomeAssistant, panel: Panel) -> dict[str, str]:
    """Latch the flag on the panel's entry and register its four v1 solar rows, as the v3 -> v4 migration leaves them.

    Returns `{suffix: entity_id}` of the rows.
    """
    hass.config_entries.async_update_entry(panel.entry, data={**panel.entry.data, PENDING: True})
    registry = er.async_get(hass)
    return {
        suffix: registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"span_{panel.serial}{suffix}",
            config_entry=panel.entry,
            suggested_object_id=f"span_panel{suffix}",
        ).entity_id
        for suffix in V1_ROWS
    }


def bind(hass_storage: dict[str, object], panel: Panel, circuit_id: str | None) -> None:
    """Write the PV binding's record as an earlier setup left it."""
    key = f"{DOMAIN}.pv_binding.{panel.entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"circuit_id": circuit_id},
    }


def assert_moved_onto(
    hass: HomeAssistant, panel: Panel, rows: Mapping[str, str], circuit: str
) -> None:
    """Every row is now that circuit's sensor, under its old entity id, and the flag is cleared."""
    registry = er.async_get(hass)
    for suffix, description_key in V1_ROWS.items():
        row = registry.async_get(rows[suffix])
        assert row is not None, f"{rows[suffix]} was removed"
        assert row.unique_id == build_circuit_unique_id(panel.serial, circuit, description_key)
    # The platforms built the circuit's power sensor on the moved row, not beside it.
    assert panel.power(circuit) == rows["_solar_current_power"]
    assert hass.states.get(rows["_solar_current_power"]) is not None
    assert PENDING not in panel.entry.data
    assert not notified(hass, panel)


def assert_untouched(hass: HomeAssistant, panel: Panel, rows: Mapping[str, str]) -> None:
    registry = er.async_get(hass)
    for suffix in V1_ROWS:
        row = registry.async_get(rows[suffix])
        assert row is not None
        assert row.unique_id == f"span_{panel.serial}{suffix}"


async def set_up(hass: HomeAssistant, panel: Panel) -> None:
    """Set the entry up, as `Panel.set_up` does, and check it asked for no reload before its first update.

    Moving the rows and clearing the flag are what the setup applies, so
    neither asks for one: the setup that migrated built the one client there
    is. Counted before the first update, because a fresh install's first
    update asks for a reload of its own, to name the circuit devices.
    """
    assert await hass.config_entries.async_setup(panel.entry.entry_id) is True
    await hass.async_block_till_done()
    assert panel.entry.state is ConfigEntryState.LOADED
    assert len(panel.clients) == 1
    await panel.push(panel.tree)


NOTICE_SECTION: Final = "solar_migration"
"""The notice's section in `notifications/*.json`."""

LANGUAGES: Final = ("en", "es", "fr", "ja", "pt")


def notice_id(panel: Panel) -> str:
    return f"{DOMAIN}_solar_migration_{panel.entry.entry_id}"


def notified(hass: HomeAssistant, panel: Panel) -> bool:
    notifications: Mapping[str, object] = hass.data.get("persistent_notification", {})
    return notice_id(panel) in notifications


def notice(hass: HomeAssistant, panel: Panel) -> tuple[str, str]:
    """Return the notice's title and message, or fail where none is shown."""
    notifications: Mapping[str, Mapping[str, str]] = hass.data.get("persistent_notification", {})
    shown = notifications.get(notice_id(panel))
    assert shown is not None, "no solar migration notice is shown"
    return shown["title"], shown["message"]


def assert_says_nothing_needs_doing(hass: HomeAssistant, panel: Panel, case: str) -> None:
    """Assert the notice says what happened in `case`, in English, and asks for nothing."""
    english = read_translations("en", NOTICE_SECTION)
    label = panel_label(hass, panel.entry)
    assert notice(hass, panel) == (
        english["title"].format(panel=label),
        english[case].format(panel=label),
    )
    assert label in notice(hass, panel)[0]
    assert "Nothing needs doing" in english[case]
    assert "reconfigure" not in english[case].lower()


# ---------------------------------------------------------------------------
# The flag
# ---------------------------------------------------------------------------

V1_SOLAR_OPTIONS: Final[Mapping[str, object]] = {"leg1": 30, "leg2": 32}
"""The two tabs release 1 summed, under the options it kept them in."""

V1_RETRY_OPTIONS: Final[Mapping[str, object]] = {
    "api_retries": 3,
    "api_retry_timeout": 0.5,
    "api_retry_backoff_multiplier": 2,
}
"""Release 1's REST retry options, which nothing reads any more."""


@pytest.mark.parametrize("solar", [True, False], ids=["solar-enabled", "solar-disabled"])
async def test_the_v3_migration_latches_the_flag_only_where_solar_was_enabled(
    hass: HomeAssistant, solar: bool
) -> None:
    """The flag is what the first setup to see the panel moves the rows by; the release 1 options go.

    Latched where the entry enabled the solar circuit and nowhere else: an
    entry that never had the rows has nothing to move.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        minor_version=1,
        title="Span Panel",
        data={CONF_HOST: "192.0.2.10", CONF_API_VERSION: "v1"},
        options={"enable_solar_circuit": solar, **V1_SOLAR_OPTIONS, **V1_RETRY_OPTIONS},
        unique_id="synthetic-v3-serial",
    )
    entry.add_to_hass(hass)

    await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (
        CURRENT_CONFIG_VERSION,
        CURRENT_CONFIG_MINOR_VERSION,
    )
    assert entry.data.get(PENDING) is (True if solar else None)
    retired = {"enable_solar_circuit", *V1_SOLAR_OPTIONS, *V1_RETRY_OPTIONS}
    assert retired.isdisjoint(entry.options)


# ---------------------------------------------------------------------------
# Which circuit
# ---------------------------------------------------------------------------


async def test_the_migration_takes_the_bound_circuit(
    hass: HomeAssistant, hass_storage: dict[str, object], panels: Callable[..., Panel]
) -> None:
    """Two inverters, each fed by its own circuit, and the binding names the second: the rows go there.

    Neither the order the circuits are published in nor their typing chooses.
    Fails while the migration selects by `device_type == "pv"`: two circuits
    are typed `pv`, so it refused.
    """
    tree = one_inverter()
    second = other_circuit(tree)
    panel, rows = pending(hass, panels, with_second_inverter(tree, fed_by=second))
    bind(hass_storage, panel, second)

    await set_up(hass, panel)

    assert panel.runtime.pv_binding.bound_key == second
    assert_moved_onto(hass, panel, rows, second)


async def test_the_migration_takes_the_lone_inverters_feed_circuit_when_unbound(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Unbound, the rows go to the circuit feeding the one inverter a circuit feeds.

    The binding is unbound because a second inverter no circuit feeds appeared
    with the first. The first is fed by two circuits, so two circuits are typed
    `pv`, and the library keys the inverter by one of them. Fails while the
    migration selects by `device_type == "pv"`, which refused.
    """
    tree = one_inverter()
    panel, rows = pending(hass, panels, with_second_inverter(fed_twice(tree), fed_by=None))

    await set_up(hass, panel)

    assert panel.runtime.pv_binding.bound_key is None
    assert_moved_onto(hass, panel, rows, feeding_circuit(tree))


async def test_a_second_pv_typed_circuit_does_not_turn_a_migration_into_a_refusal(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """One inverter fed by two circuits: the binding is bound to the circuit it is keyed by, and the rows follow.

    Fails while the migration selects by `device_type == "pv"`: both feeding
    circuits are typed `pv`, so it refused and left the rows where they were.
    """
    tree = one_inverter()
    panel, rows = pending(hass, panels, fed_twice(tree))

    await set_up(hass, panel)

    assert panel.runtime.pv_binding.bound_key == feeding_circuit(tree)
    assert_moved_onto(hass, panel, rows, feeding_circuit(tree))


async def test_several_inverters_and_no_binding_leave_the_rows_and_say_so(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Two inverters, each fed by its own circuit, and nothing bound: nothing says which the tabs were.

    The rows stay, the flag stays latched for a later setup, and the notice
    says so and that nothing needs doing.
    """
    tree = one_inverter()
    panel, rows = pending(hass, panels, with_second_inverter(tree, fed_by=other_circuit(tree)))

    await set_up(hass, panel)

    assert panel.runtime.pv_binding.bound_key is None
    assert_untouched(hass, panel, rows)
    assert panel.entry.data.get(PENDING) is True
    assert_says_nothing_needs_doing(hass, panel, "several_inverters")


async def test_a_dismissed_notice_stays_dismissed_while_the_flag_stays_latched(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Each setup tries again, and says nothing it already said: the user dismissed it."""
    tree = one_inverter()
    several = with_second_inverter(tree, fed_by=other_circuit(tree))
    panel, rows = pending(hass, panels, several)
    await set_up(hass, panel)
    assert notified(hass, panel)

    async_dismiss(hass, notice_id(panel))
    await hass.async_block_till_done()
    await panel.restart_on(several)

    assert panel.entry.data.get(PENDING) is True
    assert_untouched(hass, panel, rows)
    assert not notified(hass, panel)


async def test_the_notice_is_in_the_user_s_language(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    tree = one_inverter()
    panel, _rows = pending(hass, panels, with_second_inverter(tree, fed_by=other_circuit(tree)))
    hass.config.language = "es"

    await set_up(hass, panel)

    spanish = read_translations("es", NOTICE_SECTION)
    label = panel_label(hass, panel.entry)
    assert notice(hass, panel) == (
        spanish["title"].format(panel=label),
        spanish["several_inverters"].format(panel=label),
    )
    assert spanish["title"] != read_translations("en", NOTICE_SECTION)["title"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_language_has_the_notice(language: str) -> None:
    """Each file carries the notice's strings, under English's keys, and none asks for the solar settings."""
    text = read_translations(language, NOTICE_SECTION)
    assert text.keys() == read_translations("en", NOTICE_SECTION).keys()
    assert text.keys() == {"title", "circuit_taken", "several_inverters"}
    assert all(value.strip() for value in text.values())


@pytest.mark.parametrize(
    "name",
    ["r202639-a", "main32_r202633", "main32_r202639-upstream-pv"],
    ids=["no-inverter", "one-inverter-no-circuit-feeds", "two-inverters-no-circuit-feeds"],
)
async def test_no_inverter_keeps_the_cleanup_path(
    hass: HomeAssistant, panels: Callable[..., Panel], name: str
) -> None:
    """No inverter a circuit feeds: the rows had no circuit to become, so they are removed and the flag cleared.

    An inverter no circuit feeds sits upstream of the panel, never on its
    tabs, which is all release 1 could sum. No circuit is typed `pv` on these
    captures, so this is the path the migration always took for them.
    """
    panel, rows = pending(hass, panels, capture(name).tree())

    await set_up(hass, panel)

    registry = er.async_get(hass)
    assert [row for row in rows.values() if registry.async_get(row) is not None] == []
    assert PENDING not in panel.entry.data
    assert not notified(hass, panel)


async def test_a_lone_solar_role_circuit_takes_the_rows(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A circuit whose role is solar, with no inverter behind it, is where the rows go.

    The panel publishes roles, and one circuit says it feeds SOLAR without an
    inverter device behind it. That circuit is not typed `pv`, so the typing
    rule found no circuit and removed the rows. It is a solar source of its
    own, bound at first sight as a lone circuit-fed inverter is, and the rows
    now migrate onto it: release 1 summed exactly such tabs.
    """
    tree = capture(ROLES).tree()
    tree[SOLAR_ROLE_CIRCUIT]["connection/feeds-role"] = "SOLAR"
    served = snapshot(tree)
    assert served.publishes_solar_roles
    assert served.pv_inverters == {}
    assert served.circuits[SOLAR_ROLE_CIRCUIT].device_type != "pv"
    panel, rows = pending(hass, panels, tree)

    await set_up(hass, panel)

    assert panel.runtime.pv_binding.bound_key == SOLAR_ROLE_CIRCUIT
    assert_moved_onto(hass, panel, rows, SOLAR_ROLE_CIRCUIT)


# ---------------------------------------------------------------------------
# What a migration that succeeded before still does
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "beside",
    ["nothing", "an-inverter-no-circuit-feeds"],
)
async def test_one_pv_typed_circuit_still_takes_the_rows(
    hass: HomeAssistant, panels: Callable[..., Panel], beside: str
) -> None:
    """Exactly one circuit typed `pv`, the case the typing rule migrated, migrates onto that circuit still.

    With nothing beside its inverter the binding is bound to that circuit. With
    an inverter no circuit feeds beside it the binding is unbound, and the
    circuit is the feeding circuit of the one inverter a circuit feeds.
    """
    tree = one_inverter()
    served = tree if beside == "nothing" else with_second_inverter(tree, fed_by=None)
    (typed,) = [
        c for c, circuit in snapshot(served).circuits.items() if circuit.device_type == "pv"
    ]
    panel, rows = pending(hass, panels, served)

    await set_up(hass, panel)

    assert_moved_onto(hass, panel, rows, typed)


# ---------------------------------------------------------------------------
# A circuit whose sensors an earlier setup already registered
# ---------------------------------------------------------------------------


async def test_a_circuit_that_already_has_its_sensors_is_told_once_and_not_tried_again(
    hass: HomeAssistant, hass_storage: dict[str, object], panels: Callable[..., Panel]
) -> None:
    """An entry latched under an earlier release, whose fed circuit's sensors are registered, still loads.

    The typing rule refused an inverter fed by two circuits, so the rows stayed
    and the flag stayed latched while the platforms registered the circuits'
    sensors and the binding recorded the circuit. The first setup after the
    upgrade now chooses that circuit, whose sensors hold the unique ids the
    rows would move to. Nothing moves, the setup loads, the notice says so
    and that nothing needs doing, and the flag is cleared: no later setup
    can move them either. Fails while the migration moves the rows
    regardless: the registry refuses the move and the setup fails.
    """
    tree = fed_twice(one_inverter())
    panel = panels(tree, monitored=False, entry_id="entry-solar-migration")
    await panel.set_up(tree)
    await panel.unload()
    assert _record(hass_storage, panel) == {"circuit_id": feeding_circuit(tree)}
    taken = panel.power(feeding_circuit(tree))
    rows = latch(hass, panel)

    await panel.set_up(tree)

    assert_untouched(hass, panel, rows)
    assert panel.power(feeding_circuit(tree)) == taken
    assert PENDING not in panel.entry.data
    assert_says_nothing_needs_doing(hass, panel, "circuit_taken")

    async_dismiss(hass, notice_id(panel))
    await hass.async_block_till_done()
    await panel.restart_on(tree)

    assert not notified(hass, panel)
    assert_untouched(hass, panel, rows)


def _record(hass_storage: dict[str, object], panel: Panel) -> object:
    stored = hass_storage.get(f"{DOMAIN}.pv_binding.{panel.entry.entry_id}")
    return stored.get("data") if isinstance(stored, dict) else None


async def test_two_rows_for_one_sensor_move_nothing(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Two v1 rows in one entry that would become the same circuit sensor: nothing moves.

    Moving the first would leave the second with a unique id the first now
    holds, which the registry refuses, so the setup would fail half-moved.
    The rows stay, the flag is cleared and the notice says so.
    """
    panel, rows = pending(hass, panels, one_inverter())
    extra = (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            DOMAIN,
            "span_synthetic-other-serial_solar_current_power",
            config_entry=panel.entry,
            suggested_object_id="span_panel_other_solar_current_power",
        )
        .entity_id
    )

    await set_up(hass, panel)

    assert_untouched(hass, panel, rows)
    row = er.async_get(hass).async_get(extra)
    assert row is not None
    assert row.unique_id == "span_synthetic-other-serial_solar_current_power"
    assert PENDING not in panel.entry.data
    assert_says_nothing_needs_doing(hass, panel, "circuit_taken")
