"""What the dashboard card draws for the battery card: the battery's own power, and the site's battery flow.

Battery Power Flow is the panel's own reading of the battery flow, the site's
total, on the panel's device. The card's tile shows it beside the battery's
own reading, as the Solar tile shows PV Power Flow beside the inverter's, so
the topology command names both on the battery card's record, as entity ids,
in a `battery` block that mirrors the Solar device's `solar` block:
`power_entity_id` for the battery's own reading, which the tile heads with,
and `site_power_entity_id` for the site's. Entity ids rather than keys,
because the favorites view copies sub-devices verbatim from several panels'
topologies, and an entity id survives that.

The battery's own reading is the card row that reads the battery alone
(`bess_binding.battery_card_power_unique_id`): Meter Power where the battery
values its own meter, else Battery Power where it reads the circuit that feeds
the battery, else none, as the card's only power row then reads the site's
flow. Named rather than left to the card to pick by name or suffix, which
cannot tell those apart.

Structure comes from the setup snapshot and the binding resolved from it, the
inputs the battery card was built from: the block is there exactly while the
card is built (`battery_card_reads_a_battery`). A battery card left from an
earlier setup whose battery is gone gets none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from .bess_binding import battery_card_power_unique_id, battery_card_reads_a_battery

if TYPE_CHECKING:
    from collections.abc import Callable

    from span_panel_api import SpanPanelSnapshot

    from .bess_binding import BessBinding


class BatteryTopology(TypedDict):
    """The `battery` block on the battery card's record in `span_panel/panel_topology`."""

    power_entity_id: str | None
    """The battery's own power: Meter Power, else Battery Power read from its feeding circuit; `None` where the card has neither, or it is not registered or is disabled."""

    site_power_entity_id: str | None
    """Battery Power Flow, the site's battery flow, on the panel's device; `None` where it is not registered."""


def battery_topology(
    binding: BessBinding,
    setup: SpanPanelSnapshot,
    entity_id_of: Callable[[str], str | None],
    site_power_entity_id: str | None,
) -> BatteryTopology | None:
    """Return the block for the battery card, or None where the card is not built at `setup`.

    `entity_id_of` answers the entity id of a live sensor of this entry by its
    unique id, or None where it is not registered or is disabled.
    """
    if not battery_card_reads_a_battery(binding, setup):
        return None
    power = battery_card_power_unique_id(setup.serial_number, binding, setup)
    return BatteryTopology(
        power_entity_id=None if power is None else entity_id_of(power),
        site_power_entity_id=site_power_entity_id,
    )
