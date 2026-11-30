"""Review pages: the form on the client's request, the reviews and replies on the profile
(spec Part 2, PRODUCT_RULES C6/C8). The app runs on the rolled-back test session."""

import re
from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.time import utcnow
from app.models import JobRequest, MasterProfile, Review, User
from app.schemas.requests import ResponseInput
from app.services import auth, jobs, reviews
from app.services import requests as request_svc
from app.services import responses as response_svc
from tests import feed_support as fs

SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-review-tests"
PHONE = "+992901234567"
TEXT = "Всё сделал быстро и аккуратно, рекомендую."


@pytest.fixture
def web(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(web: TestClient, db: Session, user: User | None) -> None:
    web.cookies.delete(SITE_COOKIE)
    if user is not None:
        web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def completed(
    db: Session, *, name: str = "Фарида Каримова"
) -> tuple[User, JobRequest, User, MasterProfile]:
    town = fs.city_without_districts(db)
    client = fs.user(db, name=name)
    request = fs.post(db, client, city_id=town.id)
    owner, profile = fs.master(db, city_ids=(town.id,))
    response = response_svc.respond(db, owner, request.id, ResponseInput(message="Готов"))
    request_svc.choose_master(db, client, request.id, response.id, PHONE)
    request_svc.complete_request(db, client, request.id)
    return client, request, owner, profile


def reviewed(db: Session, rating: int = 5) -> tuple[User, JobRequest, User, MasterProfile, Review]:
    client, request, owner, profile = completed(db)
    review = reviews.create_review(db, client, request.id, rating, TEXT)
    db.flush()
    return client, request, owner, profile, review


def rurl(request: JobRequest) -> str:
    return f"/requests/{request.id}"


# --- the client's request page ----------------------------------------------------------------


def test_the_form_is_for_the_client_of_a_completed_request_only(
    web: TestClient, db: Session
) -> None:
    client, request, owner, _ = completed(db)
    as_user(web, db, client)
    page = web.get(rurl(request))
    assert f'action="/requests/{request.id}/review"' in page.text
    assert 'name="rating"' in page.text and 'name="text"' in page.text
    # The master sees their own view, never the form.
    as_user(web, db, owner)
    assert f"/requests/{request.id}/review" not in web.get(rurl(request)).text
    # A request that is not completed has no form.
    town = fs.city_without_districts(db)
    open_request = fs.post(db, client, city_id=town.id)
    as_user(web, db, client)
    assert "/review" not in web.get(rurl(open_request)).text


def test_create_a_review(web: TestClient, db: Session) -> None:
    client, request, _, profile = completed(db)
    as_user(web, db, client)
    resp = web.post(
        f"{rurl(request)}/review", data=form(rating="4", text=TEXT), follow_redirects=False
    )
    assert resp.status_code == 303 and resp.headers["location"].endswith("?done=reviewed")
    row = db.scalars(select(Review).where(Review.request_id == request.id)).one()
    assert (row.rating, row.text, row.master_id) == (4, TEXT, profile.id)
    page = web.get(rurl(request))
    assert f'action="/requests/{request.id}/review/edit"' in page.text  # now it is editable
    assert f'action="/requests/{request.id}/review"' not in page.text


@pytest.mark.parametrize(
    ("data", "status", "key"),
    [
        ({"rating": "", "text": TEXT}, 422, "Выберите оценку"),
        ({"rating": "9", "text": TEXT}, 422, "Выберите оценку"),
        ({"rating": "abc", "text": TEXT}, 422, "Выберите оценку"),
        ({"rating": "5", "text": "коротко"}, 422, "не короче"),
        ({"rating": "5", "text": "x" * 2001}, 422, "не короче"),
    ],
)
def test_bad_input_is_a_friendly_422_that_keeps_the_text(
    web: TestClient, db: Session, data: dict[str, str], status: int, key: str
) -> None:
    client, request, _, _ = completed(db)
    as_user(web, db, client)
    resp = web.post(f"{rurl(request)}/review", data=form(**data))
    assert resp.status_code == status and key in resp.text
    assert db.scalars(select(Review).where(Review.request_id == request.id)).first() is None
    if data["text"] == "коротко":
        assert "коротко" in resp.text


def test_a_second_review_is_a_friendly_409(web: TestClient, db: Session) -> None:
    client, request, _, _, _ = reviewed(db)
    as_user(web, db, client)
    resp = web.post(f"{rurl(request)}/review", data=form(rating="1", text=TEXT + " Ещё раз."))
    assert resp.status_code == 409 and "уже оставили" in resp.text
    assert db.scalars(select(Review).where(Review.request_id == request.id)).all().__len__() == 1


def test_a_request_not_completed_is_a_409(web: TestClient, db: Session) -> None:
    client = fs.user(db)
    request = fs.post(db, client, city_id=fs.city_without_districts(db).id)
    as_user(web, db, client)
    resp = web.post(f"{rurl(request)}/review", data=form(rating="5", text=TEXT))
    assert resp.status_code == 409


def test_someone_else_cannot_review_another_clients_request(web: TestClient, db: Session) -> None:
    _, request, owner, _ = completed(db)
    for stranger in (fs.user(db, name="Чужой"), owner):
        as_user(web, db, stranger)
        resp = web.post(f"{rurl(request)}/review", data=form(rating="5", text=TEXT))
        assert resp.status_code == 404
    assert db.scalars(select(Review).where(Review.request_id == request.id)).first() is None


def test_edit_the_review_within_the_window(web: TestClient, db: Session) -> None:
    client, request, _, profile, review = reviewed(db, rating=5)
    as_user(web, db, client)
    new_text = "Передумала: мастер опоздал на час, но работу сделал."
    resp = web.post(
        f"{rurl(request)}/review/edit",
        data=form(rating="3", text=new_text),
        follow_redirects=False,
    )
    assert resp.status_code == 303 and resp.headers["location"].endswith("?done=review_saved")
    db.refresh(review)
    assert (review.rating, review.text) == (3, new_text)
    db.refresh(profile)
    assert str(profile.rating_avg) == "3.00"


def test_edit_after_14_days_is_refused_and_the_form_is_gone(web: TestClient, db: Session) -> None:
    client, request, _, _, review = reviewed(db)
    review.created_at = utcnow() - timedelta(days=15)
    db.flush()
    as_user(web, db, client)
    page = web.get(rurl(request))
    assert "/review/edit" not in page.text and TEXT in page.text
    resp = web.post(f"{rurl(request)}/review/edit", data=form(rating="1", text=TEXT + "!"))
    assert resp.status_code == 409 and "срок" in resp.text.lower()
    db.refresh(review)
    assert review.rating == 5


def test_edit_validation_is_422_with_the_typed_text(web: TestClient, db: Session) -> None:
    client, request, _, _, review = reviewed(db)
    as_user(web, db, client)
    resp = web.post(f"{rurl(request)}/review/edit", data=form(rating="3", text="мало"))
    assert resp.status_code == 422 and "не короче" in resp.text and "мало" in resp.text
    db.refresh(review)
    assert review.text == TEXT


def test_someone_else_cannot_edit_a_review(web: TestClient, db: Session) -> None:
    _, request, owner, _, review = reviewed(db)
    for stranger in (fs.user(db, name="Чужой"), owner):
        as_user(web, db, stranger)
        resp = web.post(f"{rurl(request)}/review/edit", data=form(rating="1", text=TEXT + "!!"))
        assert resp.status_code == 404
    db.refresh(review)
    assert review.rating == 5


def test_a_hidden_review_tells_the_author_and_cannot_be_edited(
    web: TestClient, db: Session
) -> None:
    client, request, _, _, review = reviewed(db)
    review.hidden_at = utcnow()
    db.flush()
    as_user(web, db, client)
    page = web.get(rurl(request))
    assert "скрыл" in page.text and "/review/edit" not in page.text
    resp = web.post(f"{rurl(request)}/review/edit", data=form(rating="1", text=TEXT + "!!"))
    assert resp.status_code == 409


def test_blocked_or_signed_out_clients(web: TestClient, db: Session) -> None:
    client, request, _, _ = completed(db)
    as_user(web, db, None)
    for path in ("review", "review/edit"):
        resp = web.post(f"{rurl(request)}/{path}", data=form(rating="5", text=TEXT))
        assert resp.status_code == 303 and resp.headers["location"].startswith("/signin")
    as_user(web, db, client)
    client.blocked_at = utcnow()
    db.flush()
    resp = web.post(f"{rurl(request)}/review", data=form(rating="5", text=TEXT))
    assert resp.status_code in (303, 404)
    assert db.scalars(select(Review).where(Review.request_id == request.id)).first() is None


@pytest.mark.parametrize("path", ["review", "review/edit"])
def test_review_posts_need_csrf(web: TestClient, db: Session, path: str) -> None:
    client, request, _, _ = completed(db)
    as_user(web, db, client)
    resp = web.post(f"{rurl(request)}/{path}", data={"rating": "5", "text": TEXT})
    assert resp.status_code == 403
    web.cookies.set(CSRF_COOKIE, "other")
    resp = web.post(f"{rurl(request)}/{path}", data=form(rating="5", text=TEXT))
    assert resp.status_code == 403


# --- the profile ------------------------------------------------------------------------------


def test_profile_shows_reviews_to_a_guest_without_any_forms(web: TestClient, db: Session) -> None:
    client, _, _, profile, review = reviewed(db, rating=4)
    review.master_reply = "Спасибо за добрые слова!"
    review.master_replied_at = utcnow()
    db.flush()
    as_user(web, db, None)
    page = web.get(f"/m/{profile.slug}")
    body = page.text
    assert page.status_code == 200
    assert TEXT in body and "Фарида" in body and "Каримова" not in body
    assert "Спасибо за добрые слова!" in body
    assert "<form" not in body.split('id="reviews"', 1)[1].split("</section>", 1)[0]
    assert "/report/review" not in body  # a guest has no report link
    assert client.email not in body


def test_profile_summary_and_pagination(web: TestClient, db: Session) -> None:
    _owner, profile = fs.master(db, city_ids=(fs.city_without_districts(db).id,))
    for number in range(12):
        author = fs.user(db, name=f"Автор{number:02d} Фамилия")
        town = fs.city_without_districts(db)
        request = fs.post(db, author, city_id=town.id)
        db.add(
            Review(
                request_id=request.id,
                master_id=profile.id,
                author_id=author.id,
                rating=5 if number % 2 else 3,
                text=f"Отзыв номер {number:02d}, всё хорошо.",
                created_at=utcnow() - timedelta(hours=12 - number),
            )
        )
    db.flush()
    reviews.recompute(db, profile.id)
    as_user(web, db, None)
    first = web.get(f"/m/{profile.slug}").text
    assert "Отзыв номер 11" in first and "Отзыв номер 02" in first
    assert "Отзыв номер 01" not in first  # 10 per page, newest first
    assert first.index("Отзыв номер 11") < first.index("Отзыв номер 10")
    assert "4,0" in first
    second = web.get(f"/m/{profile.slug}?page=2").text
    assert "Отзыв номер 01" in second and "Отзыв номер 11" not in second
    assert web.get(f"/m/{profile.slug}?page=999").status_code == 200  # clamped
    assert web.get(f"/m/{profile.slug}?page=junk").status_code == 200


def test_a_deleted_author_is_labelled_and_a_hidden_review_is_not_shown(
    web: TestClient, db: Session
) -> None:
    client, _, _, profile, review = reviewed(db)
    client.deleted_at = utcnow()
    db.flush()
    as_user(web, db, None)
    page = web.get(f"/m/{profile.slug}").text
    assert "Удалённый пользователь" in page and "Фарида" not in page
    review.hidden_at = utcnow()
    db.flush()
    reviews.recompute(db, profile.id)
    page = web.get(f"/m/{profile.slug}").text
    assert TEXT not in page


def test_review_markup_leaks_no_contacts(web: TestClient, db: Session) -> None:
    client, _, _, profile, _ = reviewed(db)
    client.phone = "+992900000001"
    db.flush()
    as_user(web, db, None)
    block = web.get(f"/m/{profile.slug}").text.split('id="reviews"', 1)[1]
    block = block.split("<footer", 1)[0]  # the footer shows the support email
    assert client.email not in block and "+992900000001" not in block
    assert "@" not in re.sub(r"<[^>]*>", "", block).replace("@click", "")


def test_review_text_is_escaped(web: TestClient, db: Session) -> None:
    client, request, _, profile = completed(db)
    evil = "<script>alert(1)</script> и ещё немного текста"
    reviews.create_review(db, client, request.id, 5, evil)
    as_user(web, db, None)
    page = web.get(f"/m/{profile.slug}").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page


def test_a_hidden_profile_shows_no_reviews(web: TestClient, db: Session) -> None:
    _, _, _, profile, _ = reviewed(db)
    profile.hidden_at = utcnow()
    db.flush()
    as_user(web, db, None)
    page = web.get(f"/m/{profile.slug}")
    assert page.status_code == 404 and TEXT not in page.text


def test_report_link_for_others_but_not_the_author(web: TestClient, db: Session) -> None:
    client, _, owner, profile, review = reviewed(db)
    link = f'href="/report/review/{review.id}"'
    for who, expected in ((client, False), (owner, True), (fs.user(db, name="Сосед"), True)):
        as_user(web, db, who)
        assert (link in web.get(f"/m/{profile.slug}").text) is expected


# --- the master's reply -----------------------------------------------------------------------


def test_the_owner_sees_the_reply_form_others_do_not(web: TestClient, db: Session) -> None:
    client, _, owner, profile, review = reviewed(db)
    action = f'action="/reviews/{review.id}/reply"'
    as_user(web, db, owner)
    assert action in web.get(f"/m/{profile.slug}").text
    for other in (client, None):
        as_user(web, db, other)
        assert action not in web.get(f"/m/{profile.slug}").text


def test_reply_then_fix_it_within_24_hours(web: TestClient, db: Session) -> None:
    _, _, owner, profile, review = reviewed(db)
    as_user(web, db, owner)
    resp = web.post(
        f"/reviews/{review.id}/reply", data=form(text="Спасибо вам!"), follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/m/{profile.slug}")
    assert f"#review-{review.id}" in resp.headers["location"]
    db.refresh(review)
    assert review.master_reply == "Спасибо вам!"
    page = web.get(f"/m/{profile.slug}").text
    assert f'action="/reviews/{review.id}/reply/edit"' in page
    assert f'action="/reviews/{review.id}/reply"' not in page
    resp = web.post(f"/reviews/{review.id}/reply/edit", data=form(text="Спасибо вам огромное!"))
    assert resp.status_code == 303
    db.refresh(review)
    assert review.master_reply == "Спасибо вам огромное!"


def test_reply_twice_and_late_edit_are_friendly(web: TestClient, db: Session) -> None:
    _, _, owner, profile, review = reviewed(db)
    as_user(web, db, owner)
    assert web.post(f"/reviews/{review.id}/reply", data=form(text="Раз")).status_code == 303
    again = web.post(f"/reviews/{review.id}/reply", data=form(text="Два"))
    assert again.status_code == 409 and "уже ответили" in again.text
    review.master_replied_at = utcnow() - timedelta(hours=25)
    db.commit()  # a savepoint: the refused attempt rolls back to here
    late = web.post(f"/reviews/{review.id}/reply/edit", data=form(text="Три"))
    assert late.status_code == 409 and "в течение 24 часов" in late.text
    assert 'role="alert"' in late.text
    db.refresh(review)
    assert review.master_reply == "Раз"
    assert f'action="/reviews/{review.id}/reply/edit"' not in web.get(f"/m/{profile.slug}").text


def test_empty_or_long_reply_is_422_and_keeps_the_text(web: TestClient, db: Session) -> None:
    _, _, owner, _, review = reviewed(db)
    as_user(web, db, owner)
    assert web.post(f"/reviews/{review.id}/reply", data=form(text="  ")).status_code == 422
    long = web.post(f"/reviews/{review.id}/reply", data=form(text="я" * 1001))
    assert long.status_code == 422 and "не длиннее" in long.text
    db.refresh(review)
    assert review.master_reply is None


def test_someone_else_cannot_reply(web: TestClient, db: Session) -> None:
    client, _, _, _, review = reviewed(db)
    _, other_master = fs.master(db, city_ids=(fs.city_without_districts(db).id,))
    other_owner = db.get(User, other_master.user_id)
    for stranger in (client, other_owner, fs.user(db, name="Сосед")):
        as_user(web, db, stranger)
        for path in ("reply", "reply/edit"):
            resp = web.post(f"/reviews/{review.id}/{path}", data=form(text="Я мастер"))
            assert resp.status_code == 404
    as_user(web, db, None)
    resp = web.post(f"/reviews/{review.id}/reply", data=form(text="Я гость"))
    assert resp.status_code == 303 and resp.headers["location"].startswith("/signin")
    db.refresh(review)
    assert review.master_reply is None


def test_reply_to_a_hidden_review_is_refused(web: TestClient, db: Session) -> None:
    _, _, owner, _, review = reviewed(db)
    review.hidden_at = utcnow()
    db.flush()
    as_user(web, db, owner)
    resp = web.post(f"/reviews/{review.id}/reply", data=form(text="Ответ"))
    assert resp.status_code in (404, 409)
    db.refresh(review)
    assert review.master_reply is None


@pytest.mark.parametrize("path", ["reply", "reply/edit"])
def test_reply_posts_need_csrf(web: TestClient, db: Session, path: str) -> None:
    _, _, owner, _, review = reviewed(db)
    as_user(web, db, owner)
    resp = web.post(f"/reviews/{review.id}/{path}", data={"text": "Ответ"})
    assert resp.status_code == 403
    resp = web.post("/reviews/2000000000/reply", data=form(text="Ответ"))
    assert resp.status_code == 404


def test_a_stale_reply_to_a_review_hidden_meanwhile_says_why(web: TestClient, db: Session) -> None:
    _, _, owner, _, review = reviewed(db)
    as_user(web, db, owner)
    review.hidden_at = utcnow()
    db.commit()
    resp = web.post(f"/reviews/{review.id}/reply", data=form(text="Ответ"))
    assert resp.status_code == 409
    assert resp.text.count('role="alert"') == 1 and "Сейчас оставить или изменить" in resp.text


def test_a_stale_first_reply_when_one_exists_shows_the_message(
    web: TestClient, db: Session
) -> None:
    _, _, owner, _, review = reviewed(db)
    as_user(web, db, owner)
    review.master_reply = "Уже есть"
    review.master_replied_at = utcnow() - timedelta(hours=30)  # no edit form either
    db.commit()
    resp = web.post(f"/reviews/{review.id}/reply", data=form(text="Ещё"))
    assert resp.status_code == 409 and "уже ответили" in resp.text
    assert resp.text.count('role="alert"') == 1


def test_a_refused_review_on_an_unfinished_request_shows_the_message(
    web: TestClient, db: Session
) -> None:
    client = fs.user(db)
    request = fs.post(db, client, city_id=fs.city_without_districts(db).id)
    as_user(web, db, client)
    resp = web.post(f"{rurl(request)}/review", data=form(rating="5", text=TEXT))
    assert resp.status_code == 409 and 'role="alert"' in resp.text
    assert "Сейчас оставить или изменить" in resp.text
