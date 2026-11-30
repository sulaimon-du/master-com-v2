"""Week 11 polish (spec Part 3): the friendly 404 for impossible path ids and the withdrawn
master's way back to their read-only chat. The purge and mark-read edges are in
`tests/test_periodic.py` and `tests/test_chat_service.py`."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models import User
from app.schemas.requests import ResponseInput
from app.services import auth, chat, responses
from tests import feed_support as fs

SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-polish-tests"
NOT_FOUND = "Страница не найдена"


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(web: TestClient, db: Session, user: User) -> User:
    web.cookies.delete(SITE_COOKIE)
    web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint
    return user


# --- 404 instead of FastAPI's JSON 422 for path ids --------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/requests/99999999999",  # past the 32-bit id
        "/requests/0",
        "/requests/abc",
        "/requests/1/chat/99999999999",
        "/support/99999999999",
    ],
)
def test_an_impossible_path_id_is_the_sites_404_page(
    web: TestClient, db: Session, path: str
) -> None:
    user = as_user(web, db, fs.user(db, name="Зарина"))
    r = web.get(path)
    assert r.status_code == 404, path
    assert r.headers["content-type"].startswith("text/html")
    assert NOT_FOUND in r.text and '"detail"' not in r.text
    assert r.headers["cache-control"] == "no-store"
    # The header still knows who is signed in.
    assert 'href="/account"' in r.text and user.id


def test_a_guest_gets_the_404_page_too(web: TestClient) -> None:
    r = web.get("/requests/99999999999")
    assert r.status_code == 404 and NOT_FOUND in r.text and 'href="/signin"' in r.text


def test_a_form_post_with_an_impossible_id_is_a_404_page(web: TestClient, db: Session) -> None:
    as_user(web, db, fs.user(db))
    r = web.post("/requests/99999999999/withdraw", data={"csrf_token": TOKEN})
    assert r.status_code == 404 and NOT_FOUND in r.text


def test_the_404_page_renders_when_the_database_is_down(client: TestClient) -> None:
    """`invalid_input` looks up the header user; a failing database only costs the header."""

    def probe(n: int) -> str:  # a route that takes no database, so only the handler opens one
        return str(n)

    routes = client.app.router.routes  # type: ignore[attr-defined]
    client.app.add_api_route("/__probe/{n}", probe)  # type: ignore[attr-defined]
    routes.insert(0, routes.pop())  # ahead of the SEO catch-alls
    opened: list[bool] = []

    def broken_db() -> Iterator[Session]:  # a generator, as get_db
        opened.append(True)
        raise RuntimeError("database is down")
        yield

    client.app.dependency_overrides[get_db] = broken_db  # type: ignore[attr-defined]
    client.cookies.set(SITE_COOKIE, "a-session-that-needs-the-database")
    try:
        r = client.get("/__probe/abc")
    finally:
        client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert NOT_FOUND in r.text and 'href="/signin"' in r.text  # a guest header
    assert opened == [True]  # the handler did reach for the database, and it failed


def test_htmx_and_json_clients_keep_the_422(web: TestClient, db: Session) -> None:
    as_user(web, db, fs.user(db))
    r = web.get("/requests/99999999999", headers={"HX-Request": "true"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][0] == "path"
    r = web.get("/requests/99999999999", headers={"Accept": "application/json"})
    assert r.status_code == 422


def test_a_bad_query_value_is_still_a_422(web: TestClient, db: Session) -> None:
    """Only path ids mean "no such page"; other validation keeps FastAPI's answer."""
    as_user(web, db, fs.user(db))
    r = web.get("/requests/1/chat/1/messages", params={"after": "not-a-number"})
    assert r.status_code == 422
    assert [e["loc"][0] for e in r.json()["detail"]] == ["query"]


# --- a withdrawn master's read-only chat link --------------------------------------------------


class Scene:
    def __init__(self, db: Session) -> None:
        town = fs.city_without_districts(db)
        self.client = fs.user(db)
        self.request = fs.post(db, self.client, city_id=town.id)
        self.master, self.profile = fs.master(db, city_ids=(town.id,))
        responses.respond(db, self.master, self.request.id, ResponseInput())
        thread = chat.thread_for(db, self.master, self.request.id, self.profile.id)
        chat.send_text(db, self.client, thread.id, "Когда сможете прийти?")
        self.chat_url = f"/requests/{self.request.id}/chat/{self.profile.id}"


def test_my_responses_links_the_read_only_chat_after_withdrawing(
    web: TestClient, db: Session
) -> None:
    fs.hide_other_requests(db)
    s = Scene(db)
    as_user(web, db, s.master)
    page = web.get("/responses/mine").text
    assert 'id="withdrawn-chats"' not in page  # still an active response
    r = web.post(f"/requests/{s.request.id}/withdraw", data={"csrf_token": TOKEN})
    assert r.status_code == 303
    page = web.get(r.headers["location"]).text
    assert 'id="withdrawn-chats"' in page and f'href="{s.chat_url}"' in page
    assert "только чтение" in page
    chat_page = web.get(s.chat_url)
    assert chat_page.status_code == 200 and "Когда сможете прийти?" in chat_page.text


def test_the_request_page_links_the_read_only_chat_while_it_is_still_open(
    web: TestClient, db: Session
) -> None:
    fs.hide_other_requests(db)
    s = Scene(db)
    as_user(web, db, s.master)
    web.post(f"/requests/{s.request.id}/withdraw", data={"csrf_token": TOKEN})
    page = web.get(f"/requests/{s.request.id}").text
    assert 'action="/requests/' in page  # the respond form is back
    assert f'href="{s.chat_url}"' in page and "только чтение" in page


def test_another_master_sees_no_link_to_the_thread(web: TestClient, db: Session) -> None:
    fs.hide_other_requests(db)
    s = Scene(db)
    responses.withdraw(db, s.master, s.request.id)
    other, _ = fs.master(db, city_ids=(s.request.city_id,))
    as_user(web, db, other)
    assert s.chat_url not in web.get("/responses/mine").text
    assert s.chat_url not in web.get(f"/requests/{s.request.id}").text
    assert web.get(s.chat_url).status_code == 404
