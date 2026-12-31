"""Chat pages (spec Part 3): the page, the polling fragment, sending, photos and the photo route.

Who may see and write what is the service's job (tests/test_chat_service.py); here every route
must answer 404 to anyone who is not one of the thread's two sides, refuse a forged or missing
CSRF token, never put a storage URL or another thread's content on the page, and keep working
without JavaScript. The app runs on the rolled-back test session.
"""

import io
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.body_limit import REQUEST_UPLOAD_REQUEST_CAP, request_cap
from app.core.db import get_db
from app.core.time import utcnow
from app.models import ChatMessage, ChatThread, User
from app.services import auth, chat, jobs
from app.services.storage import get_storage
from app.web.templating import message_time
from tests import feed_support as fs
from tests.test_chat_service import ADDRESS, PHONE, Scene

# A session cookie: the body cap is big only for signed-in requests (A4).
SIGNED_IN = {"mc_session": "x"}

SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-chat-tests"
HTMX = {"HX-Request": "true", "X-CSRF-Token": TOKEN}


@pytest.fixture
def web(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


@pytest.fixture
def scene(db: Session) -> Scene:
    return Scene(db)


def as_user(web: TestClient, db: Session, user: User | None) -> None:
    web.cookies.delete(SITE_COOKIE)
    if user is not None:
        web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def curl(s: Scene, profile, tail: str = "") -> str:  # type: ignore[no-untyped-def]
    return f"/requests/{s.request.id}/chat/{profile.id}{tail}"


def thread_id(db: Session, s: Scene, profile) -> int:  # type: ignore[no-untyped-def]
    return s.thread(db, s.client, profile).id


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (10, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


def upload(web: TestClient, url: str, n: int = 1, **kw):  # type: ignore[no-untyped-def]
    return web.post(
        url,
        data={"csrf_token": TOKEN},
        files=[("photos", (f"{i}.png", _png(), "application/octet-stream")) for i in range(n)],
        **kw,
    )


def stored() -> set[str]:
    root: Path = get_storage().root  # type: ignore[attr-defined]
    if not root.exists():
        return set()
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def messages(db: Session, tid: int) -> list[ChatMessage]:
    db.expire_all()
    return list(db.scalars(select(ChatMessage).where(ChatMessage.thread_id == tid).order_by("id")))


# --- the page: who may open it ----------------------------------------------------------------


def test_guest_is_sent_to_sign_in(web: TestClient, db: Session, scene: Scene) -> None:
    as_user(web, db, None)
    r = web.get(curl(scene, scene.a_profile))
    assert r.status_code == 303 and r.headers["location"].startswith("/signin?next=")


def test_page_access_matrix(web: TestClient, db: Session, scene: Scene) -> None:
    stranger = fs.user(db)
    silent, silent_profile = fs.master(db, city_ids=(fs.city_without_districts(db).id,))
    allowed = [(scene.client, scene.a_profile), (scene.a, scene.a_profile)]
    refused = [
        (scene.b, scene.a_profile),  # another responder
        (stranger, scene.a_profile),
        (silent, scene.a_profile),
        (silent, silent_profile),  # never responded
        (scene.client, silent_profile),
    ]
    for user, profile in allowed:
        as_user(web, db, user)
        assert web.get(curl(scene, profile)).status_code == 200
    for user, profile in refused:
        as_user(web, db, user)
        page = web.get(curl(scene, profile))
        assert page.status_code == 404
    as_user(web, db, scene.client)
    assert web.get(f"/requests/{scene.request.id}/chat/999999999").status_code == 404
    assert web.get(f"/requests/999999999/chat/{scene.a_profile.id}").status_code == 404


def test_the_page_shows_the_conversation_and_marks_it_read(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    chat.send_text(db, scene.a, tid, "Приду завтра <b>утром</b>")
    as_user(web, db, scene.client)
    page = web.get(curl(scene, scene.a_profile))
    assert page.status_code == 200
    assert "Приду завтра &lt;b&gt;утром&lt;/b&gt;" in page.text  # autoescaped
    assert "Мастер" in page.text
    assert db.get(ChatThread, tid).client_read_at is not None
    # The send form and the photo form; no address button before a master is chosen.
    assert f'action="{curl(scene, scene.a_profile, "/send")}"' in page.text
    assert f'action="{curl(scene, scene.a_profile, "/photos")}"' in page.text
    assert "/address" not in page.text
    assert "chat." not in page.text  # every key has a text
    # No inline script or style; polling comes from the static file.
    assert "/static/js/chat-poll.js" in page.text
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page.text)
    assert 'style="' not in page.text and "hx-on" not in page.text
    assert f'data-poll-url="{curl(scene, scene.a_profile, "/messages")}"' in page.text


def test_the_master_has_no_address_button(web: TestClient, db: Session, scene: Scene) -> None:
    as_user(web, db, scene.a)
    page = web.get(curl(scene, scene.a_profile)).text
    assert "/address" not in page
    assert ADDRESS not in page  # not sent yet


def test_a_read_only_thread_has_no_forms_and_says_why(
    web: TestClient, db: Session, scene: Scene
) -> None:
    thread_id(db, scene, scene.a_profile)
    scene.choose(db, scene.b_profile)
    as_user(web, db, scene.a)
    page = web.get(curl(scene, scene.a_profile))
    assert page.status_code == 200
    assert "/send" not in page.text and "/photos" not in page.text
    assert "выбрал другого мастера" in page.text
    as_user(web, db, scene.b)
    assert curl(scene, scene.b_profile, "/send") in web.get(curl(scene, scene.b_profile)).text


def test_a_hidden_message_is_a_placeholder_and_others_get_a_report_link(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    rude = chat.send_text(db, scene.a, tid, "Грубое слово")
    other = chat.send_text(db, scene.a, tid, "Обычное слово")
    own = chat.send_text(db, scene.client, tid, "Моё слово")
    rude.hidden_at = utcnow()
    db.flush()
    as_user(web, db, scene.client)
    page = web.get(curl(scene, scene.a_profile)).text
    assert "Грубое слово" not in page and "Сообщение скрыто модератором" in page
    assert f"/report/chat_message/{other.id}" in page
    assert f"/report/chat_message/{own.id}" not in page
    assert f"/report/chat_message/{rude.id}" not in page


# --- the polling fragment ---------------------------------------------------------------------


def test_the_fragment_returns_only_newer_messages(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    first = chat.send_text(db, scene.client, tid, "Первое")
    second = chat.send_text(db, scene.a, tid, "Второе")
    as_user(web, db, scene.client)
    url = curl(scene, scene.a_profile, "/messages")
    r = web.get(url, params={"after": first.id}, headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "Второе" in r.text and "Первое" not in r.text
    assert f'data-message-id="{second.id}"' in r.text
    assert "<html" not in r.text  # a fragment, not a page
    nothing = web.get(url, params={"after": second.id})
    assert nothing.status_code == 204 and nothing.text == ""
    assert web.get(url, params={"after": "abc"}).status_code == 422
    assert web.get(url, params={"after": "-1"}).status_code == 422


def test_polling_keeps_the_read_marker_fresh(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.a)
    web.get(curl(scene, scene.a_profile, "/messages"), params={"after": 0})
    assert db.get(ChatThread, tid).master_read_at is not None


def test_the_fragment_is_404_for_everyone_else(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    chat.send_text(db, scene.a, tid, "Секрет клиента")
    url = curl(scene, scene.a_profile, "/messages")
    for user in (None, scene.b, fs.user(db)):
        as_user(web, db, user)
        r = web.get(url, params={"after": 0})
        assert r.status_code == 404 and "Секрет клиента" not in r.text


def test_a_thread_never_opened_is_404_for_the_fragment(
    web: TestClient, db: Session, scene: Scene
) -> None:
    """Polling, sending and photos never create a thread: only the page does."""
    as_user(web, db, scene.client)
    assert web.get(curl(scene, scene.a_profile, "/messages")).status_code == 404
    r = web.post(curl(scene, scene.a_profile, "/send"), data=form(text="Привет"))
    assert r.status_code == 404
    db.expire_all()
    made = select(ChatThread.id).where(ChatThread.master_id == scene.a_profile.id)
    assert db.scalar(made) is None


# --- sending ----------------------------------------------------------------------------------


def test_send_without_javascript_redirects_back(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.a)
    r = web.post(curl(scene, scene.a_profile, "/send"), data=form(text="  Добрый день  "))
    assert r.status_code == 303 and r.headers["location"].startswith(curl(scene, scene.a_profile))
    assert [(m.text, m.sender_id) for m in messages(db, tid)] == [("Добрый день", scene.a.id)]


def test_send_with_htmx_returns_the_new_messages(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    earlier = chat.send_text(db, scene.a, tid, "Раньше")
    as_user(web, db, scene.client)
    r = web.post(
        curl(scene, scene.a_profile, "/send"),
        data={"text": "Сейчас", "after": str(earlier.id)},
        headers=HTMX,
    )
    assert r.status_code == 200
    assert "Сейчас" in r.text and "Раньше" not in r.text and "<html" not in r.text


def test_someone_else_cannot_send(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    for user in (scene.b, fs.user(db)):
        as_user(web, db, user)
        for tail, data in (("/send", form(text="Чужое")), ("/address", form())):
            assert web.post(curl(scene, scene.a_profile, tail), data=data).status_code == 404
        assert upload(web, curl(scene, scene.a_profile, "/photos")).status_code == 404
    as_user(web, db, None)
    r = web.post(curl(scene, scene.a_profile, "/send"), data=form(text="Гость"))
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")
    assert messages(db, tid) == [] and stored() == set()


def test_send_needs_the_csrf_token(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    url = curl(scene, scene.a_profile, "/send")
    assert web.post(url, data={"text": "Без токена"}).status_code == 403
    assert web.post(url, data={"text": "Чужой", "csrf_token": "x"}).status_code == 403
    bad = {"HX-Request": "true", "X-CSRF-Token": "forged"}
    assert web.post(url, data={"text": "HTMX"}, headers=bad).status_code == 403
    assert web.post(curl(scene, scene.a_profile, "/address"), data={}).status_code == 403
    assert upload_without_token(web, curl(scene, scene.a_profile, "/photos")).status_code == 403
    assert messages(db, tid) == []
    assert web.post(url, data={"text": "С токеном"}, headers=HTMX).status_code == 200


def upload_without_token(web: TestClient, url: str):  # type: ignore[no-untyped-def]
    return web.post(url, files=[("photos", ("a.png", _png(), "image/png"))])


def test_bad_text_is_a_friendly_422(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    url = curl(scene, scene.a_profile, "/send")
    r = web.post(url, data=form(text="   "))
    assert r.status_code == 422 and 'role="alert"' in r.text
    long = "я" * 2001
    r = web.post(url, data=form(text=long))
    assert r.status_code == 422 and long in r.text  # the typed text is kept
    r = web.post(url, data={"text": ""}, headers=HTMX)
    assert r.status_code == 422 and 'role="alert"' in r.text and "<html" not in r.text
    assert r.headers["HX-Retarget"] == "#chat-error"
    assert messages(db, tid) == []


def test_sending_to_a_read_only_thread_is_a_409(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    scene.choose(db, scene.b_profile)
    for user in (scene.a, scene.client):
        as_user(web, db, user)
        r = web.post(curl(scene, scene.a_profile, "/send"), data=form(text="Ещё вопрос"))
        assert r.status_code == 409 and 'role="alert"' in r.text
    as_user(web, db, scene.client)
    assert web.post(curl(scene, scene.a_profile, "/address"), data=form()).status_code == 409
    assert upload(web, curl(scene, scene.a_profile, "/photos")).status_code == 409
    assert messages(db, tid) == [] and stored() == set()


def test_the_client_sends_the_address_to_the_chosen_master(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    r = web.post(curl(scene, scene.a_profile, "/address"), data=form(address=ADDRESS))
    assert r.status_code == 409 and messages(db, tid) == []  # nobody chosen yet
    scene.choose(db, scene.a_profile)
    page = web.get(curl(scene, scene.a_profile)).text
    assert f'action="{curl(scene, scene.a_profile, "/address")}"' in page
    assert f'value="{ADDRESS}"' in page  # the request's own, to check before it is sent
    as_user(web, db, scene.a)
    r = web.post(curl(scene, scene.a_profile, "/address"), data=form(address=ADDRESS))
    assert r.status_code == 409 and messages(db, tid) == []  # the master cannot
    as_user(web, db, scene.client)
    r = web.post(curl(scene, scene.a_profile, "/address"), data=form(address=ADDRESS))
    assert r.status_code == 303
    assert [(m.kind, m.text) for m in messages(db, tid)] == [("address", ADDRESS)]
    as_user(web, db, scene.a)
    assert ADDRESS in web.get(curl(scene, scene.a_profile)).text
    # The other master never sees it, and the client cannot send it there.
    as_user(web, db, scene.b)
    thread_id(db, scene, scene.b_profile)
    assert ADDRESS not in web.get(curl(scene, scene.b_profile)).text
    as_user(web, db, scene.client)
    assert "/address" not in web.get(curl(scene, scene.b_profile)).text
    assert (
        web.post(curl(scene, scene.b_profile, "/address"), data=form(address=ADDRESS)).status_code
        == 409
    )


def test_the_chat_asks_for_an_address_the_request_does_not_have(
    web: TestClient, db: Session
) -> None:
    s = Scene(db, address=None)
    tid = thread_id(db, s, s.a_profile)
    s.choose(db, s.a_profile)
    as_user(web, db, s.client)
    url = curl(s, s.a_profile, "/address")
    assert f'action="{url}"' in web.get(curl(s, s.a_profile)).text
    too_long = web.post(url, data=form(address="<b>" + "я" * 300))
    assert too_long.status_code == 422 and "Напишите адрес, до 300 символов" in too_long.text
    assert "&lt;b&gt;яя" in too_long.text  # nothing typed is lost
    assert '<details class="chat-address" open>' in too_long.text
    assert web.post(url, data=form()).status_code == 422 and messages(db, tid) == []
    r = web.post(url, data=form(address="ул. Айни 1", after="0"), headers=HTMX)
    assert r.status_code == 200 and "ул. Айни 1" in r.text and "<html" not in r.text
    assert [(m.kind, m.text) for m in messages(db, tid)] == [("address", "ул. Айни 1")]


# --- the top of the page ------------------------------------------------------------------------


def test_the_top_says_who_and_which_request(web: TestClient, db: Session, scene: Scene) -> None:
    scene.a_profile.contact_phone = "+992900000001"
    as_user(web, db, scene.client)
    page = web.get(curl(scene, scene.a_profile)).text
    chosen = f"/requests/{scene.request.id}/choose/{scene.response_id(db, scene.a_profile)}"
    assert 'href="tel:+992900000001"' in page and f'href="{chosen}"' in page
    assert f'href="/m/{scene.a_profile.slug}"' in page and "Заявка: " in page
    as_user(web, db, scene.a)
    page = web.get(curl(scene, scene.a_profile)).text
    assert "tel:" not in page and "/choose/" not in page  # nobody is chosen yet
    scene.choose(db, scene.a_profile)
    as_user(web, db, scene.a)
    assert f'href="tel:{PHONE}"' in web.get(curl(scene, scene.a_profile)).text
    as_user(web, db, scene.b)
    assert PHONE not in web.get(curl(scene, scene.b_profile)).text
    as_user(web, db, scene.client)
    assert "/choose/" not in web.get(curl(scene, scene.a_profile)).text


def test_the_time_of_a_message_has_its_day_unless_it_is_today() -> None:
    now = utcnow()
    assert re.fullmatch(r"\d\d:\d\d", message_time(now))
    old = datetime(2020, 3, 5, 9, 2, tzinfo=UTC)
    assert message_time(old) == "05.03.2020, 14:02"  # Dushanbe is five hours ahead


# --- photos -----------------------------------------------------------------------------------


def test_photos_are_sent_and_served_only_through_the_checked_route(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    r = upload(web, curl(scene, scene.a_profile, "/photos"), n=2)
    assert r.status_code == 303, r.text
    (message,) = messages(db, tid)
    assert message.kind == "photo" and len(message.photo_keys) == 2
    full = curl(scene, scene.a_profile, f"/photo/{message.id}/0")
    for user in (scene.client, scene.a):
        as_user(web, db, user)
        page = web.get(curl(scene, scene.a_profile)).text
        assert full in page
        assert "/media/" not in page and message.photo_keys[0] not in page
        r = web.get(full)
        assert r.status_code in (302, 303, 307)
        assert r.headers["location"].endswith(message.photo_keys[0])
        assert "no-store" in r.headers["cache-control"]
        assert r.headers["referrer-policy"] == "no-referrer"
        thumb = web.get(full, params={"thumb": "1"})
        assert thumb.headers["location"].endswith(message.photo_keys[0].replace(".webp", "-t.webp"))
    assert len(stored()) == 4  # two photos, two thumbnails


def test_the_photo_route_is_404_for_outsiders(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    other = thread_id(db, scene, scene.b_profile)
    as_user(web, db, scene.client)
    assert upload(web, curl(scene, scene.a_profile, "/photos")).status_code == 303
    (message,) = messages(db, tid)
    url = curl(scene, scene.a_profile, f"/photo/{message.id}/0")
    for user in (None, scene.b, fs.user(db)):
        as_user(web, db, user)
        r = web.get(url)
        assert r.status_code == 404 and "location" not in r.headers
    as_user(web, db, scene.client)
    assert web.get(curl(scene, scene.a_profile, f"/photo/{message.id}/1")).status_code == 404
    # The message through another thread's URL.
    assert web.get(curl(scene, scene.b_profile, f"/photo/{message.id}/0")).status_code == 404
    text_message = chat.send_text(db, scene.client, other, "Текст")
    assert web.get(curl(scene, scene.b_profile, f"/photo/{text_message.id}/0")).status_code == 404
    message.hidden_at = utcnow()
    db.flush()
    assert web.get(url).status_code == 404


def test_photos_sent_with_htmx_answer_with_what_is_new(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    old = chat.send_text(db, scene.a, tid, "Старое")
    as_user(web, db, scene.client)
    url = curl(scene, scene.a_profile, "/photos")
    r = web.post(
        url,
        data={"csrf_token": TOKEN, "after": str(old.id)},
        files=[("photos", ("a.png", _png(), "image/png"))],
        headers=HTMX,
    )
    assert r.status_code == 200 and "<html" not in r.text
    assert r.text.count("<img") == 1 and "Старое" not in r.text
    r = web.post(
        url, data=form(), files=[("photos", ("a.txt", b"text", "image/png"))], headers=HTMX
    )
    assert r.status_code == 422 and r.headers["hx-retarget"] == "#chat-error"
    assert "<html" not in r.text


def test_photo_errors_are_friendly(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    url = curl(scene, scene.a_profile, "/photos")
    r = upload(web, url, n=5)
    assert r.status_code == 422 and 'role="alert"' in r.text
    r = web.post(url, data={"csrf_token": TOKEN})
    assert r.status_code == 422
    r = web.post(
        url,
        data={"csrf_token": TOKEN},
        files=[("photos", ("a.png", b"not an image", "image/png"))],
    )
    assert r.status_code == 422 and "JPEG" in r.text
    assert messages(db, tid) == [] and stored() == set()


def test_files_of_a_failed_commit_are_removed(
    web: TestClient, db: Session, scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    real_commit = db.commit
    state = {"failed": False}

    def failing_commit() -> None:
        if not state["failed"] and stored():  # files are written: this commit dies
            state["failed"] = True
            raise OperationalError("commit", {}, Exception("connection lost"))
        real_commit()

    monkeypatch.setattr(db, "commit", failing_commit)
    r = upload(web, curl(scene, scene.a_profile, "/photos"))
    assert state["failed"]
    assert r.status_code == 422 and 'role="alert"' in r.text and "connection lost" not in r.text
    monkeypatch.undo()
    assert messages(db, tid) == [] and stored() == set()


def test_uploads_off_hides_the_form_and_the_post_is_404(
    web: TestClient, db: Session, scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    thread_id(db, scene, scene.a_profile)
    monkeypatch.setenv("UPLOADS_ENABLED", "false")
    get_settings.cache_clear()
    as_user(web, db, scene.client)
    assert "/photos" not in web.get(curl(scene, scene.a_profile)).text
    assert upload(web, curl(scene, scene.a_profile, "/photos")).status_code == 404


def test_the_chat_photo_path_takes_four_photos() -> None:
    assert request_cap("/requests/12/chat/7/photos", SIGNED_IN) == REQUEST_UPLOAD_REQUEST_CAP
    assert request_cap("/requests/12/chat/7/send", SIGNED_IN) < REQUEST_UPLOAD_REQUEST_CAP
    assert request_cap("/requests/12/chat/x/photos", SIGNED_IN) < REQUEST_UPLOAD_REQUEST_CAP


# --- links from the request pages -------------------------------------------------------------


def test_request_pages_link_to_the_chats(web: TestClient, db: Session, scene: Scene) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    chat.send_text(db, scene.a, tid, "Есть вопрос")
    as_user(web, db, scene.client)
    page = web.get(f"/requests/{scene.request.id}").text
    assert curl(scene, scene.a_profile) in page and curl(scene, scene.b_profile) in page
    assert "Новые сообщения" in page  # A's thread is unread
    as_user(web, db, scene.a)
    page = web.get(f"/requests/{scene.request.id}").text
    assert curl(scene, scene.a_profile) in page and curl(scene, scene.b_profile) not in page


# --- fix wave: script order, a send without `after` ---------------------------------------------


def test_the_polling_script_loads_after_htmx(web: TestClient, db: Session, scene: Scene) -> None:
    """Both are `defer`, so document order is run order: chat-poll.js needs window.htmx."""
    thread_id(db, scene, scene.a_profile)
    as_user(web, db, scene.client)
    page = web.get(curl(scene, scene.a_profile)).text
    htmx_at = page.index("/static/js/htmx.min.js")
    poll_at = page.index("/static/js/chat-poll.js")
    assert htmx_at < poll_at
    assert page.index("</head>") < poll_at  # in the end-of-body scripts block


def test_an_htmx_send_without_after_returns_only_the_new_message(
    web: TestClient, db: Session, scene: Scene
) -> None:
    tid = thread_id(db, scene, scene.a_profile)
    for n in range(3):
        chat.send_text(db, scene.a, tid, f"История {n}")
    as_user(web, db, scene.client)
    r = web.post(curl(scene, scene.a_profile, "/send"), data={"text": "Новое"}, headers=HTMX)
    assert r.status_code == 200
    assert "Новое" in r.text and "История" not in r.text
    assert len(re.findall(r"data-message-id=", r.text)) == 1
