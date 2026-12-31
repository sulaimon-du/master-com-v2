"""The public side of an imported (unclaimed) profile (Task 10; spec Part 4, R-015, R-016):
the label, "Позвонить" for signed-in visitors only, and "Удалить мои данные" for anyone."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models import DataRemovalRequest, Job, MasterProfile, User
from app.services import auth, imports
from tests import feed_support as fs
from tests.test_admin_imports import imported

SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-imported-tests"
HTMX = {"HX-Request": "true", "X-CSRF-Token": TOKEN}


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(web: TestClient, db: Session, user: User | None = None) -> User:
    user = user or fs.user(db)
    web.cookies.delete(SITE_COOKIE)
    web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint
    return user


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def calls(db: Session, profile: MasterProfile) -> int:
    db.refresh(profile)
    return profile.call_count


# --- the page ---------------------------------------------------------------------------------


def test_a_guest_sees_the_label_and_no_number(web: TestClient, db: Session) -> None:
    profile = imported(db)
    html = web.get(f"/m/{profile.slug}").text
    assert "Не подтверждено мастером" in html
    assert "Войдите, чтобы увидеть контакты" in html
    assert profile.source_phone is not None
    assert profile.source_phone not in html and profile.source_phone[4:] not in html
    assert "tel:" not in html
    assert f'action="/m/{profile.slug}/call"' not in html
    assert f'href="/m/{profile.slug}/remove-my-data"' in html
    assert "Принимает заказы" not in html


def test_a_signed_in_visitor_gets_the_call_button_but_no_number_yet(
    web: TestClient, db: Session
) -> None:
    profile = imported(db)
    as_user(web, db)
    html = web.get(f"/m/{profile.slug}").text
    assert f'action="/m/{profile.slug}/call"' in html and "Позвонить" in html
    assert profile.source_phone not in html  # type: ignore[operator]
    assert f'href="/m/{profile.slug}/remove-my-data"' in html


def test_no_respond_chat_or_review_entry_points(web: TestClient, db: Session) -> None:
    profile = imported(db)
    as_user(web, db)
    html = web.get(f"/m/{profile.slug}").text.split("<main")[1].split("</main>")[0]
    assert 'id="reviews"' not in html
    assert "/chat" not in html and "/respond" not in html and "/review" not in html
    assert "Отзывы" not in html


def test_a_self_profile_has_no_call_or_removal(web: TestClient, db: Session) -> None:
    _, own = fs.master(db, cities=("dushanbe",))
    html = web.get(f"/m/{own.slug}").text
    assert "/remove-my-data" not in html and "/call" not in html
    as_user(web, db)
    assert web.post(f"/m/{own.slug}/call", data=form()).status_code == 404
    assert web.get(f"/m/{own.slug}/remove-my-data").status_code == 404
    assert web.post(f"/m/{own.slug}/remove-my-data", data=form()).status_code == 404
    assert (
        db.scalars(select(DataRemovalRequest).where(DataRemovalRequest.master_id == own.id)).all()
        == []
    )


# --- "Позвонить" --------------------------------------------------------------------------------


def test_call_reveals_the_number_and_counts_once_a_day_per_user(
    web: TestClient, db: Session
) -> None:
    profile = imported(db)
    phone = profile.source_phone
    as_user(web, db)
    r = web.post(f"/m/{profile.slug}/call", data=form(), headers=HTMX)
    assert r.status_code == 200
    assert f'href="tel:{phone}"' in r.text
    assert "<html" not in r.text  # a fragment
    assert calls(db, profile) == 1
    r = web.post(f"/m/{profile.slug}/call", data=form(), headers=HTMX)
    assert f'href="tel:{phone}"' in r.text  # shown again, not counted again
    assert calls(db, profile) == 1
    as_user(web, db)  # someone else
    web.post(f"/m/{profile.slug}/call", data=form(), headers=HTMX)
    assert calls(db, profile) == 2
    # A day later the first visitor counts again.
    db.execute(text("UPDATE rate_limits SET window_start = window_start - interval '1 day'"))
    web.post(f"/m/{profile.slug}/call", data=form(), headers=HTMX)
    assert calls(db, profile) == 3


def test_reveals_are_capped_per_day(web: TestClient, db: Session) -> None:
    """Audit week 12 A10: one account cannot harvest every scraped phone (R-015)."""
    limit = imports.REVEAL_DAILY_LIMIT
    profiles = [imported(db) for _ in range(limit + 1)]
    user = as_user(web, db)
    for profile in profiles[:limit]:
        r = web.post(f"/m/{profile.slug}/call", data=form(), headers=HTMX)
        assert f'href="tel:{profile.source_phone}"' in r.text
    last = profiles[limit]
    r = web.post(f"/m/{last.slug}/call", data=form(), headers=HTMX)
    assert r.status_code == 200 and "<html" not in r.text  # a fragment HTMX swaps in
    assert last.source_phone not in r.text and 'role="alert"' in r.text
    assert "завтра" in r.text
    assert calls(db, last) == 0
    r = web.post(f"/m/{last.slug}/call", data=form())  # without JS: the page, as a 429
    assert r.status_code == 429 and last.source_phone not in r.text and "завтра" in r.text
    # Someone else is not affected.
    as_user(web, db)
    r = web.post(f"/m/{last.slug}/call", data=form(), headers=HTMX)
    assert f'href="tel:{last.source_phone}"' in r.text
    assert user.id


def test_call_without_js_renders_the_page_with_the_number(web: TestClient, db: Session) -> None:
    profile = imported(db)
    as_user(web, db)
    r = web.post(f"/m/{profile.slug}/call", data=form())
    assert r.status_code == 200
    assert f'href="tel:{profile.source_phone}"' in r.text
    assert "Не подтверждено мастером" in r.text


def test_a_guest_cannot_call(web: TestClient, db: Session) -> None:
    profile = imported(db)
    r = web.post(f"/m/{profile.slug}/call", data=form(), follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/signin?next=")
    assert profile.source_phone not in r.text  # type: ignore[operator]
    assert calls(db, profile) == 0


def test_call_needs_the_csrf_token(web: TestClient, db: Session) -> None:
    profile = imported(db)
    as_user(web, db)
    assert web.post(f"/m/{profile.slug}/call", data={}).status_code == 403
    assert web.post(f"/m/{profile.slug}/call", data={"csrf_token": "x"}).status_code == 403
    assert calls(db, profile) == 0


def test_a_hidden_profile_cannot_be_called(web: TestClient, db: Session) -> None:
    profile = imported(db)
    imports.request_removal(db, profile.slug, ip="198.51.100.9", contact=None, message=None)
    as_user(web, db)
    r = web.post(f"/m/{profile.slug}/call", data=form(), headers=HTMX)
    assert r.status_code == 404
    assert profile.source_phone not in r.text  # type: ignore[operator]


# --- "Удалить мои данные" -------------------------------------------------------------------------


def test_a_guest_files_a_removal_and_the_profile_is_hidden_at_once(
    web: TestClient, db: Session
) -> None:
    profile = imported(db)
    r = web.get(f"/m/{profile.slug}/remove-my-data")
    assert r.status_code == 200
    assert 'name="contact"' in r.text and 'name="message"' in r.text
    assert "Импортный Мастер" in r.text
    assert profile.source_phone not in r.text  # type: ignore[operator]
    r = web.post(
        f"/m/{profile.slug}/remove-my-data",
        data=form(contact="", message="Это я, уберите"),
        follow_redirects=False,
    )
    assert r.status_code == 303
    sent = web.get(r.headers["location"])
    assert sent.status_code == 200 and "Запрос отправлен" in sent.text
    assert web.get(f"/m/{profile.slug}").status_code == 404
    [row] = db.scalars(
        select(DataRemovalRequest).where(DataRemovalRequest.master_id == profile.id)
    ).all()
    assert (row.contact, row.message, row.status) == (None, "Это я, уберите", "pending")
    alerts = db.scalars(select(Job).where(Job.kind == "admin_alert")).all()
    assert [j.payload for j in alerts] == [{"removal_id": row.id}]
    # Hidden now, but a second request still works (merged) and the name is not shown.
    again = web.get(f"/m/{profile.slug}/remove-my-data")
    assert again.status_code == 200 and "Импортный Мастер" not in again.text
    web.post(f"/m/{profile.slug}/remove-my-data", data=form(message="Ещё раз"))
    [merged] = db.scalars(
        select(DataRemovalRequest)
        .where(DataRemovalRequest.master_id == profile.id)
        .execution_options(populate_existing=True)
    ).all()
    assert merged.message is not None and "Ещё раз" in merged.message


def test_past_the_daily_cap_a_removal_waits_and_the_page_says_so(
    web: TestClient, db: Session, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from app.services import moderation

    monkeypatch.setattr(moderation, "AUTO_HIDE_DAILY_CAP", 0)
    profile = imported(db)
    r = web.post(f"/m/{profile.slug}/remove-my-data", data=form(), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/sent?queued=1")
    db.refresh(profile)
    assert profile.hidden_at is None
    assert (
        len(
            db.scalars(
                select(DataRemovalRequest).where(DataRemovalRequest.master_id == profile.id)
            ).all()
        )
        == 1
    )
    sent = web.get(r.headers["location"])
    assert "Администратор проверит" in sent.text and "уже скрыта" not in sent.text


def test_removal_needs_the_csrf_token(web: TestClient, db: Session) -> None:
    profile = imported(db)
    assert web.post(f"/m/{profile.slug}/remove-my-data", data={}).status_code == 403
    assert web.get(f"/m/{profile.slug}").status_code == 200


def test_bad_input_is_answered_in_words(web: TestClient, db: Session) -> None:
    profile = imported(db)
    db.commit()  # a savepoint: the route's rollback after a refusal keeps it
    url = f"/m/{profile.slug}/remove-my-data"
    r = web.post(url, data=form(contact="x" * (imports.REMOVAL_CONTACT_MAX + 1)))
    assert r.status_code == 422 and 'role="alert"' in r.text
    r = web.post(url, data=form(message="я" * (imports.REMOVAL_MESSAGE_MAX + 1)))
    assert r.status_code == 422 and 'role="alert"' in r.text
    assert web.get(f"/m/{profile.slug}").status_code == 200  # nothing filed
    r = web.post(url, data=form(contact="a\x00b"), follow_redirects=False)
    assert r.status_code == 303  # NUL dropped


def test_removals_are_limited_per_address(
    web: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imports, "REMOVAL_DAILY_LIMIT", 1)
    first, second = imported(db), imported(db)
    db.commit()  # a savepoint, see above
    r = web.post(f"/m/{first.slug}/remove-my-data", data=form(), follow_redirects=True)
    assert r.status_code == 200
    r = web.post(f"/m/{second.slug}/remove-my-data", data=form(message="тест"))
    assert r.status_code == 429
    assert 'role="alert"' in r.text and "тест" in r.text
    assert web.get(f"/m/{second.slug}").status_code == 200


def test_unknown_slug_is_404(web: TestClient) -> None:
    assert web.get("/m/no-such-master/remove-my-data").status_code == 404
    assert web.post("/m/no-such-master/remove-my-data", data=form()).status_code == 404


def test_the_removal_pages_stay_out_of_search(web: TestClient, db: Session) -> None:
    profile = imported(db)
    r = web.get(f"/m/{profile.slug}/remove-my-data")
    assert '<meta name="robots" content="noindex, nofollow">' in r.text
    assert r.headers["X-Robots-Tag"] == "noindex, nofollow"
    sent = web.get(f"/m/{profile.slug}/remove-my-data/sent")
    assert sent.headers["X-Robots-Tag"] == "noindex, nofollow"
