"""A unit's power reads the circuit that feeds it, where its card names one, and the power flow otherwise.

PV Power on the Solar card and Battery Power on the battery card read the
circuit that feeds the unit the card describes (`pv_binding.solar_card_feed`,
`bess_binding.battery_card_feed`). Unbound, undecided, or bound to a unit no
circuit feeds, they read the panel's `power-flows/pv` or `power-flows/battery`
as they always have. A further inverter's card gains PV Power where a circuit
feeds it; a further battery's card gains Battery Power where a circuit feeds it
and it has no meter of its own (`bess_binding.own_card_feed`).

Each reads positive while its unit delivers to the house: an inverter
producing, a battery discharging. `SpanCircuitSnapshot.instant_power_w` is in
the into-the-device frame for a breaker in the panel, so the reading is its
negation, which is the generation circuit's own Power for an inverter and the
battery's own meter for a battery (`bess_meter_power`, discharge-positive).
For a meter outside the panel it is import-positive, positive while power
flows into the panel, so the reading is the value as published.

The captures fix a breaker-fed inverter's direction. None has a battery circuit
carrying power, or a unit behind a meter outside the panel, so those are set
as SPAN and the library document them: a battery on a panel breaker reports
the same sign in its BESS meter as its breaker's circuit meter, positive while
discharging into the panel, and a remote CT reads power into the panel as
positive.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Final
from unittest.mock import patch

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.span_panel.bess_binding import (
    BessBinding,
    battery_card_feed,
    own_card_feed,
)
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.energy_orientation import circuit_is_generation
from custom_components.span_panel.id_builder import (
    build_bess_unit_unique_id,
    build_panel_unique_id,
    build_pv_inverter_unique_id,
)
from custom_components.span_panel.pv_binding import PvBinding, PvBindingMode, solar_card_feed
from custom_components.span_panel.sensor_definitions import (
    BATTERY_POWER_FLOW_SENSOR,
    BATTERY_POWER_SENSOR,
    BESS_UNIT_POWER_SENSOR,
    PV_INVERTER_POWER_SENSOR,
    PV_POWER_FLOW_SENSOR,
    PV_POWER_SENSOR,
)
from custom_components.span_panel.solar_sources import solar_sources

from .captures_replay import (
    BESS_TYPE,
    CAPTURES,
    RetainedTree,
    capture,
    devices_of_type,
    panel_device_id,
    snapshot,
    with_circuit_feeding,
    with_device_from,
    without_device,
    without_topics,
)
from .replayed_panel import Panel, replayed_panels
from .test_battery_units import fed_and_unmetered
from .test_bess_binding import SECOND_SERIAL, one_battery, second_device, two_batteries
from .test_remote_ct_inverter_naming import derived_tree

FED_INVERTER: Final = "main32_r202639"
"""A Solar card bound to a lone inverter its circuit feeds, producing: the circuit reads -1565.7 W into the device."""

UNFED_INVERTER: Final = "main32_r202633"
"""A lone inverter no circuit feeds: bound to nothing, the card reads the flow."""

UPSTREAM_INVERTERS: Final = "main32_r202639-upstream-pv"
"""Two inverters no circuit feeds: unbound, each with a card of its own and no reading."""

FED_BATTERY: Final = "r202639-c"
"""The battery card bound to a battery its circuit feeds, idle at 0.1 W into the device."""

METER_TOPIC: Final = "meter/active-power"
BATTERY_FLOW_TOPIC: Final = "power-flows/battery"


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the switch platform's relock and debounce timers to outlive a replayed setup."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    """Make panels whose setups connect to the trees they serve."""
    with replayed_panels(hass) as make:
        yield make


def _state_of(panel: Panel, entity_id: str) -> str:
    state = panel.hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


def _state(panel: Panel, unique_id: str) -> str:
    return _state_of(panel, panel.entity_id("sensor", unique_id))


def _delivered(value: float | None) -> str:
    """Return the state a reading of `value` W into the device is shown as: negated, unknown where unset."""
    assert value is not None
    return str(-value or 0.0)


def _flow_state(value: float | None) -> str:
    """Return the state a flow sensor shows for a flow of `value`: negated, unknown where unset."""
    return STATE_UNKNOWN if value is None else str(-value or 0.0)


def _battery_feed(tree: RetainedTree) -> str:
    """Return the circuit that feeds the tree's lone battery."""
    (battery,) = snapshot(tree).batteries.values()
    assert battery.feed_circuit_id is not None, "the premise: a circuit feeds the battery"
    return battery.feed_circuit_id


# ---------- T2: which circuit, or the flow ----------


@pytest.mark.parametrize("stem", [FED_INVERTER, "main32_r202645"])
async def test_the_solar_card_reads_the_circuit_feeding_its_bound_inverter(
    panels: Callable[..., Panel], stem: str
) -> None:
    """PV Power is the feeding circuit's reading, the circuit's own Power, not the site's flow."""
    tree = capture(stem).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    binding = panel.runtime.pv_binding
    assert binding.mode == "inverter" and binding.bound_key is not None, "the premise: bound"
    replayed = panel.snapshot
    feed = solar_card_feed(binding, replayed)
    assert feed == binding.bound_key

    pv_power = _state(panel, build_panel_unique_id(panel.serial, PV_POWER_SENSOR.key))

    assert pv_power == _delivered(replayed.circuits[feed].instant_power_w)
    assert pv_power == _state_of(panel, panel.power(feed))
    assert pv_power != _flow_state(replayed.power_flow_pv), "the premise: the two differ"


@pytest.mark.parametrize("stem", [UNFED_INVERTER, UPSTREAM_INVERTERS])
async def test_a_solar_card_with_no_fed_inverter_reads_the_flow(
    panels: Callable[..., Panel], stem: str
) -> None:
    """A lone inverter no circuit feeds, or inverters read unbound: PV Power is the site's solar, as PV Power Flow is."""
    tree = capture(stem).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    assert solar_card_feed(panel.runtime.pv_binding, panel.snapshot) is None

    assert _state(panel, build_panel_unique_id(panel.serial, PV_POWER_SENSOR.key)) == _state(
        panel, build_panel_unique_id(panel.serial, PV_POWER_FLOW_SENSOR.key)
    )
    assert _state(panel, build_panel_unique_id(panel.serial, PV_POWER_SENSOR.key)) == (
        _flow_state(panel.snapshot.power_flow_pv)
    )


async def test_the_battery_card_reads_the_circuit_feeding_its_bound_battery(
    panels: Callable[..., Panel],
) -> None:
    """Battery Power is the feeding circuit's reading, delivered-positive, not the site's battery flow."""
    tree = capture(FED_BATTERY).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    assert panel.runtime.bess_binding.mode == "battery", "the premise: bound"
    feed = _battery_feed(tree)
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) == feed

    battery_power = _state(panel, build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key))

    assert battery_power == _delivered(panel.snapshot.circuits[feed].instant_power_w)
    assert battery_power != _flow_state(panel.snapshot.power_flow_battery), "the premise"


async def test_a_battery_card_bound_to_a_battery_no_circuit_feeds_reads_the_flow(
    panels: Callable[..., Panel],
) -> None:
    """Battery Power is the site's battery flow, as Battery Power Flow is."""
    tree = one_battery()
    panel = panels(tree)
    await panel.set_up(tree)
    assert panel.runtime.bess_binding.mode == "battery", "the premise: bound"
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) is None

    assert _state(panel, build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key)) == _state(
        panel, build_panel_unique_id(panel.serial, BATTERY_POWER_FLOW_SENSOR.key)
    )


def test_the_solar_feed_is_the_circuit_of_what_the_card_describes() -> None:
    """Bound, the bound circuit; unbound, undecided, or bound to a key that holds its own card: none."""
    replayed = snapshot(capture(FED_INVERTER).tree())
    ((key, source),) = solar_sources(replayed).items()
    assert source.feed_circuit_id == key, "the premise: a lone circuit-fed inverter"
    none: frozenset[str] = frozenset()

    def binding(mode: PvBindingMode, bound: str | None, legacy: str | None) -> PvBinding:
        return PvBinding(mode, bound, legacy, none, solar_link=False, inverter_links=none)

    assert solar_card_feed(binding("inverter", key, key), replayed) == key
    assert solar_card_feed(binding("inverter", key, None), replayed) is None
    assert solar_card_feed(binding("unbound", None, None), replayed) is None
    assert solar_card_feed(binding("undecided", None, None), replayed) is None
    assert (
        solar_card_feed(binding("inverter", "a-circuit-gone", "a-circuit-gone"), replayed) is None
    )


def test_the_battery_feed_is_the_bound_battery_s_circuit() -> None:
    """Bound to a fed battery, its circuit; bound to one gone, unbound or undecided: none."""
    replayed = snapshot(capture(FED_BATTERY).tree())
    ((key, battery),) = replayed.batteries.items()
    assert battery.feed_circuit_id is not None

    assert (
        battery_card_feed(BessBinding("battery", key, battery.device_id), replayed)
        == battery.feed_circuit_id
    )
    assert battery_card_feed(BessBinding("battery", "gone", "gone-device"), replayed) is None
    assert battery_card_feed(BessBinding("unbound", None, None), replayed) is None
    assert battery_card_feed(BessBinding("undecided", None, None), replayed) is None


# ---------- T3: signs ----------


def test_every_captured_solar_feed_is_a_generation_circuit() -> None:
    """The Solar card's reading is its circuit's own Power only while that circuit reads as generation."""
    fed = 0
    for captured in CAPTURES:
        replayed = snapshot(captured.tree())
        for source in solar_sources(replayed).values():
            if source.feed_circuit_id is None:
                continue
            fed += 1
            assert circuit_is_generation(replayed.circuits[source.feed_circuit_id]), captured.name
    assert fed, "the premise: some capture has a circuit feeding its solar"


async def test_a_producing_inverter_reads_positive(panels: Callable[..., Panel]) -> None:
    """The panel reports the site producing; PV Power, its circuit's Power and PV Power Flow all read positive."""
    tree = capture(FED_INVERTER).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    replayed = panel.snapshot
    assert replayed.power_flow_pv is not None and replayed.power_flow_pv < 0, "producing"
    feed = solar_card_feed(panel.runtime.pv_binding, replayed)
    assert feed is not None

    pv_power = float(_state(panel, build_panel_unique_id(panel.serial, PV_POWER_SENSOR.key)))
    flow = float(_state(panel, build_panel_unique_id(panel.serial, PV_POWER_FLOW_SENSOR.key)))

    assert pv_power > 0 and flow > 0
    assert pv_power == float(_state_of(panel, panel.power(feed)))


def discharging(tree: RetainedTree, watts: float) -> RetainedTree:
    """Return the tree with its lone battery discharging `watts`, as SPAN documents the three readings.

    The breaker's circuit meter and the BESS's own meter both positive (into
    the panel, out of the battery); the panel's battery flow, charge-positive,
    negative.
    """
    result = {device: dict(topics) for device, topics in tree.items()}
    (battery,) = devices_of_type(tree, BESS_TYPE)
    result[_battery_feed(tree)][METER_TOPIC] = str(watts)
    result[battery][METER_TOPIC] = str(watts)
    result[panel_device_id(tree)][BATTERY_FLOW_TOPIC] = str(-watts)
    return result


async def test_a_discharging_battery_reads_positive_and_agrees_with_its_meter(
    panels: Callable[..., Panel],
) -> None:
    """Battery Power from the circuit, Meter Power and Battery Power Flow read alike; the circuit's own Power reads a load."""
    tree = discharging(capture(FED_BATTERY).tree(), 2400.0)
    panel = panels(tree)
    await panel.set_up(tree)
    feed = _battery_feed(tree)
    (key,) = panel.snapshot.batteries
    assert panel.snapshot.batteries[key].power_w == 2400.0, "the premise: discharge-positive"

    battery_power = _state(panel, build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key))
    meter = _state(panel, f"span_{panel.serial}_bess_meter_power")
    flow = _state(panel, build_panel_unique_id(panel.serial, BATTERY_POWER_FLOW_SENSOR.key))

    assert battery_power == meter == flow == "2400.0"
    assert _state_of(panel, panel.power(feed)) == "-2400.0"


async def test_an_inverter_behind_a_meter_outside_the_panel_reads_positive_while_producing(
    panels: Callable[..., Panel],
) -> None:
    """A remote CT is import-positive, so power flowing into the panel, the inverter producing, reads as published."""
    tree, remote = derived_tree()
    tree[remote][METER_TOPIC] = "1500"
    panel = panels(tree)
    await panel.set_up(tree)
    circuit = panel.snapshot.circuits[remote]
    assert circuit.measures_outside_panel and circuit.instant_power_w == 1500.0, "the premise"
    assert panel.runtime.pv_binding.has_own_card(remote)

    reading = _state(
        panel, build_pv_inverter_unique_id(panel.serial, remote, PV_INVERTER_POWER_SENSOR.key)
    )

    assert reading == "1500.0"


def battery_behind_a_meter_outside_the_panel(watts: float) -> tuple[RetainedTree, str]:
    """Return a tree whose one battery is fed through a remote CT and discharges `watts`, and that CT's id.

    No capture has a battery behind a meter outside the panel, so the battery
    is `FED_BATTERY`'s, published on the derived remote-CT tree, with the CT
    feeding it. Discharging, power flows into the panel, so the CT reads
    positive (import-positive), as the battery's own meter does
    (discharge-positive).
    """
    tree, remote = derived_tree()
    donor_tree = capture(FED_BATTERY).tree()
    (donor,) = devices_of_type(donor_tree, BESS_TYPE)
    battery = f"{panel_device_id(tree)}-bess-1"
    tree = with_device_from(tree, donor_tree, donor, device_id=battery)
    tree = with_circuit_feeding(tree, remote, battery)
    tree[remote][METER_TOPIC] = str(watts)
    tree[battery][METER_TOPIC] = str(watts)
    return tree, remote


async def test_a_battery_behind_a_meter_outside_the_panel_reads_positive_while_discharging(
    panels: Callable[..., Panel],
) -> None:
    """Battery Power reads the CT as published, and agrees with the battery's own meter."""
    tree, remote = battery_behind_a_meter_outside_the_panel(2400.0)
    panel = panels(tree)
    await panel.set_up(tree)
    (battery,) = panel.snapshot.batteries.values()
    assert battery.feed_circuit_id == remote, "the premise: the CT feeds the battery"
    assert panel.snapshot.circuits[remote].measures_outside_panel
    assert panel.snapshot.circuits[remote].instant_power_w == 2400.0, "import-positive"
    assert battery_card_feed(panel.runtime.bess_binding, panel.snapshot) == remote

    battery_power = _state(panel, build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key))
    meter = _state(panel, f"span_{panel.serial}_bess_meter_power")

    assert battery_power == meter == "2400.0"


# ---------- T4: a further unit's own card ----------


async def test_an_inverter_s_own_card_reads_the_circuit_that_feeds_it(
    panels: Callable[..., Panel],
) -> None:
    """Two inverters, one fed by a hosted circuit: its own card has PV Power, reading that circuit."""
    tree, remote = derived_tree()
    panel = panels(tree)
    await panel.set_up(tree)
    (hosted,) = (key for key in panel.snapshot.pv_inverters if key != remote)
    assert panel.snapshot.pv_inverters[hosted].feed_circuit_id == hosted, "the premise"
    assert panel.runtime.pv_binding.has_own_card(hosted)

    reading = _state(
        panel, build_pv_inverter_unique_id(panel.serial, hosted, PV_INVERTER_POWER_SENSOR.key)
    )

    assert reading == _delivered(panel.snapshot.circuits[hosted].instant_power_w)


async def test_an_inverter_no_circuit_feeds_has_no_power_on_its_own_card(
    panels: Callable[..., Panel],
) -> None:
    """Upstream of the panel, it counts toward PV Power Flow only."""
    tree = capture(UPSTREAM_INVERTERS).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    keys = list(panel.snapshot.pv_inverters)
    assert len(keys) == 2 and all(panel.runtime.pv_binding.has_own_card(key) for key in keys)
    assert all(panel.snapshot.pv_inverters[key].feed_circuit_id is None for key in keys), (
        "the premise"
    )

    for key in keys:
        assert _no_entity(
            panel, build_pv_inverter_unique_id(panel.serial, key, PV_INVERTER_POWER_SENSOR.key)
        )
        assert not _no_entity(panel, build_pv_inverter_unique_id(panel.serial, key, "pv_vendor"))


def _no_entity(panel: Panel, unique_id: str) -> bool:
    return er.async_get(panel.hass).async_get_entity_id("sensor", DOMAIN, unique_id) is None


@pytest.mark.parametrize(
    ("variant", "expected"),
    [("metered-unfed", False), ("metered-fed", False), ("fed-unmetered", True)],
)
async def test_a_battery_s_own_card_reads_its_circuit_only_where_fed_and_unmetered(
    panels: Callable[..., Panel], variant: str, expected: bool
) -> None:
    """A battery with its own meter shows it as Meter Power; Battery Power only where a circuit feeds one without."""
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    if variant == "metered-unfed":
        tree = two_batteries(one)
    elif variant == "metered-fed":
        tree = fed_and_unmetered(one)
        tree[second_device(one)][METER_TOPIC] = "-1200.0"
    else:
        tree = fed_and_unmetered(one)
    await panel.restart_on(tree)
    battery = panel.snapshot.batteries[SECOND_SERIAL]
    assert (own_card_feed(battery, power_row_held=False) is not None) is expected

    unique_id = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, BESS_UNIT_POWER_SENSOR.key)
    meter = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "meter_power")
    if not expected:
        assert _no_entity(panel, unique_id)
        assert not _no_entity(panel, meter)
        return
    feed = battery.feed_circuit_id
    assert feed is not None
    assert _state(panel, unique_id) == _delivered(panel.snapshot.circuits[feed].instant_power_w)
    assert _no_entity(panel, meter)


async def test_a_held_battery_power_stays_built_when_the_battery_s_meter_is_valued_later(
    panels: Callable[..., Panel],
) -> None:
    """The row a user has is kept, reading its circuit, beside the Meter Power the meter now gives.

    Built while the battery's meter valued nothing. The meter is valued in the
    running session, and the next setup, a restart here, builds Meter Power
    from it (the meter is read at setup); the Battery Power the registry holds
    is built again beside it rather than left registered and unavailable.
    """
    one = one_battery()
    panel = panels(one)
    await panel.set_up(one)
    unmetered = fed_and_unmetered(one)
    await panel.restart_on(unmetered)
    battery_power = build_bess_unit_unique_id(
        panel.serial, SECOND_SERIAL, BESS_UNIT_POWER_SENSOR.key
    )
    meter = build_bess_unit_unique_id(panel.serial, SECOND_SERIAL, "meter_power")
    entity_id = panel.entity_id("sensor", battery_power)
    assert _no_entity(panel, meter), "the premise: no meter at the setup that built the row"

    metered = {device: dict(topics) for device, topics in unmetered.items()}
    metered[second_device(one)][METER_TOPIC] = "-1200.0"
    await panel.push(metered)
    await panel.restart_on(metered)

    battery = panel.snapshot.batteries[SECOND_SERIAL]
    assert battery.power_w == -1200.0 and battery.feed_circuit_id is not None
    assert _state(panel, meter) == "-1200.0", "the reload built Meter Power"
    assert panel.entity_id("sensor", battery_power) == entity_id
    assert _state(panel, battery_power) == _delivered(
        panel.snapshot.circuits[battery.feed_circuit_id].instant_power_w
    )


# ---------- T6: nothing published reads as nothing, never 0 ----------


async def test_a_feeding_circuit_publishing_no_reading_reads_unknown(
    panels: Callable[..., Panel],
) -> None:
    """As the circuit's own Power reads: unknown, never 0."""
    tree = capture(FED_BATTERY).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    feed = _battery_feed(tree)
    battery_power = build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key)

    await panel.push(without_topics(tree, feed, METER_TOPIC))

    assert panel.snapshot.circuits[feed].instant_power_w is None, "the premise"
    assert _state(panel, battery_power) == STATE_UNKNOWN
    assert _state_of(panel, panel.power(feed)) == STATE_UNKNOWN


async def test_a_feeding_circuit_the_panel_stops_publishing_reads_unavailable(
    panels: Callable[..., Panel],
) -> None:
    """In the session it leaves, before the reload its departure asks for: unavailable, never 0."""
    tree = capture(FED_BATTERY).tree()
    panel = panels(tree)
    await panel.set_up(tree)
    feed = _battery_feed(tree)
    battery_power = build_panel_unique_id(panel.serial, BATTERY_POWER_SENSOR.key)
    asked: list[str] = []

    with patch(
        "custom_components.span_panel.coordinator.async_request_rebuild",
        side_effect=lambda _hass, entry_id: asked.append(entry_id),
    ):
        await panel.push(without_device(tree, feed))

    assert asked == [panel.entry.entry_id], "the premise: the departure asks for a reload"
    assert feed not in panel.snapshot.circuits
    assert _state(panel, battery_power) == STATE_UNAVAILABLE
