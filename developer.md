# Development Guide

## Repository Layout

The SPAN Panel integration consists of three repositories:

| Repo               | Purpose                         | Branch |
| ------------------ | ------------------------------- | ------ |
| `span` (this repo) | HA custom integration (Python)  | `main` |
| `span-panel-api`   | API client library (Python)     | `main` |
| `span-card`        | Frontend dashboard (JavaScript) | `main` |

The card repo produces two JS bundles:

- `span-panel-card.js` -- Lovelace card (loaded on every dashboard by the integration)
- `span-panel.js` -- Full-page sidebar panel (served by the integration)

Both bundles are committed as build artifacts in `custom_components/span_panel/frontend/dist/`.

## Prerequisites

- [uv](https://docs.astral.sh/uv/) for Python dependency management
- [prek](https://github.com/j178/prek) for pre-commit hooks (fast, Rust-based)
- Python 3.14.3+
- Node.js 24+ and npm (for the card repo)
- [Home Assistant Core](https://developers.home-assistant.io/docs/development_environment) for local development
- [direnv](https://direnv.net/) (recommended, for automatic env setup)

## Initial Setup

```bash
# Clone all repos
git clone <span-repo-url> ~/projects/HA/span
git clone <span-panel-api-url> ~/projects/span/span-panel-api
git clone <span-card-repo-url> ~/projects/HA/cards/span-card

# Set up the integration, with the published library
cd ~/projects/HA/span
uv sync
prek install

# Set up the API library, only needed to work on it
cd ~/projects/span/span-panel-api
uv sync

# Set up the card
cd ~/projects/HA/cards/span-card
npm install
```

## Environment Variables

The `.env` file configures paths to sibling repos and the local HA config directory. These variables are used by build scripts.

```bash
cd ~/projects/HA/span
cp .env.example .env
```

The defaults assume the standard workspace layout:

```dotenv
# Path to span-card frontend repo (for build-frontend.sh)
export SPAN_CARD_DIR=../cards/span-card

# Path to HA config directory
export HA_CONFIG_DIR=./ha-config
```

VS Code loads `.env` automatically into Python terminals (requires `python.terminal.useEnvFile` enabled in workspace settings). For shell use outside VS Code,
[direnv](https://direnv.net/) is recommended -- create an `.envrc` that sources `.env`:

```bash
echo 'dotenv' > .envrc
direnv allow
```

## Worktrees

Create worktrees with the script rather than `git worktree add`:

```bash
./scripts/new-worktree.sh <name> [<branch>]    # <branch> defaults to feat/<name>
```

It fetches `origin`, fast-forwards `main` where that is safe, creates `../span-<name>` on a branch that does not track a remote, links `.env` from the primary
checkout, and runs `setup-hooks.sh` inside it. The worktree gets a virtual environment of its own, with the published library in it. When a library worktree of
the same name exists, the script ends by printing the command to install it, described below.

`setup-hooks.sh` creates an environment only where there is none, so that it never replaces a local library. After pulling a change to `uv.lock`, run `uv sync`
yourself.

## Start from the wire

**A capture of a real panel is the ground truth.** Documents and the specification say what a panel should publish; a capture records what one did. A
specification can be wrong and firmware can drift from it, so where they disagree, build for the capture and report the difference.

```mermaid
flowchart TD
    panel["Real panel"] -->|"diagnostics download"| capture["Masked capture<br/>(ground truth)"]
    spec["eBus specification"] -->|"vocabulary"| emitter["ebus-panel-sim<br/>(emitter)"]
    capture -->|"fidelity tests"| emitter
    emitter -->|"device tree"| bench["PanelBench<br/>(simulated panel)"]
    capture -->|"replayed in tests"| library["span-panel-api"]
    bench -->|"live MQTT and HTTP"| library
    library -->|"snapshot"| integration["span integration"]
    integration -->|"entities and topology"| card["span-card"]
```

The two routes into the library answer different questions. Replaying a capture shows that we read what a panel really sent. PanelBench shows that the
integration behaves with a live, changing panel, but only as faithfully as the emitter models one.

- **Use an existing capture** where one has what you need: `ebus-panel-sim`
  [ships several](https://github.com/electrification-bus/distribution-enclosure-simulator#5-replay-a-reference-capture), across panel models and firmware
  releases.
- **Otherwise ask for a diagnostics download.** Any user can send one, from any panel the integration is connected to. Its `device_tree` section holds the
  panel's whole device tree with its values, and masks serial numbers, device ids and site details. The tree keeps circuit names, and the rest of the download
  also carries the panel's serial number, so extract the tree and check its names before committing or publishing it.
- **Turn it into a panel definition** with
  [`panel-sim-capture`](https://github.com/electrification-bus/distribution-enclosure-simulator#4-capture-a-definition-from-a-published-panel), which also reads
  a live broker and lists what it had to assume:

  ```bash
  jq .data.device_tree <diagnostics>.json > tree.json
  uv run --no-sync panel-sim-capture --from-snapshot tree.json --generic-names -o panel.yaml
  ```

- **Do not read absence as proof.** A capture is one panel, on one firmware release, at one moment.
- **The adapter's `parent_child_tree.json` is not a panel capture.** The emitter generates it from a synthetic definition, so it shares the emitter's
  assumptions.

## Checklist

### 1. Change

- [ ] If the change depends on what a panel publishes, [find or take a capture](#start-from-the-wire) that shows it.
- [ ] Create a [worktree](#worktrees), and one in each other repo the change touches.
- [ ] If the library changes, [install your checkout](#working-against-unreleased-library-code).
- [ ] If the card changes, [rebuild the bundles](#frontend).
- [ ] Put user-facing text in `strings.json` and its [translations](#translations).

### 2. Test

- [ ] Add or update tests, then run the [checks](#checks).
- [ ] If the entities or topology changed on purpose, regenerate the [expected files](docs/dev/testing.md#what-each-captured-panel-produces).
- [ ] [Try it in Home Assistant](#trying-a-candidate-in-home-assistant) against PanelBench: a fresh install, and an upgrade from the last release.
- [ ] If the change alters what the panel publishes, [test the emitter through PanelBench](#when-the-change-alters-what-the-panel-publishes) and check it
      against a real panel or capture.

### 3. Document

- [ ] Add user-facing behavior to `CHANGELOG.md`, following the [changelog rules](docs/dev/releasing.md#the-changelog).
- [ ] Update the user documents it affects: `README.md`, `entities.md`, `frontend.md`, `websocket-api.md`.
- [ ] Record a design decision in [architecture.md](docs/dev/architecture.md).
- [ ] Open the PR and merge it once CI is green.

### 4. Beta

- [ ] Publish betas of the [library](https://github.com/SpanPanel/span-panel-api/blob/main/RELEASE.md) and card first, if they changed.
- [ ] Pin the library beta, bundle the card beta, and bump the integration to `X.Y.ZbN`.
- [ ] Merge the release PR and create the GitHub pre-release: [Releasing a beta](docs/dev/releasing.md#releasing-a-beta).
- [ ] Install the published beta on a Home Assistant VM and repeat the PanelBench test.

### 5. Production

- [ ] Publish finals of the library and card, then pin and bundle those.
- [ ] Bump to `X.Y.Z` and check that nothing names a beta.
- [ ] Merge the release PR and create the GitHub release: [Releasing a final](docs/dev/releasing.md#releasing-a-final).
- [ ] Upgrade a Home Assistant install from the previous final.

## Trying a candidate in Home Assistant

**Test against [PanelBench](https://github.com/SpanPanel/panelbench), not the emitter alone.** The integration needs a panel's HTTP, TLS and mDNS surfaces as
well as its MQTT tree, and only PanelBench supplies them all. One instance runs several panels, each on its own ports. Run it either way:

- **Locally**, beside a local or VM Home Assistant: [Quick Start](https://github.com/SpanPanel/panelbench#quick-start-macos-standalone).
- **As an app** on the Home Assistant VM: [Home Assistant App](https://github.com/SpanPanel/panelbench#home-assistant-app).

See also [ports and discovery](https://github.com/SpanPanel/panelbench#several-panels-at-one-address),
[panel templates](https://github.com/SpanPanel/panelbench#templates), the
[config schema](https://github.com/SpanPanel/panelbench/blob/main/DEVELOPER.md#full-config-schema) and
[rehearsing a firmware upgrade](https://github.com/SpanPanel/panelbench#rehearsing-a-span-firmware-upgrade).

### When the change alters what the panel publishes

PanelBench publishes through the eBus emitter, [ebus-panel-sim](https://github.com/electrification-bus/distribution-enclosure-simulator), and adds what is
specific to SPAN. If the change belongs in the emitter, install your emitter checkout in PanelBench's environment and start it with
`UV_NO_SYNC=1 ./scripts/run-local.sh`, which tests the whole chain before anything is released.

Then confirm the result against a real panel or a capture of one. PanelBench shares the emitter's reading of the specification, so the two agree even where that
reading is wrong.

### Installing the candidate

| Target              | Integration                                                                | Library                                           |
| ------------------- | -------------------------------------------------------------------------- | ------------------------------------------------- |
| Local HA Core       | Symlink `custom_components/span_panel` into `config/custom_components/`    | Editable install into Core's environment, or PyPI |
| HA VM, unreleased   | `scp -r custom_components/span_panel <ha-host>:/config/custom_components/` | The `manifest.json` pins, from PyPI               |
| HA VM, beta release | The pre-release, through HACS                                              | The `manifest.json` pins, from PyPI               |

Restart Home Assistant after each install.

- **An unreleased library on a VM needs a PyPI beta.** Home Assistant installs what `manifest.json` pins, so publish the beta and pin it in the copy you send.
- **On local Core, an editable library whose version differs from the pin is replaced at startup.** Start with
  `hass --skip-pip-packages span-panel-api,span-panel-api-schema-1` to keep it.
- **`scp` does not remove files the change deleted.** Delete the old `span_panel` folder on the VM first.

## Working against unreleased library code

`pyproject.toml` and `uv.lock` name the published `span-panel-api` and its parent/child adapter, `span-panel-api-schema-1`, at the versions `manifest.json`
pins. That is what `uv sync` installs, what CI tests and what users get.

To use the library you are developing, install your checkout, or a worktree of it, into your virtual environment:

```bash
uv pip install -e ../../span/span-panel-api -e ../../span/span-panel-api/packages/schema-1
```

Edits to the library then take effect at once, and nothing is committed. Install both: they are two distributions, and the one left out stays at its published
release.

**`uv sync` and a plain `uv run` put the published library back, without saying so.** That is how you undo the install, and it is also easy to do by accident:

- Use `python -m pytest` with the environment active, or `uv run --no-sync`. Setting `UV_NO_SYNC=1` in your shell makes every `uv run` behave that way.
- After a `uv sync`, run the install again.
- The commit hooks and `setup-hooks.sh` leave a local library in place.

To see which one is in use, run `python -c "import span_panel_api; print(span_panel_api.__file__)"`.

**Do not name a local library in `pyproject.toml`.** The file is shared, so the path would apply to everyone, and Dependabot cannot read the project while it
names a folder outside the repository.

How the install works and what guards it: [docs/dev/library-development.md](docs/dev/library-development.md).

## Checks

```bash
python -m pytest tests/ -q    # add --cov=custom_components/span_panel --cov-report=term-missing for coverage
prek run --all-files          # lint, format, types, translations and coverage; also runs on staged files at commit
./scripts/fix-markdown.sh .   # reflow Markdown
```

A hook that modifies a file fails the commit: review the change, stage it again and recommit.

Starter VS Code settings are in `.vscode/settings.json.example`.

## Frontend

The card's source is in `span-card`; this repo commits only its two built bundles. After changing the card:

```bash
./scripts/build-frontend.sh [<span-card checkout>]    # defaults to SPAN_CARD_DIR
```

It builds the card and copies both bundles into `custom_components/span_panel/frontend/dist/`. Commit them here and the source in `span-card`, then restart Home
Assistant and hard-refresh the browser.

## Translations

Edit `strings.json`, never `translations/en.json`, which the commit hook generates. Add the same keys to every other `translations/<lang>.json`; the hook fails
on a missing or orphaned key.

## Further reading

| Document                                                                | Covers                                                             |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------ |
| [library-development.md](docs/dev/library-development.md)               | How a local library install works, and its guards                  |
| [testing.md](docs/dev/testing.md)                                       | Reference payload, captured panels, unread-declaration gate        |
| [releasing.md](docs/dev/releasing.md)                                   | Versions, tags, changelog rules, release steps, dependency updates |
| [architecture.md](docs/dev/architecture.md)                             | Entity ids, device identity, adoption, curation, CA pinning        |
| [Entity id and name handling](developer_entity_id_and_name_handling.md) | The naming rules, R1 to R5                                         |
