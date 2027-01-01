"""Admin screens (spec Part 1): 404 for everyone else, CSRF, HTMX and full-page actions, friendly
409 on stale clicks, and a hide or block that shows on the public pages at once.

The app runs on the rolled-back test session; the admin session is opened directly (the sign-in
flow itself is covered by tests/test_admin_auth.py).
"""

import json
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.time import utcnow
from app.models import (
    AdminAction,
    AuthSession,
    ChatMessage,
    Complaint,
    JobRequest,
    MasterProfile,
    Review,
    User,
)
from app.services import auth, chat, requests
from app.services.storage import get_storage
from tests import feed_support as fs
from tests.test_chat_service import Scene as ChatScene

ADMIN_COOKIE = "admin"
SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-admin-tests"
HTMX = {"HX-Request": "true", "X-CSRF-Token": TOKEN}


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    db.execute(text("UPDATE complaints SET status = 'dismissed', resolved_at = now()"))
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def make_admin(db: Session) -> User:
    admin = User(
        email=f"boss-{uuid.uuid4().hex[:8]}@example.com",
        name="Босс",
        is_admin=True,
        telegram_id=int(uuid.uuid4().int % 10**9),
    )
    db.add(admin)
    db.flush()
    return admin


@pytest.fixture
def admin(web: TestClient, db: Session) -> User:
    user = make_admin(db)
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, user, kind="admin"))
    db.commit()  # a savepoint: a route's rollback after a refused action keeps it
    return user


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def published(db: Session) -> tuple[User, MasterProfile]:
    return fs.master(db, specs=("santekhnik",), cities=("dushanbe",))


def a_request(db: Session) -> JobRequest:
    return fs.post(db, city_id=fs.city_without_districts(db).id)


def a_review(db: Session) -> Review:
    _, profile = published(db)
    request = a_request(db)
    review = Review(
        request_id=request.id,
        master_id=profile.id,
        author_id=request.client_id,
        rating=1,
        text="Сделал плохо и <b>нагрубил</b>.",
    )
    db.add(review)
    db.flush()
    return review


def a_message(db: Session, words: str = "Грубое <b>слово</b>") -> ChatMessage:
    s = ChatScene(db)
    thread = s.thread(db, s.client, s.a_profile)
    return chat.send_text(db, s.a, thread.id, words)


def complaint(db: Session, **target: int) -> Complaint:
    reporter = fs.user(db, name="Жалобщик")
    row = Complaint(
        reporter_id=reporter.id, reason="other", text="Это <script>x</script>", **target
    )
    db.add(row)
    db.flush()
    return row


def logged(db: Session) -> list[str]:
    return list(db.scalars(select(AdminAction.action).order_by(AdminAction.id)))


def assert_clean(html: str) -> None:
    """CSP 'self': no inline script or style in admin pages."""
    assert "style=" not in html
    for tag in re.findall(r"<script[^>]*>", html):
        assert "src=" in tag, tag
    assert "<script>x</script>" not in html


# --- who may see the panel --------------------------------------------------------------------

GETS = (
    "/admin/complaints",
    "/admin/users",
    "/admin/users/{user}",
    "/admin/profiles/{profile}",
    "/admin/requests/{request}",
    "/admin/reviews/{review}",
    "/admin/messages/{message}",
    "/admin/reference",
)
POSTS = (
    "/admin/complaints/{complaint}",
    "/admin/users/{user}/block",
    "/admin/users/{user}/unblock",
    "/admin/profiles/{profile}/hide",
    "/admin/profiles/{profile}/unhide",
    "/admin/requests/{request}/hide",
    "/admin/requests/{request}/unhide",
    "/admin/reviews/{review}/hide",
    "/admin/reviews/{review}/unhide",
    "/admin/messages/{message}/hide",
    "/admin/messages/{message}/unhide",
)


def targets(db: Session) -> dict[str, int]:
    owner, profile = published(db)
    review = a_review(db)
    row = complaint(db, master_profile_id=profile.id)
    message = a_message(db)
    db.commit()  # a savepoint, see `admin`
    return {
        "message": message.id,
        "user": owner.id,
        "profile": profile.id,
        "request": review.request_id,
        "review": review.id,
        "complaint": row.id,
    }


def test_guest_site_user_and_site_session_of_an_admin_get_404(web: TestClient, db: Session) -> None:
    ids = targets(db)
    site_user = fs.user(db)
    admin_user = make_admin(db)
    for cookie in (None, auth.open_session(db, site_user), auth.open_session(db, admin_user)):
        web.cookies.delete(SITE_COOKIE)
        if cookie:
            web.cookies.set(SITE_COOKIE, cookie)
        for path in GETS:
            assert web.get(path.format(**ids)).status_code == 404, path
        for path in POSTS:
            url = path.format(**ids)
            assert web.post(url, data=form(status="resolved")).status_code == 404, url
            assert web.post(url, data=form(), headers=HTMX).status_code == 404, url
    assert logged(db) == []
    assert db.get(MasterProfile, ids["profile"]).hidden_at is None  # type: ignore[union-attr]


def test_posts_need_the_csrf_token(web: TestClient, db: Session, admin: User) -> None:
    ids = targets(db)
    for path in POSTS:
        url = path.format(**ids)
        assert web.post(url, data={"status": "resolved"}).status_code == 403, url
        assert web.post(url, data={"csrf_token": "wrong"}).status_code == 403, url
    assert logged(db) == []


def test_unknown_ids_are_404(web: TestClient, admin: User) -> None:
    for path in GETS[2:6]:
        url = re.sub(r"\{\w+\}", str(2**62), path)
        assert web.get(url).status_code == 404, url
    for path in POSTS:
        url = re.sub(r"\{\w+\}", str(2**62), path)
        assert web.post(url, data=form(status="resolved")).status_code == 404, url
    # Ids that can never be a row get the panel's own 404, the same as an unknown id, not the
    # site's page (week 11 polish and PR C review M5; it was FastAPI's JSON 422, week 10 Task 3
    # M2). Guests get 404 before it.
    unknown = web.get(f"/admin/users/{2**62}")
    for url in ("/admin/users/0", f"/admin/users/{2**63}", "/admin/users/abc"):
        r = web.get(url)
        assert r.status_code == 404, url
        assert r.content == unknown.content and "Страница не найдена" not in r.text, url
    web.cookies.delete(ADMIN_COOKIE)
    assert web.get("/admin/users/0").status_code == 404
    assert web.post(f"/admin/users/{2**63}/block", data=form()).status_code == 404


def test_every_screen_renders_clean_for_the_admin(
    web: TestClient, db: Session, admin: User
) -> None:
    ids = targets(db)
    for path in ("/admin", *GETS):
        r = web.get(path.format(**ids))
        assert r.status_code == 200, path
        assert 'name="viewport"' in r.text
        assert_clean(r.text)


# --- dashboard and reference ------------------------------------------------------------------


def test_dashboard_shows_counts_and_last_actions(web: TestClient, db: Session, admin: User) -> None:
    ids = targets(db)
    r = web.post(f"/admin/profiles/{ids['profile']}/hide", data=form(note="фейковые фото"))
    assert r.status_code == 303
    r = web.get("/admin")
    assert r.status_code == 200
    assert re.search(r'data-count="complaints">\s*1<', r.text)
    assert "Профиль скрыт" in r.text
    assert "фейковые фото" in r.text
    assert f'href="/admin/profiles/{ids["profile"]}"' in r.text


def test_reference_is_read_only_counts(web: TestClient, admin: User) -> None:
    r = web.get("/admin/reference")
    assert r.status_code == 200
    assert "Специальности" in r.text
    assert "<form" not in r.text.split("</header>", 1)[1]


# --- complaints -------------------------------------------------------------------------------


def test_queue_lists_open_complaints_escaped(web: TestClient, db: Session, admin: User) -> None:
    ids = targets(db)
    r = web.get("/admin/complaints")
    assert f'id="complaint-{ids["complaint"]}"' in r.text
    assert "Жалобщик" in r.text
    assert "&lt;script&gt;" in r.text


def test_resolve_with_hide_over_htmx_then_stale_is_a_friendly_409(
    web: TestClient, db: Session, admin: User
) -> None:
    ids = targets(db)
    url = f"/admin/complaints/{ids['complaint']}"
    r = web.post(url, data={"status": "resolved", "also": "hide", "note": "да"}, headers=HTMX)
    assert r.status_code == 200
    assert "Жалоба решена." in r.text
    assert "<html" not in r.text
    assert db.get(MasterProfile, ids["profile"]).hidden_at is not None  # type: ignore[union-attr]
    assert logged(db) == ["hide_profile", "resolve_complaint"]

    r = web.post(url, data={"status": "dismissed"}, headers=HTMX)
    assert r.status_code == 409
    assert "Это уже сделано" in r.text
    assert logged(db) == ["hide_profile", "resolve_complaint"]


def test_resolve_without_js_redirects_with_a_banner(
    web: TestClient, db: Session, admin: User
) -> None:
    ids = targets(db)
    r = web.post(f"/admin/complaints/{ids['complaint']}", data=form(status="dismissed"))
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/complaints?done=dismissed"
    r = web.get(r.headers["location"])
    assert "Жалоба отклонена." in r.text
    assert f'id="complaint-{ids["complaint"]}"' not in r.text
    r = web.post(f"/admin/complaints/{ids['complaint']}", data=form(status="resolved"))
    assert r.status_code == 409
    assert "Это уже сделано" in r.text


def test_dismiss_with_hide_is_422_and_changes_nothing(
    web: TestClient, db: Session, admin: User
) -> None:
    ids = targets(db)
    r = web.post(
        f"/admin/complaints/{ids['complaint']}",
        data={"status": "dismissed", "also": "hide"},
        headers=HTMX,
    )
    assert r.status_code == 422
    assert f'id="complaint-{ids["complaint"]}"' in r.text
    assert db.get(Complaint, ids["complaint"]).status == "open"  # type: ignore[union-attr]
    assert logged(db) == []


# --- users ------------------------------------------------------------------------------------


def test_user_search_and_detail(web: TestClient, db: Session, admin: User) -> None:
    owner, profile = published(db)
    assert owner.email is not None
    r = web.get("/admin/users", params={"q": owner.email})
    assert f'href="/admin/users/{owner.id}"' in r.text
    r = web.get(f"/admin/users/{owner.id}")
    assert f'href="/admin/profiles/{profile.id}"' in r.text
    assert owner.email in r.text


def test_block_over_htmx_ends_sessions_and_hides_the_master_at_once(
    web: TestClient, db: Session, admin: User
) -> None:
    owner, profile = published(db)
    site = auth.open_session(db, owner)
    assert f"/m/{profile.slug}" in web.get("/search", params={"c": "dushanbe"}).text
    assert f"/m/{profile.slug}<" in web.get("/sitemap.xml").text  # now cached

    r = web.post(f"/admin/users/{owner.id}/block", data={"note": "мошенник"}, headers=HTMX)
    assert r.status_code == 200
    assert 'id="mod-box"' in r.text and "<html" not in r.text
    assert "все его сеансы завершены" in r.text
    left = db.scalar(select(func.count()).where(AuthSession.user_id == owner.id))
    assert left == 0
    assert auth.user_for_session(db, site) is None
    assert f"/m/{profile.slug}" not in web.get("/search", params={"c": "dushanbe"}).text
    assert f"/m/{profile.slug}<" not in web.get("/sitemap.xml").text  # cache dropped

    r = web.post(f"/admin/users/{owner.id}/block", data={}, headers=HTMX)
    assert r.status_code == 409
    assert "Это уже сделано" in r.text

    r = web.post(f"/admin/users/{owner.id}/unblock", data=form())
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/users/{owner.id}?done=unblocked"
    assert f"/m/{profile.slug}" in web.get("/search", params={"c": "dushanbe"}).text


def test_admins_cannot_be_blocked_from_the_panel(web: TestClient, db: Session, admin: User) -> None:
    r = web.get(f"/admin/users/{admin.id}")
    assert f"/admin/users/{admin.id}/block" not in r.text
    r = web.post(f"/admin/users/{admin.id}/block", data=form())
    assert r.status_code == 409
    assert admin.blocked_at is None


# --- content ----------------------------------------------------------------------------------


def test_hide_profile_without_js_and_the_public_pages_follow(
    web: TestClient, db: Session, admin: User
) -> None:
    _, profile = published(db)
    assert web.get(f"/m/{profile.slug}").status_code == 200
    seo_before = web.get("/dushanbe/santekhnik").text
    assert f'href="/m/{profile.slug}"' in seo_before

    r = web.post(f"/admin/profiles/{profile.id}/hide", data=form())
    assert r.status_code == 303
    assert r.headers["location"] == f"/admin/profiles/{profile.id}?done=hidden"
    assert "Скрыто." in web.get(r.headers["location"]).text
    assert web.get(f"/m/{profile.slug}").status_code == 404
    assert f'href="/m/{profile.slug}"' not in web.get("/dushanbe/santekhnik").text
    assert f'href="/m/{profile.slug}"' not in web.get("/").text

    r = web.post(f"/admin/profiles/{profile.id}/hide", data=form())
    assert r.status_code == 409
    assert "Это уже сделано" in r.text

    r = web.post(f"/admin/profiles/{profile.id}/unhide", data={}, headers=HTMX)
    assert r.status_code == 200
    assert "Снова видно." in r.text
    assert web.get(f"/m/{profile.slug}").status_code == 200


@pytest.mark.parametrize("kind", ["requests", "reviews"])
def test_hide_request_and_review_over_htmx(
    web: TestClient, db: Session, admin: User, kind: str
) -> None:
    review = a_review(db)
    target_id = review.request_id if kind == "requests" else review.id
    page = web.get(f"/admin/{kind}/{target_id}")
    assert page.status_code == 200
    assert "&lt;b&gt;" in page.text or kind == "requests"
    r = web.post(f"/admin/{kind}/{target_id}/hide", data={"note": "x"}, headers=HTMX)
    assert r.status_code == 200
    assert "Скрыто." in r.text
    row = db.get(JobRequest if kind == "requests" else Review, target_id)
    assert row is not None and row.hidden_at is not None
    r = web.post(f"/admin/{kind}/{target_id}/hide", data={}, headers=HTMX)
    assert r.status_code == 409


def test_message_detail_hide_and_unhide(web: TestClient, db: Session, admin: User) -> None:
    s = ChatScene(db)
    s.client.name = "Фарида Каримова"
    s.a.name = "Али Рахимов"
    thread = s.thread(db, s.client, s.a_profile)
    words = chat.send_text(db, s.a, thread.id, "Грубое <b>слово</b>")
    s.choose(db, s.a_profile)
    address = chat.send_address(db, s.client, thread.id, "ул. Рудаки 10, кв. 5")
    db.commit()
    page = web.get(f"/admin/messages/{words.id}")
    assert page.status_code == 200
    assert "Грубое &lt;b&gt;слово&lt;/b&gt;" in page.text
    assert "Фарида" in page.text and "Каримова" not in page.text
    assert "Али" in page.text and "Рахимов" not in page.text
    assert f'href="/admin/requests/{s.request.id}"' in page.text
    assert_clean(page.text)
    r = web.post(f"/admin/messages/{words.id}/hide", data={"note": "грубость"}, headers=HTMX)
    assert r.status_code == 200 and "Скрыто." in r.text
    assert db.get(ChatMessage, words.id).hidden_at is not None  # type: ignore[union-attr]
    assert web.post(f"/admin/messages/{words.id}/hide", data={}, headers=HTMX).status_code == 409
    r = web.post(f"/admin/messages/{words.id}/unhide", data=form())
    assert r.status_code == 303
    assert db.get(ChatMessage, words.id).hidden_at is None  # type: ignore[union-attr]
    assert logged(db)[-2:] == ["hide_message", "unhide_message"]
    # The address message: the moderator sees what it is, never the address.
    page = web.get(f"/admin/messages/{address.id}").text
    assert address.text not in page and "Адрес клиента" in page


def test_admin_sees_a_reported_photo_through_its_own_route(
    web: TestClient, db: Session, admin: User
) -> None:
    from tests.test_chat_service import _png

    s = ChatScene(db)
    thread = s.thread(db, s.client, s.a_profile)
    photo = chat.send_photos(db, get_storage(), s.a, thread.id, [_png(), _png()])
    photo.hidden_at = utcnow()  # hidden by a moderator: the admin still sees it
    db.commit()
    page = web.get(f"/admin/messages/{photo.id}")
    assert page.status_code == 200
    assert f'src="/admin/messages/{photo.id}/photo/1?thumb=1"' in page.text
    assert photo.photo_keys[0] not in page.text and "/media/" not in page.text
    assert_clean(page.text)
    r = web.get(f"/admin/messages/{photo.id}/photo/1")
    assert r.status_code == 302 and r.headers["location"].endswith(photo.photo_keys[1])
    assert "no-store" in r.headers["cache-control"] and "private" in r.headers["cache-control"]
    assert r.headers["referrer-policy"] == "no-referrer"
    thumb = web.get(f"/admin/messages/{photo.id}/photo/0", params={"thumb": "1"})
    assert thumb.headers["location"].endswith(photo.photo_keys[0].replace(".webp", "-t.webp"))
    assert web.get(f"/admin/messages/{photo.id}/photo/2").status_code == 404
    assert web.get(f"/admin/messages/{photo.id}/photo/9").status_code in (404, 422)
    words = chat.send_text(db, s.client, thread.id, "Текст")
    db.commit()
    assert web.get(f"/admin/messages/{words.id}/photo/0").status_code == 404
    assert web.get(f"/admin/messages/{2**62}/photo/0").status_code == 404
    assert logged(db) == []  # looking is not an action
    # Not an admin: 404 (guest, a site user, an admin's site session).
    web.cookies.delete(ADMIN_COOKIE)
    for cookie in (None, auth.open_session(db, fs.user(db)), auth.open_session(db, admin)):
        web.cookies.delete(SITE_COOKIE)
        if cookie:
            web.cookies.set(SITE_COOKIE, cookie)
        r = web.get(f"/admin/messages/{photo.id}/photo/0")
        assert r.status_code == 404 and "location" not in r.headers


def test_the_complaint_queue_links_a_reported_message(
    web: TestClient, db: Session, admin: User
) -> None:
    message = a_message(db)
    complaint(db, chat_message_id=message.id)
    db.commit()
    page = web.get("/admin/complaints").text
    assert f'href="/admin/messages/{message.id}"' in page


def test_request_detail_never_shows_the_address(web: TestClient, db: Session, admin: User) -> None:
    request = a_request(db)
    request.address = "ул. Секретная, 1"
    db.flush()
    r = web.get(f"/admin/requests/{request.id}")
    assert r.status_code == 200
    assert "Секретная" not in r.text


def test_request_detail_names_the_master_also_after_it_was_shown_to_all(
    web: TestClient, db: Session, admin: User
) -> None:
    _, profile = published(db)
    client = fs.user(db)
    request = fs.post(db, client, city_id=fs.city_without_districts(db).id, master=profile.slug)
    url = f"/admin/requests/{request.id}"
    link = f'href="/admin/profiles/{profile.id}"'
    html = web.get(url).text
    assert link in html and "видна только этому мастеру" in html
    requests.show_to_all(db, client, request.id)
    html = web.get(url).text
    assert link in html and "показана всем" in html


def test_request_detail_says_why_it_was_closed(web: TestClient, db: Session, admin: User) -> None:
    """Clients read one word, «Закрыта»; a moderator needs the reason too (R-040)."""
    request = a_request(db)
    request.status, request.close_reason = "cancelled", "client_cancelled"
    request.closed_at = utcnow()
    db.flush()
    assert "Опубликована по ошибке" in web.get(f"/admin/requests/{request.id}").text


# --- fix round 1 ------------------------------------------------------------------------------


def test_nul_bytes_are_never_a_500(web: TestClient, db: Session, admin: User) -> None:
    ids = targets(db)
    assert web.get("/admin/users", params={"q": "a\x00b"}).status_code == 200
    r = web.post(f"/admin/profiles/{ids['profile']}/hide", data={"note": "x\x00"}, headers=HTMX)
    assert r.status_code == 422
    assert 'id="mod-box"' in r.text
    r = web.post(f"/admin/complaints/{ids['complaint']}", data=form(status="resolved", note="\x00"))
    assert r.status_code == 422
    assert logged(db) == []


def test_dashboard_shows_system_actions(web: TestClient, db: Session, admin: User) -> None:
    from app.services import moderation

    _, profile = published(db)
    moderation.hide_profile(db, None, profile.id, action="auto_hide_wrong_number")
    r = web.get("/admin")
    assert "Система" in r.text
    assert "Профиль скрыт автоматически" in r.text
    assert "admin.action." not in r.text


def test_htmx_swaps_only_html_errors() -> None:
    """The 409/422 swap lives in a static listener that checks the content type (no inline
    script, and the htmx config no longer swaps 4xx on its own)."""
    root = Path(__file__).resolve().parents[1]
    base = (root / "app" / "templates" / "admin" / "base.html").read_text(encoding="utf-8")
    assert "responseHandling" not in base
    assert "js/admin.js" in base
    script = (root / "assets" / "js" / "admin.js").read_text(encoding="utf-8")
    assert "text/html" in script and "htmx:beforeSwap" in script


def test_panel_pages_carry_the_hidden_generic_error(web: TestClient, admin: User) -> None:
    r = web.get("/admin")
    assert re.search(r'<p id="admin-error"[^>]*hidden>', r.text)


# --- translations -----------------------------------------------------------------------------

LOCALES = Path(__file__).resolve().parents[1] / "app" / "locales"


def test_admin_texts_exist_in_both_languages() -> None:
    from app.models.admin import ADMIN_TARGET_TYPES
    from app.models.complaint import COMPLAINT_REASONS
    from app.web.admin.common import DONE_CODES, STATUS

    ru = json.loads((LOCALES / "ru.json").read_text(encoding="utf-8"))
    tg = json.loads((LOCALES / "tg.json").read_text(encoding="utf-8"))
    assert {k for k in ru if k.startswith("admin.")} == {k for k in tg if k.startswith("admin.")}
    needed = (
        [f"admin.target.{t}" for t in ADMIN_TARGET_TYPES]
        + [f"admin.reason.{r}" for r in COMPLAINT_REASONS]
        + [f"admin.done_{d}" for d in DONE_CODES]
        + [f"admin.error_{c}" for c in STATUS if c != "not_found"]
        + [
            f"admin.action.{a}"
            for a in [
                "block_user",
                "unblock_user",
                "hide_profile",
                "unhide_profile",
                "hide_request",
                "unhide_request",
                "hide_review",
                "unhide_review",
                "hide_message",
                "unhide_message",
                "resolve_complaint",
                "dismiss_complaint",
                "grant",
                "revoke",
                "emergency_code",
                "unlock",
            ]
        ]
    )
    assert [k for k in needed if k not in ru] == []
    templates = Path(__file__).resolve().parents[1] / "app" / "templates" / "admin"
    used = set()
    for path in templates.glob("*.html"):
        used |= set(re.findall(r"t\('(admin\.[a-z_.]+)'", path.read_text(encoding="utf-8")))
    assert [k for k in sorted(used) if k not in ru and not k.endswith((".", "_"))] == []
