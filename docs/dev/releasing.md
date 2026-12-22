# Releasing and Dependencies

The full procedure behind the beta and production checklists in [developer.md](../../developer.md#checklist).

## Releasing

A release is a version bump merged to `main` and a GitHub release whose tag names the merge commit that carries it. No workflow runs on the tag: nothing builds,
and nothing compares the tag with the manifest, so the checks below are done by hand before the release is created.

### What a release carries

Everything a release ships is committed in the tagged tree:

- **The integration's version** is in three places: `version` in `manifest.json`, `[project].version` in `pyproject.toml`, and the `span` entry in `uv.lock`. No
  hook keeps them in step, so bump all three in one commit.
- **The library** is pinned exactly (`==`) in `manifest.json`'s `requirements`, for `span-panel-api` and `span-panel-api-schema-1`. Home Assistant installs what
  that file requires, so these are the pins a user gets; the `sync-dependencies` hook copies them into `pyproject.toml` and `requirements_test.txt`.
- **The card** is the two files in `custom_components/span_panel/frontend/dist/`, copied by `scripts/build-frontend.sh` from a card checkout at its release tag.

The pins can only name releases that are on PyPI, because `uv lock` resolves them there. `tests/test_library_resolution.py` fails when the installed release is
not the pinned one, so run `uv sync` after the pins move.

### Versions and tags

| Release | Version   | Tag        | Branch of the release PR | GitHub release          |
| ------- | --------- | ---------- | ------------------------ | ----------------------- |
| Beta    | `X.Y.ZbN` | `vX.Y.ZbN` | `release/X.Y.ZbN`        | pre-release, not latest |
| Final   | `X.Y.Z`   | `vX.Y.Z`   | `release/X.Y.Z`          | latest                  |

A beta's manifest carries the beta's own number, so an install reports which beta it runs. The release PR holds the bundle commit, when the card moved
(`build: bundle span-card <version>`), and the bump commit (`chore: release <version>`).

A beta line that has to stay off `main` while `main` moves on lives on a `prerelease/<version>` branch, where CI runs too, and merges into `main` before its
final.

### The changelog

- **Public versions only.** A heading names a final, `## [X.Y.Z] - M/YYYY`. A beta gets no heading: its changes go under the final it is working towards,
  described against the last final, and a fix to something only an earlier beta broke gets no entry.
- **User-facing behaviour only.** Internal fixes, refactors and library-only changes get no entry.
- **Each entry stands on its own**, in at most two sentences, naming the thing it is about rather than pointing at a neighbouring entry.
- **A release that changes what a user must decide before upgrading** opens its section with a bold line to read first, linking the document that explains it,
  as `[2.3.0]` and `[2.3.3]` do.

The GitHub release notes are the section's body without its heading, with relative links rewritten to `https://github.com/SpanPanel/span/blob/main/...`.

### Releasing a beta

1. **Release the card first** if it changed, as a beta of its own (span-card `DEVELOPER.md`, "Releasing"), and bundle that build, checking it as in step 3 of a
   final. A beta may pin a library or card beta.
2. **Open the release PR** from `release/X.Y.ZbN`: the bundle, the bump to `X.Y.ZbN` and the changelog lines it adds under `## [X.Y.Z]`.
3. **Merge it once CI is green.**
4. **Create the GitHub release** on the merge commit, as a pre-release that is not latest:

   ```bash
   gh release create vX.Y.ZbN --target <merge commit> --title vX.Y.ZbN \
     --prerelease --latest=false --notes-file <the X.Y.Z section>
   ```

### Releasing a final

A final pins only finals. Its library and card go out first, so that the integration names releases rather than betas or unreleased commits.

1. **Release the library finals** (span-panel-api `RELEASE.md`) **and the card final** (span-card `DEVELOPER.md`, "Releasing").
2. **Repin the library** in `manifest.json` and commit; the `sync-dependencies` hook carries the pins into the other two files. Run `uv lock` and `uv sync`,
   which also replaces a local library, and run the suite. If uv has not seen the new release yet, run
   `uv lock --refresh-package span-panel-api --refresh-package span-panel-api-schema-1`.
3. **Bundle the card final.** Run `./scripts/build-frontend.sh` with the card checkout at its tag, then compare each file with the one the card committed at
   that tag. The hashes must be equal:

   ```bash
   git -C "$SPAN_CARD_DIR" show <card tag>:dist/span-panel-card.js | shasum -a 256
   shasum -a 256 custom_components/span_panel/frontend/dist/span-panel-card.js
   git -C "$SPAN_CARD_DIR" show <card tag>:dist/span-panel.js | shasum -a 256
   shasum -a 256 custom_components/span_panel/frontend/dist/span-panel.js
   ```

4. **Bump to `X.Y.Z`** in `manifest.json`, `pyproject.toml` and `uv.lock`.
5. **Check that nothing names a beta.** The first command prints nothing for a final; the second prints the card version each bundle reports in the browser
   console:

   ```bash
   grep -nE '^version = ".*(a|b|rc)[0-9]+"|span-panel-api[^"]*(a|b|rc)[0-9]|"version": "[^"]*(a|b|rc)[0-9]' \
     custom_components/span_panel/manifest.json pyproject.toml requirements_test.txt
   grep -oE 'SPAN-PANEL(-CARD)? %c v[^ ]*' custom_components/span_panel/frontend/dist/*.js
   ```

6. **Open the release PR** from `release/X.Y.Z` and merge it once CI is green. Read the PR's `HA beta` run too: it runs the suite on the newest Home Assistant
   test release, betas included, and is advisory, so it never blocks the merge.
7. **Create the GitHub release** on the merge commit, as latest:

   ```bash
   gh release create vX.Y.Z --target <merge commit> --title vX.Y.Z --latest --notes-file <the X.Y.Z section>
   ```

## Dependency updates

Dependabot opens the routine updates on Mondays, for the Python packages (`pyproject.toml` and `uv.lock`) and for the GitHub Actions. A release has to be a week
old before it is offered; security updates do not wait. The settings are in `.github/dependabot.yml`.

| Update                                      | What happens                                                                  |
| ------------------------------------------- | ----------------------------------------------------------------------------- |
| Patch or minor version                      | Approved automatically, and merged once the required checks pass              |
| Major version, alone or in a grouped PR     | Gets a comment saying so, and waits for a maintainer                          |
| `span-panel-api`, `span-panel-api-schema-1` | By hand, starting from `manifest.json` (see "Releasing")                      |
| `homeassistant`, `pytest-homeassistant`     | By hand, both to the same version, because the plugin pins its Home Assistant |

For an update by hand, change the pin, run `uv lock`, then `uv sync`. Run the install of a local library again afterwards.

`requirements_test.txt` repeats some of these pins for a setup with plain pip. Dependabot updates it together with `pyproject.toml`, and the `sync-dependencies`
hook copies the library's pins into it. Carry any other pin you change by hand across yourself, such as the Home Assistant pair.
