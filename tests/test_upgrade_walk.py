"""An installation of the current release, set up on this code, keeps every device and entity it had.

`tests/fixtures/release_registries/<stem>.json` is what the current release
registers for a captured panel, a byte copy of that release's
`tests/fixtures/expected_entities/<stem>.json` (the release's commit is in
`RELEASE.source`). Each test writes those devices and entities into the
registries, as the release left them, and sets the entry up over the same
capture with this code: an upgrade, walked.

Every row the release registered must come through with its unique id, its
entity id, its device and its name unchanged; the upgrade may only add. And it
must end exactly where a new installation of this code does: the same devices
and the same unique ids as `tests/fixtures/expected_entities/<stem>.json`, so
nothing is left behind beside a row that moved. Each row the upgrade adds must
take the entity id a new installation gives it, so none collides with a row the
release registered.

`r202645-g` is a panel with a battery, a charger and solar; `main32_r202639`
one with a battery and a solar inverter of its own, each declaring a count of
units.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import json
from pathlib import Path
import subprocess
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest

from custom_components.span_panel.const import DOMAIN

from .captures_replay import capture
from .replayed_panel import Panel, replayed_panels

FIXTURES: Final = Path(__file__).parent / "fixtures"
RELEASE_REGISTRIES: Final = FIXTURES / "release_registries"
EXPECTED_ENTITIES: Final = FIXTURES / "expected_entities"
REPO: Final = Path(__file__).parent.parent

STEMS: Final = ("r202645-g", "main32_r202639")


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the refresh timer the replayed panel's coordinator leaves scheduled at teardown."""
    return True


@pytest.fixture
def panels(hass: HomeAssistant) -> Iterator[Callable[..., Panel]]:
    with replayed_panels(hass) as make:
        yield make


def _record(
    path: Path,
) -> tuple[dict[str, dict[str, str | None]], dict[str, dict[str, str | None]]]:
    """Return a record's devices and entities, `{identifier: row}` and `{unique id: row}`."""
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    devices: object = loaded["devices"]
    entities: object = loaded["entities"]
    assert isinstance(devices, dict) and isinstance(entities, dict)
    return _rows(devices), _rows(entities)


def _rows(section: dict[object, object]) -> dict[str, dict[str, str | None]]:
    rows: dict[str, dict[str, str | None]] = {}
    for key, row in section.items():
        assert isinstance(key, str) and isinstance(row, dict)
        rows[key] = {
            str(field): value if value is None else str(value) for field, value in row.items()
        }
    return rows


def _text(row: Mapping[str, str | None], field: str) -> str:
    value = row[field]
    assert value is not None, f"{field} is null"
    return value


def _seed_devices(
    hass: HomeAssistant, entry_id: str, devices: Mapping[str, Mapping[str, str | None]]
) -> dict[str, str]:
    """Register the release's devices, as it left them; return `{identifier: registry id}`.

    A device another names as its `via_device` or `parent_device` is
    registered first. A circuit's device is a child device, which carries a
    name and its parent only.
    """
    registry = dr.async_get(hass)
    ids: dict[str, str] = {}
    pending = dict(devices)
    while pending:
        ready = {
            identifier: row
            for identifier, row in pending.items()
            if _parent(row) is None or _parent(row) in ids
        }
        assert ready, f"devices name parents that are never registered: {sorted(pending)}"
        for identifier, row in ready.items():
            del pending[identifier]
            if "parent_device" in row:
                ids[identifier] = registry.async_get_or_create_child(
                    config_entry_id=entry_id,
                    identifiers={(DOMAIN, identifier)},
                    name=row["name"],
                    parent_device_id=ids[_text(row, "parent_device")],
                ).id
                continue
            via = row["via_device"]
            ids[identifier] = registry.async_get_or_create(
                config_entry_id=entry_id,
                identifiers={(DOMAIN, identifier)},
                name=row["name"],
                manufacturer=row["manufacturer"],
                model=row["model"],
                hw_version=row["hw_version"],
                sw_version=row["sw_version"],
                serial_number=row["serial_number"],
                via_device_id=None if via is None else ids[via],
            ).id
    return ids


def _parent(row: Mapping[str, str | None]) -> str | None:
    """Return the identifier of the device a device row names above it, its parent or the one it is via."""
    return row["parent_device"] if "parent_device" in row else row["via_device"]


def _seed_entities(
    hass: HomeAssistant,
    panel: Panel,
    entities: Mapping[str, Mapping[str, str | None]],
    device_ids: Mapping[str, str],
) -> None:
    """Register the release's entities under their entity ids, names and devices, enabled or not as it left them."""
    registry = er.async_get(hass)
    for unique_id, row in entities.items():
        domain, object_id = _text(row, "entity_id").split(".", 1)
        device = row["device"]
        disabled_by = row["disabled_by"]
        hidden_by = row["hidden_by"]
        registered = registry.async_get_or_create(
            domain,
            DOMAIN,
            unique_id,
            config_entry=panel.entry,
            suggested_object_id=object_id,
            original_name=row["original_name"],
            translation_key=row["translation_key"],
            device_id=None if device is None else device_ids[device],
            disabled_by=None if disabled_by is None else er.RegistryEntryDisabler(disabled_by),
            hidden_by=None if hidden_by is None else er.RegistryEntryHider(hidden_by),
        )
        assert registered.entity_id == row["entity_id"]


def _device_identifier(hass: HomeAssistant, device_id: str | None) -> str | None:
    if device_id is None:
        return None
    device = dr.async_get(hass).async_get(device_id)
    assert device is not None
    (identifier,) = (name for domain, name in device.identifiers if domain == DOMAIN)
    return identifier


def _registered_identifiers(hass: HomeAssistant, entry_id: str) -> set[str]:
    registry = dr.async_get(hass)
    devices = (
        *dr.async_entries_for_config_entry(registry, entry_id),
        *dr.async_child_entries_for_config_entry(registry, entry_id),
    )
    return {name for device in devices for domain, name in device.identifiers if domain == DOMAIN}


@pytest.mark.parametrize("stem", STEMS)
async def test_an_installation_of_the_current_release_keeps_every_row(
    hass: HomeAssistant, panels: Callable[..., Panel], stem: str
) -> None:
    """Each row the release registered keeps its unique id, entity id, device and name; the rest is additions."""
    before_devices, before_entities = _record(RELEASE_REGISTRIES / f"{stem}.json")
    new_devices, new_entities = _record(EXPECTED_ENTITIES / f"{stem}.json")
    tree = capture(stem).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-{stem}")
    device_ids = _seed_devices(hass, panel.entry.entry_id, before_devices)
    _seed_entities(hass, panel, before_entities, device_ids)

    await panel.set_up(tree)

    registry = er.async_get(hass)
    changed: dict[str, tuple[object, object]] = {}
    for unique_id, row in before_entities.items():
        entity_id = registry.async_get_entity_id(_text(row, "platform"), DOMAIN, unique_id)
        entity = None if entity_id is None else registry.async_get(entity_id)
        now = (
            None
            if entity is None
            else {
                "entity_id": entity.entity_id,
                "device": _device_identifier(hass, entity.device_id),
                "original_name": entity.original_name,
            }
        )
        then = {field: row[field] for field in ("entity_id", "device", "original_name")}
        if now != then:
            changed[unique_id] = (then, now)
    assert not changed, f"rows the release registered changed on the upgrade: {changed}"

    registered = {
        entity.unique_id
        for entity in er.async_entries_for_config_entry(registry, panel.entry.entry_id)
    }
    assert registered == new_entities.keys()
    assert before_entities.keys() <= registered
    added = new_entities.keys() - before_entities.keys()
    assert {
        unique_id: registry.async_get_entity_id(
            _text(new_entities[unique_id], "platform"), DOMAIN, unique_id
        )
        for unique_id in added
    } == {unique_id: new_entities[unique_id]["entity_id"] for unique_id in added}, (
        "a row the upgrade added composed another entity id than a new installation's"
    )
    identifiers = _registered_identifiers(hass, panel.entry.entry_id)
    assert identifiers == new_devices.keys()
    assert before_devices.keys() <= identifiers
    assert {identifier: device_ids[identifier] for identifier in before_devices} == {
        identifier: _registry_id(hass, panel.entry.entry_id, identifier)
        for identifier in before_devices
    }, "a device the release registered was replaced, not kept"


B2_TEST_BUILD: Final = {
    "battery_power": ("bess", "battery_power_from_battery_card", "Battery Battery Power"),
    "pv_power": ("pv", "pv_power_from_solar_card", "Solar PV Power"),
}
"""What a 2.4.0b2 test build left for each power row, by unique id suffix.

That build, never released, moved Battery Power and PV Power to the panel's
device and gave each a card-named translation key and name. Literals, as the
build's registries were: the card's identifier suffix, the key, the name.
"""


@pytest.mark.parametrize("stem", STEMS)
async def test_one_setup_puts_the_power_rows_a_b2_test_build_moved_back_on_their_cards(
    hass: HomeAssistant, panels: Callable[..., Panel], stem: str
) -> None:
    """From a registry the b2 test build left, one setup returns each row to its card, standard key and name, same entity id.

    Core writes an entity's `device_id`, `translation_key` and
    `original_name` from the entity at every add, so the setup needs no write
    of its own; this pins that it ends where a new installation does.
    """
    before_devices, before_entities = _record(RELEASE_REGISTRIES / f"{stem}.json")
    _, new_entities = _record(EXPECTED_ENTITIES / f"{stem}.json")
    tree = capture(stem).tree()
    panel = panels(tree, monitored=False, entry_id=f"entry-b2-{stem}")
    moved = {
        f"span_{panel.serial}_{suffix}": (card, key, name)
        for suffix, (card, key, name) in B2_TEST_BUILD.items()
    }
    assert moved.keys() <= before_entities.keys(), "the premise: the release had both rows"
    b2 = dict(before_entities)
    for unique_id, (card, key, name) in moved.items():
        assert before_entities[unique_id]["device"] == f"{panel.serial}_{card}", "the premise"
        b2[unique_id] = {
            **before_entities[unique_id],
            "device": panel.serial,
            "translation_key": key,
            "original_name": name,
        }
    device_ids = _seed_devices(hass, panel.entry.entry_id, before_devices)
    _seed_entities(hass, panel, b2, device_ids)
    registry = er.async_get(hass)
    for unique_id in moved:
        seeded = registry.async_get(_text(b2[unique_id], "entity_id"))
        assert seeded is not None and seeded.device_id == device_ids[panel.serial], "the premise"

    await panel.set_up(tree)

    for unique_id in moved:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        entity = None if entity_id is None else registry.async_get(entity_id)
        assert entity is not None
        assert {
            "entity_id": entity.entity_id,
            "device": _device_identifier(hass, entity.device_id),
            "translation_key": entity.translation_key,
            "original_name": entity.original_name,
        } == {
            field: new_entities[unique_id][field]
            for field in ("entity_id", "device", "translation_key", "original_name")
        } | {"entity_id": before_entities[unique_id]["entity_id"]}


def _registry_id(hass: HomeAssistant, entry_id: str, identifier: str) -> str | None:
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((DOMAIN, identifier), entry_id)
    if device is not None:
        return device.id
    child = registry.async_get_child_device_by_identifier((DOMAIN, identifier), entry_id)
    return None if child is None else child.id


def _release() -> str:
    return (RELEASE_REGISTRIES / "RELEASE.source").read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("stem", STEMS)
def test_the_release_registries_are_the_release_s_records(stem: str) -> None:
    """Each copy must still be the release's own record, byte for byte.

    Without this, "what the current release registers" is a claim in a
    docstring. A commit is content-addressed, so the comparison cannot go
    stale; it skips where the commit is not reachable, as a shallow clone has
    no history to compare against, as `test_library_path_hook` does for its
    copies.
    """
    release = _release()
    blob = subprocess.run(
        [
            "git",
            "-C",
            str(REPO),
            "cat-file",
            "-p",
            f"{release}:tests/fixtures/expected_entities/{stem}.json",
        ],
        capture_output=True,
        check=False,
    )
    if blob.returncode != 0:
        pytest.skip(f"{release} is not reachable from this checkout")
    assert blob.stdout == (RELEASE_REGISTRIES / f"{stem}.json").read_bytes(), (
        f"tests/fixtures/release_registries/{stem}.json is no longer the release's record. "
        f"Re-vendor it with `git show {release}:tests/fixtures/expected_entities/{stem}.json`."
    )
