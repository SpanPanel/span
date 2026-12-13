"""A sub-device card's hardware identity: which rows it shows, and what may be written to them.

A sub-device card shows a manufacturer, a model and, depending on the card, a
serial number, a hardware revision and a firmware version. Two writers put
them in the device registry: setup, through the `DeviceInfo` each entity
carries (`util.resolve_sub_device_info`), and the running session, through
`sub_device_identity`. Both decide what to write here, by one rule, so a
restart and the next snapshot can never disagree about a card.

The rule, for a card the entry already has:

- **While the unit is the same, an unpublished value is unknown.** A row the
  panel has not published (None, or an empty string) is left as the registry
  stores it, published or fallback; it is never cleared and never replaced by
  a fallback. That covers a snapshot taken before the panel replayed a
  device's `info` values.
- **A changed serial is another unit.** Where the card shows a serial, the
  panel publishes one, the registry stores one, and the two differ once
  surrounding whitespace is stripped from both, every row
  is the new unit's: what it publishes is written, and what it does not is
  cleared, so a battery replaced under the same device id never keeps the old
  unit's firmware or model.
- **No serial published, or none stored yet, is not a change of unit.** A
  serial arriving after the card was created is a late value, not a
  replacement.

A card the entry does not have yet is created with what the panel publishes,
and with a fallback manufacturer and model where it has published neither, so
a new card never shows neither. Fallbacks are never written to a card that
exists.

Core is what makes the rule expressible: it writes every `DeviceInfo` field
and every `async_update_device` argument it is given to a device it already
has, `None` included, which clears it, and leaves alone every one it is not
given. So a row left alone is one left out (`IdentityRows`), and nothing here
names Core's sentinel for an unset field.
"""

from __future__ import annotations

from typing import Final, Literal, NotRequired, ReadOnly, TypedDict

from span_panel_api import (
    SpanBatterySnapshot,
    SpanEvseSnapshot,
    SpanMidSnapshot,
    SpanPVSnapshot,
)

type IdentityRow = Literal["manufacturer", "model", "serial_number", "hw_version", "sw_version"]
"""An identity row a card can show, named as `DeviceInfo` and `async_update_device` name it."""

IDENTITY_ROWS: Final[tuple[IdentityRow, ...]] = (
    "manufacturer",
    "model",
    "serial_number",
    "hw_version",
    "sw_version",
)


class CardIdentity(TypedDict):
    """The identity rows a sub-device's card shows, as the panel publishes them now.

    None for a row the panel has not published. A row the card does not show
    at all is absent: the Solar and inverter cards show no serial, and only
    the MID's shows a hardware revision. Those are never written, whatever
    the panel publishes.
    """

    manufacturer: ReadOnly[str | None]
    model: ReadOnly[str | None]
    serial_number: ReadOnly[NotRequired[str | None]]
    """Stripped of surrounding whitespace (`_serial`): what is written, and what is compared."""
    hw_version: ReadOnly[NotRequired[str | None]]
    sw_version: ReadOnly[str | None]


class IdentityRows(TypedDict, total=False):
    """What to write to each identity row: a value, or None to clear it. A row absent is left as the registry stores it.

    Keyed as `DeviceInfo` and `async_update_device` take them, so it is passed
    to either as keyword arguments.
    """

    manufacturer: str | None
    model: str | None
    serial_number: str | None
    hw_version: str | None
    sw_version: str | None


def battery_identity(battery: SpanBatterySnapshot) -> CardIdentity:
    """Return the rows a battery's card shows, the battery card's or its own, as `battery` publishes them."""
    return CardIdentity(
        manufacturer=battery.vendor_name,
        # `model` is the human designation, which the BESS publishes as `info/model`.
        model=battery.model,
        serial_number=_serial(battery.serial_number),
        sw_version=battery.software_version,
    )


def mid_identity(mid: SpanMidSnapshot) -> CardIdentity:
    """Return the rows the MID's card shows, as `mid` publishes them.

    Read without a schema or version gate, deliberately: r202633 documents the
    firmware and hardware versions on the MID's `info` node, and `has_mid`
    keeps every caller off a panel that declares no MID.
    """
    return CardIdentity(
        manufacturer=mid.vendor_name,
        model=mid.model,
        serial_number=_serial(mid.serial_number),
        hw_version=mid.hardware_version,
        sw_version=mid.software_version,
    )


def evse_identity(evse: SpanEvseSnapshot) -> CardIdentity:
    """Return the rows a charger's card shows, as `evse` publishes them."""
    return CardIdentity(
        manufacturer=evse.vendor_name,
        model=evse.model,
        serial_number=_serial(evse.serial_number),
        sw_version=evse.software_version,
    )


def pv_identity(pv: SpanPVSnapshot) -> CardIdentity:
    """Return the rows the Solar card or an inverter's own card shows, as `pv` publishes them.

    No serial: `util.pv_device_info` says why neither the card nor its
    identifier carries one.
    """
    return CardIdentity(
        manufacturer=pv.vendor_name,
        model=pv.model,
        sw_version=pv.software_version,
    )


def _serial(value: str | None) -> str | None:
    """Return a published serial without surrounding whitespace, or None where nothing is left.

    The library passes a serial through as the panel publishes it, while
    `bess_binding` keys a battery by it stripped. Stripped here too, so a
    serial republished with a stray space is the same unit, not another one
    whose unpublished rows would be cleared, and the card stores it clean.
    """
    stripped = value.strip() if value else ""
    return stripped or None


def _published(value: str | None) -> str | None:
    """Return a value the panel publishes, or None where it publishes none (None or an empty string)."""
    return value or None


def is_another_unit(identity: CardIdentity, stored_serial: str | None) -> bool:
    """Whether the card now describes a different unit: the published serial differs from a stored one.

    Only a card that shows a serial can tell, and only once both sides have
    one: no serial published, or none stored yet, is not a change of unit.
    Compared stripped, as the published one already is (`_serial`), so a
    serial stored before it was stripped is not taken for another unit.
    """
    current = _published(identity.get("serial_number"))
    stored = stored_serial.strip() if stored_serial else ""
    return current is not None and bool(stored) and current != stored


def rows_for_existing(identity: CardIdentity, stored_serial: str | None) -> IdentityRows:
    """Return what to write to a card the entry already has, whose stored serial is `stored_serial`.

    A published value always; for an unpublished one, None where the card now
    describes another unit (`is_another_unit`), else nothing, so the stored
    value stands. A row the card does not show is never in it.
    """
    another_unit = is_another_unit(identity, stored_serial)
    rows = IdentityRows()
    for row in IDENTITY_ROWS:
        if row not in identity:
            continue
        value = _published(identity[row])
        if value is not None or another_unit:
            rows[row] = value
    return rows


def rows_for_new(
    identity: CardIdentity, fallback_manufacturer: str, fallback_model: str
) -> IdentityRows:
    """Return what a new card is created with: what the panel publishes, and the fallbacks where it has no manufacturer or model."""
    rows = IdentityRows(
        manufacturer=_published(identity["manufacturer"]) or fallback_manufacturer,
        model=_published(identity["model"]) or fallback_model,
    )
    for row in IDENTITY_ROWS:
        if row not in rows and (value := _published(identity.get(row))) is not None:
            rows[row] = value
    return rows
