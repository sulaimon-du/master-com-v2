"""The entrance page for masters (R-042)."""

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from tests import feed_support as fs
from tests.test_shell import as_user

PAGE = "/for-masters"
WIZARD = "/master/onboarding/basics"


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch, web: TestClient) -> Iterator[None]:
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "test_bot")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _main(html: str) -> str:
    return html.split("<main", 1)[1].split("</main>", 1)[0]


def test_a_guest_reads_how_it_works(web: TestClient) -> None:
    r = web.get(PAGE)
    assert r.status_code == 200
    main = _main(r.text)
    assert "Ваши работы найдут клиентов" in main and main.count("<li") == 3
    assert f'href="/register?next={WIZARD}"' in main
    assert 'href="/search"' in main and "Это я" in main  # the way to an imported profile
    assert "for_masters." not in main and "t.me/" not in main  # no bot: only the email way
    assert "style=" not in main


@pytest.mark.usefixtures("telegram")
def test_telegram_comes_first_and_leads_to_the_wizard(web: TestClient) -> None:
    r = web.get(PAGE)
    main = _main(r.text)
    assert "https://t.me/test_bot?start=login" in main
    assert main.index("t.me/test_bot") < main.index("/register")
    # The bot's link comes back without an address: the cookie of the sign-in page has it (R-034).
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith("mc_next="))
    assert "onboarding%2Fbasics" in cookie


def test_signed_in_without_a_profile_one_button(web: TestClient, db: Session) -> None:
    as_user(web, db, fs.user(db))
    main = _main(web.get(PAGE).text)
    assert f'href="{WIZARD}"' in main and "/register" not in main


def test_a_master_goes_to_their_profile(web: TestClient, db: Session) -> None:
    owner, _ = fs.master(db, cities=("dushanbe",))
    as_user(web, db, owner)
    r = web.get(PAGE, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/master/edit"


def test_every_way_in_leads_here(web: TestClient, db: Session) -> None:
    home = web.get("/").text
    assert home.count(f'href="{PAGE}"') >= 2  # the menu and the block for masters
    assert WIZARD not in home
    as_user(web, db, fs.user(db))
    assert f'href="{PAGE}"' in web.get("/account").text


def test_search_engines_may_show_it(web: TestClient) -> None:
    html = web.get(PAGE).text
    assert re.search(r'<meta name="description" content="[^"]{40,}"', html)
    assert re.search(rf'<link rel="canonical" href="[^"]+{PAGE}"', html)


def test_the_page_in_tajik(web: TestClient) -> None:
    web.cookies.set("mc_lang", "tg")
    assert "for_masters." not in _main(web.get(PAGE).text)
