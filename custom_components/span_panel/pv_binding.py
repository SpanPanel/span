"""Which inverter the Solar card's PV entities read: the one first seen, by its circuit.

An install with solar has PV entities on the panel's `{serial}_pv` Solar card
-- `pv_power`, `pv_vendor`, `pv_product`, `pv_nameplate_capacity`,
`pv_panel_link` -- under panel-scoped unique ids. PV Power reads the circuit
that feeds the inverter the card describes where one does, and the panel's
`power-flows/pv` otherwise (`solar_card_feed`). Before firmware
r202639 a panel published one inverter, and only its feeding circuit carried a
connection record (SPAN's r202639 CHANGELOG), so that inverter was already read
by its circuit. The circuit is recorded once, at the first setup that sees an
inverter, and those entities read the inverter it feeds from then on. Every
other inverter gets a card of its own. Nothing is re-keyed or moved, and
nothing is matched by device id, serial or model.

Where the first setup sees one inverter no circuit feeds (an upstream PV, as
behind a Tesla Gateway in SpanPanel/span#269) or several at once, nothing says
which inverter the Solar card's entities meant. The record is unbound and they
read `snapshot.pv`: the lone inverter, or the inverters together. An unbound
record is refined to a circuit exactly once -- when the lone inverter the card
already reads, holding no card of its own, is published fed by that circuit --
because that only remembers what the card reads, before a second inverter
makes it unanswerable.

The record is needed because the moment it matters -- a second inverter
appearing -- is the moment neither the wire nor the registry can say which
inverter came first.

**A bound card is its source's.** Bound, the card is built only while the
source it is bound to is published; unbound or undecided, while the panel has
solar at all (`has_pv`), its `power-flows/pv` reading included
(`solar_card_reads_a_source`). The same test refuses its deletion
(`sub_device_removal`), so a bound card whose source has gone can be deleted,
and a card reading the panel's solar together is kept while there is any.

**A circuit whose role is solar is a source too.** Where a panel says where its
solar is without publishing an inverter device behind the circuit (eBus
`connection/feeds-role` SOLAR), that circuit is a solar source keyed by its own
id -- the key a `pv` device it later publishes would get, so nothing moves when
one appears. `solar_sources` lists the published inverters first, exactly as
`pv_inverters` holds them, then such circuits by id; on a panel that publishes
no roles it is `pv_inverters` itself. The rules above are unchanged: a lone
solar-role circuit binds at first sight as a lone circuit-fed inverter does.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Final, Literal, TypedDict

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from span_panel_api import SpanPVSnapshot

from .const import DOMAIN, PV_PANEL_LINK_KEY
from .entity_resolver import entity_id_in_entry
from .helpers import has_pv
from .id_builder import (
    build_binary_sensor_unique_id,
    build_panel_unique_id,
    build_pv_inverter_unique_id,
)
from .sensor_definitions import PV_INVERTER_POWER_SENSOR, PV_METADATA_SENSORS, PV_POWER_SENSOR
from .solar_sources import SolarSource, solar_sources

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from span_panel_api import SpanPanelSnapshot

_LOGGER = logging.getLogger(__name__)

_STORE_VERSION: Final = 1

_CARD_ENTITIES: Final[tuple[tuple[str, str], ...]] = (
    ("sensor", PV_INVERTER_POWER_SENSOR.key),
    *(("sensor", description.key) for description in PV_METADATA_SENSORS),
    ("binary_sensor", PV_PANEL_LINK_KEY),
)
"""`(domain, description key)` of the entities an inverter's own card carries."""


type PvBindingMode = Literal["inverter", "unbound", "undecided"]
"""How a setup reads its inverters: bound to a circuit, unbound, or not yet decided."""


class StoredPvBinding(TypedDict):
    """The one shape this module writes: the bound circuit, or `None` for unbound."""

    circuit_id: str | None


@dataclass(frozen=True, slots=True)
class PvBinding:
    """How this setup reads its inverters. Held in `runtime_data` and nowhere else."""

    mode: PvBindingMode
    bound_key: str | None
    """The circuit the Solar card's PV entities are bound to."""

    legacy_key: str | None
    """The inverter the Solar card's PV entities describe at this setup. It gets no card of its own."""

    withheld: frozenset[str]
    """Device-id keys given no card while the bound circuit's record is pending."""

    solar_link: bool
    """Whether the Solar card has its link entity at this setup.

    Decided by what does not change with a reading: the entity is already
    registered, so it never vanishes, or every inverter the card reads publishes
    a link record. The second is what 2.1.1 asked of its one inverter. A link a
    circuit publishes reads OK, LOST or DEGRADED, so it is the record, never
    its reading, that decides; the reading is what the entity shows.
    """

    inverter_links: frozenset[str]
    """Keys whose own card has its link entity at this setup.

    `solar_link`'s rule applied per key, among the keys with a card of their
    own: the link is already registered, or the inverter's circuit publishes a
    link record. A registered link never vanishes; it reads unknown while its
    inverter reports nothing.
    """

    def has_own_card(self, key: str) -> bool:
        """Whether inverter `key` gets a card and entities of its own at this setup."""
        return key != self.legacy_key and key not in self.withheld

    def source(self, snapshot: SpanPanelSnapshot) -> SpanPVSnapshot:
        """Return what the Solar card's PV entities read: the bound inverter, else `snapshot.pv`.

        The empty snapshot while the bound inverter is not published, as a
        departed SPAN Drive reads empty.
        """
        if self.bound_key is None:
            return snapshot.pv
        return snapshot.pv_inverters.get(self.bound_key, SpanPVSnapshot())


UNDECIDED_PV_BINDING: Final = PvBinding(
    "undecided", None, None, frozenset(), solar_link=False, inverter_links=frozenset()
)
"""What setup resolves while no inverter has been seen: nothing bound, nothing withheld, nothing written.

Its link is kept only where the entity is already registered; see `resolve`.
"""


def read_record(stored: object) -> StoredPvBinding | None:
    """Return the stored record, or `None` where the file is absent or not what this module wrote.

    This runs inside `async_setup_entry`, where an exception would leave the
    entry in SETUP_ERROR (see `additions._load`). An unreadable record is decided
    again from the current snapshot.
    """
    if not isinstance(stored, dict) or "circuit_id" not in stored:
        return None
    circuit_id: object = stored["circuit_id"]
    if circuit_id is None or isinstance(circuit_id, str):
        return StoredPvBinding(circuit_id=circuit_id)
    return None


def _lone_fed_source(sources: Mapping[str, SolarSource]) -> str | None:
    """Return the lone source's key, where there is exactly one source and a circuit feeds it."""
    if len(sources) != 1:
        return None
    key, source = next(iter(sources.items()))
    return key if source.feed_circuit_id is not None else None


def _reads_link_records(sources: Mapping[str, SolarSource], bound: str | None) -> bool:
    """Whether every inverter the Solar card reads publishes a link record.

    Bound, that is the bound inverter, which must be published to have one.
    Unbound, the card reads the lone inverter or the inverters together, so
    every inverter must have one: with any left unreported the aggregate is
    known only while another link is down, and the entity would come and go
    with a reading.
    """
    if bound is not None:
        source = sources.get(bound)
        return source is not None and source.connected is not None
    return bool(sources) and all(source.connected is not None for source in sources.values())


def _inverter_links(
    sources: Mapping[str, SolarSource],
    legacy: str | None,
    withheld: frozenset[str],
    inverter_links_held: frozenset[str],
) -> frozenset[str]:
    """Return the carded keys whose link exists: registered already, or recorded by their circuit."""
    return frozenset(
        key
        for key, source in sources.items()
        if key != legacy
        and key not in withheld
        and (key in inverter_links_held or source.connected is not None)
    )


def resolve(
    snapshot: SpanPanelSnapshot,
    record: StoredPvBinding | None,
    held: frozenset[str],
    *,
    link_held: bool,
    inverter_links_held: frozenset[str],
) -> tuple[PvBinding, StoredPvBinding | None]:
    """Decide this setup's identity from a snapshot's solar sources; see `resolve_sources`."""
    return resolve_sources(
        solar_sources(snapshot),
        snapshot.circuits,
        record,
        held,
        link_held=link_held,
        inverter_links_held=inverter_links_held,
    )


def resolve_sources(
    sources: Mapping[str, SolarSource],
    circuits: Collection[str],
    record: StoredPvBinding | None,
    held: frozenset[str],
    *,
    link_held: bool,
    inverter_links_held: frozenset[str],
) -> tuple[PvBinding, StoredPvBinding | None]:
    """Decide this setup's identity, and the record to keep.

    Independent of the order `sources` iterates in: the only positional read is
    of a map holding exactly one source, and every set built here is a set.

    `held` is the inverter keys that already have a card of their own,
    `link_held` whether the Solar card's link entity is already registered, and
    `inverter_links_held` the keys whose own link entity is. The
    record is written at first sight, binding only a lone circuit-fed inverter
    that holds no card; its only rewrite is refining an unbound record the same
    way. A key in `held` always keeps its card, and a held link is always kept:
    nothing here withdraws any of them.
    """
    lone_fed = _lone_fed_source(sources)
    bindable = lone_fed if lone_fed is not None and lone_fed not in held else None
    if record is None:
        if not sources:
            undecided = PvBinding(
                "undecided",
                None,
                None,
                frozenset(),
                solar_link=link_held,
                inverter_links=frozenset(),
            )
            return undecided, None
        record = StoredPvBinding(circuit_id=bindable)
    elif record["circuit_id"] is None and bindable is not None:
        record = StoredPvBinding(circuit_id=bindable)
    bound = record["circuit_id"]
    if bound is not None:
        pending = bound not in sources and bound in circuits
        withheld = frozenset(
            key
            for key, source in sources.items()
            if pending and source.feed_circuit_id is None and key not in held
        )
        # A bound key that somehow holds a card (a store restored from an older backup) keeps it.
        legacy = None if bound in held else bound
        solar_link = link_held or _reads_link_records(sources, bound)
        links = _inverter_links(sources, legacy, withheld, inverter_links_held)
        return PvBinding("inverter", bound, legacy, withheld, solar_link, links), record
    lone = next(iter(sources)) if len(sources) == 1 else None
    legacy = lone if lone is not None and lone not in held else None
    solar_link = link_held or _reads_link_records(sources, None)
    links = _inverter_links(sources, legacy, frozenset(), inverter_links_held)
    return PvBinding("unbound", None, legacy, frozenset(), solar_link, links), record


def store_for(hass: HomeAssistant, entry: ConfigEntry) -> Store[StoredPvBinding]:
    """Per entry. A `Store`, not config entry data: writing entry data during setup fires the update listener."""
    return Store(hass, _STORE_VERSION, f"{DOMAIN}.pv_binding.{entry.entry_id}")


def _registered_in(registry: er.EntityRegistry, entry_id: str, domain: str, unique_id: str) -> bool:
    """Whether `unique_id` is registered under `domain` in this entry; another entry's says nothing."""
    return entity_id_in_entry(registry, entry_id, domain, unique_id) is not None


def inverter_card_unique_ids(serial: str, key: str) -> dict[tuple[str, str], str]:
    """Return the unique id of every entity inverter `key`'s own card carries, by domain and description key.

    Built with `build_pv_inverter_unique_id`, as `SpanPVInverterSensor` and
    `SpanPVInverterBinarySensor` build theirs, over the closed set those two
    are built from (`_CARD_ENTITIES`). Where `key` is the circuit that feeds
    the inverter, the device-id migration asks this for the circuit's old id
    and its new one and pairs the answers key by key.
    """
    return {
        (domain, description_key): build_pv_inverter_unique_id(serial, key, description_key)
        for domain, description_key in _CARD_ENTITIES
    }


def keys_holding_cards(
    registry: er.EntityRegistry, entry_id: str, serial: str, keys: Iterable[str]
) -> frozenset[str]:
    """Return the inverter keys among `keys` that already have an entity on a card of their own, in this entry.

    Read by `inverter_card_unique_ids`; scoped to `entry_id` like every
    registry lookup here.
    """

    def holds(key: str) -> bool:
        return any(
            _registered_in(registry, entry_id, domain, unique_id)
            for (domain, _description_key), unique_id in inverter_card_unique_ids(
                serial, key
            ).items()
        )

    return frozenset(key for key in keys if holds(key))


def inverter_links_held(
    registry: er.EntityRegistry, entry_id: str, serial: str, keys: Iterable[str]
) -> frozenset[str]:
    """Return the keys among `keys` whose own link entity is already registered in this entry.

    Built with `build_pv_inverter_unique_id`, as `SpanPVInverterBinarySensor` builds its id.
    """
    return frozenset(
        key
        for key in keys
        if _registered_in(
            registry,
            entry_id,
            "binary_sensor",
            build_pv_inverter_unique_id(serial, key, PV_PANEL_LINK_KEY),
        )
    )


def solar_link_held(registry: er.EntityRegistry, entry_id: str, serial: str) -> bool:
    """Return whether the Solar card's link entity is already registered in this entry.

    Built with `build_binary_sensor_unique_id`, as `SpanPVSolarLinkBinarySensor`
    builds its id through the panel binary sensor it extends.
    """
    return _registered_in(
        registry,
        entry_id,
        "binary_sensor",
        build_binary_sensor_unique_id(serial, PV_PANEL_LINK_KEY),
    )


async def async_resolve_pv_binding(
    hass: HomeAssistant, entry: ConfigEntry, snapshot: SpanPanelSnapshot
) -> PvBinding:
    """Resolve this setup's identity, writing the record at first sight or at its one refinement."""
    store = store_for(hass, entry)
    record = read_record(await store.async_load())
    registry = er.async_get(hass)
    sources = solar_sources(snapshot)
    held = keys_holding_cards(registry, entry.entry_id, snapshot.serial_number, sources)
    link_held = solar_link_held(registry, entry.entry_id, snapshot.serial_number)
    links_held = inverter_links_held(registry, entry.entry_id, snapshot.serial_number, sources)
    identity, kept = resolve_sources(
        sources,
        snapshot.circuits,
        record,
        held,
        link_held=link_held,
        inverter_links_held=links_held,
    )
    if kept is not None and kept != record:
        await store.async_save(kept)
        _LOGGER.info("Solar card's PV entities: %s", identity.mode)
    return identity


async def async_rekey_circuit_ids(
    hass: HomeAssistant, entry: ConfigEntry, mapping: Mapping[str, str]
) -> int:
    """Move a bound record from its circuit's old id to its new one, on disk.

    Run by the device-id migration before `async_resolve_pv_binding` reads the
    record, so the Solar card's PV entities stay bound to the inverter they
    describe. Nothing can collide: the one write an older release makes
    without being asked refines an unbound record, whose value was `None`.
    Returns 1 when the record moved, 0 otherwise.
    """
    store = store_for(hass, entry)
    record = read_record(await store.async_load())
    bound = record["circuit_id"] if record is not None else None
    current = mapping.get(bound) if bound is not None else None
    if current is None:
        return 0
    await store.async_save(StoredPvBinding(circuit_id=current))
    return 1


def solar_card_reads_a_source(binding: PvBinding, snapshot: SpanPanelSnapshot) -> bool:
    """Whether the Solar card is built: what builds the card, and what refuses its deletion.

    Bound, while the bound circuit's source is published. A bound circuit that
    is published without its source, its record pending or the circuit no
    longer feeding solar, is no unit: the two read alike.

    Unbound, or with nothing decided, the card reads the panel's solar
    together, so while the panel has any (`has_pv`): a source, or the
    `power-flows/pv` reading alone, as where solar is DC-coupled into a
    battery. PV Power on such a card is the panel's only reading of that
    solar, so the card stays while the reading does.
    """
    if binding.mode == "inverter" and binding.bound_key is not None:
        return binding.bound_key in solar_sources(snapshot)
    return has_pv(snapshot)


def solar_card_source(binding: PvBinding, snapshot: SpanPanelSnapshot) -> SolarSource | None:
    """Return the one source the Solar card describes, `legacy_key`'s, or `None` where it describes none alone.

    Bound, the bound circuit's source; unbound, a lone source no circuit feeds.
    `None` where the card reads the panel's solar together (unbound with
    several, or undecided), where the bound key also holds a card of its own (a
    store restored from an older backup; `legacy_key` is then `None`), or where
    the source is not in `snapshot`.
    """
    if binding.legacy_key is None:
        return None
    return solar_sources(snapshot).get(binding.legacy_key)


def solar_card_feed(binding: PvBinding, snapshot: SpanPanelSnapshot) -> str | None:
    """Return the circuit the Solar card's PV Power reads, or `None` for the panel's `power-flows/pv`.

    The circuit that feeds the source the card describes (`solar_card_source`):
    bound, that is the bound circuit; unbound, a lone source no circuit feeds,
    so none. Not `bound_key`, as a bound key that also holds a card (a store
    restored from an older backup) has its own card reading its circuit, and
    reading it here too would show one reading twice. Where nothing the card
    describes is fed by a circuit -- unbound, undecided, an upstream inverter
    -- the card reads the site's solar. The Solar device's topology block
    draws the same circuit (`solar_topology`), so the tile and the card agree.

    Decided once per setup, from the setup's snapshot.
    """
    described = solar_card_source(binding, snapshot)
    return None if described is None else described.feed_circuit_id


def solar_card_power_unique_id(
    serial: str, binding: PvBinding, snapshot: SpanPanelSnapshot
) -> str | None:
    """Return the unique id of the Solar card's PV Power where it reads its source's feeding circuit, else `None`.

    The reading of the source the card describes, on the card. Where the card
    reads `power-flows/pv` instead, its PV Power is the site's total, not that
    source's, so there is none.
    """
    if solar_card_feed(binding, snapshot) is None:
        return None
    return build_panel_unique_id(serial, PV_POWER_SENSOR.key)


def inverter_card_power_unique_id(serial: str, key: str, inverter: SpanPVSnapshot) -> str | None:
    """Return the unique id of a further inverter's PV Power, built where a circuit feeds it, else `None`."""
    if inverter.feed_circuit_id is None:
        return None
    return build_pv_inverter_unique_id(serial, key, PV_INVERTER_POWER_SENSOR.key)


async def async_forget_pv_binding(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the record with the entry, as `curation.async_forget_curation` drops its own."""
    await store_for(hass, entry).async_remove()
