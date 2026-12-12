"""The text of a notice that lists what a setup changed: its lists, and the names in them.

A notice of this kind lists every line however many there are, because it is
the only record of what a name or an area was. Its lists reach the description
as placeholders already formatted as markdown, and the lines are kept in the
issue's data, which a later run adds to (`lines_kept`).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr, issue_registry as ir

from .runtime import SpanPanelConfigEntry, loaded_runtime_data
from .util import device_display_name

NOTHING_LISTED: Final = "—"
"""What stands in for a list with nothing in it, or for no area."""


def area_name(areas: ar.AreaRegistry, area_id: str | None) -> str:
    """Return an area's name, its id where the area is not in the registry, or a dash for no area."""
    if area_id is None:
        return NOTHING_LISTED
    area = areas.async_get_area(area_id)
    return area.name if area is not None else area_id


def markdown_list(lines: Iterable[str]) -> str:
    """Format lines as a markdown list, or a dash for none."""
    return "\n".join(f"- {line}" for line in lines) or NOTHING_LISTED


def one_line(text: str) -> str:
    """Return text on one line, which is what a list item and a kept line each are."""
    return " ".join(text.splitlines())


def distinct(lines: Iterable[str]) -> list[str]:
    """Return the lines without repeats, each where it first appears."""
    seen: set[str] = set()
    kept: list[str] = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            kept.append(line)
    return kept


def lines_kept(issue: ir.IssueEntry | None, listed: str) -> list[str]:
    """Return the lines an earlier notice kept for one of its lists, or none."""
    if issue is None or issue.data is None:
        return []
    kept = issue.data.get(listed)
    return kept.split("\n") if isinstance(kept, str) and kept else []


def panel_name(hass: HomeAssistant, entry: SpanPanelConfigEntry) -> str:
    """Return the name the user knows the panel's device by, or failing that the entry's title."""
    runtime_data = loaded_runtime_data(entry)
    if runtime_data is not None:
        device = dr.async_get(hass).async_get(runtime_data.panel_device_id)
        if device is not None and (name := device_display_name(device)):
            return name
    return entry.title
