"""Energy dip detection and compensation logic for Span Panel energy sensors.

Pure functions for detecting energy value dips (typically caused by panel firmware
resets) and computing the compensated value to maintain monotonic TOTAL_INCREASING
sensor readings.

A dip is compensated as soon as it is seen, because the sensor must stay correct
in the meantime, but the *conclusion* that a reset happened is held open until a
later reading settles it. That is the difference between this and a plain
"lower reading means reset" rule, and the reason is that the write is
irreversible: the offset lands in Home Assistant's long-term statistics, where
undoing it is a manual statistics adjustment per affected hour.

Corroboration is evidence rather than proof, so it is not the end of the record
either. A burst of stale samples can deliver a low reading and then a slightly
higher low reading before the true value arrives, which looks exactly like a
counter starting to climb from a fresh base. A corroborated dip is therefore
kept for `CONFIRMED_RETRACTION_WINDOW` further readings, during which a return
to its baseline still retracts it. For `PROOF_WINDOW` after the fall it stays
open to proof as well, a climb no use explains. When both have passed the dip
*settles*: only then is the offset final, and only then is the user told a reset
happened.

The records are kept apart. A dip that occurs inside another dip's window is
its own dip, with its own baseline — the reading it fell from, not the older
high-water mark — because that is what it has to return to in order to be
undone. Folding them together would leave a small artefact judged against a
baseline it can never reach, and so compensated for good.

A counter can also come back *short* of its baseline: a panel restarting its
metering publishes zeros and then resumes from totals it saved a few minutes
before. That climb is too large to be consumption, which is how it is told from
a fresh counter's progress, and the dip is then re-measured as the shortfall.

See `process_energy_dip` for the rule, and `tests/test_energy_dip_retraction.py`
and `tests/test_energy_dip_false_zero_rewind.py` for the sequences it is written
against.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, NamedTuple

DIP_THRESHOLD_WH = 1.0
"""How far a counter must fall before the drop counts as a dip.

Also how far it must return before the drop counts as undone, so the two
decisions are made against the same tolerance rather than one being exact.
"""


CONFIRMED_RETRACTION_WINDOW = 3
"""How many readings a corroborated dip stays retractable for.

Three is the shortest window that covers the failure it exists for: a debounced
snapshot burst replaying two or three stale samples before the true reading
lands. What it costs is a genuine reset that, within its next three readings,
climbs the whole way back to the counter's old lifetime total — which would mean
a circuit consuming its entire recorded history in a few polling intervals, so
the exchange is a physically implausible mis-retraction for a plausible
mis-confirmation. A small rewind is the exception, re-measured or not: the
circuit's own use can carry the counter back over a baseline a few Wh away, and
the sensor then steps back by at most that rewind. Longer would be safer against
replays and costlier here; the bound exists so the offset does become final
rather than staying open forever.
"""

PROOF_WINDOW = timedelta(minutes=10)
"""How long after its fall a dip past its retraction window stays open to proof.

The first reading to move after that can still disprove it, however late it comes:
the bound it is judged by allows for the whole time since the counter last moved.
A counter that does not move settles nothing, so its reset is reported when it does.

Proof is an impossible climb, which disproves a dip still inside that window, or
not yet corroborated, whatever its age.

A counter that starts from zero and counts up until the panel loads its saved
totals corroborates its own dip, and three readings pass in seconds at a short
snapshot interval. So the readings bound what ambiguous evidence may undo, and
this bounds what proof may.

It is short because a climb can be misjudged: a false zero straight after an
outage makes what was used during the outage look impossible. Disproving a
genuine reset takes back all that was used since, so the time is kept short to
keep that small.

It cannot help a reset that happened during the outage itself, where the false
zero is the first low reading: that dip is not yet corroborated, and what was
used during the outage is lost. Allowing the climb the whole outage would keep
it, but a false zero after an outage would then book the lifetime total of every
counter that resumed short and was small enough to have run it up in that time.
"""


class PendingDip(NamedTuple):
    """A booked dip that is still, in some degree, provisional.

    `baseline` is what the counter read before it — the mark a recovery is
    judged against, which does not move if the counter falls again. `delta` is
    how much has been added to the offset provisionally, and is what gets
    removed if the dip turns out not to have happened.

    `confirmed_ticks_left` is `None` for an unsettled dip, which waits
    open-endedly for evidence either way. On a corroborated dip it holds how
    many further readings may still retract it; at 0 only proof can, for the
    rest of `PROOF_WINDOW`. After that the dip settles and its offset is final.

    `booked_at` is when its latest fall was seen, or `None` where that is not known, as
    in a record an earlier release stored.
    """

    baseline: float
    delta: float
    confirmed_ticks_left: int | None = None
    booked_at: datetime | None = None


def _open_to_proof(record: PendingDip, now: datetime | None, possible_climb: float | None) -> bool:
    """Whether an impossible climb could still disprove a record on a later reading.

    Never where nothing bounds the climb. A fall later than `now` means the clock
    was set back, so the age is not known, and the record is not held open for it.
    """
    if possible_climb is None or now is None or record.booked_at is None:
        return False
    return timedelta(0) <= now - record.booked_at < PROOF_WINDOW


def _release(
    record: PendingDip, disprovable: tuple[PendingDip, ...], possible_climb: float | None
) -> tuple[tuple[PendingDip, ...], float]:
    """Close a corroborated record's retraction window.

    Returns the dips still open to proof, with this one added, and what settled.
    It settles here only where nothing could ever disprove it; how long it stays
    open is for `_expire`.
    """
    if possible_climb is None or record.booked_at is None:
        return disprovable, record.delta
    return (*disprovable, record._replace(confirmed_ticks_left=0)), 0.0


def _age(
    record: PendingDip | None,
    disprovable: tuple[PendingDip, ...],
    possible_climb: float | None,
) -> tuple[PendingDip | None, tuple[PendingDip, ...], float]:
    """Spend one reading of a corroborated record's retraction window.

    Returns the record while its window lasts, the dips still open to proof, and
    what settled.
    """
    if record is None or record.confirmed_ticks_left is None:
        return record, disprovable, 0.0
    if record.confirmed_ticks_left > 1:
        aged = record._replace(confirmed_ticks_left=record.confirmed_ticks_left - 1)
        return aged, disprovable, 0.0
    return None, *_release(record, disprovable, possible_climb)


def _has_returned(raw_value: float, record: PendingDip) -> bool:
    """Whether a reading is back at a record's own baseline, within tolerance."""
    return raw_value >= record.baseline - DIP_THRESHOLD_WH


class DipEvent(StrEnum):
    """What a reading did to the provisional state, when it did anything."""

    BOOKED = "booked"
    """A drop was seen and compensated. Not yet believed."""

    CONFIRMED = "confirmed"
    """The counter counted up from the lower base, so the reset is believed.

    Believed, not closed: the dip stays retractable for
    `CONFIRMED_RETRACTION_WINDOW` more readings, and is reported when it
    settles rather than here.
    """

    RETRACTED = "retracted"
    """The counter came back, so no reset happened and the offset is removed."""

    REMEASURED = "remeasured"
    """The counter came back short of its baseline, so the dip is only the shortfall.

    The low reading was false, and what is booked in its place is as
    provisional as any other dip.
    """

    SETTLED = "settled"
    """A corroborated dip ran out of both windows, so its offset is now final.

    This is the point at which the reset is worth telling the user about,
    because it is the first point at which nothing can take it back.
    """


class DipOutcome(NamedTuple):
    """The result of feeding one raw reading through the rule."""

    offset: float
    pending: PendingDip | None
    compensated: float
    event: DipEvent | None
    delta: float | None
    """The amount the event concerns, or None when nothing happened."""

    recently_confirmed: PendingDip | None = None
    """A corroborated dip still inside its retraction window, if there is one."""

    settled: float | None = None
    """What settled on this reading, if anything.

    Carried separately from `event` because a dip can settle on the same
    reading that books or retracts another one, and the caller must report it
    either way.
    """

    disprovable: tuple[PendingDip, ...] = ()
    """The corroborated dips past their retraction window but still open to proof.

    Oldest first. Each fell from below the baseline of the one before it, so the
    newest has the lowest baseline and is the first a climb reaches.
    """


def _book(
    raw_value: float,
    last_panel_reading: float,
    current_offset: float,
    pending: PendingDip | None,
    recently_confirmed: PendingDip | None,
    disprovable: tuple[PendingDip, ...],
    possible_climb: float | None,
    now: datetime | None,
) -> DipOutcome:
    """Compensate a fall, and age whatever was already provisional.

    A fall cannot also be a return: every reading since any record was booked
    has been below that record's baseline, and this one is below the last of
    them. So a corroborated dip only ages here, and the fall is a dip in its own
    right — booked against the reading it fell from, or accumulated into an
    unsettled dip that is still waiting on the same question.
    """
    dip = last_panel_reading - raw_value
    offset = current_offset + dip
    booked = (
        PendingDip(baseline=last_panel_reading, delta=dip, booked_at=now)
        if pending is None
        else pending._replace(delta=pending.delta + dip, booked_at=now)
    )
    aged, disprovable, settled = _age(recently_confirmed, disprovable, possible_climb)
    return DipOutcome(
        offset,
        booked,
        raw_value + offset,
        DipEvent.BOOKED,
        dip,
        aged,
        settled or None,
        disprovable,
    )


def _expire(outcome: DipOutcome, now: datetime | None, possible_climb: float | None) -> DipOutcome:
    """Settle the dips a reading leaves standing that are no longer open to proof.

    Only for a reading that moved, and only once it has judged them. A repeat is
    no evidence, and after an outage it is what comes first: a reconnect has
    every sensor read the snapshot from before it again. Settling on that would
    leave the first real reading nothing to disprove.
    """
    still_open = tuple(
        dip for dip in outcome.disprovable if _open_to_proof(dip, now, possible_climb)
    )
    expired = sum(dip.delta for dip in outcome.disprovable if dip not in still_open)
    if not expired:
        return outcome
    settled = (outcome.settled or 0.0) + expired
    outcome = outcome._replace(settled=settled, disprovable=still_open)
    if outcome.event in (None, DipEvent.SETTLED):
        return outcome._replace(event=DipEvent.SETTLED, delta=settled)
    return outcome


def _climbed_impossibly(
    raw_value: float, climbed_from: float | None, possible_climb: float | None
) -> bool:
    """Whether a reading is further above another than its meter could have passed since."""
    return (
        possible_climb is not None
        and climbed_from is not None
        and raw_value - climbed_from > possible_climb
    )


class _Judgement(NamedTuple):
    """What a reading above every other open dip says of the ones open only to proof."""

    standing: tuple[PendingDip, ...]
    removed: float
    """The offset of the dips an impossible climb took back in full."""
    settled: float
    """The offset of the dips the counter has outgrown."""
    disproved: PendingDip | None
    """The dip to re-measure, if there is one."""


def _judge(
    raw_value: float,
    climbed_from: float | None,
    possible_climb: float | None,
    disprovable: tuple[PendingDip, ...],
) -> _Judgement:
    """Judge the dips open only to proof, newest first.

    Each climb is measured from the baseline of the dip below, because the
    counter had been that high already. A dip whose baseline the reading reached
    is taken back if the climb to it was impossible, and has been outgrown if
    not. The first it did not reach is disproved if the climb was impossible,
    and stands with all the older ones if not.
    """
    removed = settled = 0.0
    while disprovable:
        *older, newest = disprovable
        impossible = _climbed_impossibly(raw_value, climbed_from, possible_climb)
        if not _has_returned(raw_value, newest):
            if impossible:
                return _Judgement(tuple(older), removed, settled, newest)
            break
        if impossible:
            removed += newest.delta
        else:
            settled += newest.delta
        climbed_from = newest.baseline
        disprovable = tuple(older)
    return _Judgement(disprovable, removed, settled, None)


def _advance(
    raw_value: float,
    last_panel_reading: float | None,
    current_offset: float,
    pending: PendingDip | None,
    recently_confirmed: PendingDip | None,
    possible_climb: float | None,
    now: datetime | None,
    disprovable: tuple[PendingDip, ...],
) -> DipOutcome:
    """Judge every open dip by one reading; see `process_energy_dip` for the rule."""
    if last_panel_reading is not None and last_panel_reading - raw_value >= DIP_THRESHOLD_WH:
        return _book(
            raw_value,
            last_panel_reading,
            current_offset,
            pending,
            recently_confirmed,
            disprovable,
            possible_climb,
            now,
        )

    confirmed = recently_confirmed
    removed = settled = 0.0
    climbed_from = last_panel_reading

    if pending is not None and _has_returned(raw_value, pending):
        # The counter had already been this high, so only what lies above it is
        # a climb for an older dip to be judged by.
        removed = pending.delta
        climbed_from = pending.baseline
        pending = None

    # An impossible climb disproves the low reading it started from, which is
    # the unsettled dip's where there is one.
    disproved: PendingDip | None = None
    if _climbed_impossibly(raw_value, climbed_from, possible_climb):
        disproved = pending if pending is not None else confirmed

    if confirmed is not None:
        if _has_returned(raw_value, confirmed):
            # A corroborated dip's baseline is the higher of the two, so a
            # reading that reached it has reached the other as well: both come
            # off together, and neither is left to re-measure.
            removed += confirmed.delta
            climbed_from = confirmed.baseline
            confirmed = disproved = None
        elif disproved is confirmed:
            confirmed = None
        else:
            confirmed, disprovable, closed = _age(confirmed, disprovable, possible_climb)
            settled += closed

    if pending is None and confirmed is None and disproved is None:
        judged = _judge(raw_value, climbed_from, possible_climb, disprovable)
        disprovable, disproved = judged.standing, judged.disproved
        removed += judged.removed
        settled += judged.settled

    if disproved is not None:
        shortfall = disproved.baseline - raw_value
        offset = current_offset - removed - disproved.delta + shortfall
        return DipOutcome(
            offset,
            PendingDip(baseline=disproved.baseline, delta=shortfall, booked_at=now),
            raw_value + offset,
            DipEvent.REMEASURED,
            shortfall,
            confirmed,
            settled or None,
            disprovable,
        )

    if removed:
        offset = current_offset - removed
        return DipOutcome(
            offset,
            pending,
            raw_value + offset,
            DipEvent.RETRACTED,
            removed,
            confirmed,
            settled or None,
            disprovable,
        )

    if pending is not None and last_panel_reading is not None and raw_value > last_panel_reading:
        if confirmed is not None:
            # Superseded rather than merged, so its retraction window closes now.
            disprovable, closed = _release(confirmed, disprovable, possible_climb)
            settled += closed
        return DipOutcome(
            current_offset,
            None,
            raw_value + current_offset,
            DipEvent.CONFIRMED,
            pending.delta,
            pending._replace(confirmed_ticks_left=CONFIRMED_RETRACTION_WINDOW),
            settled or None,
            disprovable,
        )

    return DipOutcome(
        current_offset,
        pending,
        raw_value + current_offset,
        DipEvent.SETTLED if settled else None,
        settled or None,
        confirmed,
        settled or None,
        disprovable,
    )


def process_energy_dip(
    raw_value: float,
    last_panel_reading: float | None,
    current_offset: float,
    pending: PendingDip | None,
    recently_confirmed: PendingDip | None = None,
    possible_climb: float | None = None,
    now: datetime | None = None,
    disprovable: tuple[PendingDip, ...] = (),
) -> DipOutcome:
    """Advance dip compensation by one reading.

    A firmware counter reset is permanent: the counter restarts low and counts
    up from there. So a reading that drops and then returns to where it was is
    not a reset — it is a transport artefact, a stale sample, or a reading the
    panel never actually made. Both look identical on the tick they arrive, and
    that single sample used to be enough to add a circuit's whole lifetime
    counter to its offset for good (`SpanPanel/span#259`).

    The rule keeps the compensation and defers the belief:

    - **A drop of at least `DIP_THRESHOLD_WH`** is compensated immediately and
      recorded as pending. The compensated value does not move on this tick,
      which is why the spike shows up one sample later.
    - **A later reading back at the baseline** (within the same tolerance)
      retracts it: the counter never reset, so the offset is removed.
    - **A later reading above the dipped one but still below the baseline**
      corroborates it: the counter is demonstrably counting up from the lower
      base, which only a reset produces.
    - **Unless it climbed further than `possible_climb`**, which no consumption
      explains. The low reading was false and the counter resumed short of its
      baseline, so the dip is re-measured as that shortfall: the rest of the
      offset is removed, and the shortfall is booked as a dip still to settle.
      A dip already corroborated is re-measured the same way, in the
      `CONFIRMED_RETRACTION_WINDOW` readings after that and for as long as
      `PROOF_WINDOW` after its fall.
    - **A repeat of the dipped reading** settles nothing and is held.
    - **A return to the baseline in the `CONFIRMED_RETRACTION_WINDOW` readings
      after that** retracts it after all, because a replayed burst can produce
      corroborating progress out of two stale samples.
    - **A return after those readings** retracts it only by an impossible climb,
      and only until `PROOF_WINDOW` closes. One the circuit's own use explains is
      a counter that has outgrown its old total, and settles the dip.
    - **The first reading to move once both windows are closed** can still undo
      the dip, and settles it if it does not. The offset is then final and the
      reset is reported. Where nothing bounds the climb there is no proof to wait
      for, and the readings alone decide.

    That repeat is why corroboration needs *progress* rather than just a
    second low reading. Snapshots are dispatched on a debounce, so one replay
    can deliver the same incomplete state twice; a rule that accepted any low
    reading as corroboration would be satisfied by a second copy of the very
    sample it exists to reject. The window exists because the same burst can
    just as easily deliver two *different* stale samples, the later one higher,
    which is corroboration by coincidence.

    A counter that falls again while a dip is unsettled accumulates into it and
    keeps that dip's baseline, because a recovery has to be judged against what
    the counter read before any of the fall. A fall inside a *corroborated*
    dip's window is a separate dip instead, judged against the reading it fell
    from: the two are undone by different readings, and merging them would leave
    a small artefact needing the counter's whole lifetime total back before it
    could ever be retracted. The older dip ages either way — a fall is not a
    return, so it does not buy a window more readings — and if an unsettled dip
    is corroborated while an older one is still open, the older one's retraction
    window closes then and there rather than merging, so the bound stays three
    readings from the most recent corroboration.

    The cost is that a genuine reset on a circuit drawing nothing stays
    unsettled until it next moves, deferring only the notification —
    compensation is applied throughout, so the sensor reads correctly while the
    evidence is outstanding.

    Args:
        raw_value: The current raw energy reading from the panel.
        last_panel_reading: The previous raw reading, or None if this is the first.
        current_offset: The cumulative compensation offset so far.
        pending: An unsettled dip from an earlier reading, if there is one.
        recently_confirmed: A corroborated dip still inside its retraction
            window, if there is one.
        possible_climb: The most energy this meter can have passed since the
            counter came to `last_panel_reading`, or None where nothing bounds it.
        now: When this reading was taken, or None where its time is not known.
        disprovable: The corroborated dips past their retraction window but
            still open to proof, oldest first.

    Returns:
        A `DipOutcome`. `event` names what happened, if anything; `delta` is the
        amount it concerns; `settled` is what became final on this reading;
        `pending`, `recently_confirmed` and `disprovable` are the state to carry
        into the next call.

    """
    outcome = _advance(
        raw_value,
        last_panel_reading,
        current_offset,
        pending,
        recently_confirmed,
        possible_climb,
        now,
        disprovable,
    )
    if raw_value == last_panel_reading:
        return outcome
    return _expire(outcome, now, possible_climb)


def build_dip_attributes(
    energy_offset: float,
    last_dip_delta: float | None,
    is_total_increasing: bool,
    dip_enabled: bool,
) -> dict[str, Any]:
    """Build extra_state_attributes dict for energy dip compensation diagnostics.

    Returns an empty dict when dip compensation is disabled or the sensor is not
    TOTAL_INCREASING.

    Args:
        energy_offset: Cumulative dip compensation offset.
        last_dip_delta: Size of the most recent dip, or None if none observed.
        is_total_increasing: Whether the sensor uses TOTAL_INCREASING state class.
        dip_enabled: Whether energy dip compensation is enabled in options.

    Returns:
        A dict of attribute key/value pairs (may be empty).

    """
    if not dip_enabled or not is_total_increasing:
        return {}

    attrs: dict[str, Any] = {}
    if energy_offset > 0:
        attrs["energy_offset"] = round(energy_offset, 1)
    if last_dip_delta is not None:
        attrs["last_dip_delta"] = round(last_dip_delta, 1)
    return attrs
