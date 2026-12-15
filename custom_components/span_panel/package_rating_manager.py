"""Package ratings copied from the SPAN app for one panel, and the notices their removal raises.

`package_ratings` is the rule: whether an entry applies, and why one is removed.
This module is what holds the entries and acts on that rule. It stores them per
config entry, reconciles them against each complete snapshot, fires an event for
every change so a card can re-read its ratings, and keeps one notice per panel
listing the removals the user has not yet seen.

Nothing here decides whether an entry applies. Every comparison is a call into
`package_ratings`, so every reader of a rating agrees.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
import logging
from typing import TYPE_CHECKING, Final, TypedDict

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.storage import Store
from span_panel_api import FieldMetadata, SpanPanelSnapshot

from . import notices
from .const import DOMAIN, EVENT_PACKAGE_RATINGS_CHANGED
from .device_id_migration import rekeyed
from .helpers import construct_circuit_label
from .naming import panel_label
from .package_ratings import (
    ChangeReason,
    Declaration,
    JudgedState,
    MonitoringRating,
    PackageRatings,
    RatingChange,
    Refused,
    StoredPackage,
    admit,
    is_change_reason,
    mains_limit_a,
    panel_describes_breakers,
    reconcile as reconcile_packages,
    resolve as resolve_rating,
    service_rating_declaration,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_STORAGE_VERSION: Final = 1
_STORAGE_MINOR_VERSION: Final = 2
"""Minor version 2 writes each entry's `spaces` beside its `space`.

No migration is defined. Where the major version matches, HA's `Store` then
hands over the data as stored, whichever minor version wrote it, and the
loader reads a row without `spaces` as one space. A new major version would
instead make 2.3.0b1 fail setup after a rollback: its store, version 1 with no
migration, cannot read a higher major version.
"""
_STORAGE_KEY_PREFIX: Final = "span_panel_package_ratings"

_NOTICE_ID: Final = "package_ratings_changed"

_NOTICE_FALLBACK: Final[dict[str, str]] = {
    "title": "{panel}: ratings copied from the SPAN app removed",
    "intro": (
        "{panel} changed something that ratings you copied from the SPAN app depend on, so "
        "those ratings were removed. To review a circuit, open it in the Span Panel dashboard: "
        "the ratings are in the circuit's **Monitoring** section, shown while monitoring is on "
        "for that circuit."
    ),
}
"""The notice's English title and opening, used when a translation cannot be read, as `extension._OVERFLOW_FALLBACK` is."""

type FieldMetadataSource = Callable[[], Mapping[str, FieldMetadata] | None]
"""Reads the adapter's field metadata: the client's `field_metadata`, read on demand."""


class _StoredPackageRow(TypedDict):
    """One entry as written to disk.

    `spaces` are the spaces it was copied for, in order of space. `space`, the
    first of them, is all a row of minor version 1 says of its spaces, and every
    row keeps it: 2.3.0b1 reads only `space`, so after a rollback it still loads
    the store, and removes a two-space entry as one whose spaces changed,
    telling the user.
    """

    package_ratings_a: list[int]
    space: int
    spaces: list[int]
    label: str


class _StoredChangeRow(TypedDict):
    circuit_id: str
    label: str
    reason: ChangeReason
    package_ratings_a: list[int]
    panel_after_a: float | None
    service_a: float | None


class StoredPackages(TypedDict):
    """What is written to disk for one panel."""

    packages: dict[str, _StoredPackageRow]
    unacknowledged: dict[str, _StoredChangeRow]


class PackageDiagnosticsRow(TypedDict):
    """One stored entry, as the diagnostics download shows it.

    `spaces` are the spaces it was copied for, in order of space. `state` is
    what the rule makes of it against the current snapshot: it `applies`; it is
    `pending`, kept while a declared panel or service rating, or the circuit's
    space, has not arrived, or while the service rating's declaration is not
    known; or it is `averaged_legs`, kept across two spaces and never applied,
    since the panel reports the average of the circuit's two legs. It is None
    where the rule would remove the entry, which only a snapshot not yet
    reconciled can show: the reconcile removes it.
    """

    label: str
    package_ratings_a: list[int]
    spaces: list[int]
    state: JudgedState | None


class PackageRatingsDiagnostics(TypedDict):
    """The diagnostics download's `package_ratings` row, keyed by wire circuit id."""

    panel_describes_breakers: bool
    service_rating_declaration: Declaration
    packages: dict[str, PackageDiagnosticsRow]
    unacknowledged: dict[str, _StoredChangeRow]


def _integer(value: object) -> int | None:
    """Return a JSON integer; None for anything else, a bool included."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(value: object) -> float | None:
    """Return a JSON number as a float; None for anything else, a bool included."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _optional_number(row: Mapping[object, object], key: str) -> tuple[bool, float | None]:
    """Read a number that may be null: whether the row holds one as written, and its value."""
    raw = row.get(key)
    value = _number(raw)
    return (value is not None) == (raw is not None), value


def _package(value: object) -> PackageRatings | None:
    """Read a package's two ratings, each a whole number of at least 1, or None where it is not that."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    first, other = _integer(value[0]), _integer(value[1])
    if first is None or other is None or first < 1 or other < 1:
        return None
    return (first, other)


def _space(value: object) -> int | None:
    """Read a breaker space, a whole number of at least 1, or None where it is not that."""
    space = _integer(value)
    return space if space is not None and space >= 1 else None


def _spaces(value: object) -> tuple[int, ...] | None:
    """Read a package's one or two different spaces, in order of space, or None where it is not that."""
    if not isinstance(value, list) or len(value) not in (1, 2):
        return None
    spaces: list[int] = []
    for item in value:
        space = _space(item)
        if space is None or space in spaces:
            return None
        spaces.append(space)
    return tuple(sorted(spaces))


def _load_package(row: object) -> StoredPackage | None:
    """Read one entry off disk, or None where the row is not what was written.

    Its spaces are `spaces`, and otherwise the `space` every row keeps: a row of
    minor version 1, written before a package could span two spaces, has only
    that, and one whose `spaces` is not what was written still has its first.
    """
    if not isinstance(row, dict):
        return None
    ratings = _package(row.get("package_ratings_a"))
    spaces = _spaces(row.get("spaces"))
    if spaces is None:
        space = _space(row.get("space"))
        spaces = None if space is None else (space,)
    label: object = row.get("label")
    if ratings is None or spaces is None or not isinstance(label, str):
        return None
    return StoredPackage(ratings, spaces, label)


def _load_packages(stored: object) -> dict[str, StoredPackage]:
    """Read the entries off disk, dropping any row that is not what was written."""
    rows = stored.get("packages") if isinstance(stored, dict) else None
    if not isinstance(rows, dict):
        return {}
    kept: dict[str, StoredPackage] = {}
    for circuit_id, row in rows.items():
        package = _load_package(row)
        if package is None:
            _LOGGER.warning("Dropping malformed package ratings for %s", circuit_id)
        else:
            kept[str(circuit_id)] = package
    return kept


def _load_change(circuit_id: str, row: object) -> RatingChange | None:
    """Read one removal off disk, or None where the row is not what was written."""
    if not isinstance(row, dict):
        return None
    reason: object = row.get("reason")
    ratings = _package(row.get("package_ratings_a"))
    label: object = row.get("label")
    after_ok, after = _optional_number(row, "panel_after_a")
    service_ok, service = _optional_number(row, "service_a")
    if not is_change_reason(reason) or ratings is None or not isinstance(label, str):
        return None
    if not after_ok or not service_ok:
        return None
    return RatingChange(circuit_id, label, reason, ratings, after, service)


def _load_unacknowledged(stored: object) -> dict[str, RatingChange]:
    """Read the removals the user has not yet seen, dropping any row that is not what was written."""
    rows = stored.get("unacknowledged") if isinstance(stored, dict) else None
    if not isinstance(rows, dict):
        return {}
    kept: dict[str, RatingChange] = {}
    for circuit_id, row in rows.items():
        change = _load_change(str(circuit_id), row)
        if change is None:
            _LOGGER.warning("Dropping a malformed package ratings removal for %s", circuit_id)
        else:
            kept[str(circuit_id)] = change
    return kept


def _figure(value: float | None) -> str:
    """Print a rating as the notice does: 20, not 20.0."""
    return "" if value is None else f"{value:g}"


def _package_text(ratings: PackageRatings) -> str:
    """Print a package as the SPAN app shows it, without its unit: 20-30."""
    return "-".join(str(rating) for rating in ratings)


class PackageRatingManager:
    """Holds one panel's package ratings and tells the user when the rule removes them."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the manager with nothing stored and no first reconcile run."""
        self._hass = hass
        self._entry = entry
        self._packages: dict[str, StoredPackage] = {}
        # What each entry was at the last reconcile or set, so a change to it,
        # as well as a removal, is announced on the bus.
        self._states: dict[str, JudgedState] = {}
        self._unacknowledged: dict[str, RatingChange] = {}
        self._service: Declaration = "unknown"
        self._begun = False
        self._announce_pending = False
        self._store = _store_for(hass, entry)

    async def async_load(self) -> None:
        """Load the entries and the unacknowledged removals from HA Storage.

        `async_setup_entry` calls this after the first refresh and the device-id
        migration, which re-keys the store on disk first
        (`async_rekey_circuit_ids`), and before `begin`. Nothing reads the
        entries before then: `reconcile` waits for `begin`.
        """
        data = await self._store.async_load()
        self._packages = _load_packages(data)
        self._unacknowledged = _load_unacknowledged(data)

    def resolve(self, circuit_id: str, snapshot: SpanPanelSnapshot) -> MonitoringRating:
        """Return the rating a reader should use for one circuit.

        Judged against the panel's service rating declaration, which is
        "unknown" until `begin`, so before then a circuit with an entry is
        pending and has no judged rating.
        """
        return resolve_rating(
            snapshot.circuits.get(circuit_id),
            self._packages.get(circuit_id),
            mains_limit_a(snapshot),
            self._service,
            describes_breakers=panel_describes_breakers(snapshot),
        )

    def diagnostics(self, snapshot: SpanPanelSnapshot) -> PackageRatingsDiagnostics:
        """Every stored entry and every removal the notice still lists.

        Each entry's state comes from `resolve`, the call every reader makes, so
        the download says what monitoring is doing with it. After a reconcile a
        stored entry applies, waits on a value that has not arrived, or is kept
        on averaged legs; any other outcome has already removed it. The removals
        are the notice's lines while it is on screen (`_unseen`), and none once
        it is dismissed.
        """
        return PackageRatingsDiagnostics(
            panel_describes_breakers=panel_describes_breakers(snapshot),
            service_rating_declaration=self._service,
            packages={
                circuit_id: PackageDiagnosticsRow(
                    label=stored.label,
                    package_ratings_a=list(stored.ratings_a),
                    spaces=list(stored.spaces),
                    state=self.resolve(circuit_id, snapshot).state,
                )
                for circuit_id, stored in self._packages.items()
            },
            unacknowledged={
                circuit_id: _change_row(change) for circuit_id, change in self._unseen().items()
            },
        )

    def _on_screen(self) -> bool:
        """Whether the notice is on screen: standing, or waiting on its text to be raised.

        Standing is the notices module's to say, so this asks it rather than
        tracking dismissals here. A notice still waiting to be raised counts as on
        screen, or two removals in a row would drop the first.
        """
        return self._announce_pending or notices.is_standing(self._hass, self._entry, _NOTICE_ID)

    def _unseen(self) -> dict[str, RatingChange]:
        """Return the removals the notice lists while it is on screen; none once the user has dismissed it."""
        return self._unacknowledged if self._on_screen() else {}

    def begin(
        self,
        snapshot: SpanPanelSnapshot,
        field_metadata: Mapping[str, FieldMetadata] | None,
    ) -> None:
        """Run the first reconcile of a setup, and let later ones run.

        Until this is called `reconcile` does nothing: an entry must not be
        judged against a snapshot that is not yet the panel's complete state.

        The service rating declaration is taken from `field_metadata` here, and
        once it is "declared" or "undeclared" it holds for the session. The
        declaration is static within one: a schema change reloads the entry,
        which starts a new session with a new manager. Taking it again on every
        snapshot would cost a schema walk each time, and would read the None a
        rebuild hands out as "unknown", leaving every entry unrated for that
        snapshot.
        """
        self._begun = True
        self._service = service_rating_declaration(field_metadata)
        self._reconcile(snapshot)

    def reconcile(self, snapshot: SpanPanelSnapshot, field_metadata: FieldMetadataSource) -> None:
        """Apply the rule to every stored entry and announce what it removed.

        `field_metadata` is read only while the service rating declaration is
        still unknown, as when the metadata was not ready at `begin`.
        """
        if not self._begun:
            return
        if self._service == "unknown":
            self._service = service_rating_declaration(field_metadata())
        self._reconcile(snapshot)

    def _reconcile(self, snapshot: SpanPanelSnapshot) -> None:
        """Apply the rule, then tell readers of every entry removed or changed in what it is.

        An entry that goes pending, or applies again, changes what its circuit is
        judged against without anything being removed, so it fires the event and
        raises no notice. An entry first judged here, at `begin`, sets what it is
        without firing: no reader has the topology before setup completes, and
        the runtime data readers go through is set after this.
        """
        result = reconcile_packages(
            self._packages, snapshot, self._service, construct_circuit_label
        )
        stored_changed = result.packages != self._packages
        moved = {
            circuit_id
            for circuit_id, state in result.states.items()
            if self._states.get(circuit_id, state) != state
        }
        self._packages = result.packages
        self._states = dict(result.states)
        if result.changes:
            self._record(result.changes)
        if stored_changed:
            self._save()
        if result.changes or moved:
            self._fire([*(change.circuit_id for change in result.changes), *moved])
        if result.changes:
            self._announce()

    def set_package_ratings(
        self, circuit_id: str, snapshot: SpanPanelSnapshot, ratings_a: Sequence[int]
    ) -> None:
        """Store the ratings a user copied from the SPAN app for one circuit, in the app's order.

        What the rule makes of them is `admit`'s to say: an entry, stored only
        where it applies or, across two spaces, is kept on averaged legs; a
        clear, for the panel's rating alone; or a refusal, raised as a
        ServiceValidationError with its own key.
        """
        admission = admit(snapshot, circuit_id, ratings_a, self._service, construct_circuit_label)
        if isinstance(admission, Refused):
            raise _refusal(f"package_ratings_{admission.reason}", **_placeholders(admission))
        if not isinstance(admission, StoredPackage):
            self._remove(circuit_id)
            return
        if self._packages.get(circuit_id) == admission:
            return
        self._packages[circuit_id] = admission
        # What the entry is, as a reconcile records it. admit stores only what
        # the rule keeps, so it applies or, across two spaces, is kept on
        # averaged legs; the rule says which.
        if (state := self.resolve(circuit_id, snapshot).state) is not None:
            self._states[circuit_id] = state
        self._forget(circuit_id)
        self._save()
        self._fire([circuit_id])

    def clear_package_ratings(self, circuit_id: str, snapshot: SpanPanelSnapshot) -> None:
        """Remove a circuit's entry; raises where the circuit is not on the panel."""
        if circuit_id not in snapshot.circuits:
            raise _refusal("package_ratings_circuit_unknown")
        self._remove(circuit_id)

    def _remove(self, circuit_id: str) -> None:
        self._states.pop(circuit_id, None)
        if self._packages.pop(circuit_id, None) is None:
            return
        self._forget(circuit_id)
        self._save()
        self._fire([circuit_id])

    def _forget(self, circuit_id: str) -> None:
        """Drop a circuit the user has just changed from what the notice says.

        The notice reports an entry the rule removed, and the user has since
        copied the package again, so its line would be stale. A notice with
        other lines is raised again without it; one left with none has nothing
        true to say and is withdrawn, as the download's list of removals empties.
        A notice whose text is still being read raises nothing once it is empty.
        """
        if self._unacknowledged.pop(circuit_id, None) is None or not self._on_screen():
            return
        if self._unacknowledged:
            self._announce_pending = True
            self._hass.async_create_task(self._async_announce())
        else:
            notices.async_withdraw(self._hass, self._entry, _NOTICE_ID)

    def _record(self, changes: tuple[RatingChange, ...]) -> None:
        """Add removals to those the user has not seen, the latest for each circuit.

        What the user has seen is what was on screen (`_on_screen`): once the
        notice has been dismissed the earlier removals are spent.
        """
        if not self._on_screen():
            self._unacknowledged = {}
        for change in changes:
            self._unacknowledged[change.circuit_id] = change

    def _announce(self) -> None:
        """Raise the notice again as it now stands."""
        self._announce_pending = True
        self._hass.async_create_task(self._async_announce())

    async def _async_announce(self) -> None:
        """Raise the notice listing every unacknowledged removal.

        Reading the translations is blocking file I/O, so it runs in an executor
        and the raise is deferred to a task, as the schema-change notice is.
        """
        try:
            text = await self._hass.async_add_executor_job(
                notices.read_translations, self._hass.config.language, _NOTICE_ID
            )
        finally:
            self._announce_pending = False
        if not self._unacknowledged:
            # Emptied by `_forget` while the text was read: the user changed the
            # only circuit listed, so there is nothing left to say.
            return
        lines = [
            "- "
            + text.get(change.reason, "**{circuit}**").format(
                circuit=change.label,
                package=_package_text(change.package_ratings_a),
                before=_figure(change.package_ratings_a[0]),
                after=_figure(change.panel_after_a),
                service=_figure(change.service_a),
            )
            for change in self._unacknowledged.values()
        ]
        panel = panel_label(self._hass, self._entry)
        intro = (text.get("intro") or _NOTICE_FALLBACK["intro"]).format(panel=panel)
        message = "\n\n".join([intro, "\n".join(lines)])
        notices.async_raise(
            self._hass,
            self._entry,
            _NOTICE_ID,
            title=(text.get("title") or _NOTICE_FALLBACK["title"]).format(panel=panel),
            message=message,
        )

    def _fire(self, circuit_ids: Iterable[str]) -> None:
        self._hass.bus.async_fire(
            EVENT_PACKAGE_RATINGS_CHANGED,
            {"config_entry_id": self._entry.entry_id, "circuit_ids": sorted(set(circuit_ids))},
        )

    def _save(self) -> None:
        self._hass.async_create_task(self.async_save())

    async def async_save(self) -> None:
        """Persist the entries and the unacknowledged removals to HA Storage."""
        await self._store.async_save(_stored(self._packages, self._unacknowledged))


def _stored(
    packages: Mapping[str, StoredPackage], unacknowledged: Mapping[str, RatingChange]
) -> StoredPackages:
    """Return what is written to disk for these entries and removals, the shape every writer saves."""
    return StoredPackages(
        packages={
            circuit_id: _StoredPackageRow(
                package_ratings_a=list(stored.ratings_a),
                space=stored.spaces[0],
                spaces=list(stored.spaces),
                label=stored.label,
            )
            for circuit_id, stored in packages.items()
        },
        unacknowledged={
            circuit_id: _change_row(change) for circuit_id, change in unacknowledged.items()
        },
    )


async def async_rekey_circuit_ids(
    hass: HomeAssistant, entry: ConfigEntry, mapping: Mapping[str, str]
) -> int:
    """Move the stored entries and removals from old circuit ids to new ones, on disk.

    Run by the device-id migration before `PackageRatingManager.async_load`, so
    the manager never holds an old key and its first reconcile never removes an
    entry for a circuit that only changed its id. Read and written with the
    manager's own readers and shape. A value already under the new id wins
    (`device_id_migration.rekeyed`): only a person copies a package, and a
    removal is recorded under the id the circuit had when it was removed.
    Written only when something moved. Returns how many values moved.
    """
    store = _store_for(hass, entry)
    data = await store.async_load()
    packages, moved_packages = rekeyed(_load_packages(data), mapping)
    unacknowledged, moved_removals = rekeyed(_load_unacknowledged(data), mapping)
    if not moved_packages and not moved_removals:
        return 0
    await store.async_save(
        _stored(
            packages,
            {
                circuit_id: replace(change, circuit_id=circuit_id)
                for circuit_id, change in unacknowledged.items()
            },
        )
    )
    return moved_packages + moved_removals


def _store_for(hass: HomeAssistant, entry: ConfigEntry) -> Store[StoredPackages]:
    """Return the store holding one panel's entries and unacknowledged removals."""
    return Store(
        hass,
        _STORAGE_VERSION,
        f"{_STORAGE_KEY_PREFIX}.{entry.entry_id}",
        minor_version=_STORAGE_MINOR_VERSION,
    )


async def async_forget_package_ratings(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the stored entries when the config entry is removed.

    The keys are wire circuit ids, so a store left behind would be loaded by the
    next config entry added for the same panel, re-applying package ratings the
    user removed the panel to be rid of. The notice they raised goes with the
    entry's other notices.
    """
    await _store_for(hass, entry).async_remove()


def _change_row(change: RatingChange) -> _StoredChangeRow:
    return _StoredChangeRow(
        circuit_id=change.circuit_id,
        label=change.label,
        reason=change.reason,
        package_ratings_a=list(change.package_ratings_a),
        panel_after_a=change.panel_after_a,
        service_a=change.service_a,
    )


def _placeholders(refused: Refused) -> dict[str, str]:
    """Return what a refusal's message names: the panel's rating, or the service rating."""
    if refused.reason == "first_not_panel":
        return {"panel_rating": _figure(refused.panel_a)}
    if refused.reason == "above_service_rating":
        return {"service_rating": _figure(refused.service_a)}
    return {}


def _refusal(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )
