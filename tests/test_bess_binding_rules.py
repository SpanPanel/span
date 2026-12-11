"""Which battery the battery card's entities read, decided over plain snapshots.

Each `resolve` rule in order, what a bound or unbound card reads, and how the
one lookup finds a bound battery whose key moved. The serials, device ids and
circuit ids here are synthetic.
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

    The bound battery is still published, under its device id, so that is what the card reads.
    """
    shared = "tg000000000009xx"
    lower = _battery(shared, "sp3-000000-001-a", 40.0)
    bound_now = _battery("sp3-000000-001-b", "sp3-000000-001-b", 90.0)
    snapshot = _snapshot(bound_now, lower)

    assert battery_for(snapshot, shared, "sp3-000000-001-b") is bound_now
    identity, kept = resolve(snapshot, _bound(shared, "sp3-000000-001-b"), legacy_card_held=True)

    assert kept == _bound("sp3-000000-001-b", "sp3-000000-001-b")
    assert identity.source(snapshot) is bound_now


def test_a_renumbered_device_keeps_its_battery_by_key() -> None:
    """The serial survives a change of device id; with no battery under the old id, the key decides."""
    renumbered = replace(FIRST, device_id="sp3-000000-001-renumbered")
    snapshot = _snapshot(renumbered)

    identity, kept = resolve(snapshot, _bound(FIRST_SERIAL, FIRST_DEVICE), legacy_card_held=True)

    assert identity.source(snapshot) is renumbered
    assert kept == _bound(FIRST_SERIAL, FIRST_DEVICE), "the key did not move, so nothing is rewritten"


def test_a_bound_battery_with_no_recorded_device_id_is_read_by_key_alone() -> None:
    snapshot = _snapshot(FIRST)

    assert battery_for(snapshot, FIRST_SERIAL, None) is FIRST
    assert battery_for(snapshot, FEEDING_CIRCUIT, None) == SpanBatterySnapshot()


# --- the stored file -------------------------------------------------------------------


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
