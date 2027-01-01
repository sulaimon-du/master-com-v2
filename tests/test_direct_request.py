"""A request to one chosen master (R-044): who sees it, who is told, and what opens it to all."""

from collections.abc import Iterator

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.models import Job, JobRequest, MasterProfile, User
from app.schemas.requests import RequestInput, ResponseInput
from app.services import claims, complaints, feed, notifications, responses
from app.services import requests as request_svc
from app.services.requests import RequestError
from tests import feed_support as fs
from tests.test_notifications import reachable


@pytest.fixture(autouse=True)
def _clean(db: Session) -> Iterator[None]:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    yield


def send(db: Session, client: User, profile: MasterProfile, **kw) -> JobRequest:  # type: ignore[no-untyped-def]
    town = fs.city_without_districts(db)
    data = RequestInput(
        specialty_ids=[fs.spec(db, kw.pop("trade", "santekhnik")).id],
        city_id=kw.pop("city_id", town.id),
        district_id=kw.pop("district_id", None),
        description="Нужно заменить смеситель на кухне, срочно",
        timing="flexible",
        master=profile.slug,
    )
    return request_svc.create_request(db, client, data, **kw)


@pytest.fixture
def two(db: Session) -> tuple[tuple[User, MasterProfile], tuple[User, MasterProfile]]:
    """Two masters of the same trade in the same town: both would match an ordinary request."""
    town = fs.city_without_districts(db)
    return fs.master(db, city_ids=(town.id,)), fs.master(db, city_ids=(town.id,))


def ids(db: Session, user: User) -> list[int]:
    return [c.id for c in feed.feed(db, user, None).items]


def test_only_the_chosen_master_sees_and_answers_it(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (ali, ali_profile), (bek, _) = two
    request = send(db, fs.user(db), ali_profile)
    assert request.direct_only and request.direct_master_id == ali_profile.id
    assert ids(db, ali) == [request.id]
    assert feed.feed(db, ali, None).items[0].direct
    # Someone else tries: the feed, the page, the response and the report all know nothing of it.
    assert ids(db, bek) == []
    assert responses.request_for_master(db, bek, request.id) is None
    with pytest.raises(responses.ResponseError) as refused:
        responses.respond(db, bek, request.id, ResponseInput())
    assert refused.value.code == "not_found"
    with pytest.raises(complaints.ComplaintError):
        complaints.resolve(db, bek, "request", request.id)
    view = responses.request_for_master(db, ali, request.id)
    assert view is not None and view.direct and view.can_respond
    assert feed.matching_masters(db, request, limit=10) == [ali]


def test_it_reaches_a_master_of_another_trade_and_place(db: Session) -> None:
    """The client chose the person: trade and district do not decide."""
    dushanbe = fs.city(db, "dushanbe").id
    sino = fs.district(db, "dushanbe", "sino").id
    ali, profile = fs.master(db, city_ids=(fs.city_without_districts(db).id,))
    request = send(
        db, fs.user(db), profile, trade="arkhitektor", city_id=dushanbe, district_id=sino
    )
    assert ids(db, ali) == [request.id]
    assert feed.matching_masters(db, request, limit=10) == [ali]


def test_it_goes_through_response_choice_and_completion(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (ali, profile), _ = two
    client = fs.user(db)
    request = send(db, client, profile)
    response = responses.respond(db, ali, request.id, ResponseInput(message="Приеду завтра"))
    request_svc.choose_master(db, client, request.id, response.id, "+992900000001")
    request_svc.complete_request(db, client, request.id)
    assert request.status == "completed" and request.chosen_master_id == profile.id


@pytest.mark.parametrize("case", ["unknown", "own", "draft", "blocked", "busy", "unclaimed"])
def test_a_master_who_takes_no_requests(db: Session, case: str) -> None:
    client = fs.user(db)
    town = fs.city_without_districts(db)
    owner, profile = fs.master(db, city_ids=(town.id,), ready=case != "draft")
    if case == "own":
        client = owner
    elif case == "blocked":
        owner.blocked_at = fs.utcnow()
    elif case == "busy":
        profile.is_available = False
    elif case == "unclaimed":
        profile.user_id, profile.origin = None, "import"
        profile.source_url, profile.imported_at = "https://example.com/1", fs.utcnow()
    elif case == "unknown":
        profile = MasterProfile(slug="no-such-master")
    if case != "unknown":
        db.flush()
    assert request_svc.direct_target(db, profile.slug, client) is None
    with pytest.raises(RequestError) as refused:
        send(db, client, profile)
    assert refused.value.code == "direct_gone"


def test_show_to_all(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (ali, profile), (bek, _) = two
    client = fs.user(db)
    request = send(db, client, profile)
    with pytest.raises(RequestError) as refused:  # someone else tries
        request_svc.show_to_all(db, bek, request.id)
    assert refused.value.code == "not_found"
    request_svc.show_to_all(db, client, request.id)
    assert ids(db, ali) == [request.id] == ids(db, bek)
    assert not feed.feed(db, ali, None).items[0].direct
    with pytest.raises(RequestError) as again:  # a double click
        request_svc.show_to_all(db, client, request.id)
    assert again.value.code == "state"


def test_the_first_master_keeps_it_after_it_is_shown_to_all(db: Session) -> None:
    ali, profile = fs.master(db, city_ids=(fs.city_without_districts(db).id,))
    client = fs.user(db)
    request = send(db, client, profile, trade="arkhitektor")
    request_svc.show_to_all(db, client, request.id)
    assert ids(db, ali) == [request.id]
    assert ali in feed.matching_masters(db, request, limit=10)


def test_a_closed_request_is_not_shown_to_all(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (_, profile), _ = two
    client = fs.user(db)
    request = send(db, client, profile)
    request_svc.close_request(db, client, request.id, "closed")
    with pytest.raises(RequestError) as refused:
        request_svc.show_to_all(db, client, request.id)
    assert refused.value.code == "state"


def test_it_stays_private_when_the_profile_is_deleted(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (_, profile), (bek, _) = two
    client = fs.user(db)
    request = send(db, client, profile)
    db.execute(delete(MasterProfile).where(MasterProfile.id == profile.id))
    db.expire_all()
    assert request.direct_master_id is None and request.direct_only
    assert ids(db, bek) == []
    assert feed.matching_masters(db, request, limit=10) == []
    view = request_svc.request_for_client(db, client, request.id)
    assert view.direct is not None and view.direct.name is None and not view.direct.reachable


def test_the_client_sees_whom_it_went_to(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (ali, profile), _ = two
    client = fs.user(db)
    request = send(db, client, profile)
    direct = request_svc.request_for_client(db, client, request.id).direct
    assert direct is not None and direct.name == "Мастер" and direct.slug == profile.slug
    assert direct.reachable
    assert request_svc.client_requests(db, client)[0].direct_to == "Мастер"
    ali.blocked_at = fs.utcnow()
    db.flush()
    gone = request_svc.request_for_client(db, client, request.id).direct
    assert gone is not None and not gone.reachable and gone.slug is None
    request_svc.show_to_all(db, client, request.id)
    assert request_svc.request_for_client(db, client, request.id).direct is None
    assert request_svc.client_requests(db, client)[0].direct_to is None


def _told(db: Session) -> list[int]:
    jobs = db.scalars(select(Job).where(Job.kind == notifications.NOTIFY)).all()
    return [j.payload["user_id"] for j in jobs]


def test_only_the_chosen_master_is_told_even_past_the_daily_cap(
    db: Session,
    two,  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (ali, profile), (bek, _) = two
    for user in (ali, bek):
        reachable(user)
    db.flush()
    monkeypatch.setattr(notifications, "DAILY_NEW_REQUEST_CAP", 0)
    request = send(db, fs.user(db), profile)
    db.execute(delete(Job).where(Job.kind == notifications.NOTIFY))
    notifications.fan_out_new_request(db, {"request_id": request.id})
    assert set(_told(db)) == {ali.id}
    subject, body = notifications.render("new_request", "ru", request, db)
    assert "лично вам" in subject + body


def test_showing_to_all_tells_the_others_and_not_the_first_again(
    db: Session,
    two,  # type: ignore[no-untyped-def]
) -> None:
    (ali, profile), (bek, _) = two
    for user in (ali, bek):
        reachable(user)
    db.flush()
    client = fs.user(db)
    request = send(db, client, profile)
    db.execute(delete(Job).where(Job.kind == notifications.NOTIFY))
    notifications.fan_out_new_request(db, {"request_id": request.id})
    first = len(_told(db))
    request_svc.show_to_all(db, client, request.id)
    queued = db.scalars(select(Job.dedupe_key).where(Job.kind == "new_request")).all()
    assert f"new_request:{request.id}:all" in queued
    notifications.fan_out_new_request(db, {"request_id": request.id})
    told = _told(db)
    assert told.count(ali.id) == first and bek.id in told
    subject, body = notifications.render("new_request", "ru", request, db)
    assert "лично вам" not in subject + body


def test_a_profile_somebody_wrote_to_is_not_a_disposable_draft(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (_, profile), _ = two
    profile.published_at = None
    db.flush()
    assert claims.is_disposable_draft(db, profile)
    profile.published_at = fs.utcnow()
    db.flush()
    send(db, fs.user(db), profile)
    profile.published_at = None
    db.flush()
    assert not claims.is_disposable_draft(db, profile)
