"""The integration uses no name Home Assistant Core has deprecated.

Core keeps a deprecated name working until the release it names, and logs a
warning for each use at every start. It marks such a name with a module global
`_DEPRECATED_<name>` beside it (`homeassistant.helpers.deprecation`), which is
what this reads, so the check holds against whichever Core the suite runs on:
the pinned one, and the newest test release in the HA beta workflow, which
sees a deprecation before the release that ships it.

Read from the source rather than from the log of a setup: an import is made
once per test session, so a log captured in one test would see only the
modules that test happened to import first.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
import importlib
from pathlib import Path
from types import ModuleType

COMPONENT = Path(__file__).parent.parent / "custom_components" / "span_panel"

type ModuleResolver = Callable[[str], ModuleType | None]
"""Return the module of a dotted name, or None where the name is not a module."""


def _import(name: str) -> ModuleType | None:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        return None


def deprecated_uses(source: str, resolve: ModuleResolver) -> Iterator[tuple[int, str]]:
    """Yield the line and dotted name of each use of a deprecated Core name in `source`.

    A name imported from a Core module (`from homeassistant.x import NAME`), and
    an attribute read off a Core module bound by an import (`dr.NAME`).
    """
    tree = ast.parse(source)
    bound: dict[str, ModuleType] = {}

    def deprecated(module: ModuleType, name: str) -> bool:
        return f"_DEPRECATED_{name}" in vars(module)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("homeassistant") and alias.asname is not None:
                    module = resolve(alias.name)
                    if module is not None:
                        bound[alias.asname] = module
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and node.module.split(".")[0] == "homeassistant"
        ):
            module = resolve(node.module)
            if module is None:
                continue
            for alias in node.names:
                if deprecated(module, alias.name):
                    yield node.lineno, f"{node.module}.{alias.name}"
                submodule = resolve(f"{node.module}.{alias.name}")
                if submodule is not None:
                    bound[alias.asname or alias.name] = submodule
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and (module := bound.get(node.value.id)) is not None
            and deprecated(module, node.attr)
        ):
            yield node.lineno, f"{module.__name__}.{node.attr}"


def test_the_integration_uses_no_deprecated_core_name() -> None:
    """Every Core name the integration imports or reads off a Core module is one Core has not deprecated."""
    sources = sorted(COMPONENT.rglob("*.py"))
    assert sources, "no integration source found, so the check proves nothing"
    found = [
        f"{path.relative_to(COMPONENT)}:{line} {name}"
        for path in sources
        for line, name in deprecated_uses(path.read_text(encoding="utf-8"), _import)
    ]
    assert not found, f"deprecated Core names in use: {found}"


def test_the_check_finds_an_imported_and_an_attribute_use() -> None:
    """The check sees a deprecated name both imported from its module and read off the module.

    Against a stand-in for Core's typing helpers as 2026.12 ships them, which
    deprecate `UNDEFINED` for `Undefined`, so this holds on any pinned Core.
    """
    typing_helpers = ModuleType("homeassistant.helpers.typing")
    vars(typing_helpers).update(
        UNDEFINED=object(), _DEPRECATED_UNDEFINED=object(), Undefined=object()
    )
    helpers = ModuleType("homeassistant.helpers")
    modules = {module.__name__: module for module in (helpers, typing_helpers)}
    source = (
        "from homeassistant.helpers.typing import UNDEFINED, Undefined\n"
        "from homeassistant.helpers import typing as ht\n"
        "import homeassistant.helpers.typing as typing_helpers\n"
        "ht.UNDEFINED\n"
        "ht.Undefined\n"
        "typing_helpers.UNDEFINED\n"
    )

    found = list(deprecated_uses(source, modules.get))

    assert found == [
        (1, "homeassistant.helpers.typing.UNDEFINED"),
        (4, "homeassistant.helpers.typing.UNDEFINED"),
        (6, "homeassistant.helpers.typing.UNDEFINED"),
    ]
