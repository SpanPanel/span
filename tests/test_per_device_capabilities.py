"""A battery's telemetry and a battery's or an inverter's units appear when that device reports them.

The telemetry sensors of a battery card are created where the battery reads
them at setup, and a Units sensor where the connection naming the battery or
inverter declares a count. Both can change with values alone: a battery's
`meter` and `status` readings arriving, or a connection that already declares
`count` starting to name the device (`connection/fed-by-device-id` is a
value). Values move no structure fingerprint, so the capability set carries
one token per device for each, digested from its device id
(`helpers.per_device_capability_tokens`). A token that is new asks for a
reload, and the setup after it builds what the device now reports.

The baseline is per setup, so a token a device already had at setup reloads
nothing, on a fresh install, a restart or an upgrade.

The scenarios run the integration's real setup over a replayed capture.
Reloads are counted by the clients the entry's setups build
(`Panel.clients`). The second battery's serial and values are synthetic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from span_panel_api import SpanBatterySnapshot, SpanPVSnapshot

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.helpers import (
    declares_unit_count,
    detect_capabilities,
    identity_digest,
    per_device_capability_tokens,
)
from custom_components.span_panel.id_builder import build_bess_unique_id, build_bess_unit_unique_id

from .captures_replay import (
    BESS_TYPE,
    RetainedTree,
    capture,
    devices_of_type,
    snapshot as snapshot_of,
    without_topics,
)
from .replayed_panel import Panel, replayed_panels
from .test_bess_binding import SECOND_SERIAL, second_device, two_batteries

TREE: Final = "main32_r202639"
"""A battery fed through the upstream lugs, whose connection declares a count, publishing telemetry."""

TELEMETRY: Final = ("meter/active-power", "status/communication-state")
"""The battery readings `battery_has_telemetry` reads, as the capture publishes them."""

NAMING: Final = (
    "connection/fed-by-device-id",
    "connection/fed-by-device-status",
    "connection/fed-by-device-type",
)
"""The values by which the upstream lugs name the battery they are fed by."""


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a test."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def full() -> RetainedTree:
    return capture(TREE).tree()


def battery(tree: RetainedTree) -> str:
    """Return the captured battery's device id."""
    return devices_of_type(tree, BESS_TYPE)[0]


def naming_connection(tree: RetainedTree) -> str:
    """Return the device whose connection names the captured battery: the upstream lugs."""
    named_by = [
        device_id
        for device_id, topics in tree.items()
        if topics.get("connection/fed-by-device-id") == battery(tree)
    ]
    assert len(named_by) == 1, named_by
    return named_by[0]


def silent(tree: RetainedTree, device_id: str) -> RetainedTree:
    """`tree` with this battery declaring its telemetry and publishing none of it yet."""
    return without_topics(tree, device_id, *TELEMETRY)


async def installed(panels: Callable[..., Panel], tree: RetainedTree) -> Panel:
    """Install `tree` fresh and let it settle: its first update's one name-sync reload, and no other."""
    panel = panels(tree)
    await panel.set_up(tree)
    assert len(panel.clients) == 2
    return panel


def registered_sensor(hass: HomeAssistant, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)


def state_of(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state.state


# ---------------------------------------------------------------------------
# The tokens
# ---------------------------------------------------------------------------


def test_each_device_reporting_telemetry_or_declaring_units_has_a_token_of_its_own() -> None:
    """One token per battery with telemetry, one per battery or inverter whose connection declares a count.

    Digested from the device id, as every capability token naming a device
    is, so the INFO line that lists new capabilities names no serial.
    """
    tree = full()
    replayed = snapshot_of(two_batteries(tree))
    first = replayed.batteries[tree[battery(tree)]["info/serial-number"]]
    second = replayed.batteries[SECOND_SERIAL]
    (inverter,) = replayed.pv_inverters.values()
    assert first.device_id is not None and second.device_id is not None
    assert inverter.device_id is not None
    assert declares_unit_count(first) and declares_unit_count(inverter)
    assert not declares_unit_count(second), "no connection names the second battery"

    tokens = per_device_capability_tokens(replayed)

    assert tokens == {
        f"bess_telemetry:{identity_digest(first.device_id)}",
        f"bess_telemetry:{identity_digest(second.device_id)}",
        f"unit_count:{identity_digest(first.device_id)}",
        f"unit_count:{identity_digest(inverter.device_id)}",
    }
    assert tokens <= detect_capabilities(replayed)
    assert "bess_telemetry" in detect_capabilities(replayed), "the panel-wide token stays"
    for device_id in (first.device_id, second.device_id, inverter.device_id):
        assert not any(device_id in token for token in detect_capabilities(replayed))


def test_a_device_with_no_device_id_has_no_token() -> None:
    """The flat schema's battery and a record describing several together carry no device id, and no token."""
    base = snapshot_of(full())
    flat = replace(
        base,
        batteries={},
        battery=SpanBatterySnapshot(power_w=1.0, unit_count_declared=True),
        pv_inverters={"k": SpanPVSnapshot(unit_count_declared=True)},
    )

    assert per_device_capability_tokens(flat) == frozenset()
    assert "bess_telemetry" in detect_capabilities(flat)


def test_only_a_declared_count_declares_units() -> None:
    """`True` alone: `False` is no count readable, and `None` no connection naming the device."""
    assert declares_unit_count(SpanBatterySnapshot(unit_count_declared=True))
    assert not declares_unit_count(SpanBatterySnapshot(unit_count_declared=False))
    assert not declares_unit_count(SpanBatterySnapshot())
    assert declares_unit_count(SpanPVSnapshot(unit_count_declared=True))
    assert not declares_unit_count(SpanPVSnapshot())


# ---------------------------------------------------------------------------
# Through setup
# ---------------------------------------------------------------------------


async def test_a_second_battery_reporting_telemetry_after_its_card_is_built_gains_it(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Its card is built by the structure reload, before its readings arrive; they arrive one push later and reload once.

    The first battery already publishes telemetry, so the panel-wide token
    says nothing new: only the second battery's own token does.
    """
    tree = full()
    two = two_batteries(tree)
    panel = await installed(panels, tree)
    meter_power = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "meter_power")

    await panel.push(silent(two, second_device(tree)))

    assert len(panel.clients) == 3, "the second battery added: one structure reload"
    assert registered_sensor(hass, meter_power) is None

    await panel.push(two)

    assert len(panel.clients) == 4
    entity_id = registered_sensor(hass, meter_power)
    assert entity_id is not None
    assert state_of(hass, entity_id) == "-1200.0"

    await panel.push(two)

    assert len(panel.clients) == 4, "a token already known reloads nothing"


async def test_a_bound_battery_reporting_telemetry_beside_one_that_does_gains_it(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The battery card's battery starts reporting while another battery already does: one reload, and the card's sensors."""
    tree = full()
    quiet = silent(tree, battery(tree))
    panel = await installed(panels, quiet)
    await panel.push(two_batteries(quiet))
    assert len(panel.clients) == 3, "the second battery added: one reload"
    meter_power = build_bess_unique_id(panel.serial, "meter_power")
    assert registered_sensor(hass, meter_power) is None

    await panel.push(two_batteries(tree))

    assert len(panel.clients) == 4
    entity_id = registered_sensor(hass, meter_power)
    assert entity_id is not None
    assert state_of(hass, entity_id) == "0.0"


async def test_a_connection_that_starts_naming_the_battery_gains_its_units(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The lugs declare a count from the start and name the battery later, by value: one reload, and the Units sensor.

    Naming is a value, so the structure fingerprint stays as it was.
    """
    tree = full()
    unnamed = without_topics(tree, naming_connection(tree), *NAMING)
    assert snapshot_of(unnamed).structure_fingerprint == snapshot_of(tree).structure_fingerprint
    assert not declares_unit_count(snapshot_of(unnamed).battery)
    panel = await installed(panels, unnamed)
    units = build_bess_unique_id(panel.serial, "unit_count")
    assert registered_sensor(hass, units) is None

    await panel.push(tree)

    assert len(panel.clients) == 3
    assert registered_sensor(hass, units) is not None


async def test_devices_reporting_at_setup_reload_nothing(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The baseline is each setup's own: a fresh install, its updates and a restart ask for no reload of their own.

    The fresh install's one reload is its first update's, which names the
    circuit devices after their circuits.
    """
    tree = full()
    panel = await installed(panels, tree)
    tokens = per_device_capability_tokens(snapshot_of(tree))
    assert tokens
    assert panel.runtime.coordinator._known_capabilities is not None
    assert tokens <= panel.runtime.coordinator._known_capabilities

    await panel.push(tree)
    assert len(panel.clients) == 2

    await panel.restart_on(tree)
    await panel.push(tree)
    assert len(panel.clients) == 3
