# Library Development

Why a local library is installed the way [developer.md](../../developer.md#working-against-unreleased-library-code) says, and what guards it.

## What the install actually does

The venv holds one `.pth` file per editable distribution — `_editable_impl_span_panel_api.pth` and `_editable_impl_span_panel_api_schema_1.pth` — each holding a
`src` directory of the checkout. The install **replaces** the published package: its files go, and the `dist-info` (including `direct_url.json`, which is where
the redirection is recorded as data) is the checkout's. There is no stacking and no shadowing, so no ordering question.

## What not to do: `PYTHONPATH` and `MYPYPATH`

Prefixing a worktree onto `PYTHONPATH` or `MYPYPATH` looks like the same thing and is not. A worktree on the path has **no distribution metadata of its own**,
so `importlib.metadata` goes on describing the installed distribution: the right name, the right version, the right location — all of it about a copy of the
library that is not the one running. `span_panel_api.__file__` is in the worktree and every version-based check in this suite reads the installed distribution
and passes.

That is the worst available state, because it is the one where everything is green. The editable install moves the code and the metadata together, so they
cannot disagree; the path prefix moves one and not the other.

## The two guards

| Guard                                       | When        | Catches                                                                   |
| ------------------------------------------- | ----------- | ------------------------------------------------------------------------- |
| `scripts/check-library-path.py` (prek hook) | commit time | a `pyproject.toml` that says where `span-panel-api` is                    |
| `tests/test_library_resolution.py`          | every run   | the library that actually resolved not being the one `manifest.json` pins |

The hook is why editing `pyproject.toml` is not the route: it rejects the commit and names the section of `developer.md` that gives the install command. The
test reads `span_panel_api.__file__` rather than metadata, so it sees the `PYTHONPATH` case as well as a local install. A local install **skips** it on your
machine, whatever its version, naming the path and version it found, and **fails** under `CI`, where the committed lock names PyPI and no legitimate override
exists. A published release other than the pinned one fails everywhere.

## Why the version alone is not enough

A checkout declares whatever version its own `pyproject.toml` says, and that number changes only at a release. Two checkouts of the library can therefore
declare the same version and hold different code: one may lack a fix the other has. A test run against either passes every version-based check, so a matching
version does not show which code the tests exercised.

**A version string does not identify content. Only a filesystem location does.** That is what both guards check and why neither of them checks a version on its
own.
