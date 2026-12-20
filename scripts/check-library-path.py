#!/usr/bin/env python3
"""Keep local copies of `span-panel-api` out of `pyproject.toml`.

`pyproject.toml` is a committed, shared file, and two blocks in it can decide
where `span_panel_api` comes from: `[tool.uv.sources]`, which every import in the
suite resolves through, and `[tool.pyright].extraPaths`, which decides what the
type checker reads. Neither may name the library. It is installed from PyPI at
the pinned version, which is what a user gets.

Two things went wrong while these blocks named a local path. `3cbf02a` pointed
both at a scratch worktree and committed it; it stood for several commits, and
while it stood the conformance tests ran against a producer defect the library
had already fixed. Every version-based check passed -- the stale worktree
declared the same version number as the corrected code. And a path outside the
repository, the right one included, is one Dependabot cannot fetch, so it
abandoned every security update to the lock.

Working against unreleased library code belongs in the virtual environment, where
it affects one developer's checkout and nothing else, and `developer.md`
("Working against unreleased library code") says how.
"""

from __future__ import annotations

from pathlib import Path
import sys
import tomllib

LIBRARY = "span-panel-api"
"""The name that makes a source or a path this hook's business.

Matched as a prefix of a source's name, which covers the schema adapter, and
anywhere in a path, which covers every checkout and worktree of the library.
"""

WORKFLOW = "developer.md, 'Working against unreleased library code'"
"""Where the supported alternative to editing this file is written down."""


def _table(parent: dict[str, object], name: str) -> dict[str, object]:
    """Return a sub-table of a parsed TOML document, or an empty one.

    Missing and present-but-not-a-table are the same answer deliberately: this
    hook reports sources that are wrong, and `check-toml` in the same hook run
    already reports a file that does not parse. Two hooks failing on one
    malformed file says nothing the first one did not.
    """
    child = parent.get(name)
    if not isinstance(child, dict):
        return {}
    narrowed: dict[str, object] = {}
    for key, value in child.items():
        narrowed[str(key)] = value
    return narrowed


def library_sources(document: dict[str, object]) -> list[tuple[str, object]]:
    """Return everything in the document that says where the library is, with where it says so.

    Both blocks, not just `[tool.uv.sources]`. They went wrong together in
    `3cbf02a` and were corrected separately -- `82a512f` moved `extraPaths` back
    six hours and several commits after the sources block, because nothing was
    looking at it.
    """
    tool = _table(document, "tool")
    found: list[tuple[str, object]] = []

    for name, source in sorted(_table(_table(tool, "uv"), "sources").items()):
        if name.startswith(LIBRARY):
            path = source.get("path") if isinstance(source, dict) else None
            found.append((f"[tool.uv.sources] {name}", source if path is None else path))

    extra_paths = _table(tool, "pyright").get("extraPaths")
    if isinstance(extra_paths, list):
        for entry in extra_paths:
            if isinstance(entry, str) and LIBRARY in entry:
                found.append(("[tool.pyright] extraPaths", entry))

    return found


def offences(path: Path) -> list[str]:
    """Return one line per source or path in the file that names the library."""
    document: dict[str, object] = dict(tomllib.loads(path.read_text(encoding="utf-8")))
    return [f"{path}: {where} = {declared!r}" for where, declared in library_sources(document)]


def main(arguments: list[str]) -> int:
    """Check each file named on the command line; default to this repository's own."""
    repository = Path(__file__).resolve().parent.parent
    targets = [Path(argument) for argument in arguments] or [repository / "pyproject.toml"]

    found: list[str] = []
    for target in targets:
        if target.is_file():
            found.extend(offences(target))

    if not found:
        return 0

    print("pyproject.toml says where span-panel-api is, and it must come from PyPI:")
    for offence in found:
        print(f"  {offence}")
    print(
        f"\nThis file is shared, and Dependabot cannot read the project while it names a local "
        f"path. To use a local library, install it into your virtual environment instead:\n"
        f"\n    uv pip install -e <library checkout> -e <library checkout>/packages/schema-1\n"
        f"\nSee {WORKFLOW}."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
