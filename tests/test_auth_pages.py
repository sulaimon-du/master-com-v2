import re

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from app.web.render import page_address
from tests.support import make_user, sign_in
from tests.test_consent import _concrete, _routes

pytestmark = pytest.mark.usefixtures("clean_auth")

PAGES = ["/signin", "/register", "/password/forgot", "/confirm/resend", "/password/reset"]


@pytest.mark.parametrize("path", PAGES)
def test_pages_render_in_russian_by_default(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200
    assert '<html lang="ru">' in r.text
    assert "/static/css/app.css" in r.text
    assert "Перейти к содержимому" in r.text


def test_tajik_is_used_when_the_language_cookie_says_so(client: TestClient) -> None:
    client.cookies.set("mc_lang", "tg")
    r = client.get("/signin")
    assert '<html lang="tg">' in r.text
    assert "Ворид шудан" in r.text


def test_language_switch_sets_the_cookie(client: TestClient) -> None:
    r = client.get("/lang/tg")
    assert r.status_code == 303
    assert "mc_lang=tg" in r.headers["set-cookie"]
    assert client.get("/lang/xx").headers["set-cookie"].startswith("mc_lang=ru")


@pytest.mark.parametrize("path", [*PAGES, "/account"])
def test_pages_have_no_inline_script_or_style(client: TestClient, path: str) -> None:
    make_user()
    sign_in(client)
    html = client.get(path).text
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert "style=" not in html
    assert "<style" not in html


def test_forms_carry_the_csrf_token(client: TestClient) -> None:
    html = client.get("/signin").text
    token = client.cookies.get("mc_csrf")
    assert token
    assert f'name="csrf_token" value="{token}"' in html


def test_user_text_is_escaped(client: TestClient) -> None:
    make_user("ana@example.com", name="<script>alert(1)</script>")
    sign_in(client)
    html = client.get("/account").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_pages_set_the_mobile_viewport(client: TestClient) -> None:
    html = client.get("/register").text
    assert 'name="viewport" content="width=device-width' in html


@pytest.mark.parametrize("path", ["/signin", "/register", "/account"])
def test_pages_are_never_cached(client: TestClient, path: str) -> None:
    make_user()
    sign_in(client)
    assert client.get(path).headers["cache-control"] == "no-store"


def test_sign_in_redirect_is_never_cached(client: TestClient) -> None:
    make_user()
    assert sign_in(client).headers["cache-control"] == "no-store"


def test_language_switch_returns_to_the_same_page(client: TestClient) -> None:
    assert client.get("/lang/tg?next=/register").headers["location"] == "/register"
    assert client.get("/lang/tg?next=//evil.example").headers["location"] == "/"
    assert client.get("/lang/tg?next=https://evil.example").headers["location"] == "/"
    html = client.get("/register").text
    assert "/lang/ru?next=/register" in html


def test_language_switch_after_a_refused_form_leads_to_a_page(client: TestClient) -> None:
    """A form's own address may answer no GET; the links then name the page above it."""
    app = client.app
    forms = 0
    for route in _routes(app.routes):  # type: ignore[attr-defined]
        # The admin's pages have a layout of their own, without these links.
        if "POST" not in route.methods or route.path.startswith("/admin"):
            continue
        path = _concrete(route.path)
        scope = {
            "type": "http", "method": "POST", "path": path, "query_string": b"x=1",
            "root_path": "", "headers": [], "app": app, "server": ("testserver", 80),
            "scheme": "http",
        }  # fmt: skip
        back = page_address(Request(scope))
        assert path.startswith(back), path
        gets = {_concrete(r.path) for r in _routes(app.routes) if "GET" in r.methods}  # type: ignore[attr-defined]
        assert back in gets, f"{path} -> {back}"
        forms += back != path
    assert forms > 20


def test_a_long_address_is_not_taken_apart(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each step asks every route, so an invented address must not buy thousands of steps."""
    asked = []
    router = client.app.router  # type: ignore[attr-defined]
    for route in router.routes:
        real = route.matches
        monkeypatch.setattr(
            route, "matches", lambda scope, real=real: asked.append(1) or real(scope)
        )
    html = client.post("/a" * 4000).text
    assert 'href="/lang/tg?next=/"' in html
    assert len(asked) <= 2 * len(router.routes)  # the router's own search, no more


@pytest.mark.parametrize(
    ("posted", "page"),
    [
        ("/requests/5/respond", "/requests/5"),
        ("/requests/5/chat/2/send", "/requests/5/chat/2"),
        ("/reviews/5/reply", "/"),  # not the SEO page "city 'reviews', trade '5'"
        ("/signin", "/signin"),
    ],
)
def test_page_above_a_form(client: TestClient, posted: str, page: str) -> None:
    html = client.post(posted).text  # refused: no token
    assert f'href="/lang/tg?next={page}"' in html
    assert f"?next={page}" in html.split("/theme/dark")[1][:200]


def test_language_switch_keeps_the_query_string(client: TestClient) -> None:
    # Switching language on a confirm or reset page must not drop ?token=.
    html = client.get("/password/reset?token=abc").text
    assert "/lang/tg?next=/password/reset%3Ftoken%3Dabc" in html
    r = client.get("/lang/tg?next=/password/reset%3Ftoken%3Dabc")
    assert r.headers["location"] == "/password/reset?token=abc"


def test_templates_get_a_view_without_sensitive_fields(client: TestClient) -> None:
    from app.schemas.account import AccountView

    make_user()
    sign_in(client)
    r = client.get("/account")
    view = r.context["user"]  # type: ignore[attr-defined]
    assert isinstance(view, AccountView)
    assert not hasattr(view, "password_hash")
    assert not hasattr(view, "google_sub")
    assert view.has_password and view.email_confirmed and not view.google_linked


@pytest.mark.parametrize(
    "path",
    [
        "/signin",
        "/register",
        "/password/forgot",
        "/confirm/resend",
        "/password/reset?token=x",
        "/confirm?token=x",
        "/account",
    ],
)
def test_forms_post_to_a_path_on_this_site(client: TestClient, path: str) -> None:
    # Absolute URLs would carry the request scheme; behind a proxy that could be http on an
    # https page, and browsers block such forms.
    make_user()
    sign_in(client)
    html = client.get(path).text
    actions = re.findall(r'action="([^"]*)"', html)
    assert actions, "expected at least one form"
    assert all(a.startswith("/") and not a.startswith("//") for a in actions), actions
