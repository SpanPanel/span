"""Every notice names the panel it is about, in every language.

Fourteen panels upgrading at once raised fourteen "SPAN Panel added new
entities" notices with nothing to tell them apart. Each notice's title and
opening sentence now name the panel by its label (`naming.panel_label`).

The sync hook holds each language to English's keys and nothing more, so a
placeholder lost or misspelt in translation passes it, and formatting the
notice would then fail or leave the panel out.
"""

from __future__ import annotations

import re
from typing import Final

import pytest

from custom_components.span_panel.additions import _FALLBACK
from custom_components.span_panel.extension import _OVERFLOW_FALLBACK
from custom_components.span_panel.notices import read_translations
from custom_components.span_panel.package_rating_manager import (
    _NOTICE_FALLBACK as _RATINGS_FALLBACK,
)
from custom_components.span_panel.solar_migration import _NOTICE_FALLBACK as _SOLAR_FALLBACK

from .language_files import COMPONENT, TRANSLATED, placeholders, texts

_NOTICES: Final = (
    "new_entities",
    "extension_overflow",
    "package_ratings_changed",
    "solar_migration",
)
"""Every notice section, each raised for one panel."""

_OPENINGS: Final[dict[str, tuple[str, ...]]] = {
    "new_entities": ("intro_one", "intro_many"),
    "extension_overflow": ("body",),
    "package_ratings_changed": ("intro",),
    "solar_migration": ("circuit_taken", "several_inverters"),
}
"""The text each notice opens with, whose first sentence names the panel."""


def _first_sentence(text: str) -> str:
    """Return a text up to the end of its first sentence, in English or Japanese."""
    return re.split(r"(?<=[.。])\s*", text, maxsplit=1)[0]


def test_the_new_entities_notice_reads_as_approved() -> None:
    """The brief's own example: "Span Panel 13 added new entities"."""
    english = read_translations("en", "new_entities")

    assert english["title"].format(panel="Span Panel 13") == "Span Panel 13 added new entities"
    assert (
        english["intro_many"].format(count=4, panel="Span Panel 13")
        == "This update added 4 new entities to Span Panel 13."
    )
    assert (
        english["intro_one"].format(panel="Span Panel 13")
        == "This update added 1 new entity to Span Panel 13."
    )


@pytest.mark.parametrize("language", ["en", *TRANSLATED])
@pytest.mark.parametrize("section", _NOTICES)
def test_every_notice_s_title_names_its_panel(language: str, section: str) -> None:
    assert "{panel}" in read_translations(language, section)["title"]


@pytest.mark.parametrize("language", ["en", *TRANSLATED])
@pytest.mark.parametrize(
    ("section", "key"),
    [(section, key) for section, keys in _OPENINGS.items() for key in keys],
)
def test_every_notice_s_opening_sentence_names_its_panel(
    language: str, section: str, key: str
) -> None:
    assert "{panel}" in _first_sentence(read_translations(language, section)[key])


@pytest.mark.parametrize(
    ("section", "fallback"),
    [
        ("new_entities", {key: _FALLBACK[key] for key in ("title", "intro_one", "intro_many")}),
        ("extension_overflow", _OVERFLOW_FALLBACK),
        ("package_ratings_changed", _RATINGS_FALLBACK),
        ("solar_migration", _SOLAR_FALLBACK),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_each_fallback_in_code_is_the_english_text(section: str, fallback: dict[str, str]) -> None:
    """Used where the file cannot be read, so it names the panel as the file does."""
    english = read_translations("en", section)
    assert {key: english[key] for key in fallback} == fallback


@pytest.mark.parametrize("language", TRANSLATED)
def test_every_notice_text_has_english_s_placeholders(language: str) -> None:
    english = texts(COMPONENT / "notifications" / "en.json")
    translated = texts(COMPONENT / "notifications" / f"{language}.json")

    assert {location: placeholders(text) for location, text in translated.items()} == {
        location: placeholders(text) for location, text in english.items()
    }
