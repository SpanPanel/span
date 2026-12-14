"""The release 1 solar entities, moved onto the circuit the Solar card reads, once, at setup.

Release 1 summed two panel tabs into four virtual solar sensors. The v3 -> v4
config migration cannot say which circuit those tabs became, because only the
panel can, so it latches `SOLAR_MIGRATION_PENDING` in the entry's data and the
first setup that sees the panel moves the four rows' unique ids onto that
circuit's sensors. Their entity ids, history and statistics carry over.

**Which circuit.** The one the PV binding is bound to, where it names a circuit
in the snapshot; else the feeding circuit of the one inverter a circuit feeds.
Circuit typing chooses nothing. A circuit is typed `pv` when it feeds an
inverter, so one inverter fed by two circuits types both, and the rule that
read typing refused to move anything there. Only inverters a circuit feeds
count, because release 1 summed tabs: an inverter no circuit feeds sits
upstream of the panel and was never what those sensors measured.

Where no circuit is chosen:

- no inverter is fed by a circuit, so the rows have nothing to become and are
  removed, and the flag is cleared;
- several are, and nothing is bound, so nothing says which the tabs were: the
  rows stay, and the flag stays latched, so each later setup tries again.

**A circuit whose sensors are already registered.** An entry latched under an
earlier release, which refused it, has had its platforms register the fed
circuits' sensors since, and its binding often names one of those circuits.
The registry refuses to give a row a unique id another row holds, so nothing
moves where any row's target is taken: the rows stay, and the flag is cleared,
because those sensors will not go away and no later setup could move the rows
either. Two rows that would become the same sensor are treated the same way,
because moving the first would leave the second refused.

**What the user is told.** Where the rows stay, a notice says what happened
and that nothing needs doing: the old entities keep their history, and the
circuits' own sensors carry the readings. It is translated
(`notifications/*.json`) and durable (`notices`), and raised once per case
(`notices.async_raise_on_change`), so a setup that tries again with the flag
latched does not put a dismissed notice back.

**When.** In setup, after the binding is resolved and before the platforms are
forwarded, so the platforms build the circuit's sensors on the moved rows. Run
after them, the circuit's sensors would already hold the unique ids the rows
are moved to, and the registry refuses the move. Nothing is reloaded: the
setup that moved the rows is the one that builds their entities.

**For as long as `migrations.py` keeps its v3 -> v4 step,** and reviewed with
it. Nothing else sets the flag.
"""

from __future__ import annotations

from collections import Counter
import logging
from typing import TYPE_CHECKING, Final, Literal

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import SOLAR_MIGRATION_PENDING
from .entry_reloads import async_update_entry_data_applied
from .id_builder import build_circuit_unique_id
from .naming import panel_label
from .notices import async_raise_on_change, read_translations

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from span_panel_api import SpanPanelSnapshot

    from .pv_binding import PvBinding

_LOGGER = logging.getLogger(__name__)

_SOLAR_SUFFIX_TO_DESCRIPTION_KEY: Final[dict[str, str]] = {
    "_solar_current_power": "instantPowerW",
    "_solar_produced_energy": "producedEnergyWh",
    "_solar_consumed_energy": "consumedEnergyWh",
    "_solar_net_energy": "netEnergyWh",
}
"""Each release 1 solar row's unique-id suffix, and the circuit sensor it becomes."""

_NOTICE: Final = "solar_migration"
"""The notice's id, and its section in `notifications/*.json`."""

type _NoticeCase = Literal["circuit_taken", "several_inverters"]
"""Why the rows stay: each is a message of the notice, and what it was raised for."""

_NOTICE_FALLBACK: Final[dict[str, str]] = {
    "title": "{panel}: solar entities from an earlier version left as they were",
    "circuit_taken": (
        "The solar entities an earlier version of this integration created for {panel} could "
        "not be moved onto your solar circuit's sensors, because that circuit already has "
        "sensors of its own, which carry its readings. The old solar entities stay as they "
        "were, with their history. Nothing needs doing."
    ),
    "several_inverters": (
        "The solar entities an earlier version of this integration created for {panel} were "
        "not moved onto a circuit's sensors, because several circuits feed solar inverters and "
        "nothing says which one those entities measured. The old solar entities stay as they "
        "were, with their history, and each circuit's own sensors carry its readings. Nothing "
        "needs doing: the integration tries again each time it starts."
    ),
}
"""English text for the notice, used when a translation cannot be read, as `extension._OVERFLOW_FALLBACK` is."""


def v1_solar_circuit(snapshot: SpanPanelSnapshot, pv_binding: PvBinding) -> str | None:
    """Return the circuit release 1's solar rows become, or None where nothing names one.

    The bound circuit where it is one of the snapshot's circuits, else the
    feeding circuit of the one inverter a circuit feeds.
    """
    bound = pv_binding.bound_key
    if bound is not None and bound in snapshot.circuits:
        return bound
    fed = _fed_inverter_circuits(snapshot)
    return fed[0] if len(fed) == 1 else None


def _fed_inverter_circuits(snapshot: SpanPanelSnapshot) -> list[str]:
    """Return the feeding circuit of every published inverter a circuit feeds."""
    return [
        inverter.feed_circuit_id
        for inverter in snapshot.pv_inverters.values()
        if inverter.feed_circuit_id is not None
    ]


async def async_migrate_v1_solar_entities(
    hass: HomeAssistant, entry: ConfigEntry, snapshot: SpanPanelSnapshot, pv_binding: PvBinding
) -> None:
    """Move release 1's solar rows onto their circuit, while the entry's flag is latched.

    Called by `async_setup_entry` with the setup snapshot and the binding
    resolved from it, before the platforms are forwarded. A coroutine only to
    read the notice's translation off disk.
    """
    if not entry.data.get(SOLAR_MIGRATION_PENDING, False):
        return
    circuit_id = v1_solar_circuit(snapshot, pv_binding)
    if circuit_id is not None:
        moves = _moves(hass, entry, snapshot.serial_number, circuit_id)
        taken = _taken(hass, moves)
        if taken:
            _LOGGER.warning(
                "Circuit %s already has the solar entities' unique IDs (%s); the release 1 "
                "solar entities stay as they are",
                circuit_id,
                ", ".join(taken),
            )
            await _async_notify(hass, entry, "circuit_taken")
            _clear_flag(hass, entry)
            return
        _move_rows(hass, moves, circuit_id)
        _clear_flag(hass, entry)
        return
    fed = _fed_inverter_circuits(snapshot)
    if not fed:
        _LOGGER.info("No inverter is fed by a circuit — removing stale solar entities")
        _remove_rows(hass, entry)
        _clear_flag(hass, entry)
        return
    _LOGGER.warning(
        "Found %d inverters fed by circuits and none bound; the release 1 solar entities "
        "stay as they are until a setup can tell which circuit they measured",
        len(fed),
    )
    await _async_notify(hass, entry, "several_inverters")


async def _async_notify(hass: HomeAssistant, entry: ConfigEntry, case: _NoticeCase) -> None:
    """Say why the rows stay and that nothing needs doing, once per case."""
    text = await hass.async_add_executor_job(read_translations, hass.config.language, _NOTICE)
    panel = panel_label(hass, entry)
    async_raise_on_change(
        hass,
        entry,
        _NOTICE,
        title=(text.get("title") or _NOTICE_FALLBACK["title"]).format(panel=panel),
        message=(text.get(case) or _NOTICE_FALLBACK[case]).format(panel=panel),
        fingerprint=case,
    )


def _v1_rows(hass: HomeAssistant, entry: ConfigEntry) -> list[tuple[er.RegistryEntry, str]]:
    """Return every release 1 solar row of this entry, with the description key of the circuit sensor it becomes."""
    rows: list[tuple[er.RegistryEntry, str]] = []
    for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        for suffix, description_key in _SOLAR_SUFFIX_TO_DESCRIPTION_KEY.items():
            if row.unique_id.endswith(suffix):
                rows.append((row, description_key))
                break
    return rows


def _moves(
    hass: HomeAssistant, entry: ConfigEntry, serial: str, circuit_id: str
) -> list[tuple[er.RegistryEntry, str]]:
    """Return each row with the unique id of the circuit sensor it becomes."""
    return [
        (row, build_circuit_unique_id(serial, circuit_id, description_key))
        for row, description_key in _v1_rows(hass, entry)
    ]


def _taken(hass: HomeAssistant, moves: list[tuple[er.RegistryEntry, str]]) -> list[str]:
    """Return the target unique ids that cannot be given, in the order of the moves.

    A target another row already holds, in any entry, and a target two rows
    would move to: moving the first would leave the second refused.
    """
    registry = er.async_get(hass)
    counts = Counter((row.domain, row.platform, new_unique_id) for row, new_unique_id in moves)
    return [
        new_unique_id
        for row, new_unique_id in moves
        if counts[(row.domain, row.platform, new_unique_id)] > 1
        or registry.async_get_entity_id(row.domain, row.platform, new_unique_id) is not None
    ]


def _move_rows(
    hass: HomeAssistant, moves: list[tuple[er.RegistryEntry, str]], circuit_id: str
) -> None:
    """Rewrite each row's unique id in place to its circuit sensor's, keeping its entity id."""
    _LOGGER.info("Migrating solar entity unique IDs onto circuit %s", circuit_id)
    registry = er.async_get(hass)
    for row, new_unique_id in moves:
        _LOGGER.info(
            "Migrating solar entity: %s → %s (entity_id=%s)",
            row.unique_id,
            new_unique_id,
            row.entity_id,
        )
        registry.async_update_entity(row.entity_id, new_unique_id=new_unique_id)
    _LOGGER.info("Solar migration complete: %d entities migrated", len(moves))


def _remove_rows(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the rows, which have no circuit to become."""
    registry = er.async_get(hass)
    for row, _description_key in _v1_rows(hass, entry):
        _LOGGER.info("Removing stale solar entity: %s (unique_id=%s)", row.entity_id, row.unique_id)
        registry.async_remove(row.entity_id)


def _clear_flag(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear the flag, as part of what this setup applies, so the entry's listener asks for no reload."""
    updated_data = dict(entry.data)
    updated_data.pop(SOLAR_MIGRATION_PENDING, None)
    async_update_entry_data_applied(hass, entry, updated_data)
