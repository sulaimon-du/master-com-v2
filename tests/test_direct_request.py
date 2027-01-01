"""A request to one chosen master (R-044): who sees it, who is told, and what opens it to all."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.models import Job, JobRequest, MasterProfile, User
from app.schemas.requests import FeedFilter, RequestInput, ResponseInput
from app.services import accounts, claims, complaints, feed, notifications, responses
from app.services import requests as request_svc
from app.services.requests import RequestError
from app.services.storage import get_storage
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


def test_one_open_request_to_the_same_master(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    """Nobody can ring one master five times a day; another master or another client may be next."""
    (_, profile), (_, other) = two
    client = fs.user(db)
    first = send(db, client, profile)
    db.commit()  # the test's own savepoint: the refusal below is rolled back, as on the site
    with pytest.raises(RequestError) as refused:
        send(db, client, profile)
    assert refused.value.code == "direct_open"
    db.rollback()
    send(db, client, other)
    send(db, fs.user(db), profile)
    fs.post(db, client, city_id=fs.city_without_districts(db).id)  # an ordinary one
    request_svc.close_request(db, client, first.id, "closed")
    send(db, client, profile)


def test_personal_requests_have_a_daily_cap_of_their_own(
    db: Session,
    two,  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (ali, profile), _ = two
    reachable(ali)
    db.flush()
    monkeypatch.setattr(notifications, "DAILY_NEW_REQUEST_CAP", 1)
    monkeypatch.setattr(notifications, "DAILY_DIRECT_CAP", 2)
    db.execute(delete(Job).where(Job.kind == notifications.NOTIFY))

    def told(request: JobRequest) -> bool:
        notifications.fan_out_new_request(db, {"request_id": request.id})
        jobs = db.scalars(select(Job).where(Job.kind == notifications.NOTIFY)).all()
        return any(j.payload["request_id"] == request.id for j in jobs)

    town = fs.city_without_districts(db).id
    assert [told(send(db, fs.user(db), profile)) for _ in range(3)] == [True, True, False]
    # They took nothing from the ordinary ones, and the other way round.
    assert [told(fs.post(db, city_id=town)) for _ in range(2)] == [True, False]


def test_past_the_personal_cap_it_is_told_once_it_is_shown_to_all(
    db: Session,
    two,  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (ali, profile), _ = two
    reachable(ali)
    db.flush()
    monkeypatch.setattr(notifications, "DAILY_DIRECT_CAP", 0)
    client = fs.user(db)
    request = send(db, client, profile)
    db.execute(delete(Job).where(Job.kind == notifications.NOTIFY))
    notifications.fan_out_new_request(db, {"request_id": request.id})
    assert _told(db) == []
    request_svc.show_to_all(db, client, request.id)
    notifications.fan_out_new_request(db, {"request_id": request.id})
    assert set(_told(db)) == {ali.id}


def test_shown_to_all_it_goes_to_the_top_of_the_feed(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (ali, profile), (bek, _) = two
    client = fs.user(db)
    old = send(db, client, profile)
    old.created_at = old.opened_at = fs.utcnow() - timedelta(days=5)
    newer = fs.post(db, city_id=fs.city_without_districts(db).id)
    newer.created_at = newer.opened_at = fs.utcnow() - timedelta(days=1)
    db.flush()
    assert ids(db, ali) == [newer.id, old.id]
    request_svc.show_to_all(db, client, old.id)
    for user in (ali, bek):
        assert ids(db, user) == [old.id, newer.id]
    # The date on the card says since when it is there, as the order does.
    assert feed.feed(db, bek, None).items[0].opened_at == old.opened_at


def test_feed_filters_by_trade_and_place_keep_personal_requests(db: Session) -> None:
    town = fs.city_without_districts(db).id
    dushanbe = fs.city(db, "dushanbe").id
    sino = fs.district(db, "dushanbe", "sino").id
    ali, profile = fs.master(db, specs=("santekhnik", "elektrik"), city_ids=(town,))
    personal = send(
        db, fs.user(db), profile, trade="arkhitektor", city_id=dushanbe, district_id=sino
    )
    plumber = fs.post(db, city_id=town)
    wiring = fs.post(db, specs=("elektrik",), city_id=town)

    def shown(**kw) -> set[int]:  # type: ignore[no-untyped-def]
        return {c.id for c in feed.feed(db, ali, None, chosen=FeedFilter(**kw)).items}

    trade = fs.spec(db, "elektrik").id
    assert shown() == {personal.id, plumber.id, wiring.id}
    assert shown(trades=[trade]) == {personal.id, wiring.id}
    assert shown(places=[f"c{town}"]) == {personal.id, plumber.id, wiring.id}
    assert shown(show="budget") == set()  # said of the request itself: it applies to all


def test_a_hidden_request_cannot_be_shown_to_all(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (_, profile), _ = two
    client = fs.user(db)
    request = send(db, client, profile)
    direct = request_svc.request_for_client(db, client, request.id).direct
    assert direct is not None and direct.can_show
    request.hidden_at = fs.utcnow()
    db.flush()
    direct = request_svc.request_for_client(db, client, request.id).direct
    assert direct is not None and not direct.can_show
    with pytest.raises(RequestError) as refused:
        request_svc.show_to_all(db, client, request.id)
    assert refused.value.code == "state"


def test_editing_never_changes_whom_it_is_for(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    (_, profile), (bek, other) = two
    client = fs.user(db)
    request = send(db, client, profile)
    ordinary = fs.post(db, client, city_id=fs.city_without_districts(db).id)
    for row in (request, ordinary):
        data = RequestInput(
            specialty_ids=[fs.spec(db, "santekhnik").id],
            city_id=row.city_id,
            description="Исправленное описание работы, подробнее",
            timing="flexible",
            master=other.slug,  # forged
        )
        request_svc.update_request(db, client, row.id, data)
    assert request.direct_only and request.direct_master_id == profile.id
    assert not ordinary.direct_only and ordinary.direct_master_id is None
    assert ids(db, bek) == [ordinary.id]


@pytest.mark.parametrize("used", [False, True])
def test_it_stays_private_when_the_master_deletes_the_account(
    db: Session,
    two,  # type: ignore[no-untyped-def]
    used: bool,
) -> None:
    """A profile with a history is emptied, one without is removed; the client reads the same."""
    (ali, profile), (bek, _) = two
    client = fs.user(db)
    request = send(db, client, profile)
    if used:
        answered = fs.post(db, city_id=fs.city_without_districts(db).id)
        responses.respond(db, ali, answered.id, ResponseInput())
        request_svc.close_request(db, db.get_one(User, answered.client_id), answered.id, "closed")
    accounts.delete_account(db, get_storage(), ali)
    db.expire_all()
    assert (request.direct_master_id is not None) is used
    assert ids(db, bek) == []
    direct = request_svc.request_for_client(db, client, request.id).direct
    assert direct is not None and direct.name is None and not direct.reachable
    card = request_svc.client_requests(db, client)[0]
    assert card.sent_to_one and card.direct_to is None


def test_the_two_directions_of_the_rule_agree(db: Session, two) -> None:  # type: ignore[no-untyped-def]
    """`matching_masters_query` is `_matches` seen from the request, for these requests too."""
    town = fs.city_without_districts(db).id
    masters = [*two, fs.master(db, specs=("elektrik",), cities=("dushanbe",))]
    made = [send(db, fs.user(db), profile, trade="elektrik") for _, profile in masters]
    shown = send(db, client := fs.user(db), masters[2][1])
    request_svc.show_to_all(db, client, shown.id)
    lost = send(db, fs.user(db), masters[0][1])
    lost.direct_master_id = None
    made += [shown, lost, fs.post(db, city_id=town)]
    db.flush()
    for request in made:
        expected = {
            u.id
            for u, _ in masters
            if feed.matching_request(db, feed.eligible_master(db, u), request.id) is not None  # type: ignore[arg-type]
        }
        found = {u.id for u in feed.matching_masters(db, request, limit=100)}
        assert found == expected, request.id
