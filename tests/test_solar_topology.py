"""The topology command's `solar` block: which inverter a PV device shows and what its power is."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from span_panel_api import ExtensionSubject, SpanPanelSnapshot

from custom_components.span_panel.extension import extension_device_identifier
from custom_components.span_panel.helpers import has_pv
from custom_components.span_panel.id_builder import (
    build_panel_unique_id,
    build_pv_inverter_unique_id,
)
from custom_components.span_panel.pv_binding import PvBinding
from custom_components.span_panel.sensor_definitions import (
    PV_INVERTER_POWER_SENSOR,
    PV_POWER_SENSOR,
)
from custom_components.span_panel.solar_topology import SolarTopology, solar_topology
from custom_components.span_panel.util import (
    SUB_DEVICE_PV,
    PvDeviceRef,
    inverter_key_of_device_identifier,
    is_pv_device_identifier,
    pv_device_identifier,
    pv_device_ref,
    pv_inverter_device_identifier,
)

from .adapter_fixtures import (
    FIRST_PV,
    SECOND_PV,
    SECOND_SOLAR_CIRCUIT,
    SOLAR_CIRCUIT,
    UNFED_PV,
    pv_inverters_tree,
    schema_one_snapshot,
    schema_one_tree,
)
from .factories import SpanPanelSnapshotFactory, pv_binding_for
from .test_pv_binding import NEW_CIRCUIT, _gateway_tree, _unfed_tree
from .test_pv_device import PV_DEVICE

PANEL = "sp3-solar-001"


def test_the_solar_device_is_the_panels_pv_identifier() -> None:
    assert pv_device_ref(f"{PANEL}_pv", PANEL) == PvDeviceRef(None)


def test_the_solar_card_reads_back_through_the_builder_of_its_identifier() -> None:
    """One spelling, `util.pv_device_identifier`, for the card, its reader and an extension on it.

    Pinned to `{panel serial}_pv` as every installed Solar card carries it, so
    the builder cannot move an identifier the registry already holds.
    """
    identifier = pv_device_identifier(PANEL)
    assert identifier == f"{PANEL}_pv"
    assert is_pv_device_identifier(PANEL, identifier)
    assert pv_device_ref(identifier, PANEL) == PvDeviceRef(None)
    assert extension_device_identifier(PANEL, ExtensionSubject(kind="pv")) == identifier
    assert pv_inverter_device_identifier(PANEL, SOLAR_CIRCUIT).startswith(f"{identifier}_")
    assert not is_pv_device_identifier(PANEL, pv_inverter_device_identifier(PANEL, SOLAR_CIRCUIT))
    assert not is_pv_device_identifier(PANEL, f"other-panel_{SUB_DEVICE_PV}")


def test_an_inverter_device_carries_its_key() -> None:
    assert pv_device_ref(f"{PANEL}_pv_5be1d2c3a4f5061728394a5b6c7d8e9f", PANEL) == PvDeviceRef(
        "5be1d2c3a4f5061728394a5b6c7d8e9f"
    )
    assert pv_device_ref(f"{PANEL}_pv_panel-se7600h-us-1", PANEL) == PvDeviceRef(
        "panel-se7600h-us-1"
    )


def test_nothing_else_is_a_pv_device() -> None:
    assert pv_device_ref(f"{PANEL}_bess", PANEL) is None
    assert pv_device_ref(f"{PANEL}_evse_node_pv_1", PANEL) is None
    assert pv_device_ref(f"{PANEL}_adopted_pv", PANEL) is None
    assert pv_device_ref(f"{PANEL}_pv_", PANEL) is None
    assert pv_device_ref("other-panel_pv", PANEL) is None
    assert pv_device_ref(f"other-panel_pv_{SOLAR_CIRCUIT}", PANEL) is None


def test_an_inverter_card_reads_back_through_the_builder_of_its_identifier() -> None:
    """Every key the builder writes reads back whole: an opaque id, a circuit's old id and its new one.

    One spelling, at `util.pv_inverter_device_identifier`, so the card, the
    reader and an extension joining the card cannot drift apart.
    """
    for key in (SOLAR_CIRCUIT, "circuit-12", f"{PANEL}-0123456789abcdef-1-16-12", "a_b_c"):
        identifier = pv_inverter_device_identifier(PANEL, key)
        assert inverter_key_of_device_identifier(PANEL, identifier) == key
        assert pv_device_ref(identifier, PANEL) == PvDeviceRef(key)
        assert (
            extension_device_identifier(PANEL, ExtensionSubject(kind="pv", instance_key=key))
            == identifier
        )
    assert inverter_key_of_device_identifier(PANEL, f"{PANEL}_pv") is None
    assert (
        inverter_key_of_device_identifier(PANEL, pv_inverter_device_identifier(PANEL, "")) is None
    )


C: Final = SOLAR_CIRCUIT
C2: Final = SECOND_SOLAR_CIRCUIT
POWER: Final = {
    C: "sensor.span_panel_commissioned_pv_system_power",
    C2: "sensor.span_panel_garage_solar_power",
}
SITE: Final = "sensor.span_panel_pv_power"

UNREGISTERED: Final[Mapping[str, str]] = {}
"""No unit's own PV Power registered: each block falls back to its feeding circuit's Power."""


def _bound(
    key: str, *, legacy: str | None = None, withheld: frozenset[str] = frozenset()
) -> PvBinding:
    return PvBinding(
        "inverter", key, legacy, withheld, solar_link=False, inverter_links=frozenset()
    )


def _site(binding: PvBinding, snapshot: SpanPanelSnapshot) -> SolarTopology | None:
    return solar_topology(None, binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE)


def _no_inverter_published() -> SpanPanelSnapshot:
    """PV commissioned -- the capture publishes `power-flows/pv` -- with no inverter published."""
    tree = _unfed_tree()
    tree.pop(PV_DEVICE)
    snapshot = schema_one_snapshot(tree)
    assert has_pv(snapshot) and not snapshot.pv_inverters
    return snapshot


def test_one_bound_inverter_puts_its_circuit_on_the_site_tile() -> None:
    snapshot = schema_one_snapshot()
    site = _site(pv_binding_for(snapshot), snapshot)

    assert site == SolarTopology(
        role="site",
        vendor=snapshot.pv_inverters[C].vendor_name,
        model=snapshot.pv_inverters[C].model,
        feed_circuit_id=C,
        power_entity_id=POWER[C],
        site_power_entity_id=SITE,
    )


def test_each_other_inverter_gets_its_own_circuit() -> None:
    snapshot = schema_one_snapshot(pv_inverters_tree())
    binding = _bound(C, legacy=C)

    site = _site(binding, snapshot)
    second = solar_topology(C2, binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE)

    assert site is not None and site["power_entity_id"] == POWER[C]
    assert second == SolarTopology(
        role="inverter",
        vendor=snapshot.pv_inverters[C2].vendor_name,
        model=snapshot.pv_inverters[C2].model,
        feed_circuit_id=C2,
        power_entity_id=POWER[C2],
        site_power_entity_id=None,
    )
    assert solar_topology(C, binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE) is None


def test_a_fed_unit_s_block_names_its_own_pv_power_where_it_is_live() -> None:
    """The row on the unit's device that reads its feeding circuit, as the `battery` block names its own reading."""
    snapshot = schema_one_snapshot(pv_inverters_tree())
    serial = snapshot.serial_number
    live: Mapping[str, str] = {
        build_panel_unique_id(serial, PV_POWER_SENSOR.key): "sensor.span_panel_solar_pv_power",
        build_pv_inverter_unique_id(
            serial, C2, PV_INVERTER_POWER_SENSOR.key
        ): "sensor.span_panel_solar_inverter_pv_power",
    }
    bound = _bound(C, legacy=C)

    site = solar_topology(None, bound, snapshot, snapshot, POWER, live.get, SITE)
    second = solar_topology(C2, bound, snapshot, snapshot, POWER, live.get, SITE)
    unbound = solar_topology(
        None, pv_binding_for(snapshot), snapshot, snapshot, POWER, live.get, SITE
    )

    assert site is not None and site["power_entity_id"] == "sensor.span_panel_solar_pv_power"
    assert second is not None
    assert second["power_entity_id"] == "sensor.span_panel_solar_inverter_pv_power"
    assert unbound is not None and unbound["power_entity_id"] is None, "PV Power reads the flow"


def test_unbound_over_several_leaves_the_site_tile_on_the_site_total() -> None:
    snapshot = schema_one_snapshot(pv_inverters_tree())
    binding = pv_binding_for(snapshot)
    assert binding.mode == "unbound"

    site = _site(binding, snapshot)

    assert site is not None
    assert site["feed_circuit_id"] is None
    assert site["power_entity_id"] is None
    assert site["site_power_entity_id"] == SITE
    first = solar_topology(C, binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE)
    assert first is not None and first["power_entity_id"] == POWER[C]


def test_an_inverter_no_circuit_feeds_has_no_individual_reading() -> None:
    snapshot = schema_one_snapshot(
        _gateway_tree(
            ("panel-se7600h-us-1", "SE7600H-US", "11680"),
            ("panel-use7600h-us-2", "USE7600H-US", "11680"),
        )
    )
    binding = pv_binding_for(snapshot)

    site = _site(binding, snapshot)
    inverter = solar_topology(
        "panel-use7600h-us-2", binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE
    )

    assert site is not None and site["vendor"] == "SolarEdge" and site["model"] is None
    assert site["power_entity_id"] is None
    assert inverter is not None
    assert inverter["feed_circuit_id"] is None and inverter["power_entity_id"] is None
    assert inverter["model"] == "USE7600H-US"


def test_a_pending_record_leaves_no_block() -> None:
    """The bound circuit published without its source builds no Solar device, so neither it nor the withheld inverter has a block."""
    snapshot = schema_one_snapshot(_unfed_tree())
    binding = _bound(C, legacy=C, withheld=frozenset({PV_DEVICE}))

    assert _site(binding, snapshot) is None
    assert (
        solar_topology(PV_DEVICE, binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE)
        is None
    )


def test_a_bound_circuit_that_is_gone_leaves_no_block() -> None:
    """The Solar device is not built once its bound circuit has gone, so it has no block."""
    tree = schema_one_tree()
    tree[NEW_CIRCUIT] = tree.pop(SOLAR_CIRCUIT)
    snapshot = schema_one_snapshot(tree)

    assert _site(_bound(C, legacy=C), snapshot) is None


def test_a_bound_key_holding_a_card_leaves_the_site_tile_on_the_site_total() -> None:
    """A restored store: the bound inverter has its own tile, so the site tile must not draw its circuit too."""
    snapshot = schema_one_snapshot(pv_inverters_tree())
    binding = _bound(C, legacy=None)

    site = _site(binding, snapshot)
    own = solar_topology(C, binding, snapshot, snapshot, POWER, UNREGISTERED.get, SITE)

    assert site is not None and site["power_entity_id"] is None
    assert own is not None and own["power_entity_id"] == POWER[C]


def test_pv_commissioned_with_no_inverter_published_heads_the_site_tile_with_the_total() -> None:
    """The unbound Solar device exists while PV is commissioned, the flow alone included, so its block does too."""
    snapshot = _no_inverter_published()
    assert has_pv(snapshot)

    assert _site(pv_binding_for(snapshot), snapshot) == SolarTopology(
        role="site",
        vendor=None,
        model=None,
        feed_circuit_id=None,
        power_entity_id=None,
        site_power_entity_id=SITE,
    )


def test_a_pending_record_with_no_inverter_published_leaves_no_block() -> None:
    snapshot = _no_inverter_published()

    assert _site(_bound(C, legacy=C), snapshot) is None


def test_without_pv_there_is_no_block() -> None:
    snapshot = SpanPanelSnapshotFactory.create()
    assert not has_pv(snapshot)

    assert _site(pv_binding_for(snapshot), snapshot) is None
    assert (
        solar_topology(
            "anything", pv_binding_for(snapshot), snapshot, snapshot, POWER, UNREGISTERED.get, SITE
        )
        is None
    )


def _without_identity(tree: dict[str, dict[str, str]], *devices: str) -> dict[str, dict[str, str]]:
    """Return the tree with these PV devices' vendor and model not yet published."""
    for device in devices:
        tree[device].pop("info/vendor-name")
        tree[device].pop("info/model")
    return tree


def test_identity_is_read_live_and_structure_as_of_setup() -> None:
    """A vendor or model published after setup is not a capability change, so nothing reloads; the tile reads it as the sensors do."""
    setup = schema_one_snapshot(_without_identity(pv_inverters_tree(), FIRST_PV, SECOND_PV))
    live = schema_one_snapshot(pv_inverters_tree(unfed=True))
    binding = _bound(C, legacy=C)

    site = solar_topology(None, binding, setup, live, POWER, UNREGISTERED.get, SITE)
    second = solar_topology(C2, binding, setup, live, POWER, UNREGISTERED.get, SITE)

    assert setup.pv_inverters[C].vendor_name is None
    assert site is not None and second is not None
    assert (site["vendor"], site["model"]) == (
        live.pv_inverters[C].vendor_name,
        live.pv_inverters[C].model,
    )
    assert (second["vendor"], second["model"]) == ("Second Vendor", live.pv_inverters[C2].model)
    assert site["vendor"] is not None and second["model"] is not None
    assert solar_topology(UNFED_PV, binding, setup, live, POWER, UNREGISTERED.get, SITE) is None


def test_an_inverter_gone_from_the_live_snapshot_keeps_its_block_with_no_identity() -> None:
    """Structure is as of setup, so the block stays until the reload the departure causes; identity reads empty, as its sensors do."""
    setup = schema_one_snapshot(pv_inverters_tree())
    live = schema_one_snapshot(pv_inverters_tree(second=False))
    assert C2 in setup.pv_inverters and C2 not in live.pv_inverters

    second = solar_topology(C2, _bound(C, legacy=C), setup, live, POWER, UNREGISTERED.get, SITE)

    assert second == SolarTopology(
        role="inverter",
        vendor=None,
        model=None,
        feed_circuit_id=C2,
        power_entity_id=POWER[C2],
        site_power_entity_id=None,
    )
