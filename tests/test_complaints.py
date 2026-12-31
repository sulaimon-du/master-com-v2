"""Public complaints ("Пожаловаться") and the admin alert (spec Part 1, R-016, R-029).

The app runs on the rolled-back test session; a site session is opened directly.
"""

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.time import utcnow
from app.models import (
    AdminAction,
    Complaint,
    Job,
    JobRequest,
    MasterProfile,
    Review,
    User,
)
from app.models.jobs import NOTIFY
from app.services import auth, complaints, moderation, notifications, rate_limit, telegram_send
from app.services.complaints import ComplaintError
from app.web.robots import robots_txt
from tests import feed_support as fs
from tests.test_notifications import FakeTelegram, Mailbox

SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-complaint-tests"
SITE = "https://ustoiman.example"
SECRET_TEXT = "ТАЙНЫЙ-ТЕКСТ-ЖАЛОБЫ"


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    db.execute(text("UPDATE complaints SET status = 'dismissed', resolved_at = now()"))
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(web: TestClient, db: Session, user: User) -> User:
    web.cookies.delete(SITE_COOKIE)
    web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint
    return user


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def report_url(kind: str, target_id: int) -> str:
    return f"/report/{kind}/{target_id}"


def a_profile(db: Session) -> MasterProfile:
    return fs.master(db, specs=("santekhnik",), cities=("dushanbe",))[1]


def an_unclaimed(db: Session) -> MasterProfile:
    profile = MasterProfile(
        user_id=None,
        slug=f"imp-{uuid.uuid4().hex[:8]}",
        display_name="Импортированный",
        origin="import",
        source_url="https://example.com/x",
        imported_at=utcnow(),
        published_at=utcnow(),
    )
    db.add(profile)
    db.flush()
    return profile


def a_request(db: Session, client: User | None = None) -> JobRequest:
    return fs.post(db, client, city_id=fs.city_without_districts(db).id)


def a_review(db: Session, profile: MasterProfile | None = None) -> Review:
    profile = profile or a_profile(db)
    request = a_request(db)
    review = Review(
        request_id=request.id,
        master_id=profile.id,
        author_id=request.client_id,
        rating=2,
        text="Не очень хорошая работа вышла.",
    )
    db.add(review)
    db.flush()
    return review


def alert_jobs(db: Session) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.kind == "admin_alert").order_by(Job.id)))


def an_admin(db: Session, **kw: object) -> User:
    admin = fs.user(db, name="Босс")
    admin.is_admin = True
    admin.telegram_id = uuid.uuid4().int % 10**12
    admin.email_verified_at = utcnow()
    for key, value in kw.items():
        setattr(admin, key, value)
    db.flush()
    return admin


# --- guests and CSRF --------------------------------------------------------------------------


def test_guest_goes_to_sign_in_on_get_and_post(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    url = report_url("master_profile", profile.id)
    for r in (web.get(url), web.post(url, data=form(reason="spam"))):
        assert r.status_code == 303
        assert r.headers["location"] == f"/signin?next={url}"
    assert db.scalar(select(Complaint.id).where(Complaint.master_profile_id == profile.id)) is None


def test_post_without_csrf_is_refused(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    as_user(web, db, fs.user(db))
    r = web.post(report_url("master_profile", profile.id), data={"reason": "spam"})
    assert r.status_code == 403
    web.cookies.delete(CSRF_COOKIE)
    r = web.post(report_url("master_profile", profile.id), data=form(reason="spam"))
    assert r.status_code == 403
    assert db.scalar(select(Complaint.id).where(Complaint.master_profile_id == profile.id)) is None


# --- each kind of target ----------------------------------------------------------------------


def test_report_a_profile(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    reporter = as_user(web, db, fs.user(db))
    page = web.get(report_url("master_profile", profile.id))
    assert page.status_code == 200
    assert 'name="csrf_token"' in page.text and "wrong_number" not in page.text
    r = web.post(report_url("master_profile", profile.id), data=form(reason="spam"))
    assert r.status_code == 303
    row = db.scalars(select(Complaint).where(Complaint.master_profile_id == profile.id)).one()
    assert (row.reporter_id, row.reason, row.status) == (reporter.id, "spam", "open")
    assert profile.hidden_at is None  # post-moderation: only wrong_number hides at once
    assert [j.payload for j in alert_jobs(db)] == [{"complaint_id": row.id}]
    thanks = web.get(r.headers["location"])
    assert thanks.status_code == 200


def test_report_a_request_as_a_master_who_sees_it(web: TestClient, db: Session) -> None:
    city = fs.city_without_districts(db)
    owner, _ = fs.master(db, city_ids=(city.id,))
    request = fs.post(db, city_id=city.id)
    as_user(web, db, owner)
    assert web.get(report_url("request", request.id)).status_code == 200
    r = web.post(
        report_url("request", request.id), data=form(reason="other", text="Подозрительная заявка")
    )
    assert r.status_code == 303
    row = db.scalars(select(Complaint).where(Complaint.request_id == request.id)).one()
    assert (row.reason, row.text) == ("other", "Подозрительная заявка")


def test_report_a_review_as_a_visitor_and_as_the_reviewed_master(
    web: TestClient, db: Session
) -> None:
    profile = a_profile(db)
    review = a_review(db, profile)
    as_user(web, db, fs.user(db))
    r = web.post(report_url("review", review.id), data=form(reason="fraud"))
    assert r.status_code == 303
    owner = db.get(User, profile.user_id)
    assert owner is not None
    as_user(web, db, owner)  # the master may report a review about them
    r = web.post(report_url("review", review.id), data=form(reason="insult"))
    assert r.status_code == 303
    rows = db.scalars(select(Complaint).where(Complaint.review_id == review.id)).all()
    assert sorted(c.reason for c in rows) == ["fraud", "insult"]


# --- visibility: a target the reporter cannot see is a 404 -------------------------------------


def test_invisible_targets_are_404(web: TestClient, db: Session) -> None:
    reporter = fs.user(db)
    hidden = a_profile(db)
    hidden.hidden_at = utcnow()
    draft = fs.master(db, ready=False)[1]
    blocked_owner, blocked = fs.master(db, specs=("santekhnik",), cities=("dushanbe",))
    blocked_owner.blocked_at = utcnow()
    someone_elses = a_request(db)  # the reporter is no master and no client of it
    hidden_review = a_review(db)
    hidden_review.hidden_at = utcnow()
    db.flush()
    as_user(web, db, reporter)
    urls = [
        report_url("master_profile", hidden.id),
        report_url("master_profile", draft.id),
        report_url("master_profile", blocked.id),
        report_url("master_profile", 2**62),
        report_url("request", someone_elses.id),
        report_url("request", 2**62),
        report_url("review", hidden_review.id),
        report_url("review", 2**62),
        report_url("chat_message", 2**62),
        report_url("user", reporter.id),
        report_url("nonsense", 1),
    ]
    for url in urls:
        assert web.get(url).status_code == 404, url
        assert web.post(url, data=form(reason="spam")).status_code == 404, url
    assert db.scalar(select(Complaint.id).where(Complaint.reporter_id == reporter.id)) is None
    assert alert_jobs(db) == []


def test_a_master_who_cannot_see_a_request_cannot_report_it(web: TestClient, db: Session) -> None:
    city = fs.city_without_districts(db)
    other_city = next(c for c in [fs.city(db, "dushanbe")] if c.id != city.id)
    owner, _ = fs.master(db, city_ids=(other_city.id,))  # the request is not in their feed
    request = fs.post(db, city_id=city.id)
    as_user(web, db, owner)
    r = web.post(report_url("request", request.id), data=form(reason="spam"))
    assert r.status_code == 404
    request.hidden_at = utcnow()
    db.flush()
    assert web.get(report_url("request", request.id)).status_code == 404


def test_a_blocked_reporter_is_signed_out(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    reporter = as_user(web, db, fs.user(db))
    reporter.blocked_at = utcnow()
    db.flush()
    r = web.post(report_url("master_profile", profile.id), data=form(reason="spam"))
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")


# --- own content ------------------------------------------------------------------------------


def test_own_content_cannot_be_reported(web: TestClient, db: Session) -> None:
    owner, profile = fs.master(db, specs=("santekhnik",), cities=("dushanbe",))
    request = a_request(db)
    client_user = db.get(User, request.client_id)
    assert client_user is not None
    review = a_review(db)
    author = db.get(User, review.author_id)
    assert author is not None
    cases = [
        (owner, report_url("master_profile", profile.id)),
        (client_user, report_url("request", request.id)),
        (author, report_url("review", review.id)),
    ]
    for user, url in cases:
        as_user(web, db, user)
        r = web.post(url, data=form(reason="spam"))
        assert r.status_code == 422, url
        assert "Нельзя пожаловаться на своё" in r.text
    assert (
        db.scalar(select(Complaint.id).where(Complaint.reporter_id.in_([u.id for u, _ in cases])))
        is None
    )


# --- reasons and text -------------------------------------------------------------------------


def test_other_needs_text_and_bad_input_is_a_friendly_422(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    as_user(web, db, fs.user(db))
    url = report_url("master_profile", profile.id)
    bad = [
        form(reason="other"),
        form(reason="other", text="   \n "),
        form(reason="nonsense"),
        form(reason=""),
        form(reason="spam", text="x" * 1001),
        form(reason="spam", text="a\x00b" * 600),
    ]
    for data in bad:
        r = web.post(url, data=data)
        assert r.status_code == 422, data
        assert "<form" in r.text  # the form again, not a bare error
    assert db.scalar(select(Complaint.id).where(Complaint.master_profile_id == profile.id)) is None
    assert web.post(url, data={"csrf_token": TOKEN}).status_code == 422  # no reason at all


def test_text_is_stored_cleaned_and_autoescaped(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    as_user(web, db, fs.user(db))
    url = report_url("master_profile", profile.id)
    r = web.post(url, data=form(reason="spam", text="  a\x00b\r\nc <script>x</script> "))
    assert r.status_code == 303
    row = db.scalars(select(Complaint).where(Complaint.master_profile_id == profile.id)).one()
    assert row.text == "ab\nc <script>x</script>"
    # a failed submit shows the typed text back, escaped
    again = web.post(url, data=form(reason="other", text="<b>y</b>"))
    assert again.status_code == 409  # a duplicate: the form again, with the typed text
    assert "&lt;b&gt;y&lt;/b&gt;" in again.text and "<b>y</b>" not in again.text


def test_wrong_number_is_only_offered_for_unclaimed_profiles(web: TestClient, db: Session) -> None:
    unclaimed = an_unclaimed(db)
    claimed = a_profile(db)
    review = a_review(db)
    as_user(web, db, fs.user(db))
    assert "wrong_number" in web.get(report_url("master_profile", unclaimed.id)).text
    assert "wrong_number" not in web.get(report_url("master_profile", claimed.id)).text
    r = web.post(report_url("master_profile", claimed.id), data=form(reason="wrong_number"))
    assert r.status_code == 422
    assert claimed.hidden_at is None
    # a review is no phone number either
    r = web.post(report_url("review", review.id), data=form(reason="wrong_number"))
    assert r.status_code == 422
    assert alert_jobs(db) == []


def test_wrong_number_on_an_unclaimed_profile_hides_it_at_once(
    web: TestClient, db: Session
) -> None:
    unclaimed = an_unclaimed(db)
    as_user(web, db, fs.user(db))
    r = web.post(report_url("master_profile", unclaimed.id), data=form(reason="wrong_number"))
    assert r.status_code == 303
    db.refresh(unclaimed)
    assert unclaimed.hidden_at is not None
    row = db.scalars(select(Complaint).where(Complaint.master_profile_id == unclaimed.id)).one()
    action = db.scalars(select(AdminAction).where(AdminAction.target_id == unclaimed.id)).one()
    assert (action.action, action.admin_id) == ("auto_hide_wrong_number", None)
    assert action.action in moderation.SYSTEM_ACTIONS
    assert [j.payload for j in alert_jobs(db)] == [{"complaint_id": row.id}]
    # now hidden: invisible to the next visitor, and not found for a second report
    assert web.get(report_url("master_profile", unclaimed.id)).status_code == 404


def test_wrong_number_on_a_self_profile_is_422(web: TestClient, db: Session) -> None:
    owner, profile = fs.master(db, specs=("santekhnik",), cities=("dushanbe",))
    as_user(web, db, owner)
    r = web.post(report_url("master_profile", profile.id), data=form(reason="wrong_number"))
    assert r.status_code == 422
    assert profile.hidden_at is None and alert_jobs(db) == []


# --- duplicates and the daily limit -----------------------------------------------------------


def test_one_open_complaint_per_reporter_and_target(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    other_profile = a_profile(db)
    admin = an_admin(db)
    as_user(web, db, fs.user(db))
    url = report_url("master_profile", profile.id)
    assert web.post(url, data=form(reason="spam")).status_code == 303
    again = web.post(url, data=form(reason="fraud"))
    assert again.status_code == 409
    assert "уже получена" in again.text
    assert (
        web.post(
            report_url("master_profile", other_profile.id), data=form(reason="spam")
        ).status_code
        == 303
    )
    row = db.scalars(select(Complaint).where(Complaint.master_profile_id == profile.id)).one()
    assert len(alert_jobs(db)) == 2
    # after the admin closed it, the same person may report again
    db.refresh(admin)  # the route's commit expired it
    moderation.resolve_complaint(db, admin, row.id, "dismissed")
    assert web.post(url, data=form(reason="fraud")).status_code == 303
    assert len(alert_jobs(db)) == 3


def test_another_reporter_may_report_the_same_target(web: TestClient, db: Session) -> None:
    profile = a_profile(db)
    url = report_url("master_profile", profile.id)
    for _ in range(2):
        as_user(web, db, fs.user(db))
        assert web.post(url, data=form(reason="spam")).status_code == 303
    assert (
        len(db.scalars(select(Complaint).where(Complaint.master_profile_id == profile.id)).all())
        == 2
    )


def test_eleventh_complaint_in_a_day_is_refused_friendly(web: TestClient, db: Session) -> None:
    reporter = fs.user(db)
    profiles = [a_profile(db) for _ in range(11)]
    as_user(web, db, reporter)
    for profile in profiles[:10]:
        r = web.post(report_url("master_profile", profile.id), data=form(reason="spam"))
        assert r.status_code == 303
    r = web.post(report_url("master_profile", profiles[10].id), data=form(reason="spam"))
    assert r.status_code == 429
    assert "<form" in r.text and "Retry-After" not in r.text
    assert (
        db.scalar(select(Complaint.id).where(Complaint.master_profile_id == profiles[10].id))
        is None
    )
    assert len(alert_jobs(db)) == 10
    # the limit is per user
    as_user(web, db, fs.user(db))
    assert (
        web.post(
            report_url("master_profile", profiles[10].id), data=form(reason="spam")
        ).status_code
        == 303
    )
    assert reporter.id


def test_a_refused_attempt_does_not_use_up_the_limit(web: TestClient, db: Session) -> None:
    reporter = fs.user(db)
    profile = a_profile(db)
    as_user(web, db, reporter)
    url = report_url("master_profile", profile.id)
    for _ in range(12):
        assert web.post(url, data=form(reason="other")).status_code == 422
    assert rate_limit.allow(db, "complaint", str(reporter.id), limit=10, window=timedelta(days=1))


# --- the service ------------------------------------------------------------------------------


def test_service_file_and_errors(db: Session) -> None:
    reporter = fs.user(db)
    profile = a_profile(db)
    row = complaints.file(db, reporter, "master_profile", profile.id, "spam", None)
    assert row.id and row.text is None
    with pytest.raises(ComplaintError) as exc:
        complaints.file(db, reporter, "master_profile", profile.id, "spam", None)
    assert exc.value.code == "duplicate"
    with pytest.raises(ComplaintError) as exc:
        complaints.file(db, reporter, "chat_message", 2**62, "spam", None)
    assert exc.value.code == "not_found"
    with pytest.raises(ComplaintError) as exc:
        complaints.file(db, reporter, "master_profile", profile.id, "other", "")
    assert exc.value.code == "text"
    with pytest.raises(ComplaintError) as exc:
        complaints.file(db, reporter, "master_profile", profile.id, "bogus", None)
    assert exc.value.code == "reason"


# --- the alert to the admins ------------------------------------------------------------------


@pytest.fixture
def tg(monkeypatch: pytest.MonkeyPatch) -> FakeTelegram:
    fake = FakeTelegram()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:SECRET-test-token")
    monkeypatch.setenv("SITE_URL", SITE)
    get_settings.cache_clear()
    monkeypatch.setattr(telegram_send, "transport", fake)
    return fake


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mailbox:
    box = Mailbox()
    monkeypatch.setattr(notifications, "email_sender", lambda: box)
    return box


def notify_jobs(db: Session) -> list[Job]:
    return list(
        db.scalars(
            select(Job)
            .where(Job.kind == NOTIFY, Job.payload["event"].as_string() == "admin_alert")
            .order_by(Job.id)
        )
    )


def one_complaint(db: Session, reason: str = "other", note: str = SECRET_TEXT) -> Complaint:
    reporter = fs.user(db, name="ИМЯ-ЖАЛОБЩИКА")
    profile = a_profile(db)
    return complaints.file(db, reporter, "master_profile", profile.id, reason, note)


def test_alert_goes_to_active_admins_only(db: Session) -> None:
    active = an_admin(db)
    email_only = an_admin(db, telegram_id=None)
    blocked = an_admin(db, blocked_at=utcnow())
    deleted = an_admin(db, deleted_at=utcnow())
    plain = an_admin(db, is_admin=False)
    muted = an_admin(db)
    db.execute(
        text(
            "INSERT INTO notification_prefs (user_id, event, channel, enabled) "
            "VALUES (:u, 'admin_alert', 'telegram', false)"
        ),
        {"u": muted.id},
    )
    complaint = one_complaint(db)
    (job,) = alert_jobs(db)
    notifications.fan_out_admin_alert(db, job.payload)
    notifications.fan_out_admin_alert(db, job.payload)  # a retry queues nothing twice
    got = sorted((j.payload["user_id"], j.payload["channel"]) for j in notify_jobs(db))
    assert got == sorted(
        [
            (active.id, "telegram"),
            (active.id, "email"),
            (email_only.id, "email"),
            (muted.id, "email"),
        ]
    )
    assert all(j.payload["complaint_id"] == complaint.id for j in notify_jobs(db))
    assert not {blocked.id, deleted.id, plain.id} & {j.payload["user_id"] for j in notify_jobs(db)}


def test_installed_handler_is_the_admin_one() -> None:
    from app.services import jobs

    notifications.install()
    assert jobs.HANDLERS["admin_alert"] is notifications.fan_out_admin_alert


def test_alert_message_has_a_link_and_no_names_or_text(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    admin = an_admin(db)
    complaint = one_complaint(db)
    (job,) = alert_jobs(db)
    notifications.fan_out_admin_alert(db, job.payload)
    for j in notify_jobs(db):
        notifications.handle_notify(db, j.payload)
    assert len(tg.sent) == 1 and len(mail.sent) == 1
    sent = [tg.sent[0][1]["text"], mail.sent[0].body, mail.sent[0].subject]
    for body in sent:
        assert SECRET_TEXT not in body and "ИМЯ-ЖАЛОБЫ" not in body
        assert "ИМЯ-ЖАЛОБЩИКА" not in body and "Импорт" not in body
    assert f"{SITE}/admin/complaints" in tg.sent[0][1]["text"]
    assert f"{SITE}/admin/complaints" in mail.sent[0].body
    assert "/account/notifications" not in mail.sent[0].body  # no prefs link: not switchable
    assert mail.sent[0].to == admin.email
    assert complaint.id


def test_alert_in_tajik_for_a_tajik_admin(db: Session, tg: FakeTelegram, mail: Mailbox) -> None:
    an_admin(db, locale="tg")
    one_complaint(db)
    (job,) = alert_jobs(db)
    notifications.fan_out_admin_alert(db, job.payload)
    for j in notify_jobs(db):
        notifications.handle_notify(db, j.payload)
    assert mail.sent[0].subject == "Шикояти нав дар UstoiMan"
    assert "Шикояти нав" in tg.sent[0][1]["text"]


def test_alert_is_dropped_when_it_no_longer_fits(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    admin = an_admin(db)
    complaint = one_complaint(db)
    (job,) = alert_jobs(db)
    notifications.fan_out_admin_alert(db, job.payload)
    queued = notify_jobs(db)
    assert queued
    admin.is_admin = False  # no longer an admin when the worker gets to it
    db.flush()
    for j in queued:
        notifications.handle_notify(db, j.payload)
    assert tg.sent == [] and mail.sent == []
    admin.is_admin = True
    complaint.status, complaint.resolved_at = "dismissed", utcnow()  # someone was quicker
    db.flush()
    for j in queued:
        notifications.handle_notify(db, j.payload)
    assert tg.sent == [] and mail.sent == []
    for payload in ({"complaint_id": 2**62}, {"complaint_id": "x"}, {}):
        notifications.fan_out_admin_alert(db, payload)
    assert len(notify_jobs(db)) == len(queued)


def test_a_forged_notify_job_for_a_non_admin_sends_nothing(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    plain = fs.user(db)
    plain.telegram_id = 4242
    plain.email_verified_at = utcnow()
    complaint = one_complaint(db)
    for channel in ("telegram", "email"):
        notifications.handle_notify(
            db,
            {
                "event": "admin_alert",
                "complaint_id": complaint.id,
                "user_id": plain.id,
                "channel": channel,
            },
        )
    assert tg.sent == [] and mail.sent == []


# --- links, robots, translations --------------------------------------------------------------


def test_report_link_on_profile_and_master_request_pages(web: TestClient, db: Session) -> None:
    city = fs.city_without_districts(db)
    owner, profile = fs.master(db, city_ids=(city.id,))
    request = fs.post(db, city_id=city.id)
    visitor = fs.user(db)
    guest = web.get(f"/m/{profile.slug}")
    assert "/report/master_profile/" not in guest.text  # guests are not offered the link
    as_user(web, db, visitor)
    assert f'href="/report/master_profile/{profile.id}"' in web.get(f"/m/{profile.slug}").text
    as_user(web, db, owner)
    assert "/report/master_profile/" not in web.get(f"/m/{profile.slug}").text
    assert f'href="/report/request/{request.id}"' in web.get(f"/requests/{request.id}").text
    client_user = db.get(User, request.client_id)
    assert client_user is not None
    as_user(web, db, client_user)
    assert "/report/request/" not in web.get(f"/requests/{request.id}").text


def test_robots_disallows_report() -> None:
    assert "Disallow: /report/\n" in robots_txt(production=True)


def test_report_texts_exist_in_both_languages() -> None:
    locales = Path(__file__).resolve().parents[1] / "app" / "locales"
    ru = json.loads((locales / "ru.json").read_text(encoding="utf-8"))
    tg = json.loads((locales / "tg.json").read_text(encoding="utf-8"))
    keys = {k for k in ru if k.startswith(("report.", "notify.admin_alert"))}
    assert keys == {k for k in tg if k.startswith(("report.", "notify.admin_alert"))}
    for needed in (
        "notify.admin_alert",
        "notify.admin_alert.subject",
        *(f"report.reason.{r}" for r in complaints.ALL_REASONS),
        *(f"report.err.{c}" for c in complaints.ERROR_CODES if c != "not_found"),
        "report.err.save",
    ):
        assert needed in ru and needed in tg, needed


# --- dismissing a wrong_number complaint lifts its automatic hide -------------------------------


def wrong_number(db: Session, profile: MasterProfile) -> Complaint:
    return complaints.file(db, fs.user(db), "master_profile", profile.id, "wrong_number", None)


def test_dismissing_wrong_number_makes_the_profile_visible_again(db: Session) -> None:
    admin = an_admin(db)
    profile = an_unclaimed(db)
    row = wrong_number(db, profile)
    assert profile.hidden_at is not None
    moderation.resolve_complaint(db, admin, row.id, "dismissed", "номер верный")
    assert profile.hidden_at is None
    logged = db.scalars(
        select(AdminAction.action)
        .where(AdminAction.target_type == "master_profile", AdminAction.target_id == profile.id)
        .order_by(AdminAction.id)
    ).all()
    assert list(logged) == ["auto_hide_wrong_number", "unhide_profile"]


def test_resolving_wrong_number_keeps_the_profile_hidden(db: Session) -> None:
    admin = an_admin(db)
    profile = an_unclaimed(db)
    row = wrong_number(db, profile)
    moderation.resolve_complaint(db, admin, row.id, "resolved")
    assert profile.hidden_at is not None


def test_another_open_wrong_number_complaint_keeps_it_hidden(db: Session) -> None:
    admin = an_admin(db)
    profile = an_unclaimed(db)
    first = wrong_number(db, profile)
    # the profile is hidden now, so a second reporter cannot file; the row exists if both
    # reported before the first hide
    other = Complaint(
        reporter_id=fs.user(db).id, master_profile_id=profile.id, reason="wrong_number"
    )
    db.add(other)
    db.flush()
    moderation.resolve_complaint(db, admin, first.id, "dismissed")
    assert profile.hidden_at is not None
    moderation.resolve_complaint(db, admin, other.id, "dismissed")
    assert profile.hidden_at is None


def test_an_admin_hide_is_not_undone_by_dismissing(db: Session) -> None:
    admin = an_admin(db)
    profile = an_unclaimed(db)
    row = wrong_number(db, profile)
    moderation.unhide_profile(db, admin, profile.id)
    moderation.hide_profile(db, admin, profile.id, "по своей причине")
    moderation.resolve_complaint(db, admin, row.id, "dismissed")
    assert profile.hidden_at is not None


# --- the site-wide cap of automatic hides (audit week 12 A6) ----------------------------------


def _cap_alerts(db: Session) -> list[Job]:
    return [j for j in alert_jobs(db) if "auto_hide_cap_day" in j.payload]


def test_automatic_hides_stop_at_the_daily_cap_and_the_admins_are_told_once(
    db: Session,
) -> None:
    from app.models import DataRemovalRequest
    from app.services import imports

    db.execute(text("DELETE FROM rate_limits"))  # a fresh day for the site-wide counter
    cap = moderation.AUTO_HIDE_DAILY_CAP
    profiles = [an_unclaimed(db) for _ in range(cap + 3)]
    half = cap // 2
    for profile in profiles[:half]:
        complaints.file(db, fs.user(db), "master_profile", profile.id, "wrong_number", None)
    for n, profile in enumerate(profiles[half:cap]):
        imports.request_removal(db, profile.slug, ip=f"198.51.100.{n}", contact=None, message=None)
    assert all(p.hidden_at is not None for p in profiles[:cap])
    assert _cap_alerts(db) == []

    # Over the cap: a removal request and a complaint are stored and alerted, nothing is hidden.
    over_removal, over_complaint, third = profiles[cap:]
    row = imports.request_removal(
        db, over_removal.slug, ip="198.51.100.99", contact=None, message=None
    )
    filed = complaints.file(
        db, fs.user(db), "master_profile", over_complaint.id, "wrong_number", None
    )
    complaints.file(db, fs.user(db), "master_profile", third.id, "wrong_number", None)
    for profile in (over_removal, over_complaint, third):
        db.refresh(profile)
        assert profile.hidden_at is None
    assert db.get(DataRemovalRequest, row.id).status == "pending"
    payloads = [j.payload for j in alert_jobs(db)]
    assert {"removal_id": row.id} in payloads and {"complaint_id": filed.id} in payloads
    day = utcnow().date().isoformat()
    assert [j.payload for j in _cap_alerts(db)] == [{"auto_hide_cap_day": day}]

    # The alert reaches the admins, names the cap and nobody's data.
    admin = an_admin(db)
    notifications.fan_out_admin_alert(db, {"auto_hide_cap_day": day})
    notify = [
        j.payload
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload.get("auto_hide_cap_day") == day and j.payload["user_id"] == admin.id
    ]
    assert notify
    _, subject, body = notifications._admin_alert_message(db, notify[0])
    assert "20" in body and "/admin" in body and over_removal.display_name not in body
    assert subject


def test_an_already_hidden_profile_uses_none_of_the_cap(db: Session) -> None:
    db.execute(text("DELETE FROM rate_limits"))
    profile = an_unclaimed(db)
    profile.hidden_at = utcnow()
    db.flush()
    for _ in range(moderation.AUTO_HIDE_DAILY_CAP + 1):
        assert (
            moderation.auto_hide_profile(db, profile.id, "x", action="auto_hide_wrong_number")
            is False
        )
    fresh = an_unclaimed(db)
    assert moderation.auto_hide_profile(db, fresh.id, "x", action="auto_hide_wrong_number") is True
    assert _cap_alerts(db) == []
