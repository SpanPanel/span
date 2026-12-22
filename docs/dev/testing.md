# Test Fixtures and Gates

What the suite replays, what it records, and how to update each. Running it is in [developer.md](../../developer.md#checks).

## The adapter reference payload

The conformance tests replay a full parent/child device tree that the emitter generates from a synthetic definition, not a capture of a real panel. It is not
committed here. It is package data of the adapter distribution — `span_panel_api_schema_1/reference/parent_child_tree.json` — and `tests/adapter_fixtures.py`
reads it through `importlib.resources`, exactly as the library's own suite does.

So the payload the suite replays is whichever one the pinned wheel ships, and the pin in `custom_components/span_panel/manifest.json` is the record of which
that is. **Moving to a newer capture is a pin bump and nothing else**: bump the adapter version there, let `scripts/sync-dependencies.py` carry it into
`pyproject.toml` and `requirements_test.txt`, then `uv lock` and `uv sync`. There is no copy to refresh and nothing to keep honest — a claim about which release
the bytes came from cannot disagree with the bytes when the bytes are the release's.

`tests/test_library_resolution.py` is what makes the pin mean something: it checks that the `span_panel_api` actually imported is the one the pins name, rather
than a worktree an override is pointing at.

## What each captured panel produces

The captured panels are not committed here either. They are the reference captures `ebus-panel-sim` ships as package data, a test-only dependency pinned exactly
in `pyproject.toml`'s `dev` group and `requirements_test.txt`, never in `manifest.json`. `tests/captures_replay.py` names the ones the suite replays by their
handles there (`main32_r202633`, `main32_r202639`) and reads each through `ebus_panel_sim.load_reference_capture`, so moving to a newer capture is a bump of
that pin, as it is for the adapter payload. It replays one through the pinned library the way the broker delivers it, and `tests/test_expected_entities.py` sets
each replay up through the real `async_setup_entry`. The MQTT client is replaced whole by a static replay of the capture, so no reconnect, offline, connection,
schema-change or streaming path runs; availability and offline behaviour stay with their own tests. Two files per stem, a capture's handle or a variant derived
from it in-test, record the result:

- `tests/fixtures/expected_entities/<stem>.json`: every device a fresh install registers (name, manufacturer, model, hardware and software version, serial,
  parent device) and every entity, by unique id, with its platform, entity id, name, translation key, device, device class, state class, unit, entity category,
  whether it is disabled or hidden by default, and its state once the first snapshot has been delivered;
- `tests/fixtures/topology/<stem>.json`: what `span_panel/panel_topology` answers, with registry device ids replaced by device identifiers; the card renders
  these in its own suite.

The state column is what pins "a value the panel did not publish reads unknown, never 0": unknown, a measured 0 and a value are different rows. The
`main32_r202639-unpublished-readings` replay drops the panel's power flows and one circuit's power, keeping their declarations, so the file holds sensors that
must read unknown.

A change that moves any of this fails until the file is regenerated in the same diff, where review sees it:
`pytest tests/test_expected_entities.py --update-capture-fixtures -k "<stem>]"`, regenerating only the stems the change means to touch. The closing bracket
matches the end of a test id, so `-k "main32_r202639]"` selects that stem alone rather than every variant that begins with it. Say why in the PR.

## Knowing what the panel publishes that nothing reads

The panel declares more than this integration surfaces, and the gap is tracked mechanically rather than by memory.

### The gate

`tests/test_declared_but_unread.py` asserts that **every property declared in a device's `$description`** is one of three things: mapped to a snapshot field by
an adapter, consumed by a known internal route (topology, dispatch, device_info, role resolution), or listed in that tree's baseline,
`tests/fixtures/unread_declarations/<stem>.json`, with a one-line reason. It runs over the adapter's reference payload (`parent_child_tree.json`) and over every
captured panel `tests/captures_replay.py` names, each against its own baseline, because a property can be read on one panel's shape and not on another's.

It decides "read" **by experiment**, not by inspecting a map. For each declared property it republishes a legal different value derived from the property's own
`datatype`/`format`, rebuilds the snapshot through the real adapter, and checks whether any field a consumer reads actually moved. That is why it sees
consumption the `_PROPERTY_FIELD_MAP` cannot express, and why it caught a case where a metadata row existed while nothing read the value.

It fails in **both** directions:

- A newly declared property that reaches nothing fails the build until somebody triages it.
- A property that becomes read fails until its baseline line is deleted.

### Working with the baseline

When you surface a property, delete its baseline line in the same change. The test will tell you if you deleted one you did not surface, or surfaced one whose
line you left.

When you decide a property should _stay_ unread, add a line with an honest reason. The reasons are load-bearing — they are what stops the file becoming a list
of things nobody remembers deciding. The current entries are all permanent: deliberate skips (`status/postal-code` and `status/time-zone`, which Home Assistant
already owns or has no use for), values held for identity reasons (`pv/info/serial-number`), redundant echoes (`connection/*-device-type` dereferences to a
declared `$type`), and properties no producer publishes (`connection/count`).

**"Unread" here means "no curated entity", not "invisible".** Since 2.1.0b7 an unread property on a _modeled_ device also surfaces through
[extension adoption](architecture.md#extension-properties) as a disabled diagnostic entity, so a baseline line records a decision not to **curate** something —
to give it a designed name, a category and a place — rather than a decision to withhold it. The two skips above were written before that distinction existed and
read as though a baseline line hid a property; it does not, and the entries were reworded rather than left to mislead. A reason that turns on the cost of a
_default-on_ entity is worth re-reading in that light: `postal-code`'s original reason was that surfacing it copies the user's location into recorder history,
which an opt-in disabled entity does only if the user asks for it.

### What it does not cover

The gate reads the **adapter's reference capture and the captured panels**, so it answers "what do those trees declare that we do not read". It cannot see a
property a real panel starts publishing in the field. The runtime half below is what answers that.

Note also that a property can be _read on one device and not another_ and the gate will not see it — it asks whether anything moved, not whether everything did.
`snapshot.pv` keeps the first `energy.ebus.device.pv` child and discards the rest, so a second inverter is invisible while the property still counts as read.

### The runtime half: what the panel in front of the user declares

The schema_1 adapter asks the same question of the live tree and puts the answer in **diagnostics**, under `schema_discovery`:

```json
"schema_discovery": {
  "available": true,
  "count": 9,
  "properties": [
    { "path": "discovered.circuit/connection/count", "datatype": "integer", "unit": null, "retained": false },
    { "path": "discovered.distribution-enclosure/status/postal-code", "datatype": "string", "unit": null, "retained": true }
  ]
}
```

`available: false` means the adapter has not reported metadata yet — a real state on a reconnect, and not the same as an empty report. `retained` says whether
the panel has published a value for the property, which is the declared-but-never-valued signal; it never says what the value is.

**Paths, datatypes, units and retention only — never values.** Diagnostics leave the house into issues and forum posts, and `TO_REDACT` in `diagnostics.py` is
key-based over the config entry: it knows nothing about wire property names and could not protect a value added here. `test_schema_discovery` asserts that
against the capture's own published values rather than leaving it to review.

This block is **maintainer-facing only**: nothing creates an entity, a Repair or a notification from a `schema_discovery` row — including for a device that _is_
adopted, whose properties are reported here as declarations exactly like any other.

That is a statement about this block, not about the properties in it. The same properties on a _modeled_ device also arrive as `snapshot.extension_properties`,
which does carry values and does become entities — see [Extension properties](architecture.md#extension-properties). Two artefacts describing one property,
joined by its `{node}/{property}` path, with opposite audiences and opposite rules about values. Adoption itself is in
[architecture.md](architecture.md#adopting-a-device-this-integration-models-nothing-for).

### Why discovered rows cannot reach the curated inventories

The adapter returns both kinds of row in one map, keyed by the library's `discovered.` namespace. `schema_validation.partition` splits them **before any other
question is asked**, and everything downstream — the producible gate, the `unread` inventory, the exemption annotations, the unit vocabulary — sees the curated
half only.

That partition is load-bearing rather than tidy. Every one of those inventories reads "in an adapter's map" as "this integration could read this", which a
discovered path is not: a discovered row in `unread` would bury ten deliberate entries under whatever a firmware release added, and would make the count depend
on the panel in front of the user. `test_the_unread_inventory_is_deaf_to_discovery` proves it by mutation — a synthetic discovered row changes `unread`,
`unresolved` and the unit mismatches not at all.

The test fixtures follow the same rule: `adapter_fixtures.schema_one_metadata()` hands out the curated half, and a test that wants the other half asks for
`schema_one_discovery()` by name.

### Keeping the library's answer honest

The adapter decides "read" from four enumerations of what it addresses — the metadata map, the lugs direction tables, the charge-limit resolution, and
`_CONSUMED_WITHOUT_A_ROW` for the properties it reads into the snapshot without a unit surface. A stale entry there fails _silently_, by keeping a property out
of the report. `tests/test_schema_one_discovery.py` in the library runs the same republish-and-diff experiment this gate uses and holds every entry to it in
both directions, so the report means "nothing reads this" rather than "nobody wrote it down".
