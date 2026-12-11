"""The integration reloads once when the panel's device tree changes, so devices it adds after setup appear.

Setup builds devices and entities from the tree as it stood then, and nothing
adds them afterwards. The snapshot's `structure_fingerprint` is a digest of
which devices the tree holds and what each declares: it moves when a device is
added or removed or a declaration changes, and never with a value, a
description's `version` stamp or a device's `name`. The coordinator records the
first fingerprint it sees and asks for a reload when a later one differs. A
snapshot with none (`None`) says nothing about the structure and is skipped,
the first one included, so the baseline is the first fingerprint there is.

The capability check (`_check_capability_change`) stays beside it, for
presence that only values show. The two can ask on the same pass, and a pass
reloads once however often it asks.

The scenarios run the integration's real setup over a replayed capture.
Reloads are counted by the clients the entry's setups build
(`Panel.clients`): every setup, a reload's included, builds one. The second
battery's serial and values are synthetic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
import json
from typing import Final
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from span_panel_api import SpanPanelSnapshot

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.helpers import (
    detect_capabilities,
    per_device_capability_tokens,
)
from custom_components.span_panel.id_builder import build_bess_unique_id
from custom_components.span_panel.util import bess_device_identifier

from .captures_replay import (
    BESS_TYPE,
    ReplayClient,
    RetainedTree,
    capture,
    description,
    devices_of_type,
    replay,
    snapshot as snapshot_of,
    without_device,
    without_topics,
)
from .replayed_panel import Panel, replayed_panels
from .test_bess_binding import (
    SECOND_SERIAL,
    legacy_card,
    own_card_id,
    second_device,
    two_batteries,
    without_serial,
)
from .test_unit_count_sensors import without_count_declarations

TREE: Final = "main32_r202639"
"""A panel with a battery, its islanding device, an inverter and sixteen circuits."""

TELEMETRY_NODES: Final = ("meter", "status")
"""The battery's own nodes, beyond its state of charge, that `has_bess_telemetry` reads."""

TELEMETRY: Final = ("meter/active-power", "status/communication-state")
"""The readings those nodes publish, which a battery may declare before it publishes."""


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


def full() -> RetainedTree:
    return capture(TREE).tree()


def battery(tree: RetainedTree) -> str:
    return devices_of_type(tree, BESS_TYPE)[0]


def plain_circuit(tree: RetainedTree) -> str:
    """Return a circuit that feeds no device, so no capability reads it."""
    replayed = snapshot_of(tree)
    return min(
        cid for cid, circuit in replayed.circuits.items() if circuit.device_type == "circuit"
    )


def fingerprint(tree: RetainedTree) -> str | None:
    return snapshot_of(tree).structure_fingerprint


def device_tokens(tree: RetainedTree) -> frozenset[str]:
    """Return the capability tokens of each battery's telemetry and each device's units, as `tree` publishes them."""
    return per_device_capability_tokens(snapshot_of(tree))


def two_quiet_batteries(tree: RetainedTree) -> RetainedTree:
    """`tree` with a second battery that declares its telemetry and publishes none, so no capability moves for it."""
    two = two_batteries(tree)
    quiet = without_topics(two, second_device(tree), *TELEMETRY)
    assert detect_capabilities(snapshot_of(quiet)) == detect_capabilities(snapshot_of(tree))
    return quiet


def republished(tree: RetainedTree) -> RetainedTree:
    """`tree` with every description stamped with a later `version`, as a panel restarting republishes it."""
    result = {device_id: dict(topics) for device_id, topics in tree.items()}
    for topics in result.values():
        parsed: dict[str, object] = json.loads(topics["$description"])
        version = parsed.get("version")
        assert isinstance(version, int), "every captured description carries a version stamp"
        parsed["version"] = version + 60_000
        topics["$description"] = json.dumps(parsed)
    return result


def with_value(tree: RetainedTree, device_id: str, topic: str, value: str) -> RetainedTree:
    """`tree` with one property publishing another value."""
    assert topic in tree[device_id], f"{device_id} publishes no {topic}"
    result = {other: dict(topics) for other, topics in tree.items()}
    result[device_id][topic] = value
    return result


def renamed_circuit(tree: RetainedTree, circuit_id: str, name: str) -> RetainedTree:
    """`tree` with a circuit renamed in the SPAN app: its `info/name` and its description's `name`."""
    result = with_value(tree, circuit_id, "info/name", name)
    parsed = dict(description(result, circuit_id))
    parsed["name"] = name
    result[circuit_id]["$description"] = json.dumps(parsed)
    return result


def without_battery_telemetry(tree: RetainedTree) -> RetainedTree:
    """`tree` with the battery declaring and publishing neither its `meter` nor its `status` node."""
    device_id = battery(tree)
    result = {other: dict(topics) for other, topics in tree.items()}
    parsed = dict(description(result, device_id))
    nodes = parsed.get("nodes")
    assert isinstance(nodes, dict), f"{device_id} declares no nodes"
    for node in TELEMETRY_NODES:
        assert node in nodes, f"{device_id} declares no {node} node"
    parsed["nodes"] = {node: value for node, value in nodes.items() if node not in TELEMETRY_NODES}
    result[device_id] = {
        topic: payload
        for topic, payload in result[device_id].items()
        if topic.split("/", 1)[0] not in TELEMETRY_NODES
    }
    result[device_id]["$description"] = json.dumps(parsed)
    return result


# ---------------------------------------------------------------------------
# The running session
# ---------------------------------------------------------------------------


READ_SNAPSHOT: Final = ReplayClient.get_snapshot
"""The replay client's own read, which `without_fingerprint` wraps."""


async def without_fingerprint(client: ReplayClient) -> SpanPanelSnapshot:
    """Stand in for `ReplayClient.get_snapshot`, answering a snapshot no adapter filled a fingerprint in."""
    return replace(await READ_SNAPSHOT(client), structure_fingerprint=None)


async def installed(panels: Callable[..., Panel], tree: RetainedTree) -> Panel:
    """Install `tree` fresh and let it settle.

    A fresh install's first update asks for one reload of its own, to name the
    circuit devices after their circuits, so the settled session is the
    second setup's.
    """
    panel = panels(tree)
    await panel.set_up(tree)
    assert len(panel.clients) == 2
    return panel


def coordinator_structure(panel: Panel) -> str | None:
    """Return the fingerprint the running coordinator judges the next snapshot against."""
    return panel.runtime.coordinator._known_structure


def registered_device(hass: HomeAssistant, panel: Panel, identifier: str) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, identifier), panel.entry.entry_id
    )


def registered_sensor(hass: HomeAssistant, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)


# ---------------------------------------------------------------------------
# The baseline
# ---------------------------------------------------------------------------


async def test_the_first_snapshot_sets_the_baseline_without_a_reload(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A setup's first snapshot is the baseline, and asks for nothing.

    Two setups show it: a fresh install, whose only reload is the one its
    first update asks for to name the circuit devices, none added on that pass
    or on the reloaded setup's first snapshot; and a restart, which builds its
    own client and no other.
    """
    tree = full()
    panel = await installed(panels, tree)

    assert coordinator_structure(panel) == fingerprint(tree)

    await panel.restart_on(tree)

    assert len(panel.clients) == 3
    assert coordinator_structure(panel) == fingerprint(tree)


async def test_a_first_snapshot_with_no_fingerprint_leaves_the_baseline_to_the_next(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """`None` is "unknown", not a structure: the first fingerprint after it is the baseline, and reloads nothing."""
    tree = full()
    panel = await installed(panels, tree)
    # The restart's setup reads no fingerprint; its first push carries one.
    with patch.object(ReplayClient, "get_snapshot", without_fingerprint):
        await panel.unload()
        assert await hass.config_entries.async_setup(panel.entry.entry_id) is True
        await hass.async_block_till_done()
        assert coordinator_structure(panel) is None
        await panel.push(tree)

    assert len(panel.clients) == 3
    assert coordinator_structure(panel) == fingerprint(tree)

    await panel.push(two_batteries(tree))

    assert len(panel.clients) == 4


# ---------------------------------------------------------------------------
# What reloads, and what does not
# ---------------------------------------------------------------------------


async def test_an_unchanged_fingerprint_never_reloads(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """Values change and a restarted panel republishes its descriptions; the devices stay the same.

    Every push replays the tree into an adapter of its own, so each is also a
    client rebuilt mid-session: the fingerprint is derived from the
    descriptions, not counted.
    """
    tree = full()
    circuit = plain_circuit(tree)
    panel = await installed(panels, tree)
    restarted = republished(tree)
    assert restarted[circuit]["$description"] != tree[circuit]["$description"]

    await panel.push(tree)
    await panel.push(with_value(tree, circuit, "meter/active-power", "-1234.5"))
    await panel.push(restarted)
    await panel.push(tree)

    assert len(panel.clients) == 2


async def test_a_changed_fingerprint_reloads_once(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A circuit commissioned after setup: one reload, and the circuit has its device after it.

    No capability reads a plain circuit, so the fingerprint is the only thing
    that sees it.
    """
    tree = full()
    circuit = plain_circuit(tree)
    before = without_device(tree, circuit)
    assert detect_capabilities(snapshot_of(before)) == detect_capabilities(snapshot_of(tree))
    panel = await installed(panels, before)
    with pytest.raises(AssertionError):
        panel.circuit_device(circuit)

    await panel.push(tree)

    assert len(panel.clients) == 3
    assert panel.circuit_device(circuit).name is not None
    assert coordinator_structure(panel) == fingerprint(tree)


async def test_a_missing_fingerprint_is_skipped(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A snapshot with no fingerprint neither reloads nor moves the baseline, so the next change still reloads.

    Read by the fallback poll from a tree whose devices did change: without a
    fingerprint the snapshot says nothing about that, and no capability moves
    for a second battery that reports nothing yet.
    """
    tree = full()
    two = two_quiet_batteries(tree)
    panel = await installed(panels, tree)
    baseline = coordinator_structure(panel)
    panel.tree = two
    panel.clients[-1].serve(replay(two))

    with patch.object(ReplayClient, "get_snapshot", without_fingerprint):
        await panel.runtime.coordinator.async_refresh()
        await hass.async_block_till_done()

    assert len(panel.snapshot.batteries) == 2
    assert len(panel.clients) == 2
    assert coordinator_structure(panel) == baseline

    await panel.push(two)

    assert len(panel.clients) == 3


@pytest.mark.parametrize(
    ("before", "gained"),
    [
        (without_battery_telemetry, {"bess_telemetry"}),
        (lambda tree: without_device(tree, battery(tree)), {"bess", "bess_telemetry", "mid"}),
    ],
    ids=["battery-gains-telemetry", "first-battery-commissioned"],
)
async def test_a_capability_and_structure_change_in_one_pass_reload_once(
    hass: HomeAssistant,
    panels: Callable[..., Panel],
    before: Callable[[RetainedTree], RetainedTree],
    gained: set[str],
) -> None:
    """Both checks ask on the same pass, and the pass reloads once.

    A battery gaining its `meter` and `status` nodes declares them, and the
    first battery commissioned is a device added: each moves the fingerprint
    and the capability set together: the panel-wide names `gained`, and the
    battery's own tokens for what it now reports.
    """
    tree = full()
    earlier = before(tree)
    assert fingerprint(earlier) != fingerprint(tree)
    assert detect_capabilities(snapshot_of(tree)) - detect_capabilities(
        snapshot_of(earlier)
    ) == gained | (device_tokens(tree) - device_tokens(earlier))
    assert device_tokens(tree) - device_tokens(earlier)
    panel = await installed(panels, earlier)

    await panel.push(tree)

    assert len(panel.clients) == 3
    assert registered_device(hass, panel, bess_device_identifier(panel.serial)) is not None
    assert registered_sensor(hass, build_bess_unique_id(panel.serial, "meter_power")) is not None


async def test_the_fallback_poll_reloads_on_a_changed_structure_too(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A panel with no live stream is read by the poll, which checks the structure as a push does.

    The second battery reports nothing yet, so no capability moves for it and
    the structure is what reloads.
    """
    tree = full()
    panel = await installed(panels, tree)
    two = two_quiet_batteries(tree)
    # What the panel serves from now on, the reload's client included.
    panel.tree = two
    panel.clients[-1].serve(replay(two))

    await panel.runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert len(panel.clients) == 3


async def test_a_device_leaving_the_tree_reloads_and_deletes_nothing(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A removal reloads too; the setup after it builds nothing for the device, and its registry rows stay."""
    tree = full()
    circuit = plain_circuit(tree)
    panel = await installed(panels, tree)
    device = panel.circuit_device(circuit)
    entities = {
        entity.entity_id for entity in er.async_entries_for_device(er.async_get(hass), device.id)
    }
    assert entities

    await panel.push(without_device(tree, circuit))

    assert len(panel.clients) == 3
    assert panel.circuit_device(circuit).id == device.id
    assert {
        entity.entity_id for entity in er.async_entries_for_device(er.async_get(hass), device.id)
    } == entities


async def test_a_renamed_circuit_reloads_once(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A rename moves no fingerprint; the one reload is the circuit's own name sync."""
    tree = full()
    circuit = plain_circuit(tree)
    renamed = renamed_circuit(tree, circuit, "Synthetic Renamed Circuit")
    assert fingerprint(renamed) == fingerprint(tree)
    panel = await installed(panels, tree)

    await panel.push(renamed)

    assert len(panel.clients) == 3
    assert panel.circuit_device(circuit).name == "Synthetic Renamed Circuit"


# ---------------------------------------------------------------------------
# What earlier changes left to the next setup
# ---------------------------------------------------------------------------


async def test_a_second_battery_added_after_setup_gets_its_own_device(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """The fingerprint moves for a second battery, and its own telemetry token: one reload, and the card stays as it was."""
    tree = full()
    two = two_batteries(tree)
    assert detect_capabilities(snapshot_of(two)) - detect_capabilities(snapshot_of(tree)) == (
        device_tokens(two) - device_tokens(tree)
    )
    assert fingerprint(two) != fingerprint(tree)
    panel = await installed(panels, tree)
    card = legacy_card(hass, panel)

    await panel.push(two)

    assert len(panel.clients) == 3
    assert own_card_id(hass, panel, SECOND_SERIAL)
    assert legacy_card(hass, panel) == card


async def test_a_unit_count_declared_after_setup_gets_its_units_sensor(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A connection that starts declaring `count` changes a declaration and the named devices' own tokens; one reload.

    The battery's and the inverter's: each connection naming one declares a count.
    """
    tree = full()
    undeclared = without_count_declarations(tree)
    gained = detect_capabilities(snapshot_of(tree)) - detect_capabilities(snapshot_of(undeclared))
    assert gained == device_tokens(tree) - device_tokens(undeclared)
    assert {token.partition(":")[0] for token in gained} == {"unit_count"}
    assert len(gained) == 2
    assert fingerprint(undeclared) != fingerprint(tree)
    panel = await installed(panels, undeclared)
    units = build_bess_unique_id(panel.serial, "unit_count")
    assert registered_sensor(hass, units) is None

    await panel.push(tree)

    assert len(panel.clients) == 3
    assert registered_sensor(hass, units) is not None


async def test_a_battery_declaring_its_serial_after_setup_keeps_its_card_under_it_at_once(
    hass: HomeAssistant, panels: Callable[..., Panel]
) -> None:
    """A serial declared late moves the battery's key on a declaration, so the reload re-keys its card.

    The same device and entity ids, under the serial. A serial declared from
    the start and published late is a value, and waits for the next setup
    (`test_battery_units`).
    """
    tree = full()
    two = two_batteries(tree)
    panel = await installed(panels, without_serial(two, second_device(tree)))
    by_device_id = own_card_id(hass, panel, second_device(tree))
    registry = er.async_get(hass)
    before = {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_device(registry, by_device_id, True)
    }

    await panel.push(two)

    assert len(panel.clients) == 3
    assert own_card_id(hass, panel, SECOND_SERIAL) == by_device_id
    after = {
        entity.entity_id: entity.unique_id
        for entity in er.async_entries_for_device(registry, by_device_id, True)
    }
    assert after.keys() == before.keys()
    assert after == {
        entity_id: unique_id.replace(f"_bess_{second_device(tree)}_", f"_bess_{SECOND_SERIAL}_")
        for entity_id, unique_id in before.items()
    }
