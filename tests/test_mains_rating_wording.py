"""The rating copied ratings are checked against is called the mains rating, apart from the utility service rating.

Current monitoring judges the mains, and checks ratings copied from the SPAN
app, against the panel's main breaker, else the protection ahead of its
upstream lugs. The panel also publishes the utility service rating, which the
Service Rating sensor shows and nothing judges against. Every message about the
first names it the mains rating, explained once in the same message, in each
language's own words, so no message reads as being about the Service Rating
sensor's value.

Keys, placeholders and the stored change reasons keep their names; only the
words a user reads change.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Final

import pytest

_COMPONENT: Final = Path(__file__).parent.parent / "custom_components" / "span_panel"

_TERMS: Final[Mapping[str, tuple[str, str, str]]] = {
    "en": ("mains rating", "its main breaker, else the protection ahead of it", "service rating"),
    "es": (
        "capacidad de la alimentación principal",
        "su interruptor principal o, si no tiene, la protección aguas arriba",
        "capacidad de servicio",
    ),
    "fr": (
        "calibre de l'alimentation principale",
        "son disjoncteur principal ou, à défaut, la protection amont",
        "calibre de service",
    ),
    "ja": ("主幹定格", "主幹ブレーカー、ない場合は上流保護", "サービス定格"),
    "pt": (
        "capacidade da alimentação principal",
        "o seu disjuntor principal ou, na falta dele, a proteção a montante",
        "capacidade de serviço",
    ),
}
"""Per language: the term, the explanation every message carries beside it, and the wording it replaced."""

_EXCEPTIONS: Final = (
    "package_ratings_no_service_rating",
    "package_ratings_not_arrived",
    "package_ratings_above_service_rating",
)
_NOTICES: Final = ("above_service_rating", "service_rating_undeclared")
_PLACEHOLDERS: Final = {
    "package_ratings_above_service_rating": ("{service_rating}",),
    "above_service_rating": ("{circuit}", "{package}", "{service}"),
    "service_rating_undeclared": ("{circuit}", "{package}"),
}


def _json(path: Path) -> Mapping[str, object]:
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, Mapping)
    return loaded


def _text(document: Mapping[str, object], *keys: str) -> str:
    """Return the string at this key path, failing on any other shape."""
    node: object = document
    for key in keys:
        assert isinstance(node, Mapping), keys
        node = node[key]
    assert isinstance(node, str), keys
    return node


def _messages(language: str) -> dict[str, str]:
    """Every message about the mains rating in this language, by key."""
    strings = _json(
        _COMPONENT / ("strings.json" if language == "en" else f"translations/{language}.json")
    )
    notices = _json(_COMPONENT / "notifications" / f"{language}.json")
    found = {key: _text(strings, "exceptions", key, "message") for key in _EXCEPTIONS}
    found["set_circuit_package_ratings"] = _text(
        strings, "services", "set_circuit_package_ratings", "description"
    )
    found.update({key: _text(notices, "package_ratings_changed", key) for key in _NOTICES})
    return found


@pytest.mark.parametrize("language", _TERMS)
def test_every_message_names_the_mains_rating_and_says_what_it_is(language: str) -> None:
    term, explanation, replaced = _TERMS[language]

    for key, message in _messages(language).items():
        assert term in message, (key, message)
        assert explanation in message, (key, message)
        assert replaced not in message, (key, message)


@pytest.mark.parametrize("language", _TERMS)
def test_the_placeholders_keep_their_names(language: str) -> None:
    messages = _messages(language)

    for key, placeholders in _PLACEHOLDERS.items():
        for placeholder in placeholders:
            assert placeholder in messages[key], (key, placeholder)


@pytest.mark.parametrize("language", _TERMS)
def test_the_service_rating_sensor_keeps_its_name(language: str) -> None:
    strings = _json(
        _COMPONENT / ("strings.json" if language == "en" else f"translations/{language}.json")
    )
    names = {
        "en": "Service Rating",
        "es": "Capacidad del Servicio",
        "fr": "Calibre du Branchement",
        "ja": "引込定格",
        "pt": "Classificação do Serviço",
    }

    assert _text(strings, "entity", "sensor", "service_rating", "name") == names[language]
