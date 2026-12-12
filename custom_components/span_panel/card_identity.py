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

Core is what makes the rule expressible: it writes every set `DeviceInfo`
field to a device it already has, `None` included, which clears it, and
leaves only an unset (UNDEFINED) field alone.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.helpers.typing import UNDEFINED, UndefinedType
from span_panel_api import (
    SpanBatterySnapshot,
    SpanEvseSnapshot,
    SpanMidSnapshot,
    SpanPVSnapshot,
)


@dataclass(frozen=True, slots=True)
class CardIdentity:
    """The identity rows a sub-device's card shows, as the panel publishes them now.

    None for a row the panel has not published. UNDEFINED for a row the card
    does not show at all: the Solar and inverter cards show no serial, and
    only the MID's shows a hardware revision. Those are never written,
    whatever the panel publishes.
    """

    manufacturer: str | None
    model: str | None
    serial_number: str | None | UndefinedType
    """Stripped of surrounding whitespace (`_serial`): what is written, and what is compared."""
    hw_version: str | None | UndefinedType
    sw_version: str | None


@dataclass(frozen=True, slots=True)
class IdentityRows:
    """What to write to each identity row: a value, None to clear it, or UNDEFINED to leave it."""

    manufacturer: str | None | UndefinedType
    model: str | None | UndefinedType
    serial_number: str | None | UndefinedType
    hw_version: str | None | UndefinedType
    sw_version: str | None | UndefinedType


def battery_identity(battery: SpanBatterySnapshot) -> CardIdentity:
    """Return the rows a battery's card shows, the battery card's or its own, as `battery` publishes them."""
    return CardIdentity(
        manufacturer=battery.vendor_name,
        # `model` is the human designation, which the BESS publishes as `info/model`.
        model=battery.model,
        serial_number=_serial(battery.serial_number),
        hw_version=UNDEFINED,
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
        hw_version=UNDEFINED,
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
        serial_number=UNDEFINED,
        hw_version=UNDEFINED,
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


def published(value: str | None) -> str | UndefinedType:
    """Return a value the panel publishes, or UNDEFINED where it publishes none (None or an empty string)."""
    return value if value else UNDEFINED


def is_another_unit(identity: CardIdentity, stored_serial: str | None) -> bool:
    """Whether the card now describes a different unit: the published serial differs from a stored one.

    Only a card that shows a serial can tell, and only once both sides have
    one: no serial published, or none stored yet, is not a change of unit.
    Compared stripped, as the published one already is (`_serial`), so a
    serial stored before it was stripped is not taken for another unit.
    """
    serial = identity.serial_number
    if serial is UNDEFINED:
        return False
    current = published(serial)
    stored = stored_serial.strip() if stored_serial else ""
    return current is not UNDEFINED and bool(stored) and current != stored


def rows_for_existing(identity: CardIdentity, stored_serial: str | None) -> IdentityRows:
    """Return what to write to a card the entry already has, whose stored serial is `stored_serial`.

    A published value always; for an unpublished one, None where the card now
    describes another unit (`is_another_unit`), else UNDEFINED, so the stored
    value stands. A row the card does not show is always UNDEFINED.
    """
    another_unit = is_another_unit(identity, stored_serial)

    def row(value: str | None | UndefinedType) -> str | None | UndefinedType:
        if value is UNDEFINED:
            return UNDEFINED
        current = published(value)
        if current is UNDEFINED and another_unit:
            return None
        return current

    return IdentityRows(
        manufacturer=row(identity.manufacturer),
        model=row(identity.model),
        serial_number=row(identity.serial_number),
        hw_version=row(identity.hw_version),
        sw_version=row(identity.sw_version),
    )


def rows_for_new(
    identity: CardIdentity, fallback_manufacturer: str, fallback_model: str
) -> IdentityRows:
    """Return what a new card is created with: what the panel publishes, and the fallbacks where it has no manufacturer or model."""
    manufacturer = published(identity.manufacturer)
    model = published(identity.model)

    def row(value: str | None | UndefinedType) -> str | UndefinedType:
        return UNDEFINED if value is UNDEFINED else published(value)

    return IdentityRows(
        manufacturer=fallback_manufacturer if manufacturer is UNDEFINED else manufacturer,
        model=fallback_model if model is UNDEFINED else model,
        serial_number=row(identity.serial_number),
        hw_version=row(identity.hw_version),
        sw_version=row(identity.sw_version),
    )
