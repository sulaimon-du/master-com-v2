"""Terms acceptance (week 11 Task 3; spec builder answer 6).

Review Focus 3: a signed-in user without the current terms reaches no page and no POST except
the acceptance flow, sign-out and the few routes in `TERMS_OPEN_ROUTES`. The route-table walk
below fails for any new site route that skips the gate.
"""

import re
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import unquote

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import hash_token
from app.core.time import utcnow
from app.models import AuthSession, User
from app.services import auth, consent
from app.web.csrf import verify_csrf
from app.web.deps import TERMS_OPEN_ROUTES, require_terms
from tests import feed_support as fs
from tests.support import post

SITE_COOKIE = "mc_session"
ADMIN_COOKIE = "admin"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-consent-tests"
ACCEPT = "/terms/accept"
# Not on the gate: the admin panel (its own session), the health checks, uploaded images.
UNGATED_PREFIXES = ("/admin", "/health", "/media/")

pytestmark = pytest.mark.terms_unaccepted


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def sign_in_as(web: TestClient, db: Session, user: User) -> str:
    raw = auth.open_session(db, user)
    web.cookies.delete(SITE_COOKIE)
    web.cookies.set(SITE_COOKIE, raw)
    db.commit()  # a savepoint
    return raw


def unaccepted(db: Session) -> User:
    user = fs.user(db)
    assert consent.needs_acceptance(user)
    return user


def accepted(db: Session) -> User:
    user = fs.user(db)
    consent.accept(db, user)
    return user


def to_accept_page(response: Any) -> bool:
    return response.status_code == 303 and response.headers["location"].startswith(ACCEPT)


# --- the service --------------------------------------------------------------------------------


def test_accept_records_the_current_version_and_time(db: Session) -> None:
    user = fs.user(db)
    assert user.terms_version is None and user.terms_accepted_at is None
    assert consent.needs_acceptance(user)
    consent.accept(db, user)
    assert user.terms_version == consent.TERMS_VERSION
    assert user.terms_accepted_at is not None
    assert not consent.needs_acceptance(user)


def test_an_older_version_must_be_accepted_again(db: Session) -> None:
    user = fs.user(db)
    user.terms_version = "2020-01"
    user.terms_accepted_at = utcnow() - timedelta(days=400)
    assert consent.needs_acceptance(user)


# --- the gate -----------------------------------------------------------------------------------


def test_a_page_load_goes_to_the_acceptance_page_and_keeps_where_it_was_going(
    web: TestClient, db: Session
) -> None:
    sign_in_as(web, db, unaccepted(db))
    r = web.get("/account?notice=linked")
    assert to_accept_page(r)
    assert r.headers["cache-control"] == "no-store"
    assert unquote(r.headers["location"]) == f"{ACCEPT}?next=/account?notice=linked"


def test_the_home_page_is_gated_too(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, unaccepted(db))
    assert to_accept_page(web.get("/"))


def test_a_guest_is_not_gated(web: TestClient) -> None:
    assert web.get("/").status_code == 200
    assert web.get(ACCEPT).headers["location"] == f"/signin?next={ACCEPT}"


def test_an_accepted_user_is_not_gated(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, accepted(db))
    assert web.get("/account").status_code == 200


def test_a_user_who_accepted_an_older_version_is_gated(web: TestClient, db: Session) -> None:
    user = accepted(db)
    user.terms_version = "2020-01"
    sign_in_as(web, db, user)
    assert to_accept_page(web.get("/account"))


def test_a_post_is_refused_before_it_does_anything(web: TestClient, db: Session) -> None:
    user = unaccepted(db)
    sign_in_as(web, db, user)
    r = web.post("/account/sessions/revoke", data=form())
    assert r.status_code == 303 and r.headers["location"] == ACCEPT
    count = db.scalars(select(AuthSession).where(AuthSession.user_id == user.id)).all()
    assert len(count) == 1  # "sign out everywhere" did not run


def test_a_post_without_a_csrf_token_still_gets_the_redirect(web: TestClient, db: Session) -> None:
    # The gate runs before the route's own dependencies, CSRF included.
    sign_in_as(web, db, unaccepted(db))
    r = web.post("/account/sessions/revoke", data={})
    assert r.status_code == 303 and r.headers["location"] == ACCEPT


def test_htmx_gets_hx_redirect(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, unaccepted(db))
    for r in (
        web.get("/partials/home-masters", headers={"HX-Request": "true"}),
        web.post(
            "/account/sessions/revoke",
            data=form(),
            headers={"HX-Request": "true", "X-CSRF-Token": TOKEN},
        ),
    ):
        assert r.status_code == 204
        assert r.headers["hx-redirect"] == ACCEPT
        assert "location" not in r.headers


def test_sign_out_works_without_accepting(web: TestClient, db: Session) -> None:
    raw = sign_in_as(web, db, unaccepted(db))
    r = web.post("/signout", data=form())
    assert r.status_code == 303 and r.headers["location"] == "/signin?notice=signed_out"
    assert auth.user_for_session(db, raw) is None


def test_the_legal_pages_open_without_accepting(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, unaccepted(db))
    for path in ("/terms", "/privacy"):
        r = web.get(path)
        assert r.status_code == 200, path
        assert "Черновик. Текст будет проверен юристом." in r.text


def test_deleting_the_account_stays_open_without_accepting(web: TestClient, db: Session) -> None:
    # A user who refuses the terms can still leave: a fresh session reaches the delete page.
    sign_in_as(web, db, unaccepted(db))
    r = web.get("/account/delete")
    assert r.status_code == 200
    assert 'id="account-delete-form"' in r.text


def test_a_stale_session_can_re_sign_in_for_deletion(web: TestClient, db: Session) -> None:
    raw = sign_in_as(web, db, unaccepted(db))
    db.execute(
        update(AuthSession)
        .where(AuthSession.token_hash == hash_token(raw))
        .values(created_at=utcnow() - timedelta(hours=1))
    )
    r = web.get("/account/delete")
    assert r.status_code == 303 and r.headers["location"].startswith("/signin?next=/account/delete")
    assert web.get(r.headers["location"]).status_code == 200  # the sign-in page is not gated


def test_admin_panel_is_not_gated_by_the_site_session(web: TestClient, db: Session) -> None:
    admin = User(
        email=f"boss-{uuid.uuid4().hex[:8]}@example.com",
        name="Босс",
        is_admin=True,
        telegram_id=uuid.uuid4().int % 10**9,
    )
    db.add(admin)
    db.flush()
    sign_in_as(web, db, admin)  # the admin's own site session: terms not accepted
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, admin, kind="admin"))
    db.commit()
    assert web.get("/admin").status_code == 200
    assert to_accept_page(web.get("/account"))  # the site itself is still gated


# --- the acceptance page ------------------------------------------------------------------------


def test_the_acceptance_page_links_the_texts_and_offers_a_way_out(
    web: TestClient, db: Session
) -> None:
    sign_in_as(web, db, unaccepted(db))
    r = web.get(ACCEPT, params={"next": "/feed"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    for href in ('href="/terms"', 'href="/privacy"', 'action="/signout"', 'href="/account/delete"'):
        assert href in r.text
    assert 'name="next" value="/feed"' in r.text


def test_accepting_needs_the_box_ticked(web: TestClient, db: Session) -> None:
    user = unaccepted(db)
    sign_in_as(web, db, user)
    r = web.post(ACCEPT, data=form(next="/feed"))
    assert r.status_code == 422
    assert "Отметьте согласие" in r.text
    assert consent.needs_acceptance(user)


def test_accepting_needs_csrf(web: TestClient, db: Session) -> None:
    user = unaccepted(db)
    sign_in_as(web, db, user)
    r = web.post(ACCEPT, data={"agree": "1", "csrf_token": "wrong"})
    assert r.status_code == 403
    assert consent.needs_acceptance(user)


def test_accepting_stores_it_and_continues_without_a_new_session(
    web: TestClient, db: Session
) -> None:
    user = unaccepted(db)
    raw = sign_in_as(web, db, user)
    opened = db.scalar(
        select(AuthSession.created_at).where(AuthSession.token_hash == hash_token(raw))
    )
    r = web.post(ACCEPT, data=form(agree="1", next="/account?notice=linked"))
    assert r.status_code == 303 and r.headers["location"] == "/account?notice=linked"
    assert "mc_session" not in r.headers.get("set-cookie", "")  # no rotation: not a sign-in
    db.refresh(user)
    assert user.terms_version == consent.TERMS_VERSION and user.terms_accepted_at is not None
    # Re-auth freshness unchanged: the same session, the same sign-in time.
    assert (
        db.scalar(select(AuthSession.created_at).where(AuthSession.token_hash == hash_token(raw)))
        == opened
    )
    assert web.get("/account").status_code == 200


@pytest.mark.parametrize(
    "next_url", ["https://evil.example/", "//evil.example/", "/\\evil.example", ACCEPT]
)
def test_next_is_same_site_only_and_never_the_acceptance_page(
    web: TestClient, db: Session, next_url: str
) -> None:
    sign_in_as(web, db, unaccepted(db))
    page = web.get(ACCEPT, params={"next": next_url})
    assert 'name="next" value="/"' in page.text
    r = web.post(ACCEPT, data=form(agree="1", next=next_url))
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_an_accepted_user_on_the_acceptance_page_moves_on(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, accepted(db))
    r = web.get(ACCEPT, params={"next": "/feed"})
    assert r.status_code == 303 and r.headers["location"] == "/feed"


# --- email sign-up ------------------------------------------------------------------------------


def _register(web: TestClient, email: str, **extra: str) -> Any:
    return web.post(
        "/register",
        data=form(name="Ана", email=email, password="correct horse 9", **extra),
    )


def test_sign_up_without_the_box_is_a_friendly_422(web: TestClient, db: Session) -> None:
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    r = _register(web, email)
    assert r.status_code == 422
    assert "примите условия использования" in r.text
    assert f'value="{email}"' in r.text  # the form keeps what was typed
    assert db.scalar(select(User).where(User.email == email)) is None


def test_sign_up_form_shows_the_box_and_the_links(web: TestClient) -> None:
    page = web.get("/register").text
    assert re.search(r'type="checkbox" name="terms" value="1" required', page)
    assert 'href="/terms"' in page and 'href="/privacy"' in page


def test_sign_up_with_the_box_records_acceptance(web: TestClient, db: Session) -> None:
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    r = _register(web, email, terms="1")
    assert r.status_code == 200
    user = db.scalar(select(User).where(User.email == email))
    assert user is not None
    assert user.terms_version == consent.TERMS_VERSION and user.terms_accepted_at is not None


def test_sign_up_for_an_existing_address_does_not_touch_its_consent(
    web: TestClient, db: Session
) -> None:
    user = unaccepted(db)
    db.commit()
    assert _register(web, user.email or "", terms="1").status_code == 200
    db.refresh(user)
    assert user.terms_version is None


# --- a new Telegram account --------------------------------------------------------------------


@pytest.mark.usefixtures("clean_auth")
def test_a_new_telegram_account_sees_the_acceptance_page_first(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings
    from app.core.db import get_sessionmaker
    from app.services import telegram

    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "MasterComTestBot")
    get_settings.cache_clear()
    with get_sessionmaker()() as s:
        raw = telegram.issue_signin(s, telegram_id=777, first_name="Дилшод", language_code="ru")
        s.commit()
    assert raw is not None
    r = post(client, f"/auth/telegram/{raw}")
    assert r.status_code == 303 and r.headers["location"] == "/account"
    r = client.get("/account")
    assert to_accept_page(r)
    r = post(client, ACCEPT, {"agree": "1", "next": "/account"})
    assert r.status_code == 303 and r.headers["location"] == "/account"
    assert client.get("/account").status_code == 200


# --- the route table ----------------------------------------------------------------------------


def _routes(routes: Any) -> list[Any]:
    """Every API route as the app serves it: with the dependencies its include added.

    FastAPI 0.14x keeps included routers as they were declared (`original_router`) and builds
    the served route on the fly; only that one carries the include's dependencies (the gate).
    """
    found: list[Any] = []
    for route in routes:
        if hasattr(route, "effective_candidates"):
            found.extend(_routes(route.effective_candidates()))
            found.extend(route.effective_low_priority_routes())
        elif isinstance(route, APIRoute) or hasattr(route, "original_route"):
            found.append(route)
    return found


def _gated(route: APIRoute) -> bool:
    return not route.path.startswith(UNGATED_PREFIXES)


def _concrete(path: str) -> str:
    """A request path for a route template: every parameter becomes "1"."""
    return re.sub(r"\{[^}]+\}", "1", path)


def test_every_site_route_runs_the_gate_first(web: TestClient) -> None:
    routes = _routes(web.app.routes)  # type: ignore[attr-defined]
    site = [r for r in routes if _gated(r)]
    assert len(site) > 50
    for route in site:
        calls = [d.call for d in route.dependant.dependencies]
        assert calls and calls[0] is require_terms, f"{route.name}: the gate must run first"
        if verify_csrf in calls:
            assert calls.index(require_terms) < calls.index(verify_csrf)
    for route in routes:
        if not _gated(route):
            assert require_terms not in [d.call for d in route.dependant.dependencies]


def test_open_routes_exist() -> None:
    from app.main import create_app

    names = {r.name for r in _routes(create_app().routes)}
    assert names >= TERMS_OPEN_ROUTES, TERMS_OPEN_ROUTES - names


def test_every_gated_get_and_post_redirects_while_unaccepted(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, unaccepted(db))
    walked = 0
    for route in _routes(web.app.routes):  # type: ignore[attr-defined]
        if not _gated(route) or route.name in TERMS_OPEN_ROUTES:
            continue
        path = _concrete(route.path)
        for method in sorted(route.methods & {"GET", "POST"}):
            data = form() if method == "POST" else None
            r = web.request(method, path, data=data)
            assert to_accept_page(r), f"{method} {path} ({route.name}): {r.status_code}"
            hx = web.request(method, path, data=data, headers={"HX-Request": "true"})
            assert hx.status_code == 204, f"HTMX {method} {path}: {hx.status_code}"
            assert hx.headers["hx-redirect"].startswith(ACCEPT)
            walked += 1
    assert walked > 50


def test_open_routes_never_send_to_the_acceptance_page(web: TestClient, db: Session) -> None:
    sign_in_as(web, db, unaccepted(db))
    for route in _routes(web.app.routes):  # type: ignore[attr-defined]
        if route.name not in TERMS_OPEN_ROUTES or route.name in {"signout"}:
            continue
        path = _concrete(route.path)
        for method in sorted(route.methods & {"GET", "POST"}):
            r = web.request(method, path, data=form() if method == "POST" else None)
            assert not to_accept_page(r), f"{method} {path} ({route.name})"
