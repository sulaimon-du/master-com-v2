"""Home, results and empty result by the mockups (R-036)."""

import re
from collections.abc import Iterator
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.i18n import LANGS, _catalog
from app.models.catalog import Category
from app.services import auth, search
from tests import feed_support as fs
from tests.test_search_service import _master, _photos

TILES = Path(__file__).resolve().parents[1] / "app" / "static" / "categories"


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def page(web: TestClient, path: str, **params: str) -> str:
    r = web.get(path, params=params)
    assert r.status_code == 200
    return unescape(r.text)


def tag(html: str, pattern: str) -> str:
    found = re.search(pattern, html)
    assert found is not None, pattern
    return found.group(0)


# --- home ---------------------------------------------------------------------------------------


def test_home_asks_what_and_where_only(web: TestClient) -> None:
    form = page(web, "/").split('role="search"')[1].split("</form>")[0]
    assert re.findall(r'name="([a-z]+)"', form) == ["q", "c"]


def test_every_direction_has_a_tile_with_a_short_name(web: TestClient, db: Session) -> None:
    html = page(web, "/")
    slugs = list(db.scalars(select(Category.slug).where(Category.is_active)))
    assert len(slugs) == 12
    for slug in slugs:
        tile = html.split(f'href="/search?cat={slug}"')[1].split("</a>")[0]
        if (TILES / f"{slug}.webp").is_file():
            assert f"/static/categories/{slug}.webp" in tile
        else:
            assert f"#cat-{slug}" in tile  # an icon until there is a photo
        name = _catalog("ru")[f"home.cat_{slug}"]
        assert name in tile and len(name) <= 14


def test_a_new_direction_without_a_short_name_shows_its_own(web: TestClient, db: Session) -> None:
    db.add(Category(slug="basseyny", name_ru="Бассейны", name_tg="Ҳавзҳо", sort_order=99))
    db.flush()
    tile = page(web, "/").split('href="/search?cat=basseyny"')[1].split("</a>")[0]
    assert "Бассейны" in tile and "home.cat_" not in tile
    assert "<svg" not in tile and "<img" not in tile


def test_tile_photos_are_small_and_belong_to_a_direction(db: Session) -> None:
    slugs = set(db.scalars(select(Category.slug)))
    files = list(TILES.glob("*.webp"))
    assert len(files) >= 10
    for file in files:
        assert file.stem in slugs
        assert Image.open(file).size == (360, 432)
        assert file.stat().st_size < 60_000


def test_home_invites_clients_and_masters(web: TestClient, db: Session) -> None:
    html = page(web, "/")
    assert "Нужен мастер?" in html and "Вы мастер?" in html
    owner, _ = fs.master(db, cities=("dushanbe",))
    web.cookies.set("mc_session", auth.open_session(db, owner))
    assert "Вы мастер?" not in page(web, "/")  # they already are one


def test_home_describes_itself_to_search_engines(web: TestClient) -> None:
    html = page(web, "/")
    assert re.search(r'<meta name="description" content="[^"]{40,160}">', html)
    assert 'property="og:title"' in html
    canonical = tag(html, r'<link rel="canonical" href="[^"]+"')
    assert canonical.endswith('/"') and canonical.count("/") == 3
    assert canonical == tag(page(web, "/", m_city="dushanbe"), r'<link rel="canonical"[^>]+"')


# --- results ------------------------------------------------------------------------------------


def test_the_heading_says_who_and_where(web: TestClient, db: Session) -> None:
    _master(db, specs=("santekhnik",), cities=("dushanbe",))

    def heading(**params: str) -> str:
        found = tag(page(web, "/search", **params), r"(?s)<h1.*?</h1>")
        return " ".join(re.sub("<[^>]+>", " ", found).split())

    assert heading() == "Мастера"
    assert heading(s="santekhnik") == "Сантехник"
    assert heading(s="santekhnik", c="dushanbe") == "Сантехник — Душанбе"
    assert heading(q="сантехник", c="dushanbe") == "Сантехник — Душанбе"
    assert heading(s="santekhnik", c="dushanbe", d="sino").startswith("Сантехник — ")
    assert "Сино" in heading(s="santekhnik", c="dushanbe", d="sino")
    assert heading(c="dushanbe") == "Мастера — Душанбе"
    assert heading(cat="santekhnika") == "Сантехника"
    assert heading(q="Петров") == "Мастера"  # not a trade: the field shows the text


def test_filters_open_as_a_sheet_and_belong_to_the_search_form(web: TestClient) -> None:
    html = page(web, "/search")
    assert 'popovertarget="filters"' in html
    panel = html.split('id="filters"')[1].split("<!-- /filters -->")[0]
    fields = re.findall(r"<(?:select|input)[^>]*>", panel)
    names = {tag(f, r'name="[a-z]+"') for f in fields}
    assert names == {'name="cat"', 'name="s"', 'name="available"', 'name="photos"'}
    assert all('form="search-form"' in f for f in fields)
    assert 'id="search-form"' in html
    assert 'name="d"' in page(web, "/search", c="dushanbe").split('id="filters"')[1]


def test_the_sort_survives_a_new_search(web: TestClient, db: Session) -> None:
    _master(db)
    form = page(web, "/search", sort="newest").split('id="search-form"')[1].split("</form>")[0]
    assert '<input type="hidden" name="sort" value="newest">' in form
    assert 'name="sort"' not in page(web, "/search").split('id="search-form"')[1]


def test_only_masters_with_photos(web: TestClient, db: Session) -> None:
    shown = _master(db, "С фото")
    _photos(db, shown, 1)
    bare = _master(db, "Без фото")
    html = page(web, "/search", photos="1")
    assert shown.slug in html and bare.slug not in html
    assert 'name="photos" value="1" checked' in html
    assert "Убрать фильтр: Есть фото работ" in html
    assert 'data-notice="photos"' in page(web, "/search", photos="yes")
    query, _ = search.parse_query({"photos": "1"})
    assert [c.slug for c in search.search(db, query, lang="ru").items] == [shown.slug]


def test_the_text_can_be_cleared(web: TestClient, db: Session) -> None:
    _master(db, specs=("santekhnik",), cities=("dushanbe",))
    html = page(web, "/search", q="сантехник", c="dushanbe")
    assert 'href="/search?c=dushanbe"' in tag(html, r'<a [^>]*id="clear-q"[^>]*>')
    assert 'id="clear-q"' not in page(web, "/search")


def test_results_end_with_a_request(web: TestClient, db: Session) -> None:
    _master(db, specs=("santekhnik",), cities=("dushanbe",))
    html = page(web, "/search", s="santekhnik", c="dushanbe")
    block = html.split('id="results-request"')[1].split("</section>")[0]
    assert 'href="/requests/new?s=santekhnik&c=dushanbe"' in block


# --- nothing found ------------------------------------------------------------------------------


def test_an_empty_result_names_the_trade_and_the_place(web: TestClient) -> None:
    html = page(web, "/search", q="сварщик", c="dushanbe")
    assert "Сварщик — Душанбе: пока никого нет" in tag(html, r"(?s)<h1.*?</h1>")
    assert "#cat-svarka-i-metallokonstruktsii" in html
    assert "Возможно, вы искали" not in html  # it was read as «сварщик» already
    assert "Пока никого не нашли" in tag(page(web, "/search", q="йцукен"), r"(?s)<h1.*?</h1>")


@pytest.mark.parametrize(
    "params",
    [
        {"cat": "elektrika", "q": "сантехник"},  # the direction and the trade contradict
        {"cat": "elektrika", "s": "santekhnik"},
        {"q": "сантехник Худжанд"},
        {"q": "сантехник Абвгдеж"},
        {"s": "santekhnik", "q": "Абвгдеж"},
        {"q": "сантехник электрик"},
        {"s": "santekhnik", "photos": "1"},
        {"q": "сантехник", "available": "1"},
    ],
)
def test_nobody_yet_is_said_only_when_it_is_true(
    web: TestClient, db: Session, params: dict[str, str]
) -> None:
    _master(db, "Рустам", specs=("santekhnik",), cities=("dushanbe",), available=False)
    html = page(web, "/search", **params)
    assert "Пока никого не нашли" in tag(html, r"(?s)<h1.*?</h1>")
    if len(params) > 1 and params.keys() & {"cat", "s", "photos", "available"}:
        reset = html.split('id="search-empty"')[1].split("</section>")[0]
        assert "Сбросить" in reset


def test_a_suggestion_leads_to_masters(web: TestClient, db: Session) -> None:
    plumber = _master(db, "Рустам", specs=("santekhnik",), cities=("dushanbe",))
    for params in (
        {"q": "сантехник", "cat": "elektrika"},
        {"q": "сантехник Абвгдеж"},
        {"q": "сантехник Абвгдеж", "cat": "santekhnika"},
    ):
        link = tag(page(web, "/search", **params), r'(?s)id="search-suggestion".*?</p>')
        target = unescape(tag(link, r"/search[^\"]*"))
        assert plumber.slug in page(web, target), params


def test_buttons_of_a_card_name_the_master(web: TestClient, db: Session) -> None:
    _photos(db, _master(db, "Рустам"), 1)
    html = page(web, "/search")
    assert 'aria-label="Связаться: Рустам"' in html
    assert 'aria-label="Все работы: Рустам"' in html


@pytest.mark.parametrize("lang", LANGS)
def test_short_names_exist_in_every_language(lang: str, db: Session) -> None:
    for slug in db.scalars(select(Category.slug).where(Category.is_active)):
        assert _catalog(lang).get(f"home.cat_{slug}"), (lang, slug)
