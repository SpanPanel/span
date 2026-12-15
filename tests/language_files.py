"""The integration's language files, read as their strings by key path, and the placeholders each string names."""

from __future__ import annotations

import json
from pathlib import Path
from string import Formatter
from typing import Final

COMPONENT: Final = Path(__file__).resolve().parent.parent / "custom_components" / "span_panel"

TRANSLATED: Final = ("es", "fr", "ja", "pt")
"""Every language shipped beside English."""


def texts(path: Path) -> dict[tuple[str, ...], str]:
    """Return every string in a language file by its key path."""
    return _leaves(json.loads(path.read_text(encoding="utf-8")))


def _leaves(node: object, location: tuple[str, ...] = ()) -> dict[tuple[str, ...], str]:
    if isinstance(node, str):
        return {location: node}
    assert isinstance(node, dict), location
    return {
        path: text
        for key, child in node.items()
        for path, text in _leaves(child, (*location, str(key))).items()
    }


def placeholders(text: str) -> list[str]:
    """Return the placeholders a string names, one entry for each use, sorted."""
    return sorted(name for _, name, _, _ in Formatter().parse(text) if name is not None)
