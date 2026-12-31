"""Plural forms in the translations (site audit part 2, item 9; R-034)."""

import re

import pytest

from app.core.i18n import LANGS, _catalog, translate


@pytest.mark.parametrize(
    ("n", "text"),
    [
        (0, "опыт 0 лет"),
        (1, "опыт 1 год"),
        (2, "опыт 2 года"),
        (4, "опыт 4 года"),
        (5, "опыт 5 лет"),
        (11, "опыт 11 лет"),
        (12, "опыт 12 лет"),
        (14, "опыт 14 лет"),
        (21, "опыт 21 год"),
        (22, "опыт 22 года"),
        (60, "опыт 60 лет"),
        (111, "опыт 111 лет"),
    ],
)
def test_russian_years_agree_with_the_number(n: int, text: str) -> None:
    assert translate("ru", "profile.experience", years=n) == text
    assert translate("ru", "profile.experience", years=str(n)) == text


def test_tajik_needs_no_plural_forms() -> None:
    assert translate("tg", "profile.experience", years=1) == "таҷриба 1 сол"
    assert translate("tg", "profile.experience", years=5) == "таҷриба 5 сол"


def test_every_plural_group_is_well_formed() -> None:
    """A group with two forms, or a typing slip, would show braces to the visitor."""
    for lang in LANGS:
        for key, text in _catalog(lang).items():
            names = set(re.findall(r"\{(\w+)", text))
            shown = translate(lang, key, **dict.fromkeys(names, "3")) if names else text
            assert not set("{}|") & set(shown), (lang, key, shown)
