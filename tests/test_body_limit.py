import asyncio
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import text

from app.core.body_limit import (
    DEFAULT_CAP,
    MULTI_UPLOAD_REQUEST_CAP,
    UPLOAD_REQUEST_CAP,
    BodyLimitMiddleware,
)
from app.core.db import get_sessionmaker
from app.models.user import User
from app.services import auth
from tests.support import csrf_token, make_user, sign_in

pytestmark = pytest.mark.usefixtures("clean_auth")


def test_oversized_content_length_on_avatar_is_413_without_auth(client: TestClient) -> None:
    r = client.post(
        "/master/avatar", content=b"x" * (UPLOAD_REQUEST_CAP + 1), headers={"content-type": "x/y"}
    )
    assert r.status_code == 413


def test_oversized_content_length_on_avatar_413_when_uploads_disabled(
    client: TestClient, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from app.core.config import get_settings

    monkeypatch.setenv("UPLOADS_ENABLED", "false")
    get_settings.cache_clear()
    r = client.post("/master/avatar", content=b"x" * (UPLOAD_REQUEST_CAP + 1))
    assert r.status_code == 413


def test_other_paths_are_capped_at_64k(client: TestClient) -> None:
    r = client.post("/signin", content=b"a=" + b"x" * DEFAULT_CAP)
    assert r.status_code == 413
    # Just under the cap is read normally (and refused by CSRF, not by the cap).
    r = client.post("/signin", content=b"a=" + b"x" * 1000)
    assert r.status_code == 403


def test_chunked_body_over_cap_is_rejected(client: TestClient) -> None:
    def chunks():  # type: ignore[no-untyped-def]
        for _ in range(DEFAULT_CAP // 1024 + 10):
            yield b"x" * 1024

    r = client.post(
        "/signin",
        content=chunks(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    # The cap cuts the body; the app sees a disconnect and answers 400 (or we answer 413).
    assert r.status_code in (400, 413)


def test_lying_content_length_is_cut_off_at_the_cap() -> None:
    reached = {"read": 0}

    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        while True:
            message = await receive()
            if message["type"] != "http.request":
                raise RuntimeError("client gone")
            reached["read"] += len(message["body"])

    sent: list[dict] = []
    chunks = [{"type": "http.request", "body": b"x" * 8192, "more_body": True}] * 1000

    async def receive():  # type: ignore[no-untyped-def]
        return chunks.pop(0)

    async def send(message):  # type: ignore[no-untyped-def]
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/signin",
        "headers": [(b"content-length", b"10")],
    }
    asyncio.run(BodyLimitMiddleware(app)(scope, receive, send))
    assert sent[0]["status"] == 413
    assert reached["read"] <= DEFAULT_CAP + 8192
    assert len(chunks) > 900  # most of the body was never read


def test_normal_avatar_upload_still_works(client: TestClient) -> None:
    make_user()
    sign_in(client)
    client.post(
        "/master/onboarding/basics",
        data={"display_name": "Али", "slug": "ali-body", "csrf_token": csrf_token(client)},
    )
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), (10, 20, 30)).save(buf, "PNG")
    r = client.post(
        "/master/avatar",
        data={"csrf_token": csrf_token(client)},
        files={"upload": ("a.png", buf.getvalue(), "image/png")},
    )
    assert r.status_code == 303


@pytest.mark.parametrize(
    "path",
    ["/master/portfolio/collections/1/photos", "/master/onboarding/collection", "/master/avatar"],
)
def test_upload_paths_get_the_small_cap_when_uploads_are_off(
    client: TestClient, monkeypatch, path: str
) -> None:  # type: ignore[no-untyped-def]
    from app.core.config import get_settings

    monkeypatch.setenv("UPLOADS_ENABLED", "false")
    get_settings.cache_clear()
    assert client.post(path, content=b"x" * (DEFAULT_CAP + 1)).status_code == 413
    # Under the small cap the body is read and the route answers (CSRF or 404), not 413.
    assert client.post(path, content=b"x" * 1000).status_code != 413


@pytest.mark.parametrize(
    "path",
    [
        "/master/portfolio/collections/1/photos",
        "/master/onboarding/collection",
        "/master/avatar",
    ],
)
def test_upload_paths_keep_the_big_cap_when_uploads_are_on(
    client: TestClient, monkeypatch, path: str
) -> None:  # type: ignore[no-untyped-def]
    from app.core.config import get_settings

    monkeypatch.setenv("UPLOADS_ENABLED", "true")
    get_settings.cache_clear()
    make_user()
    sign_in(client)
    assert client.post(path, content=b"x" * (DEFAULT_CAP + 1)).status_code != 413


@pytest.mark.parametrize(
    "path",
    [
        "/master/portfolio/collections/١/photos",  # Arabic-Indic digit
        "/master/portfolio/collections/1/photos\n",
        "/master/onboarding/collection\n",
    ],
)
def test_lookalike_paths_get_the_default_cap(monkeypatch, path: str) -> None:  # type: ignore[no-untyped-def]
    from app.core.body_limit import request_cap
    from app.core.config import get_settings

    monkeypatch.setenv("UPLOADS_ENABLED", "true")
    get_settings.cache_clear()
    assert request_cap(path, {"mc_session": "abc"}) == DEFAULT_CAP


# --- Big bodies only with a session cookie (week 12, A4 / audit-3 I2) ----------------------


def _session(kind: str = "site", email: str = "ana@example.com") -> str:
    uid = make_user(email)
    with get_sessionmaker()() as db:
        raw = auth.open_session(db, db.get(User, uid), kind=kind)
        db.commit()
    return raw


def _uploads_on(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.core.config import get_settings

    monkeypatch.setenv("UPLOADS_ENABLED", "true")
    get_settings.cache_clear()


def _through_middleware(path: str, length: int, cookie: bytes | None) -> int:
    """Status for a POST of `length` declared bytes; 200 means the app was reached."""

    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    sent: list[dict] = []

    async def receive():  # type: ignore[no-untyped-def]
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):  # type: ignore[no-untyped-def]
        sent.append(message)

    headers = [(b"content-length", str(length).encode())]
    if cookie is not None:
        headers.append((b"cookie", cookie))
    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    asyncio.run(BodyLimitMiddleware(app)(scope, receive, send))
    return sent[0]["status"]


@pytest.mark.parametrize(
    "path",
    [
        "/master/portfolio/collections/1/photos",
        "/master/onboarding/collection",
        "/master/avatar",
        "/requests/1/photos",
        "/requests/1/chat/2/photos",
    ],
)
def test_big_body_without_a_live_session_is_413(monkeypatch, path: str) -> None:  # type: ignore[no-untyped-def]
    _uploads_on(monkeypatch)
    live = _session()
    assert _through_middleware(path, 5_000_000, None) == 413
    assert _through_middleware(path, 5_000_000, b"mc_csrf=abc; other=1") == 413
    assert _through_middleware(path, 5_000_000, b"mc_session=") == 413  # empty value
    assert _through_middleware(path, 5_000_000, b"mc_session=made-up") == 413
    assert _through_middleware(path, 5_000_000, f"mc_session={live}".encode()) == 200


def test_ten_full_size_photos_still_fit_with_a_session(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _uploads_on(monkeypatch)
    path = "/master/portfolio/collections/1/photos"
    cookie = f"mc_csrf=x; mc_session={_session()}".encode()
    assert _through_middleware(path, MULTI_UPLOAD_REQUEST_CAP, cookie) == 200
    assert _through_middleware(path, MULTI_UPLOAD_REQUEST_CAP + 1, cookie) == 413
    assert MULTI_UPLOAD_REQUEST_CAP >= 10 * 10 * 1024 * 1024
    assert _through_middleware("/master/avatar", UPLOAD_REQUEST_CAP, cookie) == 200


def test_ended_expired_or_blocked_sessions_get_the_small_cap(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _uploads_on(monkeypatch)
    path = "/master/avatar"
    for change in (
        "UPDATE auth_sessions SET expires_at = now() - interval '1 s'",
        "UPDATE auth_sessions SET last_seen_at = now() - interval '31 days'",
        "UPDATE users SET blocked_at = now()",
        "DELETE FROM auth_sessions",
    ):
        with get_sessionmaker()() as db:
            db.execute(text("TRUNCATE auth_sessions, users RESTART IDENTITY CASCADE"))
            db.commit()
        cookie = f"mc_session={_session()}".encode()
        assert _through_middleware(path, 5_000_000, cookie) == 200
        with get_sessionmaker()() as db:
            db.execute(text(change))
            db.commit()
        assert _through_middleware(path, 5_000_000, cookie) == 413, change


def test_the_check_signs_nobody_out(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _uploads_on(monkeypatch)
    live = _session()
    with get_sessionmaker()() as db:
        db.execute(text("UPDATE auth_sessions SET last_seen_at = now() - interval '2 hours'"))
        db.commit()
        before = db.execute(text("SELECT last_seen_at FROM auth_sessions")).scalar_one()
    assert _through_middleware("/master/avatar", 5_000_000, f"mc_session={live}".encode()) == 200
    with get_sessionmaker()() as db:
        assert db.execute(text("SELECT last_seen_at FROM auth_sessions")).scalar_one() == before


def test_admin_csv_upload_needs_a_live_admin_session() -> None:
    big = 2 * 1024 * 1024
    site, admin = _session(), _session(kind="admin", email="adm@example.com")
    assert _through_middleware("/admin/imports", big, None) == 413
    assert _through_middleware("/admin/imports", big, f"mc_session={site}".encode()) == 413
    assert _through_middleware("/admin/imports", big, f"admin={site}".encode()) == 413
    assert _through_middleware("/admin/imports", big, b"admin=made-up") == 413
    assert _through_middleware("/admin/imports", big, f"admin={admin}".encode()) == 200


def test_secure_cookie_name_is_required_on_staging(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.core.body_limit import request_cap
    from app.core.config import get_settings

    _uploads_on(monkeypatch)
    monkeypatch.setattr(type(get_settings()), "secure_cookies", property(lambda self: True))
    path = "/master/avatar"
    assert request_cap(path, {"mc_session": "abc"}) == DEFAULT_CAP
    assert request_cap(path, {"__Host-mc_session": "abc"}) == UPLOAD_REQUEST_CAP


def test_small_bodies_need_no_cookie(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _uploads_on(monkeypatch)
    assert _through_middleware("/master/avatar", DEFAULT_CAP, None) == 200


def test_small_posts_and_other_paths_make_no_db_lookup(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Review test gap 3: only a body that would get more than 64 KB costs a session lookup."""
    from app.core import body_limit

    _uploads_on(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(body_limit, "session_alive", lambda db, raw, kind: calls.append(kind))
    cookie = b"mc_session=whatever; admin=whatever"
    assert _through_middleware("/account/telegram/link", 100, cookie) == 200
    assert _through_middleware("/signin", DEFAULT_CAP, cookie) == 200
    assert _through_middleware("/requests/new", 5_000_000, cookie) == 413  # not an upload path
    assert _through_middleware("/master/avatar", 100, None) == 200  # no cookie: small cap only
    assert calls == []
    # An upload path with a session cookie does look the session up (once).
    assert _through_middleware("/master/avatar", 100, cookie) == 200
    assert calls == ["site"]
