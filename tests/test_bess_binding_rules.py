"""Which battery the battery card's entities read, decided over plain snapshots.

Each `resolve` rule in order, what a bound or unbound card reads, how the
one lookup finds a bound battery whose key moved, and which of the other
batteries' own cards move with their battery's key. The serials, device ids
and circuit ids here are synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final

from span_panel_api import SpanBatterySnapshot, SpanPanelSnapshot

from custom_components.span_panel.bess_binding import (
    UNDECIDED_BESS_BINDING,
    BessBinding,
    StoredBessBinding,
    battery_for,
    own_card_moves,
    own_cards_after,
    read_own_cards,
    read_record,
    resolve,
)

from .factories import SpanPanelSnapshotFactory

FIRST_SERIAL: Final = "tg000000000001zz"
"""The battery a one-battery card showed: first in tree order, last by key."""

SECOND_SERIAL: Final = "aa000000000002yy"
"""A battery published beside it, whose key sorts first."""

FIRST_DEVICE: Final = "sp3-000000-001-tg000000000001zz"
SECOND_DEVICE: Final = "sp3-000000-001-aa000000000002yy"
FEEDING_CIRCUIT: Final = "0123456789abcdef0123456789abcdef"

TOGETHER: Final = SpanBatterySnapshot(soe_percentage=75.0, vendor_name="together", present=True)
"""What `battery` is with several batteries: an aggregate that identifies none of them."""


def _battery(key: str, device_id: str, soe: float, *, feed: str | None = None) -> SpanBatterySnapshot:
    return SpanBatterySnapshot(
        soe_percentage=soe,
        soe_kwh=soe / 10,
        vendor_name="Tesla",
        serial_number=key if feed is None and key != device_id else None,
        connected=True,
        present=True,
        feed_circuit_id=feed,
        device_id=device_id,
        node_id=key,
    )


FIRST: Final = _battery(FIRST_SERIAL, FIRST_DEVICE, 100.0)
SECOND: Final = _battery(SECOND_SERIAL, SECOND_DEVICE, 50.0)


def _snapshot(*batteries: SpanBatterySnapshot, legacy: str | None = None) -> SpanPanelSnapshot:
    """`batteries` in tree order; `legacy` names the first unless given."""
    keyed: dict[str, SpanBatterySnapshot] = {}
    for battery in batteries:
        assert battery.node_id is not None
        keyed[battery.node_id] = battery
    if not batteries:
        battery = SpanBatterySnapshot(present=False)
    elif len(batteries) == 1:
        battery = batteries[0]
    else:
        battery = TOGETHER
    first = batteries[0].node_id if batteries else None
    return replace(
        SpanPanelSnapshotFactory.create(),
        battery=battery,
        batteries=keyed,
        legacy_battery_key=legacy if legacy is not None else first,
    )


def _bound(key: str, device_id: str | None) -> StoredBessBinding:
    return StoredBessBinding(battery_key=key, device_id=device_id)


UNBOUND: Final = StoredBessBinding(battery_key=None, device_id=None)


# --- the rules, in order --------------------------------------------------------


def test_a_stored_record_wins_over_the_snapshot() -> None:
    """Bound to the second battery by its record, though the card is held and the first is the legacy one."""
    record = _bound(SECOND_SERIAL, SECOND_DEVICE)

    identity, kept = resolve(_snapshot(FIRST, SECOND), record, legacy_card_held=True)

    assert kept == record
    assert identity == BessBinding("battery", SECOND_SERIAL, SECOND_DEVICE)


def test_a_stored_unbound_record_wins_over_the_snapshot() -> None:
    identity, kept = resolve(_snapshot(FIRST, SECOND), UNBOUND, legacy_card_held=True)

    assert kept == UNBOUND
    assert identity.mode == "unbound"


def test_no_record_and_no_battery_is_undecided_and_writes_nothing() -> None:
    identity, kept = resolve(_snapshot(), None, legacy_card_held=True)

    assert kept is None
    assert identity == UNDECIDED_BESS_BINDING


def test_a_snapshot_with_no_batteries_map_is_undecided_and_reads_battery() -> None:
    """The flat schema, and an adapter that predates `batteries`: the card reads `battery` as it always did."""
    battery = SpanBatterySnapshot(soe_percentage=62.0)
    snapshot = replace(SpanPanelSnapshotFactory.create(), battery=battery)
    assert snapshot.batteries == {}

    identity, kept = resolve(snapshot, None, legacy_card_held=True)

    assert kept is None
    assert identity.source(snapshot) is battery


def test_one_battery_at_first_sight_is_bound_to_it() -> None:
    identity, kept = resolve(_snapshot(FIRST), None, legacy_card_held=False)

    assert kept == _bound(FIRST_SERIAL, FIRST_DEVICE)
    assert identity == BessBinding("battery", FIRST_SERIAL, FIRST_DEVICE)


def test_several_batteries_with_the_card_held_bind_to_the_legacy_battery() -> None:
    """An upgrade: the card showed the first battery in tree order, so it stays on it."""
    snapshot = _snapshot(FIRST, SECOND)
    assert next(iter(sorted(snapshot.batteries))) == SECOND_SERIAL, "the legacy battery is second by key"

    identity, kept = resolve(snapshot, None, legacy_card_held=True)

    assert kept == _bound(FIRST_SERIAL, FIRST_DEVICE)
    assert identity.source(snapshot) is FIRST


def test_several_batteries_without_the_card_are_unbound_and_written() -> None:
    snapshot = _snapshot(FIRST, SECOND)

    identity, kept = resolve(snapshot, None, legacy_card_held=False)

    assert kept == UNBOUND
    assert identity.mode == "unbound"
    assert identity.source(snapshot) is TOGETHER


# --- what the record does next -----------------------------------------------------


def test_a_bound_record_survives_a_second_battery() -> None:
    _, record = resolve(_snapshot(FIRST), None, legacy_card_held=False)
    assert record is not None
    two = _snapshot(FIRST, SECOND)

    identity, kept = resolve(two, record, legacy_card_held=True)

    assert kept == record
    assert identity.source(two) is FIRST
    assert not identity.has_own_card(FIRST_SERIAL)
    assert identity.has_own_card(SECOND_SERIAL)


def test_an_unbound_record_stays_unbound_when_one_battery_remains() -> None:
    """Never refined: an unbound card read the batteries together, and no one battery is what it showed."""
    one = _snapshot(SECOND)

    identity, kept = resolve(one, UNBOUND, legacy_card_held=True)

    assert kept == UNBOUND
    assert identity.mode == "unbound"
    assert identity.source(one) is SECOND
    assert identity.has_own_card(SECOND_SERIAL)


def test_the_bound_source_of_a_departed_battery_is_empty_not_zero() -> None:
    binding = BessBinding("battery", FIRST_SERIAL, FIRST_DEVICE)
    snapshot_without_it = _snapshot(SECOND)

    source = binding.source(snapshot_without_it)

    assert source.soe_percentage is None
    assert source == SpanBatterySnapshot()


def test_which_batteries_have_a_card_of_their_own_by_mode() -> None:
    assert not BessBinding("battery", FIRST_SERIAL, FIRST_DEVICE).has_own_card(FIRST_SERIAL)
    assert BessBinding("battery", FIRST_SERIAL, FIRST_DEVICE).has_own_card(SECOND_SERIAL)
    assert BessBinding("unbound", None, None).has_own_card(FIRST_SERIAL)
    assert not UNDECIDED_BESS_BINDING.has_own_card(FIRST_SERIAL)


# --- a key that moved ----------------------------------------------------------------


def test_a_moved_key_is_found_by_device_id_and_the_record_follows_it() -> None:
    """A serial that arrived after the library's grace moves the key off the feeding circuit, onto the serial."""
    record = _bound(FEEDING_CIRCUIT, FIRST_DEVICE)
    snapshot = _snapshot(FIRST)

    assert battery_for(snapshot, FEEDING_CIRCUIT, FIRST_DEVICE) is FIRST
    identity, kept = resolve(snapshot, record, legacy_card_held=True)

    assert kept == _bound(FIRST_SERIAL, FIRST_DEVICE)
    assert identity == BessBinding("battery", FIRST_SERIAL, FIRST_DEVICE)


def test_a_key_another_battery_took_is_not_the_bound_battery() -> None:
    """The lower device id takes a serial two batteries share; the other is keyed by its device id.

    The bound battery is still published, under its device id and still
    publishing the serial, so that is what the card reads.
    """
    shared = "tg000000000009xx"
    lower = _battery(shared, "sp3-000000-001-a", 40.0)
    bound_now = replace(
        _battery("sp3-000000-001-b", "sp3-000000-001-b", 90.0), serial_number=shared
    )
    snapshot = _snapshot(bound_now, lower)

    assert battery_for(snapshot, shared, "sp3-000000-001-b") is bound_now
    identity, kept = resolve(snapshot, _bound(shared, "sp3-000000-001-b"), legacy_card_held=True)

    assert kept == _bound("sp3-000000-001-b", "sp3-000000-001-b")
    assert identity.source(snapshot) is bound_now


def test_a_renumbered_device_keeps_its_battery_by_key() -> None:
    """The serial survives a change of device id; with no battery under the old id, the key decides.

    The record follows the battery to its new device id, so a battery the
    panel later gives the old id is never taken for it.
    """
    renumbered = replace(FIRST, device_id="sp3-000000-001-renumbered")
    snapshot = _snapshot(renumbered)

    identity, kept = resolve(snapshot, _bound(FIRST_SERIAL, FIRST_DEVICE), legacy_card_held=True)

    assert identity.source(snapshot) is renumbered
    assert kept == _bound(FIRST_SERIAL, "sp3-000000-001-renumbered")


def test_a_bound_battery_with_no_recorded_device_id_is_read_by_key_alone() -> None:
    snapshot = _snapshot(FIRST)

    assert battery_for(snapshot, FIRST_SERIAL, None) is FIRST
    assert battery_for(snapshot, FEEDING_CIRCUIT, None) == SpanBatterySnapshot()


# --- each other battery's own card ------------------------------------------------------

BOUND_FIRST: Final = BessBinding("battery", FIRST_SERIAL, FIRST_DEVICE)


def test_an_own_card_whose_battery_s_key_moved_moves_with_it() -> None:
    """Keyed by its device id until its serial arrived: the card follows the battery to the serial."""
    snapshot = _snapshot(FIRST, SECOND)
    recorded = {SECOND_DEVICE: SECOND_DEVICE}

    assert own_card_moves(snapshot, BOUND_FIRST, recorded) == {SECOND_DEVICE: SECOND_SERIAL}
    assert own_cards_after(snapshot, BOUND_FIRST, recorded) == {SECOND_DEVICE: SECOND_SERIAL}


def test_a_replaced_battery_under_the_same_device_id_takes_the_card() -> None:
    replacement = _battery("aa000000000003yy", SECOND_DEVICE, 20.0)
    snapshot = _snapshot(FIRST, replacement)

    assert own_card_moves(snapshot, BOUND_FIRST, {SECOND_DEVICE: SECOND_SERIAL}) == {
        SECOND_SERIAL: "aa000000000003yy"
    }


def test_an_unchanged_key_moves_nothing() -> None:
    snapshot = _snapshot(FIRST, SECOND)
    recorded = {SECOND_DEVICE: SECOND_SERIAL}

    assert own_card_moves(snapshot, BOUND_FIRST, recorded) == {}
    assert own_cards_after(snapshot, BOUND_FIRST, recorded) == recorded


def test_a_renumbered_device_under_the_same_key_only_rewrites_the_record() -> None:
    renumbered = replace(SECOND, device_id="sp3-000000-001-renumbered")
    snapshot = _snapshot(FIRST, renumbered)
    recorded = {SECOND_DEVICE: SECOND_SERIAL}

    assert own_card_moves(snapshot, BOUND_FIRST, recorded) == {}
    assert own_cards_after(snapshot, BOUND_FIRST, recorded) == {
        "sp3-000000-001-renumbered": SECOND_SERIAL
    }


def test_a_departed_battery_moves_nothing_and_keeps_its_entry() -> None:
    snapshot = _snapshot(FIRST)
    recorded = {SECOND_DEVICE: SECOND_SERIAL}

    assert own_card_moves(snapshot, BOUND_FIRST, recorded) == {}
    assert own_cards_after(snapshot, BOUND_FIRST, recorded) == recorded


def test_a_key_another_battery_took_moves_the_card_to_its_battery_s_device_id() -> None:
    """The lower device id takes a serial two batteries share, and the card follows its own battery, as `battery_for` does."""
    shared = "tg000000000009xx"
    lower = _battery(shared, "sp3-000000-001-a", 40.0)
    carded = replace(
        _battery("sp3-000000-001-b", "sp3-000000-001-b", 90.0), serial_number=shared
    )
    snapshot = _snapshot(FIRST, carded, lower)

    assert own_card_moves(snapshot, BOUND_FIRST, {"sp3-000000-001-b": shared}) == {
        shared: "sp3-000000-001-b"
    }


def test_a_card_whose_battery_the_battery_card_now_reads_moves_nothing() -> None:
    """Its key is now the bound key, which has no card of its own."""
    moved_onto_bound = replace(SECOND, node_id=FIRST_SERIAL)
    snapshot = replace(_snapshot(SECOND), batteries={FIRST_SERIAL: moved_onto_bound})

    assert own_card_moves(snapshot, BOUND_FIRST, {SECOND_DEVICE: SECOND_SERIAL}) == {}
    assert own_cards_after(snapshot, BOUND_FIRST, {SECOND_DEVICE: SECOND_SERIAL}) == {}


def test_the_record_holds_each_card_this_setup_builds() -> None:
    """Every battery with a card of its own, by its device id; none while nothing is decided."""
    snapshot = _snapshot(FIRST, SECOND)

    assert own_cards_after(snapshot, BessBinding("unbound", None, None), {}) == {
        FIRST_DEVICE: FIRST_SERIAL,
        SECOND_DEVICE: SECOND_SERIAL,
    }
    assert own_cards_after(snapshot, BOUND_FIRST, {}) == {SECOND_DEVICE: SECOND_SERIAL}
    assert own_cards_after(snapshot, UNDECIDED_BESS_BINDING, {}) == {}


# --- a renumbering ----------------------------------------------------------------------

NEWCOMER_SERIAL: Final = "kk000000000003yy"


def _renumbered() -> tuple[SpanBatterySnapshot, SpanBatterySnapshot, SpanPanelSnapshot]:
    """SECOND moved to another device id, and a new battery under the device id it had."""
    moved = replace(SECOND, device_id="sp3-000000-001-renumbered")
    newcomer = _battery(NEWCOMER_SERIAL, SECOND_DEVICE, 20.0)
    return moved, newcomer, _snapshot(FIRST, moved, newcomer)


def test_a_battery_whose_key_is_still_published_is_found_by_it_after_a_renumbering() -> None:
    """The key decides when it still names a battery; the battery now under the old device id is another."""
    moved, _newcomer, snapshot = _renumbered()

    assert battery_for(snapshot, SECOND_SERIAL, SECOND_DEVICE) is moved


def test_a_renumbering_moves_no_own_card() -> None:
    """The card stays with the battery its key names; the newcomer gets one of its own."""
    moved, _newcomer, snapshot = _renumbered()
    recorded = {SECOND_DEVICE: SECOND_SERIAL}

    assert own_card_moves(snapshot, BOUND_FIRST, recorded) == {}
    assert own_cards_after(snapshot, BOUND_FIRST, recorded) == {
        "sp3-000000-001-renumbered": SECOND_SERIAL,
        SECOND_DEVICE: NEWCOMER_SERIAL,
    }


def test_a_renumbering_leaves_the_battery_card_on_its_battery() -> None:
    _moved, newcomer, snapshot = _renumbered()

    identity, _kept = resolve(
        snapshot, _bound(SECOND_SERIAL, SECOND_DEVICE), legacy_card_held=True
    )

    assert identity.source(snapshot) is snapshot.batteries[SECOND_SERIAL]
    assert identity.source(snapshot) is not newcomer


# --- the stored file -------------------------------------------------------------------


def test_own_cards_are_read_back_apart_from_the_binding() -> None:
    """An unreadable entry costs only itself: the binding is read as before."""
    stored = {"battery_key": FIRST_SERIAL, "device_id": FIRST_DEVICE, "own_cards": {"d": "k"}}

    assert read_own_cards(stored) == {"d": "k"}
    assert read_record(stored) == _bound(FIRST_SERIAL, FIRST_DEVICE)
    assert read_own_cards({"own_cards": {"d": 7, "e": "k"}}) == {"e": "k"}
    assert read_own_cards({"own_cards": ["k"]}) == {}
    assert read_own_cards({"battery_key": None, "device_id": None}) == {}
    assert read_own_cards(None) == {}


def test_a_record_is_read_back_only_in_the_shape_this_module_writes() -> None:
    assert read_record({"battery_key": FIRST_SERIAL, "device_id": FIRST_DEVICE}) == _bound(
        FIRST_SERIAL, FIRST_DEVICE
    )
    assert read_record({"battery_key": None, "device_id": None}) == UNBOUND
    assert read_record(None) is None
    assert read_record({"battery_key": FIRST_SERIAL}) is None
    assert read_record({"battery_key": 7, "device_id": None}) is None
    assert read_record({"battery_key": None, "device_id": 7}) is None
    assert read_record([FIRST_SERIAL]) is None
