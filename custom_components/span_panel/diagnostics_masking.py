"""What the diagnostics download shows in place of circuit names and the panel's serial number.

A download is posted where anyone reads it. A circuit's name is its owner's
text, often a person's, and the serial number identifies the panel. The
library masks both in the device tree; this module masks them in everything
else, with the labels the tree uses, so the two still read together.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import re
from typing import Final

from homeassistant.util import slugify
from span_panel_api import SpanPanelSnapshot
from span_panel_api.models import device_id_order

from .helpers import outside_meter_label

MASKED: Final = "masked"
MASKED_SERIAL: Final = "masked-panel"
"""What the panel's serial number reads as, the library's placeholder for the panel."""

SPAN_ASSIGNED_NAMES: Final = frozenset({"Commissioned PV System", "Commissioned Backup System"})
"""Circuit names SPAN's commissioning assigns: they say what a circuit is, and nothing about its owner."""

_ENTITY_ID_WORDS: Final = frozenset(
    "battery breaker charger circuit consumed current drive energy ev exported imported inverter net"
    " panel power priority produced pv rating relay solar space span status without".split()
)
"""The words this integration's own circuit and card entity ids are made of."""

_CIRCUIT_ID_SHAPE: Final = re.compile(
    r"_(?:[0-9a-f]{32}|circuit-[0-9]+|[^_]*-[0-9]+-[0-9]+-[0-9]+)(?:_|$)"
)
"""The circuit ids panels have published, inside a unique id.

Used only to mask. A row left by a circuit the panel no longer reports names no
circuit the snapshot holds, and its entity id still carries that circuit's name.
"""


def circuit_labels(snapshot: SpanPanelSnapshot) -> dict[str, str]:
    """Return what each circuit is shown as: the breaker spaces it occupies, `Circuit 14-16`.

    The library's rule for the masked device tree (`tree_export.circuit_labels`):
    circuits sharing their spaces are numbered in the natural order of their
    ids, and one with no space is `Circuit without a space`. Kept as published
    are an empty name and one SPAN assigns. A meter outside the panel keeps the
    label its device has, which is built from its id.
    """
    spaces_labels = {
        circuit_id: f"Circuit {'-'.join(str(space) for space in sorted(set(circuit.tabs)))}"
        if circuit.tabs
        else "Circuit without a space"
        for circuit_id, circuit in sorted(
            snapshot.circuits.items(), key=lambda item: device_id_order(item[0])
        )
    }
    sharing = Counter(spaces_labels.values())
    numbers: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for circuit_id, label in spaces_labels.items():
        circuit = snapshot.circuits[circuit_id]
        numbers[label] += 1
        if circuit.measures_outside_panel:
            labels[circuit_id] = outside_meter_label(circuit_id)
        elif not circuit.name or circuit.name in SPAN_ASSIGNED_NAMES:
            labels[circuit_id] = circuit.name
        elif sharing[label] > 1:
            labels[circuit_id] = f"{label} ({numbers[label]})"
        else:
            labels[circuit_id] = label
    return labels


def has_circuit_id_shape(unique_id: str) -> bool:
    """Whether a unique id looks to name a circuit, for a row whose circuit the snapshot no longer holds."""
    return _CIRCUIT_ID_SHAPE.search(unique_id) is not None


def replace_names(entity_id: str, names: Mapping[str, str]) -> str:
    """Return the entity id with each name, as Home Assistant spells it in an id, replaced by its label.

    Longest first, so a name that contains another is replaced as itself, and
    whole words only.
    """
    domain, _, object_id = entity_id.partition(".")
    slugs = {slugify(name): slugify(label) for name, label in names.items() if name.strip()}
    if slugs:
        pattern = "|".join(re.escape(slug) for slug in sorted(slugs, key=len, reverse=True))
        object_id = re.sub(
            rf"(?<![^_])(?:{pattern})(?![^_])", lambda match: slugs[match.group()], object_id
        )
    return f"{domain}.{object_id}"


def mask_circuit_entity_id(entity_id: str, names: Mapping[str, str], panel_name: str) -> str:
    """Return a circuit entity's id with its circuit's name as its label, and any other owner's text as `masked`.

    An id can hold more than the circuit's present name: an area, a name the
    circuit had before, or whatever the user typed. So what is kept is what is
    known to be safe, the label, the panel's name, the words this integration
    writes and numbers, and each run of other words becomes `masked`. The row's
    unique id still says which entity it is.
    """
    domain, _, object_id = replace_names(entity_id, names).partition(".")
    kept = _ENTITY_ID_WORDS | {
        word for text in (panel_name, *names.values()) for word in slugify(text).split("_")
    }
    words: list[str] = []
    for word in object_id.split("_"):
        shown = word if word in kept or word.isdecimal() else MASKED
        if shown != MASKED or words[-1:] != [MASKED]:
            words.append(shown)
    return f"{domain}.{'_'.join(words)}"


def without_serial(payload: Mapping[str, object], serial: str | None) -> dict[str, object]:
    """Return the payload with the panel's serial replaced wherever a string or key holds it.

    By value and not by key, because the serial is inside other identifiers:
    every unique id, the broker's host name and, on release 202645, each circuit
    id. Letter case is ignored, since some unique ids lower-case it, and it is
    found as an entity id spells it too.
    """
    if not serial:
        return dict(payload)
    masks = {serial.casefold(): MASKED_SERIAL, slugify(serial): slugify(MASKED_SERIAL)}
    pattern = re.compile("|".join(re.escape(text) for text in masks if text), re.IGNORECASE)
    return {
        str(_swept(key, pattern, masks)): _swept(item, pattern, masks)
        for key, item in payload.items()
    }


def _swept(value: object, pattern: re.Pattern[str], masks: Mapping[str, str]) -> object:
    if isinstance(value, str):
        return pattern.sub(lambda match: masks[match.group().casefold()], value)
    if isinstance(value, Mapping):
        return {
            _swept(key, pattern, masks): _swept(item, pattern, masks) for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(_swept(item, pattern, masks) for item in value)
    if isinstance(value, list | set | frozenset):
        return [_swept(item, pattern, masks) for item in value]
    return value
