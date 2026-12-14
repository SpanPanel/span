"""Every Repair's title names the panel it is about, in every language.

Fourteen panels raising one kind of Repair listed fourteen identical titles.
Each title now names its panel through the `{panel}` placeholder, which
`async_create_entry_issue` supplies for every issue (`naming.panel_label`).

The sync hook holds each language to English's keys and nothing more, so a
placeholder lost or misspelt in translation passes it, and the frontend
cannot render a placeholder it was not given.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest

from .language_files import COMPONENT, TRANSLATED, placeholders, texts

_LEGACY_ISSUES: Final = frozenset({"breaker_switch_in_area"})
"""Issue texts kept only for Repairs an earlier release raised, which stand without `{panel}`.

Persistent, so Home Assistant restores each with the placeholders it was
raised with. Nothing raises them any more.
"""

_LANGUAGE_FILES: Final = (
    COMPONENT / "strings.json",
    *(COMPONENT / "translations" / f"{language}.json" for language in TRANSLATED),
)


def _issue_texts(language_file: Path) -> dict[tuple[str, ...], str]:
    return {
        location: text for location, text in texts(language_file).items() if location[0] == "issues"
    }


@pytest.mark.parametrize("language_file", _LANGUAGE_FILES, ids=lambda path: path.name)
def test_every_issue_raised_names_its_panel_in_its_title(language_file: Path) -> None:
    """The legacy texts are for Repairs already standing, which carry no `panel`."""
    titles = {
        location[1]: text
        for location, text in _issue_texts(language_file).items()
        if location[2:] == ("title",)
    }

    assert sorted(key for key, title in titles.items() if "{panel}" not in title) == sorted(
        _LEGACY_ISSUES
    )


@pytest.mark.parametrize("language_file", _LANGUAGE_FILES, ids=lambda path: path.name)
def test_every_fix_flow_step_names_its_panel_in_its_title(language_file: Path) -> None:
    """A fix flow opens on its step's title, so that names the panel as the issue's title does."""
    step_titles = {
        location: text
        for location, text in _issue_texts(language_file).items()
        if location[2:4] == ("fix_flow", "step") and location[-1] == "title"
    }

    assert step_titles
    assert [location for location, title in step_titles.items() if "{panel}" not in title] == []


@pytest.mark.parametrize("language", TRANSLATED)
def test_every_issue_text_has_english_s_placeholders(language: str) -> None:
    english = _issue_texts(COMPONENT / "strings.json")
    translated = _issue_texts(COMPONENT / "translations" / f"{language}.json")

    assert {location: placeholders(text) for location, text in translated.items()} == {
        location: placeholders(text) for location, text in english.items()
    }
