"""Helper functions for Span Panel integration."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import replace
from hashlib import sha256
import logging
import re
from typing import Final, TypedDict

from homeassistant.helpers import entity_registry as er
from span_panel_api import (
    ConnectionPoint,
    SpanBatterySnapshot,
    SpanCircuitSnapshot,
    SpanPanelSnapshot,
    SpanPVSnapshot,
    shared_meter_groups,
)

from .entity_resolver import (  # noqa: F401
    build_bess_unique_id_for_entry,
    build_bess_unit_unique_id_for_entry,
    build_binary_sensor_unique_id_for_entry,
    build_evse_unique_id_for_entry,
    build_mid_unique_id_for_entry,
    build_pv_inverter_unique_id_for_entry,
    build_select_unique_id_for_entry,
    build_switch_unique_id_for_entry,
    construct_circuit_unique_id_for_entry,
    construct_panel_unique_id_for_entry,
    construct_synthetic_unique_id_for_entry,
    entity_id_in_entry,
    get_device_identifier_for_entry,
    resolve_evse_display_suffix,
)
from .id_builder import (  # noqa: F401
    ALL_SUFFIX_MAPPINGS,
    CIRCUIT_SUFFIX_MAPPING,
    PANEL_ENTITY_SUFFIX_MAPPING,
    PANEL_SUFFIX_MAPPING,
    build_bess_unique_id,
    build_bess_unit_unique_id,
    build_binary_sensor_unique_id,
    build_circuit_unique_id,
    build_evse_unique_id,
    build_mid_unique_id,
    build_panel_unique_id,
    build_pv_inverter_unique_id,
    build_select_unique_id,
    build_switch_unique_id,
    construct_binary_sensor_unique_id,
    construct_circuit_unique_id,
    construct_panel_unique_id,
    construct_select_unique_id,
    construct_switch_unique_id,
    construct_synthetic_unique_id,
    get_panel_entity_suffix,
    get_suffix_from_sensor_key,
    get_user_friendly_suffix,
    match_circuit_id,
)
from .solar_sources import solar_sources

__all__ = [
    "ALL_SUFFIX_MAPPINGS",
    "CIRCUIT_SUFFIX_MAPPING",
    "PANEL_ENTITY_SUFFIX_MAPPING",
    "PANEL_SUFFIX_MAPPING",
    "CircuitFacts",
    "adopted_capability_tokens",
    "declares_unit_count",
    "build_bess_unique_id",
    "build_bess_unit_unique_id",
    "build_mid_unique_id",
    "build_bess_unique_id_for_entry",
    "build_bess_unit_unique_id_for_entry",
    "build_mid_unique_id_for_entry",
    "build_binary_sensor_unique_id",
    "build_binary_sensor_unique_id_for_entry",
    "build_circuit_unique_id",
    "build_evse_unique_id",
    "build_evse_unique_id_for_entry",
    "build_panel_unique_id",
    "build_pv_inverter_unique_id",
    "build_pv_inverter_unique_id_for_entry",
    "build_select_unique_id",
    "build_select_unique_id_for_entry",
    "build_switch_unique_id",
    "build_switch_unique_id_for_entry",
    "circuit_device_name",
    "circuit_facts",
    "circuit_has_a_breaker_switch",
    "circuit_has_a_priority_select",
    "circuit_has_a_relay",
    "construct_binary_sensor_unique_id",
    "construct_circuit_identifier_from_tabs",
    "construct_circuit_label",
    "construct_shared_with_attribute",
    "construct_shared_with_attributes",
    "construct_circuit_unique_id",
    "construct_circuit_unique_id_for_entry",
    "construct_panel_unique_id",
    "construct_panel_unique_id_for_entry",
    "construct_select_unique_id",
    "construct_switch_unique_id",
    "construct_synthetic_unique_id",
    "construct_synthetic_unique_id_for_entry",
    "construct_tabs_attribute",
    "construct_voltage_attribute",
    "detect_capabilities",
    "er",
    "get_device_identifier_for_entry",
    "get_panel_entity_suffix",
    "get_suffix_from_sensor_key",
    "get_user_friendly_suffix",
    "has_bess",
    "has_evse",
    "has_mid",
    "has_power_flows",
    "has_pv",
    "has_shed_forecast",
    "has_solar_source",
    "identity_digest",
    "per_device_capability_tokens",
    "pv_inverter_capability_tokens",
    "match_circuit_id",
    "outside_meter_label",
    "remove_withdrawn_controls",
    "resolve_battery_display_suffix",
    "resolve_battery_display_suffixes",
    "resolve_evse_display_suffix",
    "resolve_pv_display_suffix",
    "resolve_pv_display_suffixes",
    "shared_relay_groups",
]

_LOGGER = logging.getLogger(__name__)


def circuit_has_a_relay(circuit: SpanCircuitSnapshot) -> bool:
    """Whether the circuit declares a relay at all, controllable or locked.

    The snapshot carries no flag of its own for this; the two it does carry
    answer it between them. The adapter sets `always_on` only where a `switch`
    is declared and is not controllable, and reads `is_user_controllable` from
    `switch/relay-controllable`, defaulting it to whether a `switch` is
    declared. So both are false where no `switch` node is declared, with one
    exception the adapter does not rule out: it reads a `relay-controllable`
    value before it consults the declaration, so a value left retained from a
    `switch` the device has since stopped declaring still answers.

    Read from the declaration, never from `relay_state`: an `UNKNOWN` relay
    state is a relay that has not reported, not a relay that is not there.
    """
    return circuit.is_user_controllable or circuit.always_on


def circuit_has_a_breaker_switch(circuit: SpanCircuitSnapshot) -> bool:
    """Whether this circuit gets a breaker switch at all.

    One predicate, read by `switch.async_setup_entry` when it decides what to
    create and by the coordinator when it decides whether that answer has moved
    since setup. A second copy would drift, and the drift would be invisible: a
    switch left on the dashboard offering a control the panel refuses, or a
    circuit the panel has commissioned that never grows the switch it earned.

    It lives here rather than in `switch.py` because the coordinator is the only
    reader that sees every circuit, and `switch.py` imports the coordinator --
    so the predicate has to sit below both of them.

    The panel's declaration decides, for every circuit alike: a circuit that
    feeds a charger or an inverter gets a switch exactly when the panel
    declares its relay controllable, as any other circuit does. What a circuit
    feeds is not a reason to withhold a control the panel offers on it.
    """
    return circuit.is_user_controllable


def circuit_has_a_priority_select(circuit: SpanCircuitSnapshot) -> bool:
    """Whether this circuit gets a shed-priority select at all.

    The companion of `circuit_has_a_breaker_switch`, and read by the same two
    callers for the same reason: `select.async_setup_entry` to decide what to
    create, the coordinator to notice the answer changing under a live entry.

    Priority settability is its own commissioning flag, not the relay's. v1.0
    expresses never-backup as the absence of `$settable` on
    `load-shed/priority`, which the adapter carries here.

    Like the switch, decided by the panel's declaration alone, whatever the
    circuit feeds.
    """
    return circuit.is_user_controllable and not circuit.is_never_backup


def remove_withdrawn_controls(
    registry: er.EntityRegistry,
    entry_id: str,
    domain: str,
    circuits: Mapping[str, SpanCircuitSnapshot],
    qualifies: Callable[[SpanCircuitSnapshot], bool],
    unique_id_for: Callable[[str], str],
) -> list[str]:
    """Remove this entry's control for every circuit that no longer qualifies for one.

    Called by each control platform's `async_setup_entry` with the predicate and
    unique-id builder it creates with, so creation and removal cannot disagree.
    Setup sees every path a withdrawal takes: a change while running, which
    reloads; a change across a restart; and an upgrade from a release that left
    the control orphaned.

    Removed rather than disabled. A disabled control could be enabled again by a
    user while the panel refuses it, and would stay listed for a control that does
    not exist. Core keeps the removed entry's tombstone while the config entry
    exists, so a control the panel offers again returns with its entity id, name,
    area and the rest of the user's customisations.

    Only circuits in `circuits` -- the setup snapshot -- are judged. A circuit
    absent from it is never a withdrawal (see the coordinator's
    `_check_settability_change`). Only this entry's registration is removed:
    `entity_id_in_entry` ignores another entry holding the same unique id.

    Returns the entity ids removed.
    """
    removed: list[str] = []
    for circuit_id, circuit in circuits.items():
        if qualifies(circuit):
            continue
        entity_id = entity_id_in_entry(registry, entry_id, domain, unique_id_for(circuit_id))
        if entity_id is None:
            continue
        registry.async_remove(entity_id)
        _LOGGER.info(
            "Removed %s: the panel no longer offers this control on circuit %s",
            entity_id,
            circuit_id,
        )
        removed.append(entity_id)
    return removed


def construct_circuit_identifier_from_tabs(tabs: list[int], circuit_id: str = "") -> str:
    """Build a human-readable circuit identifier from tab positions.

    Used as a fallback when a circuit has no panel-assigned name.

    **`Circuit {circuit_id}` where there are no tabs, kept on purpose.** No name
    is built from a wire id where anything else can name the circuit. A meter
    outside the panel never has tabs, and is named by `outside_meter_label`
    wherever it is named: its device and entities (`circuit_device_name`), an
    inverter it feeds (`resolve_pv_display_suffix`), a message or attribute
    naming it (`construct_circuit_label`).

    No captured remote CT has a breaker switch or a priority select: each
    declares a meter, and on r202645 its connection point, and no `switch` or
    `load-shed` node, so the controls' gates (`circuit_has_a_breaker_switch`,
    `circuit_has_a_priority_select`) create neither. Nothing else holds that.
    A meter outside the panel that declared a `switch` node the user may
    operate would get a breaker switch, and with a settable `load-shed`
    priority a priority select as well. Their circuit-numbers identifiers come
    here directly, so in circuit-numbers mode their entity ids would be
    composed from `Circuit {circuit_id}`.

    What still reaches this without tabs is a hosted circuit whose spaces are
    declared and carry no value yet, and a message about a circuit that has
    left the snapshot, which nothing else names. The first is transient, the
    spaces arriving with the rest of the tree, and whatever name it takes here
    is the one entity ids are composed from at creation: any other placeholder
    would be baked into them just the same, while this one at least names the
    circuit uniquely.

    Args:
        tabs: Every panel position the breaker occupies
        circuit_id: Fallback identifier when tabs are unavailable

    Returns:
        String like "Circuit 30 32" for a two-pole breaker or "Circuit 15" for a
        single-pole one, naming every position however many there are

    """
    if tabs:
        return "Circuit " + " ".join(str(tab) for tab in sorted(tabs))
    return f"Circuit {circuit_id}"


OUTSIDE_METER_LABEL_FORMAT: Final = "Remote CT {}"
"""How a meter without a breaker space is named, filled by `outside_meter_label`."""

_TRAILING_DIGITS: Final = re.compile(r"(\d+)$")


def outside_meter_label(circuit_id: str) -> str:
    """Name a meter that has no breaker space, from its own id alone.

    Such a meter publishes no name and occupies no position, so neither the
    panel's name nor the breaker-position fallback can name it. The id's
    trailing number names it where there is one, and the whole id otherwise.
    Nothing else feeds the label: another meter appearing or leaving never
    renames this one, and the entity names and the topology rows both call
    here, so they always agree.
    """
    match = _TRAILING_DIGITS.search(circuit_id)
    return OUTSIDE_METER_LABEL_FORMAT.format(match.group(1) if match else circuit_id)


def circuit_device_name(circuit: SpanCircuitSnapshot, circuit_id: str) -> str:
    """Name a circuit's own device, which Home Assistant composes each of its entities' names from.

    One helper for everything that registers a circuit's device, so the device
    is named the same whichever of them registers it. In order:

    1. a meter outside the panel takes `outside_meter_label`, whatever name it
       carries, as its entities and topology row do;
    2. otherwise the panel's name for the circuit;
    3. otherwise "Solar" for an unnamed solar circuit, as its entities have
       been named since v1;
    4. otherwise its breaker positions, such as "Circuit 30 32".

    An unnamed charger circuit takes its positions, not "EV Charger". The
    sensors of the circuit a charger's device is fed by live on that device, so
    the circuit's own device holds only the breaker switch and priority select,
    whose names already use the positions. A second circuit feeding the same
    charger keeps its sensors on its own device, where an unnamed one's change
    from "EV Charger" to its positions.
    """
    if circuit.measures_outside_panel:
        return outside_meter_label(circuit_id)
    if circuit.name:
        return circuit.name
    if circuit.device_type == "pv":
        return "Solar"
    return construct_circuit_identifier_from_tabs(circuit.tabs, circuit_id)


def construct_circuit_label(circuit: SpanCircuitSnapshot | None, circuit_id: str) -> str:
    """Name a circuit by the panel's name for it, for a message addressed to its owner.

    The panel's own name where there is one, and the tab identifier otherwise,
    so a message names a circuit the user knows rather than a wire UUID. A
    meter outside the panel has no tabs, and takes `outside_meter_label`, as
    its own device does. `None` is accepted for a circuit the snapshot does
    not hold, which `construct_shared_with_attribute` passes for a peer the
    snapshot lacks.
    """
    if circuit is not None and circuit.measures_outside_panel:
        return outside_meter_label(circuit_id)
    if circuit is not None and circuit.name:
        return circuit.name
    tabs = circuit.tabs if circuit is not None else []
    return construct_circuit_identifier_from_tabs(tabs, circuit_id)


def construct_shared_with_attribute(
    snapshot: SpanPanelSnapshot, peer_ids: tuple[str, ...] | None
) -> list[str] | None:
    """Name the circuits a meter or relay is shared with, as their owner knows them.

    Each peer by its panel name, or by its breaker positions where it has none
    (`construct_circuit_label`), never by its id. None where the circuit does not
    say whom it shares with, so a circuit that shares nothing carries no
    attribute; an empty list where it says so and names no circuit the panel has.
    """
    if peer_ids is None:
        return None
    return [construct_circuit_label(snapshot.circuits.get(peer), peer) for peer in peer_ids]


def construct_shared_with_attributes(
    snapshot: SpanPanelSnapshot, circuit: SpanCircuitSnapshot
) -> dict[str, list[str]]:
    """Return the `meter_shared_with` and `relay_shared_with` attributes of a circuit's entities.

    Each only where the circuit says whom it shares that hardware with. The
    peers' readings are the same meter's, so nothing here or anywhere else
    adds them up.
    """
    attributes: dict[str, list[str]] = {}
    meter = construct_shared_with_attribute(snapshot, circuit.meter_shared_with)
    if meter is not None:
        attributes["meter_shared_with"] = meter
    relay = construct_shared_with_attribute(snapshot, circuit.relay_shared_with)
    if relay is not None:
        attributes["relay_shared_with"] = relay
    return attributes


def shared_relay_groups(circuits: Mapping[str, SpanCircuitSnapshot]) -> dict[str, tuple[str, ...]]:
    """Group the circuits one relay switches, keyed by their first member.

    The library groups by meter; a relay's peers form groups by the same rule,
    so its one implementation is reused over each circuit's relay peers rather
    than copied here.
    """
    return shared_meter_groups(
        {
            circuit_id: replace(circuit, meter_shared_with=circuit.relay_shared_with)
            for circuit_id, circuit in circuits.items()
        }
    )


def construct_tabs_attribute(circuit: SpanCircuitSnapshot) -> str | None:
    """Construct tabs attribute string from circuit data.

    Names every position the breaker occupies, however many that is. The panel
    publishes them literally in ``info/spaces``, so this sees exactly what the
    panel reported.

    **Accepting more than two is defensive, not a fix for observed hardware.**
    SPAN has stated that its panels "are split-phase and publish only 1- or
    2-pole breakers", and no circuit on any panel captured so far occupies more
    than two positions. The ``1:4:1`` range on ``breaker/poles`` is the generic
    eBus catalog, which covers load centres that are not SPAN. What this
    replaces is a hard failure: three positions used to drop the attribute
    entirely and log that the hardware was "not valid for US electrical
    system", which is a poor way to meet input we merely have not seen.

    Args:
        circuit: SpanCircuitSnapshot object with tabs information

    Returns:
        Tabs attribute string like "tabs [30:32]", or None if no tabs
        information is available

    Examples:
        Single tab: "tabs [28]"
        Two tabs: "tabs [30:32]"
        Three tabs: "tabs [17:19:21]"
        No tabs: None

    """
    if not circuit.tabs:
        return None

    return f"tabs [{':'.join(str(tab) for tab in sorted(circuit.tabs))}]"


def construct_voltage_attribute(circuit: SpanCircuitSnapshot) -> float | None:
    """Return the nominal voltage for a circuit: the one it declares, else one inferred from its pole count.

    **The declared rating comes first.** A circuit that publishes
    ``info/nominal-voltage`` has said what it is rated for, and that answer
    needs no inference; everything below is the fallback for one that has not.

    **Nominal, not measured.** The eBus circuit ``meter`` capability publishes
    current, active power and energy only; measured voltage is a panel-level
    quantity, published as the enclosure's ``meter/voltage-a`` /
    ``voltage-b``.

    **It is derived from the pole count, not from the positions.** Those are
    different claims and only the second would be unsound: the specification
    defines ``spaces`` as identifying every occupied slot "without assuming a
    numbering convention", so reading a leg out of a position *number* is
    exactly what the property exists to make unnecessary. The count comes from
    ``breaker/poles``, published outright. Given the count, SPAN supplies the
    rest -- it has stated that its panels "are split-phase and publish only 1-
    or 2-pole breakers" -- and on a split-phase service a two-pole breaker is
    line-to-line across both legs. So 240 rests on a vendor statement about
    service type, not on a layout convention.

    **Which is also why it stops at two poles.** Three or more is not a
    split-phase circuit at all -- 208V line-to-line on a three-phase wye
    service, 240V on a high-leg delta -- and nothing published distinguishes
    them. Deriving it from ``P / I`` does not rescue it either: that yields
    ``V * pf`` through a 0.1A quantiser, which on real circuits lands within 1%
    once in 27 and reads 0V for any circuit drawing standby current at zero
    real power. None means we do not know, and callers omit the attribute
    rather than publish a guess.

    Args:
        circuit: SpanCircuitSnapshot object with its declared nominal voltage
            and its breaker's pole count

    Returns:
        The declared nominal voltage where there is one; otherwise 120 for a
        single-pole circuit, 240 for a two-pole one, or None when the circuit
        publishes no pole count or one that does not determine it

    """
    if circuit.nominal_voltage_v is not None:
        return circuit.nominal_voltage_v
    if circuit.poles == 1:
        return 120
    if circuit.poles == 2:
        return 240
    return None


class CircuitFacts(TypedDict):
    """What a circuit publishes about itself, by the name each is presented under.

    Each is None where the circuit has not published it. Lists rather than the
    snapshot's tuples, because a state attribute and a websocket payload both
    present a sequence as a list.
    """

    tags: list[str] | None
    locations: list[str] | None
    dedicated: bool | None
    poles: int | None
    connection_point: ConnectionPoint | None


def circuit_facts(circuit: SpanCircuitSnapshot) -> CircuitFacts:
    """Return the circuit's tags, locations, dedication, pole count and connection point.

    The one place these are named, so a circuit's power sensor and its topology
    record present the same facts under the same names: the sensor omits a
    None, and the topology carries it as null.
    """
    return CircuitFacts(
        tags=None if circuit.tags is None else list(circuit.tags),
        locations=None if circuit.locations is None else list(circuit.locations),
        dedicated=circuit.dedicated,
        poles=circuit.poles,
        connection_point=circuit.connection_point,
    )


def has_bess(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether a BESS (battery energy storage system) is commissioned.

    Where the panel declares its devices, the declaration decides: a battery
    the tree describes is one, before any of its values arrive, so its sensors
    exist and read unknown rather than appearing only once it reports. The
    adapter always says, True or False. A snapshot that does not
    (`battery.present` is None, which the model allows) is unknown rather than
    batteryless, so soe_percentage decides there: it is the one reliable
    signal, because the power-flows node publishes battery=0.0 even on panels
    without a commissioned BESS.
    """
    if snapshot.battery.present is not None:
        return snapshot.battery.present
    return snapshot.battery.soe_percentage is not None


def has_solar_source(snapshot: SpanPanelSnapshot) -> bool:
    """Whether a device or circuit says where the panel's solar is.

    A published inverter or, where the panel publishes roles, a circuit whose
    role is solar (`solar_sources`); or a circuit typed `pv`.
    """
    return bool(solar_sources(snapshot)) or any(
        c.device_type == "pv" for c in snapshot.circuits.values()
    )


def has_pv(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether PV (solar) is commissioned.

    A valued `power-flows/pv` is solar whatever it reads, 0.0 included, and so
    is a solar source (`has_solar_source`). SPAN documents `pv` as unset on a
    panel with neither a battery nor solar, and every panel known to have solar
    publishes it. That includes solar DC-coupled into a battery, which can have
    no inverter device and no circuit with a SOLAR role, as on
    SpanPanel/span#347, leaving the flow the only place the panel reports it.

    The flow's presence decides, not its value. Of the two battery captures
    with no inverter and no solar circuit, one leaves `pv` unset and one values
    it 0.0, and which of them has solar is unknown. A reading cannot settle
    that: what the flow reads says whether the sun is up, not whether the
    panel has solar.
    """
    return snapshot.power_flow_pv is not None or has_solar_source(snapshot)


def resolve_pv_display_suffix(
    pv: SpanPVSnapshot,
    snapshot: SpanPanelSnapshot,
    use_circuit_numbers: bool,
) -> str | None:
    """Resolve the display suffix for one inverter's device name.

    Taken from the circuit that feeds the inverter, in the mode the user names
    circuits in: the circuit's panel name in friendly-names mode, its breaker
    positions in circuit-numbers mode, and the positions in either mode when
    the circuit has no name. A meter outside the panel, such as a remote CT,
    has no positions, and takes `outside_meter_label` in either mode, the label
    its own device and entities carry, so no inverter is named by a wire id.
    The inverter's serial is not a candidate, unlike a charger's: it is usually
    unpublished, and nothing here reads it.

    Returns None for an inverter no circuit feeds. See
    `resolve_pv_display_suffixes`, which keeps several inverters' names apart.
    """
    return _feeding_circuit_suffix(pv.feed_circuit_id, snapshot, use_circuit_numbers)


def _feeding_circuit_suffix(
    feed_circuit_id: str | None, snapshot: SpanPanelSnapshot, use_circuit_numbers: bool
) -> str | None:
    """Name a device after the circuit feeding it, in the mode the user names circuits in; see `resolve_pv_display_suffix`."""
    circuit = snapshot.circuits.get(feed_circuit_id) if feed_circuit_id else None
    if circuit is None:
        return None
    if circuit.measures_outside_panel:
        return outside_meter_label(circuit.circuit_id)
    if not use_circuit_numbers and circuit.name:
        name: str = circuit.name
        return name
    return construct_circuit_identifier_from_tabs(circuit.tabs, circuit.circuit_id)


def _distinct_suffixes(
    suffixes: Mapping[str, str | None],
    fallbacks: Mapping[str, str | None],
    order: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Make every device's suffix distinct: missing or shared ones take their fallback, then an ordinal.

    Keyed like `suffixes`. A suffix that is missing or that another device
    shares is replaced by its fallback; whatever is still missing or shared
    then takes an ordinal, never one another device already holds, assigned
    in the order of `order`'s values, ties and an absent `order` in key
    order. `resolve_pv_display_suffixes` and
    `resolve_battery_display_suffixes` both resolve collisions here.
    """
    counts = Counter(suffixes.values())
    resolved = {
        key: fallbacks[key] if suffix is None or counts[suffix] > 1 else suffix
        for key, suffix in suffixes.items()
    }
    counts = Counter(resolved.values())
    taken = {suffix for suffix, count in counts.items() if suffix is not None and count == 1}
    distinct: dict[str, str] = {}
    ordinal = 0
    for key in sorted(resolved, key=lambda key: (key if order is None else order[key], key)):
        suffix = resolved[key]
        if suffix is not None and suffix in taken:
            distinct[key] = suffix
            continue
        ordinal += 1
        while str(ordinal) in taken:
            ordinal += 1
        distinct[key] = str(ordinal)
    return {key: distinct[key] for key in suffixes}


def resolve_pv_display_suffixes(
    snapshot: SpanPanelSnapshot, use_circuit_numbers: bool
) -> dict[str, str | None]:
    """Resolve every inverter's display suffix, distinct from each other's.

    Keyed like `snapshot.pv_inverters`. Each starts from
    `resolve_pv_display_suffix`; where that is missing or shared (two
    unfed inverters, or two feeding circuits with the same panel name), a
    circuit-fed inverter falls back to its breaker positions, and whatever is
    still missing or shared then takes an ordinal, assigned in key order.
    Without this, two inverters' devices would carry the same name.

    One narrow collision follows from a remote CT being named by its label in
    either mode. In circuit-names mode, a hosted circuit the user named
    exactly as a remote CT's label, such as `Remote CT 3`, shares its suffix
    with the inverter the remote CT feeds. Both then fall back to the
    circuit-numbers form: the hosted circuit's to its breaker positions, the
    remote CT's to its label again, which is its circuit-numbers form too. So
    the remote CT's inverter keeps `Remote CT 3`, and the hosted circuit's is
    named by its positions rather than by the name the user gave it.
    """
    inverters = snapshot.pv_inverters
    suffixes: dict[str, str | None] = {
        key: resolve_pv_display_suffix(pv, snapshot, use_circuit_numbers)
        for key, pv in inverters.items()
    }
    if len(suffixes) < 2:
        return suffixes
    fallbacks = {
        key: resolve_pv_display_suffix(pv, snapshot, use_circuit_numbers=True)
        for key, pv in inverters.items()
    }
    return dict(_distinct_suffixes(suffixes, fallbacks))


def resolve_battery_display_suffix(
    battery: SpanBatterySnapshot, snapshot: SpanPanelSnapshot, use_circuit_numbers: bool
) -> str | None:
    """Resolve the display suffix for one battery's own card: its feeding circuit, else its model.

    The circuit as `resolve_pv_display_suffix` names an inverter's. A battery
    fed through the panel's lugs has no circuit, and takes its model. None
    for one with neither; see `resolve_battery_display_suffixes`.
    """
    fed = _feeding_circuit_suffix(battery.feed_circuit_id, snapshot, use_circuit_numbers)
    model: str | None = battery.model
    return fed if fed is not None else model


def resolve_battery_display_suffixes(
    snapshot: SpanPanelSnapshot, use_circuit_numbers: bool
) -> dict[str, str]:
    """Resolve every battery's display suffix, distinct from each other's, and never missing.

    Keyed like `snapshot.batteries`, and resolved over every battery, the one
    the battery card reads included, as `resolve_pv_display_suffixes` resolves
    over every inverter. Each starts from `resolve_battery_display_suffix`;
    where that is missing or shared, a circuit-fed battery falls back to its
    breaker positions, and whatever is still missing or shared then takes an
    ordinal. So two batteries of one model and no circuit are numbered, and
    discovery order never decides a name.

    The ordinals follow the batteries' device ids, as each battery's own card
    does (`bess_binding.own_card_moves`), not their keys: a serial published
    late or a battery replaced under the same device id moves its key, and
    numbering by key would swap two cards' numbers when it did. A battery with
    no device id is ordered by its key.

    Unlike an inverter's, a battery's suffix is never missing: its card's name
    always carries one, because `{panel name} Battery` alone is the battery
    card's name.
    """
    batteries = snapshot.batteries
    return _distinct_suffixes(
        {
            key: resolve_battery_display_suffix(battery, snapshot, use_circuit_numbers)
            for key, battery in batteries.items()
        },
        {
            key: resolve_battery_display_suffix(battery, snapshot, use_circuit_numbers=True)
            for key, battery in batteries.items()
        },
        {
            key: key if battery.device_id is None else battery.device_id
            for key, battery in batteries.items()
        },
    )


def has_power_flows(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether the power-flows node is publishing data."""
    return snapshot.power_flow_site is not None


def has_mid(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether a Microgrid Interconnect Device is published.

    The library makes `mid` optional, so presence is the field itself: `None`
    exactly where the panel declares no MID. The battery field is always on the
    snapshot instead, which is why `has_bess` reads the battery's `present`
    declaration.

    A panel without a MID is an ordinary panel rather than a degraded one, so
    every MID reader goes through this first.
    """
    return snapshot.mid is not None


def has_shed_forecast(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether the panel publishes an `energy.ebus.capability.shed-forecast` node.

    Presence of the *capability*, from presence of any of the five fields it
    fills. The library models each one as `None` when unpublished, and a panel
    with no such node fills none of them, so any non-`None` field is the node —
    there is no telemetry value that could be mistaken for it. That is why this
    reads all five rather than only the two that back sensors: a firmware
    publishing the node with a partial property set still has the capability,
    and the per-sensor gate in `create_shed_forecast_sensors` is what decides
    which entities that firmware can actually support.

    Gated on what the snapshot carries rather than on a firmware version, so a
    panel that gains the node mid-life reaches `detect_capabilities`, the
    coordinator reloads, and the sensors appear.
    """
    return any(
        value is not None
        for value in (
            snapshot.shed_time_to_priority_shed_min,
            snapshot.shed_total_time_remaining_min,
            snapshot.shed_full_charge_time_to_priority_shed_min,
            snapshot.shed_full_charge_total_time_remaining_min,
            snapshot.shed_forecast_confidence,
        )
    )


def has_bess_telemetry(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether the BESS publishes anything about itself beyond its state of charge.

    Presence of the BESS's own `meter` and `status` capability nodes, from
    presence of the fields they fill. A BESS may be commissioned and publish
    neither: `has_bess` reads `soc/soc`, which is a different node.

    Separate from `has_bess` rather than folded into it, because the two answer
    different questions and the wrong one is silently wrong. `has_bess` decides
    whether the sub-device exists; this decides whether two of its sensors can be
    created. Merging them would either delete the metadata sensors from a BESS
    with no meter node or invent two permanently-unknown ones on it.

    Gated on what the snapshot carries rather than on a firmware version, so a
    BESS that gains these nodes on a firmware upgrade reaches
    `detect_capabilities`, the coordinator reloads, and the sensors appear.

    Asked of every battery, not of `battery`: with several, `battery` describes
    them together and carries neither field, so a panel whose first battery
    gains these nodes would reload nothing. Where `batteries` is empty -- the
    flat schema, an adapter that predates it -- `battery` is the one there is.
    Whether *this* battery reports is a token of its own
    (`per_device_capability_tokens`), so a second battery that starts to,
    beside one that already does, reloads too.
    """
    batteries = list(snapshot.batteries.values()) or [snapshot.battery]
    return any(battery_has_telemetry(battery) for battery in batteries)


def battery_has_telemetry(battery: SpanBatterySnapshot) -> bool:
    """Whether this battery publishes its own `meter` or `status` node, by the fields they fill.

    `has_bess_telemetry` asks it of the panel's batteries and
    `per_device_capability_tokens` of each; the battery card and each
    battery's own card ask it of the battery they read, so their two telemetry
    sensors exist where that battery publishes them.
    """
    return battery.power_w is not None or battery.communication_state is not None


def declares_unit_count(device: SpanBatterySnapshot | SpanPVSnapshot) -> bool:
    """Whether the one connection naming this battery or inverter declares how many units stand behind it.

    The gate of every Units sensor, on the battery card, a battery's own card,
    the Solar card and an inverter's card, and of the token that reloads when
    it opens. The declaration decides, never the value: a count declared and
    not yet published is `True`, and its sensor reads unknown. `False` (no
    count, or several connections naming the device) and `None` (no
    connection naming it, or a record describing several devices together)
    create nothing.
    """
    return device.unit_count_declared is True


def has_pcs(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether the panel runs a Power Control System.

    The one capability gate here that cannot be a value test, and the library is
    where that is enforced: `SpanPanelSnapshot.pcs` is `None` exactly when the
    enclosure declares no `pcs` node, per the capability's own rule that
    "absence of the `pcs` node means the device does not run (or participate in)
    a Power Control System".

    A value test would be wrong rather than merely awkward. Every limit this
    capability publishes is legally `0.0`, every flag `false`, every enablement
    `UNCONFIGURED` and the binding constraint `NONE` — a PCS that exists and is
    switched off reports exactly that — so reading the values would delete the
    entities of every panel whose PCS is unconfigured, which is the state most
    panels are in and the state a user most wants to see.

    Gated on what the snapshot carries rather than on a firmware version, so a
    panel that gains the node reaches `detect_capabilities`, the coordinator
    reloads, and the entities appear.
    """
    return snapshot.pcs is not None


def has_evse(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether an EVSE (EV charger) is commissioned.

    A circuit typed `evse` counts even before the charger appears in
    `snapshot.evse`: the panel has commissioned it and the device usually
    arrives on a later snapshot. Creation still iterates `snapshot.evse`, so
    the wider signal adds no entities -- it makes the coordinator ask for a
    reload at the moment the panel first admits the charger exists.
    """
    return len(snapshot.evse) > 0 or any(
        circuit.device_type == "evse" for circuit in snapshot.circuits.values()
    )


def has_der_link_health(snapshot: SpanPanelSnapshot) -> bool:
    """Detect whether the panel reports the link to any circuit-fed DER.

    Presence of the *record*, from presence of the field it fills. The library
    models `connected` as `None` for a DER no circuit claims, and the enum a
    circuit does publish is `OK,LOST,DEGRADED` with no UNKNOWN member — so an
    absent property is the only way the panel can say it does not know, and
    `None` is the only reading that can mean it.

    A value gate would be wrong here in a way it is not for the PCS: the
    question is not what the link is doing but whether the panel says anything
    about it, and `distribution-enclosure.md` makes silence the normal state for
    a circuit that feeds an ordinary load rather than a DER.

    Coarse on purpose. This decides whether a *reload* is worth requesting, not
    which entities exist — the per-DER gate in `binary_sensor.async_setup_entry`
    does that, because two chargers can be fed by two circuits of which only one
    publishes the record.

    Gated on what the snapshot carries rather than on a firmware version, so a
    panel that starts publishing the record reaches `detect_capabilities`, the
    coordinator reloads, and the sensors appear.
    """
    # `snapshot.pv` is the lone inverter or the inverters together, so a record
    # on it is a record on some inverter here; reading the aggregate as well would
    # only add a value that comes and goes with what the links read.
    return any(pv.connected is not None for pv in snapshot.pv_inverters.values()) or any(
        evse.connected is not None for evse in snapshot.evse.values()
    )


def identity_digest(identity: str) -> str:
    """Return a short, stable digest of one wire identity.

    Not a security boundary and not trying to be one — this is the same rule
    `diagnostics.AdoptedDeviceRow` states and applies to `parent`: a device id can
    embed a serial, because producers derive a DER's id preferring a serial over a
    default slug, which is why this repository holds PV's `info/serial-number`
    unvalued. The tokens that name a device -- `adopted_capability_tokens`,
    `pv_inverter_capability_tokens`, `per_device_capability_tokens` -- are the
    only capability names that carry wire identity, and the capability set is
    *logged at INFO* by
    `_check_capability_change` whenever it expands. A serial does not belong in
    a line that ends up pasted into an issue.

    Everything the reload trigger needs survives the digest: it compares tokens for
    equality and never reads one, so a stable digest is the identity as far as
    that comparison is concerned. What is lost is only a maintainer's ability to
    read *which* device appeared out of the log line, and the diagnostics download
    already answers that with the device type and counts.
    """
    return sha256(identity.encode("utf-8")).hexdigest()[:12]


def adopted_capability_tokens(snapshot: SpanPanelSnapshot) -> frozenset[str]:
    """One token per adopted device and per vendor extension property.

    Vendor extensibility is the one part of the snapshot whose vocabulary this
    integration cannot enumerate in advance, so it cannot be reduced to a named
    flag the way `bess` or `pcs` are. It reaches the reload trigger as its
    identities, digested — see `identity_digest` for why the raw ids must not appear here.

    **One token each rather than one hash of the set.** The trigger fires on set
    *expansion* (`current - known`), and a hash of a shrinking set is as "new" as
    a hash of a growing one — so a single token would reload the integration when
    a vendor device left the tree, and flap it on a device that came and went.
    Per-identity tokens make the expansion-only rule hold for free: a device that
    arrives adds a token, a device that leaves removes one, and only the first is
    a reload.

    The extension token digests its **instance key** and keeps its subject kind
    and wire path in the clear. The key is an identity — an EVSE's node id, a
    circuit's uuid — and can carry the same serial a device id can; `battery` and
    `meter/cell-temperature` are vendor vocabulary that names no install.

    Keyed on the wire identity rather than on the value: a reading changing is
    every refresh, and the question here is only whether an entity that could not
    be created at setup now can.
    """
    return frozenset(
        [f"adopted:{identity_digest(device.device_id)}" for device in snapshot.adopted_devices]
        + [
            f"extension:{row.subject.kind}:"
            f"{'' if row.subject.instance_key is None else identity_digest(row.subject.instance_key)}:"
            f"{row.path}"
            for row in snapshot.extension_properties
        ]
    )


def pv_inverter_capability_tokens(snapshot: SpanPanelSnapshot) -> frozenset[str]:
    """One token per solar source key, one source or several, so a key the panel starts publishing reloads.

    Every source, a solar-role circuit as well as a published inverter, so a
    source appearing re-resolves the binding. Digested because a key can be a
    device id, which carries the panel serial; see `identity_digest`.
    """
    return frozenset(f"pv_inverter:{identity_digest(key)}" for key in solar_sources(snapshot))


def per_device_capability_tokens(snapshot: SpanPanelSnapshot) -> frozenset[str]:
    """One token per battery that publishes telemetry, and one per battery or inverter whose connection declares a count.

    The sensors these open are created from values at setup: a battery's
    telemetry where it reads `meter` or `status` (`battery_has_telemetry`),
    and a Units sensor where the connection naming the device declares a
    count (`declares_unit_count`), which needs the connection to name it, a
    value too. Values move no structure fingerprint, so a battery whose
    readings arrive after the setup that built its card, or a connection that
    starts naming a device, would otherwise reach the user only at a restart.

    Per device, not one flag for the panel: with one battery already
    reporting, a second that starts to would leave `bess_telemetry` as it was.
    Keyed by the device id, the identity the battery card and its own cards
    follow a battery by, and digested because a device id can embed a serial;
    see `identity_digest`. A record without one -- the flat schema, or a
    record describing several devices together -- has no token, and its
    telemetry is `bess_telemetry`'s. A device id that changes is a new token,
    so a renumbered device costs one reload.
    """
    tokens: set[str] = set()
    for battery in snapshot.batteries.values():
        if battery.device_id is None:
            continue
        if battery_has_telemetry(battery):
            tokens.add(f"bess_telemetry:{identity_digest(battery.device_id)}")
        if declares_unit_count(battery):
            tokens.add(f"unit_count:{identity_digest(battery.device_id)}")
    tokens.update(
        f"unit_count:{identity_digest(inverter.device_id)}"
        for inverter in snapshot.pv_inverters.values()
        if inverter.device_id is not None and declares_unit_count(inverter)
    )
    return frozenset(tokens)


def detect_capabilities(snapshot: SpanPanelSnapshot) -> frozenset[str]:
    """Derive the set of optional capabilities present in the snapshot.

    Used by the coordinator to detect when new hardware (BESS, PV, EVSE, MID) or a
    new published capability (shed-forecast) appears, and trigger a reload so new
    sensors are created. A capability is not hardware, but it reaches this the same
    way — the panel starts publishing a node it did not publish before — and the
    consequence is identical: entities that could not be created at setup now can.

    Adopted devices and vendor extension properties are in the set for exactly
    that reason. `adoption.py` opens by calling a device type nobody modelled an
    *expected* event rather than a hypothetical one, and nothing adds those
    entities dynamically — so with them excluded, a vendor device that appeared an
    hour after setup produced no device, no entity and no reload, and the user saw
    nothing at all until they restarted Home Assistant. See
    `adopted_capability_tokens` for why they are carried as identities.
    """
    caps: set[str] = set(adopted_capability_tokens(snapshot))
    if has_bess(snapshot):
        caps.add("bess")
    caps.update(pv_inverter_capability_tokens(snapshot))
    if has_pv(snapshot):
        caps.add("pv")
    if has_power_flows(snapshot):
        caps.add("power_flows")
    if has_evse(snapshot):
        caps.add("evse")
    if has_mid(snapshot):
        caps.add("mid")
    if has_shed_forecast(snapshot):
        caps.add("shed_forecast")
    if has_bess_telemetry(snapshot):
        caps.add("bess_telemetry")
    caps.update(per_device_capability_tokens(snapshot))
    if has_pcs(snapshot):
        caps.add("pcs")
    if has_der_link_health(snapshot):
        caps.add("der_link_health")
    return frozenset(caps)
