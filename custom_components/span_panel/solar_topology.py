"""What the dashboard card draws for each solar inverter: its identity, and the reading that is its power.

Every inverter is represented alike. Its identity is on its device, and its
power is its own reading on that device: PV Power, which reads its feeding
circuit (`pv_binding.solar_card_power_unique_id`,
`pv_binding.inverter_card_power_unique_id`), as the `battery` block names the
battery's own reading. Where that row is not registered or is disabled, the
feeding circuit's own Power stands in; where no circuit feeds the inverter,
there is none. The Solar device is the bound inverter's device. PV Power Flow, the site's
total, is on the panel's device, and the Solar device's block names it so the
tile can show it. The card cannot tell which circuit feeds which inverter and
must not guess, so the topology command says so for each PV device, as an
*entity id*. An entity id rather than a circuit id, because the favorites view merges
several panels' topologies: it re-keys and filters their circuits but copies
their sub-devices verbatim, so an entity id survives the merge and a circuit id
does not.

Structure -- which devices carry a block, and each one's feeding circuit --
comes from the setup snapshot and the binding resolved from it, the same inputs
the PV devices were built from, so a block always describes the registered
device graph. A structural change reloads the entry, because every inverter key
is a capability token. Identity is read from the live snapshot, as the PV Vendor
and PV Product sensors read it: a vendor or model published after setup changes
no capability, so nothing reloads for it, and the tile would otherwise lag the
sensors beside it until something else did. The Solar device's block follows
`solar_card_reads_a_source`, the test that builds the device. A Solar device
left from an earlier setup whose bound source is gone gets none.

On SPAN a hybrid's PV is an ordinary `pv` child of the panel: circuit-fed when
in-panel, identity-only when upstream, like span#269's inverters.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from .pv_binding import (
    inverter_card_power_unique_id,
    solar_card_power_unique_id,
    solar_card_reads_a_source,
    solar_card_source,
)
from .util import EMPTY_PV

if TYPE_CHECKING:
    from span_panel_api import SpanPanelSnapshot

    from .pv_binding import PvBinding

type SolarRole = Literal["site", "inverter"]


class SolarTopology(TypedDict):
    """The `solar` block on one PV sub-device in `span_panel/panel_topology`."""

    role: SolarRole
    vendor: str | None
    """As published. `None` where nothing is, unlike the registry's "Unknown" placeholder."""
    model: str | None
    feed_circuit_id: str | None
    power_entity_id: str | None
    """The inverter's own power reading: its PV Power, which reads its feeding circuit, else that circuit's Power; `None` where no circuit feeds it."""
    site_power_entity_id: str | None
    """PV Power Flow, the site's total, on the panel's device; on the Solar device's block only."""
    identity: NotRequired[Literal["role"]]
    """`role` where the source is a circuit whose role is solar and no inverter is published behind it.

    Absent for an inverter, so a block that describes one is exactly what it was.
    """


def solar_topology(
    inverter_key: str | None,
    binding: PvBinding,
    setup: SpanPanelSnapshot,
    live: SpanPanelSnapshot,
    circuit_power: Mapping[str, str],
    entity_id_of: Callable[[str], str | None],
    site_power_entity_id: str | None,
) -> SolarTopology | None:
    """Return the block for the Solar device (`inverter_key` None) or one inverter's own device, or None.

    None where there is nothing to describe: no Solar device built at `setup`
    (`solar_card_reads_a_source`); or an inverter that was not published at `setup` or has no
    card of its own. Identity is read from `live`, where an inverter that has
    left reads as `EMPTY_PV`, as its sensors do. `entity_id_of` answers the
    entity id of a live sensor of this entry by its unique id, or None.
    """
    if inverter_key is None:
        return _site(binding, setup, live, circuit_power, entity_id_of, site_power_entity_id)
    inverter = setup.pv_inverters.get(inverter_key)
    if inverter is None or not binding.has_own_card(inverter_key):
        return None
    identity = live.pv_inverters.get(inverter_key, EMPTY_PV)
    feed = inverter.feed_circuit_id
    own = inverter_card_power_unique_id(setup.serial_number, inverter_key, inverter)
    return SolarTopology(
        role="inverter",
        vendor=identity.vendor_name,
        model=identity.model,
        feed_circuit_id=feed,
        power_entity_id=_power(own, feed, circuit_power, entity_id_of),
        site_power_entity_id=None,
    )


def _site(
    binding: PvBinding,
    setup: SpanPanelSnapshot,
    live: SpanPanelSnapshot,
    circuit_power: Mapping[str, str],
    entity_id_of: Callable[[str], str | None],
    site_power_entity_id: str | None,
) -> SolarTopology | None:
    """Return the Solar device's block, while the device is built.

    Its circuit is the one the Solar card's PV Power reads
    (`pv_binding.solar_card_feed`): the circuit feeding the source the Solar
    device describes (`pv_binding.solar_card_source`), which has no tile of its
    own. A source is keyed as `solar_sources` keys it, so an inverter's is its
    feeding circuit, None for an upstream inverter, and a circuit whose role is
    solar is its own.
    """
    if not solar_card_reads_a_source(binding, setup):
        return None
    source = binding.source(live)
    described = solar_card_source(binding, setup)
    feed = None if described is None else described.feed_circuit_id
    own = solar_card_power_unique_id(setup.serial_number, binding, setup)
    block = SolarTopology(
        role="site",
        vendor=source.vendor_name,
        model=source.model,
        feed_circuit_id=feed,
        power_entity_id=_power(own, feed, circuit_power, entity_id_of),
        site_power_entity_id=site_power_entity_id,
    )
    if described is not None and described.inverter is None:
        # eBus connection/feeds-role SOLAR: no vendor or model to show.
        block["identity"] = "role"
    return block


def _power(
    own: str | None,
    feed: str | None,
    circuit_power: Mapping[str, str],
    entity_id_of: Callable[[str], str | None],
) -> str | None:
    """Return the unit's own PV Power where it is live, else its feeding circuit's Power, else None."""
    if own is not None and (entity_id := entity_id_of(own)) is not None:
        return entity_id
    return circuit_power.get(feed) if feed is not None else None
