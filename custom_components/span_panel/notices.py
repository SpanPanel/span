"""Notifications that outlive a restart.

A persistent notification lives in memory. Raise one, restart Home Assistant,
and it is gone whether or not anybody read it. That is why the things worth
saying exactly once have historically been filed as Repairs instead: a Repair is
stored, so it stands until the user dismisses it.

That trade is a bad one. The Repairs list means "something wants your attention
because it went wrong" -- it is stamped with a severity, it offers to fix or
ignore, and everything else filed there is a defect. Putting good news in it
tells the user their panel is broken. A firmware upgrade that took nothing away
arrived looking like a warning, which is the opposite of what it was for.

This module keeps the notification and buys back the one property the Repair had
that it lacked. A notice raised here is recorded per config entry and re-raised
at every setup until it is dismissed, and the dismissal is *observed* rather than
assumed: Home Assistant reports removals to a registered callback, so "the user
has seen it" is a fact rather than a hope. A notice therefore survives a restart,
a reload, and an owner who was on holiday when their panel upgraded.

Which is durable and which is not is a real distinction, not a default. A notice
belongs here when it reports something that happened once and cannot be
re-derived -- a firmware upgrade, an entity that appeared. Anything re-derived
from live state on every refresh does not belong here; it belongs in
`schema_repairs`, which reconciles instead, and where being a defect is the
point.

There is a middle case, and `async_raise_on_change` is for it: a condition that
*is* re-derived at every setup, but whose news value is spent the first time it
is reported. Raised through `async_raise` such a notice reappears after every
dismissal, which makes it un-dismissable in practice. That function remembers
what was announced, so the notice returns only when what it says changes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Final, NotRequired, TypedDict

from homeassistant.components.persistent_notification import (
    Notification,
    UpdateType,
    async_create,
    async_dismiss,
    async_register_callback,
)
from homeassistant.core import callback
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION: Final = 1

_SAVE_DELAY: Final = 1.0
"""Seconds to coalesce writes.

Raising and dismissing both write, and a reload raises every standing notice in
a burst. Delayed saves collapse that into one file write, and Home Assistant
flushes anything outstanding at shutdown.
"""


class StandingNotice(TypedDict):
    """A notice the user has been shown and has not dismissed.

    The rendered text is stored, not the arguments that produced it. A notice can
    outlive the state that raised it -- the event that raised one is over by the
    time it is re-raised -- so re-deriving the wording is not possible, and
    a notice that changed its story between restarts would be worse than one that
    did not survive at all.
    """

    title: str
    message: str
    items: NotRequired[dict[str, str]]
    """The lines of a notice that lists things, by what each is about; see `async_raise_list`."""


class StoredNotices(TypedDict):
    """One config entry's undismissed notices, and what it has already been told."""

    standing: dict[str, StandingNotice]
    announced: dict[str, str]


@dataclass(slots=True)
class _Notices:
    """One entry's live view of its notices.

    The store is held rather than rebuilt per call because `async_delay_save`
    schedules on the instance: two `Store` objects over the same key would each
    hold a pending write and race to be last.

    `standing` and `announced` answer different questions and are deliberately
    not one dict. `standing` is "what is on screen", and dismissal empties it.
    `announced` is "what the user has already been told", and *nothing* empties
    it -- that is the whole point of it, because a notice whose record died with
    its dismissal would be raised again by the next setup.
    """

    store: Store[StoredNotices]
    standing: dict[str, StandingNotice]
    announced: dict[str, str]


_DATA: HassKey[dict[str, _Notices]] = HassKey(f"{DOMAIN}_standing_notices")


def _notification_id(entry: ConfigEntry, notice_id: str) -> str:
    """Namespace a notice id by domain and entry.

    Per entry, not per domain: two panels upgrading are two notices, and a shared
    id would let the second overwrite the first's text and the first's dismissal
    silence the second.
    """
    return f"{DOMAIN}_{notice_id}_{entry.entry_id}"


async def async_restore(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Re-raise this entry's undismissed notices and watch for dismissals.

    Call before anything that can raise a notice. Raising needs the live view
    this builds, and building it afterwards would overwrite what was on disk with
    only what this run happened to raise.

    The watch is registered through `entry.async_on_unload`, so a reload replaces
    it rather than accumulating one per setup -- the dispatcher fans every
    notification change out to every registered callback, so a leaked
    registration would be a leaked handler running against a dead entry.

    A reload keeps the live view it already had rather than re-reading the file,
    because memory is the fresher of the two and the gap between them is exactly
    where it matters: a notice raised just before a reload can still be waiting
    on its delayed write when the setup that follows arrives. Re-reading there
    would drop the notice from the standing set while it sat on the user's
    screen, and it would not come back after the next restart.
    """
    known = hass.data.setdefault(_DATA, {})
    notices = known.get(entry.entry_id)
    if notices is None:
        store = _store_for(hass, entry)
        stored = await store.async_load()
        notices = _Notices(
            store=store,
            standing=_load(stored, entry),
            announced=_load_announced(stored, entry),
        )
        known[entry.entry_id] = notices

    for notice_id, notice in notices.standing.items():
        _LOGGER.debug("Re-raising undismissed notice %s for %s", notice_id, entry.entry_id)
        async_create(
            hass,
            notice["message"],
            title=notice["title"],
            notification_id=_notification_id(entry, notice_id),
        )

    entry.async_on_unload(async_register_callback(hass, partial(_on_change, hass, entry)))


def _load(stored: object, entry: ConfigEntry) -> dict[str, StandingNotice]:
    """Read the standing set off disk, tolerating a file that is not what we wrote.

    `StoredNotices` and `StandingNotice` are compile-time only. On-disk data
    violates them freely -- a hand edit, a partially restored backup, a file
    written by a later version and read after a rollback -- and every such shape
    used to raise straight out of setup. Home Assistant already handles
    *undecodable* JSON by renaming the file and raising a core repair; the gap is
    valid JSON of the wrong shape, which it hands back intact.

    Failing there is the wrong trade by a wide margin. This module exists to tell
    the user about something that already happened; a panel that will not load
    because its *notification bookkeeping* is malformed has turned a cosmetic
    record into a dead integration, and one that stays dead, because setup is not
    retried on a bad shape. Falling back to empty loses only the memory of which
    notices were standing, and the next raise overwrites the file with a valid
    one -- so it self-heals rather than needing the user to find and delete it.
    """
    if stored is None:
        return {}
    standing = stored.get("standing") if isinstance(stored, dict) else None
    if not isinstance(standing, dict):
        _LOGGER.warning(
            "Ignoring the notice record for %s: expected an object with a 'standing' "
            "mapping, found %s. Any notice already dismissed stays dismissed; one still "
            "standing may be shown again.",
            entry.entry_id,
            type(standing if isinstance(stored, dict) else stored).__name__,
        )
        return {}
    kept: dict[str, StandingNotice] = {}
    for notice_id, notice in standing.items():
        if (
            isinstance(notice, dict)
            and isinstance(notice.get("title"), str)
            and isinstance(notice.get("message"), str)
        ):
            kept[str(notice_id)] = StandingNotice(title=notice["title"], message=notice["message"])
            if isinstance(items := notice.get("items"), dict):
                kept[str(notice_id)]["items"] = {
                    str(about): line for about, line in items.items() if isinstance(line, str)
                }
        else:
            _LOGGER.warning(
                "Dropping malformed notice %s for %s: a notice needs a title and a "
                "message, both strings",
                notice_id,
                entry.entry_id,
            )
    return kept


def _load_announced(stored: object, entry: ConfigEntry) -> dict[str, str]:
    """Read the announced fingerprints off disk, tolerating anything else.

    Same trade as `_load`, and read separately rather than as part of it because
    the two fall back differently in one way that matters: a lost `standing` set
    shows a notice again, which is mildly annoying, while a lost `announced` set
    shows a notice the user already dismissed, which is the exact defect the
    record exists to prevent. Neither is worth failing setup over, so both fall
    back to empty and the next raise rewrites the file.

    Absent entirely on a record written before this field existed, which is the
    ordinary upgrade path rather than an error: the first setup after the upgrade
    raises once more and records it.

    A row whose fingerprint is not a string is dropped without a line of its own.
    Unlike a malformed *notice*, which loses text nothing can re-derive, a
    dropped fingerprint costs exactly one extra raise of a notice that is
    re-derived anyway.
    """
    announced = stored.get("announced") if isinstance(stored, dict) else None
    if announced is None:
        return {}
    if not isinstance(announced, dict):
        _LOGGER.warning(
            "Ignoring the announcement record for %s: expected a mapping, found %s. A "
            "notice already dismissed may be shown once more.",
            entry.entry_id,
            type(announced).__name__,
        )
        return {}
    return {
        str(notice_id): fingerprint
        for notice_id, fingerprint in announced.items()
        if isinstance(fingerprint, str)
    }


@callback
def async_raise(
    hass: HomeAssistant,
    entry: ConfigEntry,
    notice_id: str,
    *,
    title: str,
    message: str,
    items: dict[str, str] | None = None,
) -> None:
    """Show a notice, and keep showing it until the user dismisses it.

    A callback rather than a coroutine because raising does no I/O of its own:
    the notification is created in place and the write is queued, so a caller in
    synchronous code can raise one without scheduling a task.

    Re-raising the same notice id replaces the text in place, which is what makes
    the restore above a no-op when it lands on a notice already on screen.

    `items` are the lines of a notice that lists things, for `async_raise_list`.
    """
    async_create(hass, message, title=title, notification_id=_notification_id(entry, notice_id))
    notices = hass.data.get(_DATA, {}).get(entry.entry_id)
    if notices is None:
        # The entry was removed while this notice was in flight. Showing it is
        # still right -- it describes something that happened -- but there is
        # nothing left to record it against, and recreating the record here would
        # resurrect the file `async_forget` just deleted.
        _LOGGER.debug(
            "Raised %s for untracked entry %s; it will not survive a restart",
            notice_id,
            entry.entry_id,
        )
        return
    notices.standing[notice_id] = StandingNotice(title=title, message=message)
    if items is not None:
        notices.standing[notice_id]["items"] = items
    _persist(notices)


@callback
def async_raise_list(
    hass: HomeAssistant,
    entry: ConfigEntry,
    notice_id: str,
    *,
    title: str,
    preamble: str,
    items: Mapping[str, str],
) -> None:
    """Raise a notice that lists things, adding to the list still standing under its id.

    For news that arrives piecemeal. Raised through `async_raise`, each piece
    would replace the one before it, and the user would be left with the last.
    Each item is a line, keyed by what it is about, and a newer line about the
    same thing replaces the older, so a list nobody dismisses stays as long as
    the things it can name. Dismissal ends the list, and the next starts empty.
    """
    notices = hass.data.get(_DATA, {}).get(entry.entry_id)
    standing = None if notices is None else notices.standing.get(notice_id)
    listed = {**(standing.get("items", {}) if standing is not None else {}), **items}
    async_raise(
        hass,
        entry,
        notice_id,
        title=title,
        message=preamble + "\n\n" + "\n".join(listed.values()),
        items=listed,
    )


@callback
def async_raise_on_change(
    hass: HomeAssistant,
    entry: ConfigEntry,
    notice_id: str,
    *,
    title: str,
    message: str,
    fingerprint: str,
) -> bool:
    """Raise a notice only when what it reports differs from what was last reported.

    For the notices whose *cause* is re-derived from live state at every setup
    rather than happening once. Those cannot use `async_raise` directly: it
    re-raises unconditionally, so the cause being still true would put the notice
    back on screen after every restart and reload, and a notice that returns
    however often it is dismissed is not a notice, it is a nag with no off
    switch. The module's own rule (see the top of this file) says a re-derivable
    condition belongs in `schema_repairs`; this is the middle case, where the
    condition is re-derivable but the *news* is not -- being told once that a
    vendor device declares more readings than will be added is useful, and being
    told again every Tuesday is not.

    `fingerprint` is what was said, not that something was said, so a *different*
    truncation later is news again and reaches the user. The caller chooses it;
    it wants to be the rendered facts rather than the rendered prose, or a
    translation update would re-announce.

    Returns whether it raised, so a caller can scope its logging to the same
    decision rather than duplicating it.

    Dismissal does not clear the record -- that is the point -- so a user who
    wants to be told again has to remove the entry. That is the correct trade for
    a condition the diagnostics download reports in full anyway.

    The record is written *before* the raise rather than after, so `async_raise`'s
    own `_persist` carries both halves and this stays one queued write per
    action. Two would be correct on disk and worse in every other way: a `Store`
    keeps one pending write, so the second merely resets the first's timer.
    """
    notices = hass.data.get(_DATA, {}).get(entry.entry_id)
    if notices is not None:
        if notices.announced.get(notice_id) == fingerprint:
            _LOGGER.debug(
                "Notice %s already announced for %s with the same content; not raised again",
                notice_id,
                entry.entry_id,
            )
            return False
        notices.announced[notice_id] = fingerprint
    async_raise(hass, entry, notice_id, title=title, message=message)
    return True


@callback
def async_rekey_fingerprint(
    hass: HomeAssistant, entry: ConfigEntry, notice_id: str, rekey: Callable[[str], str]
) -> int:
    """Rewrite what a notice was last raised with, where what it describes is now named differently.

    For a fingerprint whose facts are keyed by an id the panel has since
    changed, so that `async_raise_on_change` finds the same facts under their
    new names and raises nothing: the device-id migration re-keys the overflow
    notice's this way. `rekey` is the caller's, which owns the fingerprint's
    grammar. Applied to the live view `async_restore` built, and persisted with
    it; the standing message is left as it was raised. Returns 1 when the
    fingerprint changed, 0 otherwise.
    """
    notices = hass.data.get(_DATA, {}).get(entry.entry_id)
    fingerprint = notices.announced.get(notice_id) if notices is not None else None
    if notices is None or fingerprint is None:
        return 0
    rekeyed = rekey(fingerprint)
    if rekeyed == fingerprint:
        return 0
    notices.announced[notice_id] = rekeyed
    _persist(notices)
    return 1


@callback
def is_standing(hass: HomeAssistant, entry: ConfigEntry, notice_id: str) -> bool:
    """Whether this entry's notice is on screen, raised and not yet dismissed.

    For a caller that accumulates into a notice while it stands and starts afresh
    once the user has dismissed it. False for an entry with no live view, which is
    the same answer: nothing is on screen to add to.
    """
    notices = hass.data.get(_DATA, {}).get(entry.entry_id)
    return notices is not None and notice_id in notices.standing


@callback
def async_withdraw(hass: HomeAssistant, entry: ConfigEntry, notice_id: str) -> None:
    """Take a notice down because nothing it reported still holds.

    For a caller whose notice lists what the user has not yet dealt with, when
    the user deals with the last of it before reading the notice: left standing,
    the notice would report what, as things stand, is no longer so.

    Dismissing the notification is enough: `_on_change` observes the removal and
    drops the standing record, as for a dismissal by the user, and leaves the
    announcement record alone. Quiet when the notice is not on screen.
    """
    async_dismiss(hass, _notification_id(entry, notice_id))


@callback
def _on_change(
    hass: HomeAssistant,
    entry: ConfigEntry,
    change: UpdateType,
    notifications: dict[str, Notification],
) -> None:
    """Forget a notice once it is dismissed.

    Dismissal is the whole acknowledgement mechanism. There is no "read" signal
    for a notification, and inventing one -- a restart count, an age -- would
    either nag somebody who read it on day one or drop it before somebody on
    holiday got back. Dismissing is the act of a user who has seen it.

    Filtered to this entry's own ids because the dispatcher delivers every
    notification change in the system, most of which belong to other
    integrations.

    Only the standing set is touched. The announcement record deliberately
    outlives dismissal -- clearing it here would let the next setup raise the
    notice the user just dismissed, which is the defect `async_raise_on_change`
    exists to close.
    """
    if change is not UpdateType.REMOVED:
        return
    notices = hass.data.get(_DATA, {}).get(entry.entry_id)
    if notices is None:
        return
    dismissed = [
        notice_id
        for notice_id in notices.standing
        if _notification_id(entry, notice_id) in notifications
    ]
    if not dismissed:
        return
    for notice_id in dismissed:
        _LOGGER.debug("Notice %s dismissed for %s", notice_id, entry.entry_id)
        del notices.standing[notice_id]
    _persist(notices)


@callback
def _persist(notices: _Notices) -> None:
    """Queue a write of the current standing set.

    The snapshot is taken now rather than read through in the callback, because
    `async_delay_save` calls its argument when the write fires rather than when it
    is queued. Defensive rather than load-bearing, and worth being precise about:
    a `Store` keeps only one pending write, so the newest queued function is the
    one that runs, and every site that mutates the standing set calls this
    immediately afterwards. There is therefore no reachable state today in which
    the live dict has moved on and no newer write has superseded this one -- a
    mutation test confirms the difference is unobservable through the store.

    It stays a snapshot anyway. The cost is one shallow dict copy, and the
    property it buys -- what is queued is what was true when it was queued -- does
    not then depend on every future mutation site remembering to re-persist.
    """
    written = StoredNotices(standing=dict(notices.standing), announced=dict(notices.announced))
    notices.store.async_delay_save(lambda: written, _SAVE_DELAY)


async def async_forget(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop this entry's notices when the entry is removed.

    Both halves matter. The record has to go, or re-adding the same panel would
    restore notices about an upgrade the new entry never saw. The notifications
    themselves have to go too: nothing else clears them, so a removed panel would
    leave the user reading about a device that is no longer in their system.

    The record goes whether or not this session restored it. An entry removed
    while disabled, or after a setup that failed before `async_restore`, has
    no live view, but its file is still on disk, and no entry would ever read
    it again. Its notifications were never raised this session, so there are
    none to dismiss.
    """
    notices = hass.data.get(_DATA, {}).pop(entry.entry_id, None)
    if notices is None:
        await _store_for(hass, entry).async_remove()
        return
    for notice_id in notices.standing:
        async_dismiss(hass, _notification_id(entry, notice_id))
    await notices.store.async_remove()


def _store_for(hass: HomeAssistant, entry: ConfigEntry) -> Store[StoredNotices]:
    """Return the store holding one entry's notices."""
    return Store(hass, _STORE_VERSION, f"{DOMAIN}.notices.{entry.entry_id}")


def read_translations(language: str, section: str) -> dict[str, str]:
    """One notification's strings for one language, or an empty mapping.

    Read from this component's `notifications/` directory rather than through
    `homeassistant.helpers.translation`, because that helper filters to the
    categories Home Assistant defines and a persistent notification is not one of
    them -- a custom category loads as nothing at all. These are this
    integration's own package files, so reading them is not reaching into
    somebody else's layout.

    **A directory of its own, not `translations/`.** hassfest validates
    `strings.json` and `translations/en.json` against Home Assistant's schema and
    rejects any key it does not define, so a `notifications` section there fails
    the check outright -- which is what a custom category being unsupported looks
    like from the outside. Keeping these strings beside those files rather than
    inside them is what makes both true at once: hassfest sees only what it
    defines, and the notices keep per-language files.

    Falls back along the language chain -- `pt-BR`, then `pt`, then `en` -- so a
    regional variant with no file of its own still gets its language rather than
    English.

    Blocking file I/O. Callers run it in an executor.
    """
    directory = Path(__file__).parent / "notifications"
    for candidate in (f"{language}.json", f"{language.split('-')[0]}.json", "en.json"):
        path = directory / candidate
        if not path.is_file():
            continue
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _LOGGER.debug("Could not read notification strings from %s", path, exc_info=True)
            continue
        if not isinstance(loaded, dict):
            continue
        strings = loaded.get(section, {})
        if isinstance(strings, dict) and strings:
            return {str(key): str(value) for key, value in strings.items()}
    return {}
