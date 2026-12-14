"""Each sub-device card's identifier has one builder, which its card, an extension on it and the classifier agree on.

The battery's `{panel serial}_bess`, the microgrid interconnect's
`{panel serial}_mid` and each charger's `{panel serial}_evse_{node id}` are
built in `util` alone. The card's `DeviceInfo` and
`extension.extension_device_identifier` both ask there, and
`classify_sub_device_identifier` reads the kind back by the token each
carries directly after the panel's identifier, and never from the key after
it. The identifiers are pinned to what every installed card carries;
the expected records hold every capture's devices to them.
"""

from __future__ import annotations

from typing import Final

import pytest
from span_panel_api import ExtensionSubject

from custom_components.span_panel.adoption import adopted_identifier
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.extension import extension_device_identifier
from custom_components.span_panel.id_builder import build_circuit_device_identifier
from custom_components.span_panel.util import (
    SUB_DEVICE_BESS,
    SUB_DEVICE_EVSE,
    SUB_DEVICE_MID,
    SUB_DEVICE_PV,
    battery_key_of_device_identifier,
    bess_device_identifier,
    bess_device_info,
    bess_unit_device_identifier,
    classify_sub_device_identifier,
    evse_device_identifier,
    evse_device_info,
    mid_device_identifier,
    mid_device_info,
    pv_device_identifier,
    pv_inverter_device_identifier,
)

from .captures_replay import capture, snapshot

CAPTURE: Final = "r202639-d"
"""A capture with a battery, a microgrid interconnect and a charger, whose snapshots the cards are built from."""

PANEL_DEVICE: Final = "panel-device"

PANEL: Final = "nt-1"
"""A synthetic panel serial, the identifier every sub-device's identifier starts with."""


def test_the_battery_card_has_one_builder() -> None:
    replayed = snapshot(capture(CAPTURE).tree())
    panel = replayed.serial_number
    identifier = bess_device_identifier(panel)
    assert identifier == f"{panel}_bess"
    info = bess_device_info(panel, replayed.battery, "Span Panel", panel_device_id=PANEL_DEVICE)
    assert info.device_info(None).identifiers == {(DOMAIN, identifier)}
    assert info.identifier == (DOMAIN, identifier)
    assert extension_device_identifier(panel, ExtensionSubject(kind="battery")) == identifier
    assert classify_sub_device_identifier(identifier, panel) == SUB_DEVICE_BESS


def test_the_microgrid_interconnect_card_has_one_builder() -> None:
    replayed = snapshot(capture(CAPTURE).tree())
    panel = replayed.serial_number
    assert replayed.mid is not None
    identifier = mid_device_identifier(panel)
    assert identifier == f"{panel}_mid"
    info = mid_device_info(panel, replayed.mid, "Span Panel", panel_device_id=PANEL_DEVICE)
    assert info.device_info(None).identifiers == {(DOMAIN, identifier)}
    assert info.identifier == (DOMAIN, identifier)
    assert extension_device_identifier(panel, ExtensionSubject(kind="mid")) == identifier
    assert classify_sub_device_identifier(identifier, panel) == SUB_DEVICE_MID


def test_a_chargers_card_has_one_builder() -> None:
    replayed = snapshot(capture(CAPTURE).tree())
    panel = replayed.serial_number
    (charger,) = replayed.evse.values()
    identifier = evse_device_identifier(panel, charger.node_id)
    assert identifier == f"{panel}_evse_{charger.node_id}"
    info = evse_device_info(panel, charger, "Span Panel", panel_device_id=PANEL_DEVICE)
    assert info.device_info(None).identifiers == {(DOMAIN, identifier)}
    assert info.identifier == (DOMAIN, identifier)
    subject = ExtensionSubject(kind="evse", instance_key=charger.node_id)
    assert extension_device_identifier(panel, subject) == identifier
    assert classify_sub_device_identifier(identifier, panel) == SUB_DEVICE_EVSE


# ---------------------------------------------------------------------------
# The kind is the token after the panel's identifier; what follows it is opaque
# ---------------------------------------------------------------------------

CIRCUIT: Final = "0ab966b95f92a6a51ec548485aa85f54"
"""A circuit id as a panel on the older ids publishes it."""

NEW_CIRCUIT: Final = f"{PANEL}-0123456789abcdef-1-16-12"
"""A circuit id as a panel on the newer ids publishes it."""


@pytest.mark.parametrize(
    ("identifier", "kind"),
    [
        (PANEL, None),
        (build_circuit_device_identifier(PANEL, CIRCUIT), None),
        (build_circuit_device_identifier(PANEL, NEW_CIRCUIT), None),
        (bess_device_identifier(PANEL), SUB_DEVICE_BESS),
        (mid_device_identifier(PANEL), SUB_DEVICE_MID),
        (pv_device_identifier(PANEL), SUB_DEVICE_PV),
        (pv_inverter_device_identifier(PANEL, CIRCUIT), SUB_DEVICE_PV),
        (pv_inverter_device_identifier(PANEL, NEW_CIRCUIT), SUB_DEVICE_PV),
        (pv_inverter_device_identifier(PANEL, "pv-2"), SUB_DEVICE_PV),
        (evse_device_identifier(PANEL, "evse-0"), SUB_DEVICE_EVSE),
        (evse_device_identifier(PANEL, "SN-EVSE-001"), SUB_DEVICE_EVSE),
        (evse_device_identifier(PANEL, "inverter_pv"), SUB_DEVICE_EVSE),
        (evse_device_identifier(PANEL, "garage_bess"), SUB_DEVICE_EVSE),
        (adopted_identifier(PANEL, "generator-1"), None),
        (adopted_identifier(PANEL, "some-pv"), None),
        (adopted_identifier(PANEL, "an_evse_thing"), None),
        (adopted_identifier(PANEL, "ends-in-mid"), None),
        (adopted_identifier(PANEL, "bess"), None),
    ],
)
def test_every_identifier_an_install_holds_keeps_its_kind(
    identifier: str, kind: str | None
) -> None:
    """Each identifier shape a release before own battery cards wrote classifies as it did then.

    The kinds are spelled out rather than derived: they are what the topology
    command reported for these devices, and a dashboard renders by them.
    """
    assert classify_sub_device_identifier(identifier, PANEL) == kind


@pytest.mark.parametrize(
    "serial", ["DRV_bess_7", "DRV_bess", "DRV_mid", "DRV_pv_1", "DRV_adopted_x"]
)
def test_a_charger_whose_serial_holds_another_kind_s_token_is_a_charger(serial: str) -> None:
    """A charger's key is its serial, free text, so nothing in it is read as a kind."""
    identifier = evse_device_identifier(PANEL, serial)
    assert classify_sub_device_identifier(identifier, PANEL) == SUB_DEVICE_EVSE
    assert battery_key_of_device_identifier(PANEL, identifier) is None


@pytest.mark.parametrize("key", ["TG_evse_1", "TG_pv_2", "TG_pv", "TG_mid", "TG_adopted_3"])
def test_a_battery_whose_key_holds_another_kind_s_token_is_a_battery(key: str) -> None:
    """A battery's key is usually its vendor's serial, free text, so nothing in it is read as a kind."""
    identifier = bess_unit_device_identifier(PANEL, key)
    assert classify_sub_device_identifier(identifier, PANEL) == SUB_DEVICE_BESS
    assert battery_key_of_device_identifier(PANEL, identifier) == key


def test_another_panel_s_cards_are_not_this_panel_s() -> None:
    """Anchored on the panel's identifier: a card of another panel names no kind here."""
    for identifier in (
        bess_device_identifier("nt-2"),
        bess_unit_device_identifier("nt-2", "k"),
        evse_device_identifier("nt-2", "evse-0"),
    ):
        assert classify_sub_device_identifier(identifier, PANEL) is None
