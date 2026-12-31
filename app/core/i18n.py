"""Translations: Russian (default) and Tajik. Catalogs are JSON files in app/locales/.

Every key must exist in both files; tests enforce it. A missing Tajik key falls back to Russian.

A word that must agree with a number is written with its three Russian forms (1, 2, 5):
`{n} {n|год|года|лет}`. Tajik nouns keep one form after a number, so Tajik texts need no group.
"""

import json
import re
from functools import lru_cache
from pathlib import Path

LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"
LANGS = ("ru", "tg")
DEFAULT_LANG = "ru"


@lru_cache
def _catalog(lang: str) -> dict[str, str]:
    return json.loads((LOCALES_DIR / f"{lang}.json").read_text(encoding="utf-8"))


_PLURAL = re.compile(r"\{(\w+)\|([^|{}]*)\|([^|{}]*)\|([^|{}]*)\}")


def _plural_form(number: int, one: str, few: str, many: str) -> str:
    """Russian agreement: 1 год, 2 года, 5 лет, 11 лет, 21 год."""
    if number % 10 == 1 and number % 100 != 11:
        return one
    if number % 10 in (2, 3, 4) and number % 100 not in (12, 13, 14):
        return few
    return many


def translate(lang: str, key: str, **params: str | int) -> str:
    text = _catalog(lang).get(key) or _catalog(DEFAULT_LANG).get(key) or key
    if not params:
        return text
    # The catalog's own text is matched, never a value: a name with braces in it stays as it is.
    text = _PLURAL.sub(lambda m: _plural_form(int(params[m[1]]), m[2], m[3], m[4]), text)
    return text.format(**params)


def normalize_lang(value: str | None) -> str:
    return value if value in LANGS else DEFAULT_LANG
