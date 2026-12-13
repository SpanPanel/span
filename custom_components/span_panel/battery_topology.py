"""What the dashboard card draws for the battery card: the site's battery flow, which is on the panel's device.

Battery Power Flow is the panel's own reading of the battery flow, the site's
total, on the panel's device. The card's tile shows it beside the battery's
own reading, as the Solar tile shows PV Power Flow, so the topology command
names it on the battery card's record, as an entity id, in a `battery` block
that mirrors the Solar device's `solar` block and its `site_power_entity_id`.
An entity id rather than a key, because the favorites view copies sub-devices
verbatim from several panels' topologies, and an entity id survives that.

Structure comes from the setup snapshot and the binding resolved from it, the
inputs the battery card was built from: the block is there exactly while the
card is built (`battery_card_reads_a_battery`). A battery card left from an
earlier setup whose battery is gone gets none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from .bess_binding import battery_card_reads_a_battery

if TYPE_CHECKING:
    from span_panel_api import SpanPanelSnapshot

    from .bess_binding import BessBinding


class BatteryTopology(TypedDict):
    """The `battery` block on the battery card's record in `span_panel/panel_topology`."""

    site_power_entity_id: str | None
    """Battery Power Flow, the site's battery flow, on the panel's device; `None` where it is not registered."""


def battery_topology(
    binding: BessBinding, setup: SpanPanelSnapshot, site_power_entity_id: str | None
) -> BatteryTopology | None:
    """Return the block for the battery card, or None where the card is not built at `setup`."""
    if not battery_card_reads_a_battery(binding, setup):
        return None
    return BatteryTopology(site_power_entity_id=site_power_entity_id)
