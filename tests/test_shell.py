"""The frame of every page (R-035): header, bottom bar, theme switch, icons, the list of chats."""

import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.time import utcnow
from app.models import ChatMessage, ChatThread, User
from app.services import auth, chat, jobs
from app.web.templating import initials
from tests import feed_support as fs
from tests.test_chat_service import Scene
from tests.test_search_service import _master, _photos

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def web(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(web: TestClient, db: Session, user: User | None) -> None:
    web.cookies.delete("mc_session")
    if user is not None:
        web.cookies.set("mc_session", auth.open_session(db, user))
    db.commit()  # a savepoint


def bar(page: str) -> str:
    """The bottom bar, or an empty string."""
    found = re.search(r'<nav id="bottom-bar".*?</nav>', page, re.S)
    return found.group(0) if found else ""


def header(page: str) -> str:
    return page.split("<header")[1].split("</header>")[0]


# --- header and bottom bar ----------------------------------------------------------------------


def test_a_guest_has_five_tabs_and_the_open_one_is_marked(web: TestClient) -> None:
    nav = bar(web.get("/").text)
    links = re.findall(r'<a [^>]*href="([^"]+)"', nav)
    assert links == ["/", "/search", "/requests/new", "/chats", "/account"]
    assert re.findall(r'href="([^"]+)" aria-current="page"', nav) == ["/"]
    assert re.findall(r'href="([^"]+)" aria-current="page"', bar(web.get("/search").text)) == [
        "/search"
    ]


def test_a_master_has_the_feed_instead_of_a_new_request(web: TestClient, db: Session) -> None:
    owner, _ = fs.master(db, cities=("dushanbe",))
    as_user(web, db, owner)
    page = web.get("/").text
    assert re.findall(r'<a [^>]*href="([^"]+)"', bar(page)) == [
        "/",
        "/search",
        "/feed",
        "/chats",
        "/account",
    ]
    assert 'href="/requests/new"' in header(page)  # a master may need another master
    assert 'href="/responses/mine"' in header(page)


def test_the_header_offers_sign_in_to_guests_only(web: TestClient, db: Session) -> None:
    assert 'href="/signin"' in header(web.get("/").text)
    as_user(web, db, fs.user(db))
    page = header(web.get("/").text)
    assert 'href="/signin"' not in page and 'href="/account"' in page


def test_the_header_switches_to_the_other_language(web: TestClient) -> None:
    assert 'href="/lang/tg?next=/search%3Fq%3Dx"' in header(web.get("/search?q=x").text)
    web.cookies.set("mc_lang", "tg")
    assert 'href="/lang/ru?next=/"' in header(web.get("/").text)


def test_a_conversation_has_no_bottom_bar(web: TestClient, db: Session) -> None:
    """The message field takes the place of the bar, as in the mockup."""
    s = Scene(db)
    as_user(web, db, s.client)
    page = web.get(f"/requests/{s.request.id}/chat/{s.a_profile.id}").text
    assert "<textarea" in page and bar(page) == ""


# --- theme ---------------------------------------------------------------------------------------


def test_the_theme_follows_the_device_until_chosen(web: TestClient) -> None:
    page = web.get("/").text
    assert "data-theme" not in page.split(">")[1]
    r = web.get("/theme/dark", params={"next": "/search"})
    assert r.status_code == 303 and r.headers["location"] == "/search"
    page = web.get("/").text
    assert '<html lang="ru" data-theme="dark">' in page
    assert re.findall(r'<meta name="theme-color" content="([^"]+)"', page) == ["#151515"]
    assert (
        '<html lang="ru" data-theme="light">'
        in web.get(web.get("/theme/light").headers["location"]).text
    )
    web.get("/theme/auto")
    assert "data-theme" not in web.get("/").text.split(">")[1]


def test_a_forged_theme_changes_nothing(web: TestClient) -> None:
    web.cookies.set("mc_theme", '"><script>')
    page = web.get("/").text
    assert "data-theme" not in page.split(">")[1] and "<script>" not in page
    r = web.get("/theme/pink", params={"next": "//evil.example"})
    assert r.headers["location"] == "/"
    assert (
        "mc_theme" not in r.headers.get("set-cookie", "") or "Max-Age=0" in r.headers["set-cookie"]
    )


# --- icons ----------------------------------------------------------------------------------------


def test_every_icon_used_in_a_template_is_in_the_file() -> None:
    sprite = ElementTree.parse(ROOT / "app/static/icons/ui.svg").getroot()  # noqa: S314  (ours)
    ids = {el.get("id") for el in sprite.iter("{http://www.w3.org/2000/svg}symbol")}
    used: set[str] = set()
    for path in (ROOT / "app/templates").rglob("*.html"):
        used |= set(re.findall(r"""ic\.icon\(\s*'([a-z-]+)'""", path.read_text(encoding="utf-8")))
    assert used and used <= ids, used - ids


def test_every_icon_on_a_page_is_in_the_file(web: TestClient, db: Session) -> None:
    """The menus put their names together from parts, so they are read from the pages."""
    ids = set(re.findall(r'<symbol id="([^"]+)"', (ROOT / "app/static/icons/ui.svg").read_text()))
    owner, _ = fs.master(db, cities=("dushanbe",))
    used: set[str] = set()
    for user in (None, owner):
        as_user(web, db, user)
        for path in ("/", "/search", "/chats", "/account", "/feed", "/requests/new"):
            used |= set(re.findall(r'ui\.svg[^"#]*#([^"]+)"', web.get(path).text))
    assert {"home-on", "chats-on", "feed", "sun"} <= used <= ids


def test_the_menu_says_where_you_are(web: TestClient, db: Session) -> None:
    owner, _ = fs.master(db, cities=("dushanbe",))
    as_user(web, db, owner)

    def current(html: str) -> list[tuple[str, str]]:
        return re.findall(r'<a [^>]*href="([^"]+)"[^>]* aria-current="([a-z]+)"', html)

    assert current(bar(web.get("/account").text)) == [("/account", "page")]
    assert ("/responses/mine", "page") in current(header(web.get("/responses/mine").text))
    as_user(web, db, fs.user(db))
    assert ("/for-masters", "page") in current(header(web.get("/for-masters").text))
    page = web.get("/master/onboarding/basics").text
    assert ("/for-masters", "true") in current(header(page))
    assert current(bar(page)) == []


# --- the list of chats ----------------------------------------------------------------------


def test_chats_need_an_account(web: TestClient) -> None:
    r = web.get("/chats")
    assert r.status_code == 303 and r.headers["location"] == "/signin?next=/chats"


def test_each_side_sees_the_conversation_and_its_last_words(web: TestClient, db: Session) -> None:
    s = Scene(db)
    thread = s.thread(db, s.client, s.a_profile)
    s.thread(db, s.client, s.b_profile)  # opened, nothing written
    chat.send_text(db, s.a, thread.id, "Приду завтра <b>утром</b>")
    link = f'href="/requests/{s.request.id}/chat/{s.a_profile.id}"'

    as_user(web, db, s.client)
    page = web.get("/chats").text
    assert link in page and "Приду завтра &lt;b&gt;утром&lt;/b&gt;" in page
    assert f"/chat/{s.b_profile.id}" not in page
    assert "Новое сообщение" in page

    as_user(web, db, s.a)
    page = web.get("/chats").text
    assert link in page and "Вы: Приду завтра" in page
    assert "Новое сообщение" not in page


def test_a_stranger_sees_none_of_it(web: TestClient, db: Session) -> None:
    s = Scene(db)
    chat.send_text(db, s.a, s.thread(db, s.client, s.a_profile).id, "Секретный текст")
    for user in (s.b, fs.user(db)):
        as_user(web, db, user)
        page = web.get("/chats").text
        assert "Секретный текст" not in page and "/chat/" not in page
        assert "Чатов пока нет" in page


def test_a_hidden_message_is_not_shown_in_the_list(web: TestClient, db: Session) -> None:
    s = Scene(db)
    message = chat.send_text(db, s.a, s.thread(db, s.client, s.a_profile).id, "Грубость")
    message.hidden_at = utcnow()
    as_user(web, db, s.client)
    page = web.get("/chats").text
    assert "Грубость" not in page and "скрыто" in page
    assert "Новое сообщение" not in page


def test_a_deleted_person_has_no_name_in_the_list(web: TestClient, db: Session) -> None:
    s = Scene(db)
    chat.send_text(db, s.a, s.thread(db, s.client, s.a_profile).id, "Здравствуйте")
    s.a_profile.display_name = "Имя Удалённого"
    s.a.deleted_at = utcnow()
    as_user(web, db, s.client)
    page = web.get("/chats").text
    assert "Имя Удалённого" not in page and "Удалённый пользователь" in page


def test_the_newest_conversation_is_first(web: TestClient, db: Session) -> None:
    s = Scene(db)
    first = s.thread(db, s.client, s.a_profile)
    second = s.thread(db, s.client, s.b_profile)
    chat.send_text(db, s.a, first.id, "Первый")
    chat.send_text(db, s.b, second.id, "Второй")
    db.get(ChatThread, first.id).last_message_at = utcnow() - timedelta(hours=1)
    as_user(web, db, s.client)
    page = web.get("/chats").text
    assert page.index("Второй") < page.index("Первый")


def test_the_tab_has_a_mark_while_something_is_unread(web: TestClient, db: Session) -> None:
    s = Scene(db)
    thread = s.thread(db, s.client, s.a_profile)
    chat.send_text(db, s.a, thread.id, "Здравствуйте")
    as_user(web, db, s.client)
    assert "есть новые" in bar(web.get("/").text)
    as_user(web, db, s.a)
    assert "есть новые" not in bar(web.get("/").text)  # their own message
    as_user(web, db, s.client)
    web.get(f"/requests/{s.request.id}/chat/{s.a_profile.id}")
    assert "есть новые" not in bar(web.get("/").text)
    assert db.query(ChatMessage).filter_by(thread_id=thread.id).count() == 1


def test_the_mark_is_for_the_two_sides_only(web: TestClient, db: Session) -> None:
    s = Scene(db)
    thread = s.thread(db, s.client, s.a_profile)
    s.thread(db, s.client, s.b_profile)
    chat.send_text(db, s.a, thread.id, "Клиенту")
    for user in (s.b, fs.user(db)):
        as_user(web, db, user)
        assert "есть новые" not in bar(web.get("/").text)


def test_the_master_has_the_mark_too(web: TestClient, db: Session) -> None:
    s = Scene(db)
    thread = s.thread(db, s.client, s.a_profile)
    chat.send_text(db, s.client, thread.id, "Мастеру")
    as_user(web, db, s.client)
    assert "есть новые" not in bar(web.get("/").text)
    as_user(web, db, s.a)
    assert "есть новые" in bar(web.get("/").text)
    web.get(f"/requests/{s.request.id}/chat/{s.a_profile.id}")
    assert "есть новые" not in bar(web.get("/").text)


def test_a_person_without_a_name_is_not_called_none(web: TestClient, db: Session) -> None:
    s = Scene(db)
    s.client.name = None  # Google may send no name
    chat.send_text(db, s.client, s.thread(db, s.client, s.a_profile).id, "Здравствуйте")
    as_user(web, db, s.a)
    for path in ("/chats", f"/requests/{s.request.id}/chat/{s.a_profile.id}"):
        page = web.get(path).text
        assert "Без имени" in page and "None" not in page


# --- the master's card ------------------------------------------------------------------


def test_the_card_leads_with_works_and_one_line_of_facts(web: TestClient, db: Session) -> None:
    master = _master(db, "Рустам Давлатов", specs=("kukhni",))
    _photos(db, master, 4)
    page = web.get("/search").text
    card = page.split("<article")[1].split("</article>")[0]
    assert card.count("<img") == 3
    assert re.search(r'alt="Работа: [^"]+"', card)
    assert card.index("<img") < card.index("Рустам Давлатов")
    assert ">РД<" in card  # no picture: the initials, as the name is written
    line = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", card))
    assert "Кухни на заказ · Душанбе · опыт 3 года" in line
    # Everybody accepts orders by default; only the exception is worth a word.
    assert "ринимает заказы" not in card


@pytest.mark.parametrize(
    ("name", "letters"), [('"Уста" Али', "УА"), ("O'Neil Bob", "ON"), ("Али & Ко", "АК")]
)
def test_marks_in_a_name_are_not_read_as_letters(
    web: TestClient, db: Session, name: str, letters: str
) -> None:
    _master(db, name)
    assert f">{letters}<" in web.get("/search").text


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Рустам Давлатов", "РД"), ("фирӯз", "Ф"), ("  Али-Акбар  Саид ", "АА"), ("«»", "?")],
)
def test_initials_follow_the_name(name: str, expected: str) -> None:
    assert initials(name) == expected
