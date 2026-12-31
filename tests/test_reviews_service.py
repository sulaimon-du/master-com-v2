"""Reviews, master replies and the rating (spec Part 2, PRODUCT_RULES C6, R-018 formula).

Runs on the rolled-back `db` session, except the two-sessions test, which commits and cleans up.
"""

import threading
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.models import JobRequest, JobResponse, MasterProfile, MasterSearch, Review, User
from app.schemas.requests import ResponseInput
from app.services import jobs, moderation, reviews, search
from app.services import requests as request_svc
from app.services import responses as response_svc
from app.services.reviews import ReviewError
from tests import feed_support as fs

PHONE = "+992901234567"
TEXT = "Всё сделал быстро и аккуратно, рекомендую."


@pytest.fixture(autouse=True)
def _alone(db: Session) -> None:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)


@pytest.fixture(autouse=True)
def queued(monkeypatch) -> list[tuple]:  # type: ignore[no-untyped-def]
    calls: list[tuple] = []

    def record(db, kind, payload, *, dedupe_key=None, run_at=None):  # type: ignore[no-untyped-def]
        calls.append((kind, payload, dedupe_key, run_at))

    monkeypatch.setattr(jobs, "enqueue", record)
    return calls


def _code(fn, *args, **kw) -> str:  # type: ignore[no-untyped-def]
    with pytest.raises(ReviewError) as exc:
        fn(*args, **kw)
    return exc.value.code


def _master(db: Session) -> tuple[User, MasterProfile]:
    """A visible master who works in the town every test request is posted in."""
    return fs.master(db, city_ids=(fs.city_without_districts(db).id,))


def _chosen(
    db: Session, profile_owner: tuple[User, MasterProfile] | None = None, *, name: str = "Фарида"
) -> tuple[User, JobRequest, User, MasterProfile]:
    """A client's request with a chosen master (not completed yet)."""
    town = fs.city_without_districts(db)
    client = fs.user(db, name=name)
    request = fs.post(db, client, city_id=town.id)
    owner, profile = profile_owner or _master(db)
    response = response_svc.respond(db, owner, request.id, ResponseInput(message="Готов"))
    request_svc.choose_master(db, client, request.id, response.id, PHONE)
    return client, request, owner, profile


def _completed(
    db: Session, profile_owner: tuple[User, MasterProfile] | None = None, *, name: str = "Фарида"
) -> tuple[User, JobRequest, User, MasterProfile]:
    client, request, owner, profile = _chosen(db, profile_owner, name=name)
    request_svc.complete_request(db, client, request.id)
    return client, request, owner, profile


def _reviewed(db: Session, rating: int = 5) -> tuple[User, Review, User, MasterProfile]:
    client, request, owner, profile = _completed(db)
    review = reviews.create_review(db, client, request.id, rating, TEXT)
    return client, review, owner, profile


def _admin(db: Session) -> User:
    row = fs.user(db, name="Админ")
    row.is_admin = True
    db.flush()
    return row


# --- who may review ---------------------------------------------------------------------------


def test_client_of_a_completed_request_reviews(db: Session) -> None:
    client, request, _, profile = _completed(db)
    review = reviews.create_review(db, client, request.id, 4, f"  {TEXT}  ")
    assert (review.master_id, review.author_id, review.rating) == (profile.id, client.id, 4)
    assert review.text == TEXT
    assert review.master_reply is None and review.hidden_at is None


@pytest.mark.parametrize("status", ["open", "master_chosen", "closed", "cancelled"])
def test_only_a_completed_request_can_be_reviewed(db: Session, status: str) -> None:
    if status == "open":
        town = fs.city_without_districts(db)
        client = fs.user(db)
        request = fs.post(db, client, city_id=town.id)
    else:
        client, request, _, _ = _chosen(db)
        if status != "master_chosen":
            request_svc.close_request(db, client, request.id, status)  # type: ignore[arg-type]
    assert _code(reviews.create_review, db, client, request.id, 5, TEXT) == "state"


def test_someone_else_cannot_review(db: Session) -> None:
    _, request, owner, _ = _completed(db)
    assert _code(reviews.create_review, db, fs.user(db), request.id, 5, TEXT) == "not_found"
    # Not even the master of the request.
    assert _code(reviews.create_review, db, owner, request.id, 5, TEXT) == "not_found"
    assert _code(reviews.create_review, db, fs.user(db), 10**9, 5, TEXT) == "not_found"


@pytest.mark.parametrize("why", ["blocked", "deleted"])
def test_inactive_author_cannot_review(db: Session, why: str) -> None:
    client, request, _, _ = _completed(db)
    setattr(client, f"{why}_at", utcnow())
    assert _code(reviews.create_review, db, client, request.id, 5, TEXT) == "inactive"


def test_one_review_per_request(db: Session) -> None:
    client, request, _, _ = _completed(db)
    reviews.create_review(db, client, request.id, 5, TEXT)
    assert _code(reviews.create_review, db, client, request.id, 3, TEXT) == "exists"


@pytest.mark.parametrize("rating", [0, 6, -1, True])
def test_rating_is_one_to_five(db: Session, rating: int) -> None:
    client, request, _, _ = _completed(db)
    assert _code(reviews.create_review, db, client, request.id, rating, TEXT) == "rating"


@pytest.mark.parametrize("body", ["", "   ", "коротко", "x" * 2001, "десять\x00букв!"])
def test_text_is_10_to_2000(db: Session, body: str) -> None:
    client, request, _, _ = _completed(db)
    assert _code(reviews.create_review, db, client, request.id, 5, body) == "text"


def test_text_bounds_are_inclusive(db: Session) -> None:
    client, request, _, _ = _completed(db)
    assert reviews.create_review(db, client, request.id, 5, "x" * 10).text == "x" * 10
    client, request, _, _ = _completed(db)
    assert len(reviews.create_review(db, client, request.id, 5, "x" * 2000).text) == 2000


def test_double_review_from_two_sessions_makes_one_row(migrated_engine, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    factory = get_sessionmaker()
    with factory() as s:
        client, request, owner, profile = _completed(s)
        s.commit()
        client_id, request_id, owner_id, master_id = client.id, request.id, owner.id, profile.id
    barrier = threading.Barrier(2)
    results: list[str] = []

    def review() -> None:
        with factory() as s:
            user = s.get(User, client_id)
            barrier.wait()
            try:
                reviews.create_review(s, user, request_id, 5, TEXT)
                s.commit()
                results.append("ok")
            except ReviewError as exc:
                s.rollback()
                results.append(exc.code)

    try:
        threads = [threading.Thread(target=review) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert sorted(results) == ["exists", "ok"]
        with factory() as s:
            rows = s.scalars(select(Review).where(Review.request_id == request_id)).all()
            assert len(rows) == 1
            assert s.get(MasterProfile, master_id).reviews_count == 1
    finally:
        with factory() as s:
            s.execute(delete(Review).where(Review.request_id == request_id))
            s.execute(delete(JobResponse).where(JobResponse.request_id == request_id))
            s.execute(delete(JobRequest).where(JobRequest.id == request_id))
            s.execute(delete(MasterProfile).where(MasterProfile.id == master_id))
            s.execute(delete(User).where(User.id.in_([owner_id, client_id])))
            s.commit()


def test_review_of_a_blocked_master_is_still_allowed(db: Session) -> None:
    """The client did get the job done: their review stays theirs to give (the profile is
    hidden anyway while the master is blocked, so nobody sees it until unblocked)."""
    client, request, owner, _ = _completed(db)
    owner.blocked_at = utcnow()
    assert reviews.create_review(db, client, request.id, 2, TEXT).rating == 2


def test_crlf_counts_as_one_character_and_is_stored_as_lf(db: Session) -> None:
    client, request, _, _ = _completed(db)
    # 2003 characters as sent; 2000 once line ends are LF and the trailing one is stripped.
    body = "x" * 999 + "\r\n" + "x" * 1000 + "\r\n"
    review = reviews.create_review(db, client, request.id, 5, body)
    assert review.text == "x" * 999 + "\n" + "x" * 1000
    assert len(review.text) == 2000


@pytest.mark.parametrize("bad", ["\x01", "\x07", "\x08", "\x0b", "\x0c", "\x0e", "\x1b", "\x1f"])
def test_control_characters_are_refused(db: Session, bad: str) -> None:
    client, request, _, _ = _completed(db)
    assert _code(reviews.create_review, db, client, request.id, 5, f"{TEXT}{bad}") == "text"
    review = reviews.create_review(db, client, request.id, 5, TEXT)
    assert _code(reviews.edit_review, db, client, review.id, 5, f"Ещё {bad} текст отзыва") == "text"


def test_tab_and_newline_are_kept(db: Session) -> None:
    client, request, _, _ = _completed(db)
    body = "Первая строка\n\tвторая строка"
    assert reviews.create_review(db, client, request.id, 5, body).text == body


@pytest.mark.parametrize("body", ["\u200b" * 12, "\ufeff \u2060" * 5, "\u200c\u200d" * 6])
def test_zero_width_only_text_is_refused(db: Session, body: str) -> None:
    client, request, _, _ = _completed(db)
    assert _code(reviews.create_review, db, client, request.id, 5, body) == "text"


def test_reply_text_is_normalised_too(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    assert _code(reviews.reply, db, owner, review.id, "\u200b\ufeff") == "text"
    assert _code(reviews.reply, db, owner, review.id, "Спасибо\x07") == "text"
    assert reviews.reply(db, owner, review.id, "Спасибо!\r\nЖдём снова").master_reply == (
        "Спасибо!\nЖдём снова"
    )


# --- editing ----------------------------------------------------------------------------------


def _at(monkeypatch, when) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(reviews, "utcnow", lambda: when)


def test_author_edits_within_14_days(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    client, review, _, profile = _reviewed(db, 5)
    _at(monkeypatch, review.created_at + timedelta(days=14))
    edited = reviews.edit_review(
        db, client, review.id, 3, "  Потом потекло, пришлось звать снова. "
    )
    assert (edited.rating, edited.text) == (3, "Потом потекло, пришлось звать снова.")
    assert profile.rating_avg == Decimal("3.00")


def test_edit_after_14_days_is_too_late(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    client, review, _, _ = _reviewed(db)
    _at(monkeypatch, review.created_at + timedelta(days=14, microseconds=1))
    assert _code(reviews.edit_review, db, client, review.id, 3, TEXT) == "too_late"
    assert review.rating == 5


def test_someone_else_cannot_edit(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    assert _code(reviews.edit_review, db, fs.user(db), review.id, 1, TEXT) == "not_found"
    assert _code(reviews.edit_review, db, owner, review.id, 1, TEXT) == "not_found"
    assert _code(reviews.edit_review, db, fs.user(db), 10**9, 1, TEXT) == "not_found"


def test_blocked_author_cannot_edit(db: Session) -> None:
    client, review, _, _ = _reviewed(db)
    client.blocked_at = utcnow()
    assert _code(reviews.edit_review, db, client, review.id, 1, TEXT) == "inactive"


def test_edit_checks_rating_and_text(db: Session) -> None:
    client, review, _, _ = _reviewed(db)
    assert _code(reviews.edit_review, db, client, review.id, 9, TEXT) == "rating"
    assert _code(reviews.edit_review, db, client, review.id, 4, "мало") == "text"


def test_hidden_review_cannot_be_edited(db: Session) -> None:
    client, review, _, _ = _reviewed(db)
    moderation.hide_review(db, _admin(db), review.id)
    assert _code(reviews.edit_review, db, client, review.id, 1, TEXT) == "state"


# --- master reply -----------------------------------------------------------------------------

REPLY = "Спасибо за отзыв!"


def test_master_replies_once(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    replied = reviews.reply(db, owner, review.id, f"  {REPLY} ")
    assert replied.master_reply == REPLY and replied.master_replied_at is not None
    assert _code(reviews.reply, db, owner, review.id, "Ещё раз") == "exists"


@pytest.mark.parametrize("body", ["", "   ", "x" * 1001, "a\x00b"])
def test_reply_text_is_1_to_1000(db: Session, body: str) -> None:
    _, review, owner, _ = _reviewed(db)
    assert _code(reviews.reply, db, owner, review.id, body) == "text"
    assert reviews.reply(db, owner, review.id, "x" * 1000).master_reply == "x" * 1000


def test_only_the_reviewed_master_replies(db: Session) -> None:
    client, review, _, _ = _reviewed(db)
    other_owner, _ = _master(db)
    assert _code(reviews.reply, db, other_owner, review.id, REPLY) == "not_found"
    assert _code(reviews.reply, db, client, review.id, REPLY) == "not_found"
    assert _code(reviews.reply, db, fs.user(db), review.id, REPLY) == "not_found"


def test_blocked_master_cannot_reply(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    owner.blocked_at = utcnow()
    assert _code(reviews.reply, db, owner, review.id, REPLY) == "inactive"


def test_no_reply_to_a_hidden_review(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    moderation.hide_review(db, _admin(db), review.id)
    assert _code(reviews.reply, db, owner, review.id, REPLY) == "state"


def test_reply_editable_for_24_hours(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _, review, owner, _ = _reviewed(db)
    reviews.reply(db, owner, review.id, REPLY)
    replied_at = review.master_replied_at
    _at(monkeypatch, replied_at + timedelta(hours=24))
    assert reviews.edit_reply(db, owner, review.id, " Исправил опечатку ").master_reply == (
        "Исправил опечатку"
    )
    assert review.master_replied_at == replied_at  # the 24 h clock does not restart
    _at(monkeypatch, replied_at + timedelta(hours=24, microseconds=1))
    assert _code(reviews.edit_reply, db, owner, review.id, "Переписал историю") == "too_late"
    assert review.master_reply == "Исправил опечатку"


def test_edit_reply_needs_a_reply_and_the_right_master(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    assert _code(reviews.edit_reply, db, owner, review.id, REPLY) == "state"
    reviews.reply(db, owner, review.id, REPLY)
    other_owner, _ = _master(db)
    assert _code(reviews.edit_reply, db, other_owner, review.id, "Чужой") == "not_found"
    assert _code(reviews.edit_reply, db, owner, review.id, "") == "text"
    owner.blocked_at = utcnow()
    assert _code(reviews.edit_reply, db, owner, review.id, "Ок") == "inactive"


@pytest.mark.parametrize("why", ["blocked", "deleted"])
def test_inactive_master_cannot_edit_the_reply(db: Session, why: str) -> None:
    _, review, owner, _ = _reviewed(db)
    reviews.reply(db, owner, review.id, REPLY)
    setattr(owner, f"{why}_at", utcnow())
    assert _code(reviews.edit_reply, db, owner, review.id, "Исправил") == "inactive"
    assert review.master_reply == REPLY


def test_reply_to_a_hidden_review_is_state(db: Session) -> None:
    _, review, owner, _ = _reviewed(db)
    moderation.hide_review(db, _admin(db), review.id)
    assert _code(reviews.reply, db, owner, review.id, REPLY) == "state"
    assert review.master_reply is None


def test_user_without_a_master_profile_cannot_reply(db: Session) -> None:
    _, review, _, _ = _reviewed(db)
    nobody = fs.user(db)
    assert _code(reviews.reply, db, nobody, review.id, REPLY) == "not_found"
    assert _code(reviews.edit_reply, db, nobody, review.id, REPLY) == "not_found"


# --- the rating -------------------------------------------------------------------------------


def _bare_reviews(db: Session, profile: MasterProfile, ratings: list[int]) -> None:
    """Reviews written straight to the table (recompute only reads them), then a recompute."""
    town = fs.city_without_districts(db)
    for rating in ratings:
        request = fs.post(db, city_id=town.id)
        db.add(
            Review(
                request_id=request.id,
                master_id=profile.id,
                author_id=request.client_id,
                rating=rating,
                text=TEXT,
            )
        )
    db.flush()
    reviews.recompute(db, profile.id)


def _search_score(db: Session, profile: MasterProfile) -> Decimal | None:
    return db.scalar(select(MasterSearch.rating_score).where(MasterSearch.master_id == profile.id))


def test_no_reviews_means_no_rating(db: Session) -> None:
    _, profile = _master(db)
    reviews.recompute(db, profile.id)
    assert (profile.reviews_count, profile.rating_avg, profile.rating_score) == (0, None, None)
    assert _search_score(db, profile) is None


@pytest.mark.parametrize(
    ("ratings", "avg", "score"),
    [
        ([5], "5.00", "4.167"),  # (20 + 5) / 6
        ([1], "1.00", "3.500"),  # (20 + 1) / 6
        ([5, 4], "4.50", "4.143"),  # 29 / 7
        ([5, 4, 4], "4.33", "4.125"),  # 33 / 8
        ([5] * 32 + [4] * 8, "4.80", "4.711"),  # 4.8 x 40: 212 / 45
    ],
)
def test_rating_formula(db: Session, ratings: list[int], avg: str, score: str) -> None:
    _, profile = _master(db)
    _bare_reviews(db, profile, ratings)
    assert profile.reviews_count == len(ratings)
    assert profile.rating_avg == Decimal(avg)
    assert profile.rating_score == Decimal(score)
    assert _search_score(db, profile) == Decimal(score)


def test_newcomer_with_one_five_ranks_below_a_veteran(db: Session) -> None:
    _, newcomer = _master(db)
    _, veteran = _master(db)
    _bare_reviews(db, newcomer, [5])
    _bare_reviews(db, veteran, [5] * 32 + [4] * 8)
    assert newcomer.rating_score < veteran.rating_score
    query, _ = search.parse_query({"sort": "rating"})
    slugs = [m.slug for m in search.search(db, query, lang="ru").items]
    assert slugs.index(veteran.slug) < slugs.index(newcomer.slug)


def test_create_and_edit_recompute_at_once(db: Session) -> None:
    client, review, _, profile = _reviewed(db, 5)
    assert (profile.reviews_count, profile.rating_avg) == (1, Decimal("5.00"))
    assert _search_score(db, profile) == Decimal("4.167")
    reviews.edit_review(db, client, review.id, 1, TEXT)
    assert (profile.rating_avg, profile.rating_score) == (Decimal("1.00"), Decimal("3.500"))
    assert _search_score(db, profile) == Decimal("3.500")


def test_hide_and_unhide_recompute(db: Session) -> None:
    _, review, _, profile = _reviewed(db, 1)
    admin = _admin(db)
    moderation.hide_review(db, admin, review.id)
    assert (profile.reviews_count, profile.rating_avg, profile.rating_score) == (0, None, None)
    assert _search_score(db, profile) is None
    moderation.unhide_review(db, admin, review.id)
    assert (profile.reviews_count, profile.rating_avg) == (1, Decimal("1.00"))
    assert _search_score(db, profile) == Decimal("3.500")


def test_search_sort_by_rating_follows_reviews(db: Session) -> None:
    first = _master(db)
    second = _master(db)
    query, _ = search.parse_query({"sort": "rating"})

    def order() -> list[str]:
        return [m.slug for m in search.search(db, query, lang="ru").items]

    client, request, _, _ = _completed(db, second)
    review = reviews.create_review(db, client, request.id, 5, TEXT)
    assert order().index(second[1].slug) < order().index(first[1].slug)
    card = next(m for m in search.search(db, query, lang="ru").items if m.slug == second[1].slug)
    assert card.rating == 5.0
    client2, request2, _, _ = _completed(db, first)
    reviews.create_review(db, client2, request2.id, 5, TEXT)
    # Both 4.167 now; then the second drops to 2 stars.
    reviews.edit_review(db, client, review.id, 2, TEXT)
    assert order().index(first[1].slug) < order().index(second[1].slug)


def test_rating_change_drops_the_public_caches_at_commit(db: Session) -> None:
    _reviewed(db)
    assert db.info.get("cache_clear_on_commit") is True


# --- completed jobs count ---------------------------------------------------------------------


def test_completing_a_request_counts_for_the_master(db: Session) -> None:
    client, request, _owner, profile = _chosen(db)
    before = profile.completed_requests_count
    request_svc.complete_request(db, client, request.id)
    db.refresh(profile)
    assert profile.completed_requests_count == before + 1
    # A second complete is refused, so the count cannot be bumped twice.
    with pytest.raises(request_svc.RequestError):
        request_svc.complete_request(db, client, request.id)
    db.refresh(profile)
    assert profile.completed_requests_count == before + 1


# --- views ------------------------------------------------------------------------------------


def test_profile_reviews_newest_first_paginated_visible_only(db: Session) -> None:
    owner_profile = _master(db)
    profile = owner_profile[1]
    made = []
    for i in range(12):
        client, request, _, _ = _completed(db, owner_profile, name=f"Имя{i} Фамилия")
        made.append(reviews.create_review(db, client, request.id, 5, TEXT))
    for i, review in enumerate(made):
        review.created_at = utcnow() - timedelta(days=30 - i)
    moderation.hide_review(db, _admin(db), made[11].id)
    db.flush()

    first = reviews.reviews_for_profile(db, profile.id, 1)
    assert (first.total, first.pages, first.page, first.reviews_count) == (11, 2, 1, 11)
    assert first.rating_avg == Decimal("5.00")
    assert [v.id for v in first.items] == [r.id for r in reversed(made[:11])][:10]
    assert first.items[0].author_name == "Имя10"
    assert not any(v.can_edit for v in first.items)
    second = reviews.reviews_for_profile(db, profile.id, 2)
    assert [v.id for v in second.items] == [made[0].id]
    # Past the end shows the last page; below 1 shows the first.
    assert reviews.reviews_for_profile(db, profile.id, 99).page == 2
    assert reviews.reviews_for_profile(db, profile.id, 0).page == 1


def test_profile_reviews_empty(db: Session) -> None:
    _, profile = _master(db)
    page = reviews.reviews_for_profile(db, profile.id, 1)
    assert (page.items, page.total, page.pages, page.page, page.rating_avg) == ([], 0, 0, 1, None)


def test_deleted_author_has_no_name(db: Session) -> None:
    client, _review, _, profile = _reviewed(db)
    client.deleted_at = utcnow()
    client.name = None
    db.flush()
    (view,) = reviews.reviews_for_profile(db, profile.id, 1).items
    assert view.author_name is None


def test_review_views_carry_no_contacts(db: Session) -> None:
    client, _review, _, profile = _reviewed(db)
    client.phone = "+992905556677"
    db.flush()
    dumped = reviews.reviews_for_profile(db, profile.id, 1).model_dump_json()
    assert client.email not in dumped and "905556677" not in dumped and "Фамилия" not in dumped


def test_review_for_request(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    client, request, owner, _ = _completed(db)
    assert reviews.review_for_request(db, client, request.id) is None
    review = reviews.create_review(db, client, request.id, 4, TEXT)
    view = reviews.review_for_request(db, client, request.id)
    assert view is not None and (view.id, view.rating, view.can_edit) == (review.id, 4, True)
    # Someone else (the master included) gets nothing.
    assert reviews.review_for_request(db, owner, request.id) is None
    assert reviews.review_for_request(db, fs.user(db), request.id) is None
    # Past 14 days, and when hidden, the author still sees it but cannot edit.
    _at(monkeypatch, review.created_at + timedelta(days=15))
    assert reviews.review_for_request(db, client, request.id).can_edit is False  # type: ignore[union-attr]
    _at(monkeypatch, utcnow())
    moderation.hide_review(db, _admin(db), review.id)
    hidden = reviews.review_for_request(db, client, request.id)
    assert hidden is not None and hidden.is_hidden and not hidden.can_edit


# --- one counted review per (client, master) pair (R-031, audit week 12 A1) -------------------


def _again(
    db: Session, client: User, profile_owner: tuple[User, MasterProfile]
) -> tuple[JobRequest, Review]:
    """Another completed request of the same client with the same master, and its review."""
    town = fs.city_without_districts(db)
    request = fs.post(db, client, city_id=town.id)
    owner, _ = profile_owner
    response = response_svc.respond(db, owner, request.id, ResponseInput(message="Готов"))
    request_svc.choose_master(db, client, request.id, response.id, PHONE)
    request_svc.complete_request(db, client, request.id)
    return request, reviews.create_review(db, client, request.id, 5, TEXT)


def test_only_the_newest_review_of_a_client_counts_for_the_rating(db: Session) -> None:
    client, request, owner, profile = _completed(db)
    first = reviews.create_review(db, client, request.id, 1, TEXT)
    _again(db, client, (owner, profile))
    _again(db, client, (owner, profile))
    # Three reviews by one client: one counts, the newest (5 stars); the 1 star no longer does.
    assert (profile.reviews_count, profile.rating_avg, profile.rating_score) == (
        1,
        Decimal("5.00"),
        Decimal("4.167"),
    )
    assert _search_score(db, profile) == Decimal("4.167")
    # All three stay visible on the profile.
    page = reviews.reviews_for_profile(db, profile.id, 1)
    assert page.total == 3 and page.reviews_count == 1
    assert first.id in {item.id for item in page.items}


def test_a_farmed_account_cannot_outweigh_real_clients(db: Session) -> None:
    owner, profile = _master(db)
    real, request, _, _ = _completed(db, (owner, profile), name="Реальный")
    reviews.create_review(db, real, request.id, 2, TEXT)
    fake, request2, _, _ = _completed(db, (owner, profile), name="Фейк")
    reviews.create_review(db, fake, request2.id, 5, TEXT)
    for _ in range(3):
        _again(db, fake, (owner, profile))
    assert (profile.reviews_count, profile.rating_avg) == (2, Decimal("3.50"))


def test_hiding_the_newest_review_lets_the_previous_one_count(db: Session) -> None:
    client, request, owner, profile = _completed(db)
    reviews.create_review(db, client, request.id, 2, TEXT)
    _, newest = _again(db, client, (owner, profile))
    assert profile.rating_avg == Decimal("5.00")
    moderation.hide_review(db, _admin(db), newest.id)
    assert (profile.reviews_count, profile.rating_avg) == (1, Decimal("2.00"))


def test_editing_an_older_review_does_not_change_the_rating(db: Session) -> None:
    client, request, owner, profile = _completed(db)
    older = reviews.create_review(db, client, request.id, 3, TEXT)
    _again(db, client, (owner, profile))
    reviews.edit_review(db, client, older.id, 1, TEXT)
    assert (profile.reviews_count, profile.rating_avg) == (1, Decimal("5.00"))
