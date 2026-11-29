"""«Задать вопрос» (spec Part 2, builder answers 1 and 9; Review Focus 4).

The service owns the rules (one open thread per user, guest append, closed is final, limits,
the 7-day close); the pages must answer 404 to anyone but the thread's owner, refuse a missing
CSRF token, never show a guest any thread and never let the guest form mail a third party
beyond the limits. Reply notices never carry another thread's text or reach another asker.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models import SupportMessage, SupportThread, User
from app.models.admin import AdminAction
from app.models.jobs import NOTIFY, Job
from app.services import auth, notifications, support
from app.services.support import SupportError
from app.worker import periodic
from tests import feed_support as fs
from tests.test_account_delete import delete as delete_account
from tests.test_account_delete import person
from tests.test_admin_pages import make_admin
from tests.test_notifications import FakeTelegram, Mailbox, reachable
from tests.test_notifications import mail as mail
from tests.test_notifications import tg as tg

SITE_COOKIE = "mc_session"
ADMIN_COOKIE = "admin"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-support-tests"
T = datetime(2020, 3, 1, 19, 30, tzinfo=UTC)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)


def guest_email() -> str:
    return f"guest-{uuid.uuid4().hex[:10]}@example.com"


def an_ip() -> str:
    return f"10.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}"


def threads_of(db: Session, **where: object) -> list[SupportThread]:
    db.expire_all()
    stmt = select(SupportThread).order_by(SupportThread.id)
    for key, value in where.items():
        stmt = stmt.where(getattr(SupportThread, key) == value)
    return list(db.scalars(stmt))


def bodies(db: Session, thread_id: int) -> list[str]:
    return list(
        db.scalars(
            select(SupportMessage.body)
            .where(SupportMessage.thread_id == thread_id)
            .order_by(SupportMessage.id)
        )
    )


def jobs_of(db: Session, kind: str) -> list[dict]:
    return [j.payload for j in db.scalars(select(Job).where(Job.kind == kind).order_by(Job.id))]


def guest_ask(db: Session, email: str, words: str = "Как стать мастером?", ip: str | None = None):
    support.ask_as_guest(db, email=email, text=words, ip=ip or an_ip(), lang="ru")


def close(db: Session, thread: SupportThread) -> None:
    thread.last_message_at = T
    db.flush()
    periodic.close_support_threads(db, T + 8 * DAY)
    db.expire_all()


# --- signed-in users: one open thread, closed is final ----------------------------------------


def test_a_users_questions_share_one_open_thread(db: Session) -> None:
    user = fs.user(db)
    first = support.ask(db, user, "  Вопрос один  ")
    second = support.ask(db, user, "Вопрос два")
    assert first.thread_id == second.thread_id
    [thread] = threads_of(db, user_id=user.id)
    assert thread.status == "open" and bodies(db, thread.id) == ["Вопрос один", "Вопрос два"]


def test_a_closed_thread_is_final_and_a_new_question_opens_a_new_one(db: Session) -> None:
    user = fs.user(db)
    old = support.ask(db, user, "Старый вопрос").thread_id
    close(db, db.get(SupportThread, old))  # type: ignore[arg-type]
    with pytest.raises(SupportError) as exc:
        support.send(db, user, old, "Ещё")
    assert exc.value.code == "closed"
    new = support.ask(db, user, "Новый вопрос").thread_id
    assert new != old
    assert [t.status for t in threads_of(db, user_id=user.id)] == ["closed", "open"]
    assert bodies(db, old) == ["Старый вопрос"]
    # The closed thread stays readable for its owner.
    assert [m.text for m in support.messages_since(db, user, old)] == ["Старый вопрос"]


def test_the_open_thread_is_unique_in_the_database(db: Session) -> None:
    from sqlalchemy.exc import IntegrityError

    user = fs.user(db)
    support.ask(db, user, "Вопрос")
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(SupportThread(user_id=user.id))
        db.flush()


@pytest.mark.parametrize("words", ["", "   ", "x" * 2001, "\x00"])
def test_text_must_be_1_to_2000_characters(db: Session, words: str) -> None:
    user = fs.user(db)
    with pytest.raises(SupportError) as exc:
        support.ask(db, user, words)
    assert exc.value.code == "text"
    assert threads_of(db, user_id=user.id) == []
    support.ask(db, user, "я" * 2000)


def test_a_blocked_user_cannot_ask(db: Session) -> None:
    user = fs.user(db)
    user.blocked_at = T
    with pytest.raises(SupportError):
        support.ask(db, user, "Вопрос")


# --- guests -----------------------------------------------------------------------------------


def test_a_guest_question_appends_to_the_open_thread_of_that_email(db: Session) -> None:
    email = guest_email()
    guest_ask(db, email, "Первый")
    guest_ask(db, email.upper(), "Второй")
    [thread] = threads_of(db, guest_email=email)
    assert bodies(db, thread.id) == ["Первый", "Второй"]
    assert thread.user_id is None and thread.guest_locale == "ru"
    close(db, thread)
    guest_ask(db, email, "Третий")
    assert [t.status for t in threads_of(db, guest_email=email)] == ["closed", "open"]


@pytest.mark.parametrize("email", ["", "nope", "a@b", "x y@example.com", "a" * 250 + "@ex.com"])
def test_guest_email_format_is_checked(db: Session, email: str) -> None:
    with pytest.raises(SupportError) as exc:
        guest_ask(db, email)
    assert exc.value.code == "email"


def test_guest_form_is_limited_to_10_a_day_per_ip(db: Session) -> None:
    """R-030 (M5): carriers put many people behind one IPv4 address, so 10, not 3."""
    ip = an_ip()
    for _ in range(10):
        guest_ask(db, guest_email(), ip=ip)
    victim = guest_email()
    with pytest.raises(SupportError) as exc:
        guest_ask(db, victim, ip=ip)
    assert exc.value.code == "rate_limited"
    assert threads_of(db, guest_email=victim) == []


def test_guest_form_is_limited_to_3_a_day_per_email_from_any_ip(db: Session) -> None:
    """Review Focus 4: a third party's address cannot be flooded from many places."""
    victim = guest_email()
    for _ in range(3):
        guest_ask(db, victim, ip=an_ip())
    with pytest.raises(SupportError) as exc:
        guest_ask(db, victim, "Четвёртый", ip=an_ip())
    assert exc.value.code == "rate_limited"
    [thread] = threads_of(db, guest_email=victim)
    assert len(bodies(db, thread.id)) == 3


def test_email_variants_share_one_thread_and_one_counter(db: Session) -> None:
    """M2: NFKC, trimmed, lowercased — full-width letters are the same address."""
    local = f"guest{uuid.uuid4().hex[:8]}"
    plain = f"{local}@gmail.com"
    wide = f"  {local.upper()}@ｇｍａｉｌ.ｃｏｍ "
    guest_ask(db, plain, "Раз")
    guest_ask(db, wide, "Два")
    guest_ask(db, plain, "Три")
    [thread] = threads_of(db, guest_email=plain)
    assert bodies(db, thread.id) == ["Раз", "Два", "Три"]
    with pytest.raises(SupportError) as exc:
        guest_ask(db, wide, "Четыре")
    assert exc.value.code == "rate_limited"


def test_a_guest_question_sends_no_mail_at_all(db: Session, mail: Mailbox) -> None:
    """Only an admin's reply ever emails a guest: asking queues no job for the address."""
    guest_ask(db, guest_email())
    assert jobs_of(db, "support_reply") == []
    for job in db.scalars(select(Job).where(Job.kind == "admin_alert")):
        notifications.fan_out_admin_alert(db, job.payload)
    assert mail.sent == []


# --- admin replies, limits, audit -------------------------------------------------------------


def test_a_reply_is_audited_and_notified(db: Session) -> None:
    admin = make_admin(db)
    user = fs.user(db)
    thread_id = support.ask(db, user, "Вопрос").thread_id
    outcome = support.reply(db, admin, thread_id, "Ответ")
    assert outcome.notified
    assert jobs_of(db, "support_reply") == [{"message_id": outcome.message_id}]
    [row] = db.scalars(select(AdminAction).where(AdminAction.target_type == "support_thread"))
    assert (row.admin_id, row.action, row.target_id, row.note) == (
        admin.id,
        "support_reply",
        thread_id,
        None,
    )
    views = support.messages_since(db, user, thread_id)
    assert [(m.text, m.from_support) for m in views] == [("Вопрос", False), ("Ответ", True)]


def test_reply_notices_are_limited_to_10_a_day_per_thread(db: Session) -> None:
    admin = make_admin(db)
    user = fs.user(db)
    thread_id = support.ask(db, user, "Вопрос").thread_id
    outcomes = [support.reply(db, admin, thread_id, f"Ответ {i}") for i in range(11)]
    assert [o.notified for o in outcomes] == [True] * 10 + [False]
    assert len(jobs_of(db, "support_reply")) == 10
    # Stored and shown to the user anyway.
    assert support.messages_since(db, user, thread_id)[-1].text == "Ответ 10"
    # Another thread has its own allowance.
    other = support.ask(db, fs.user(db), "Вопрос").thread_id
    assert support.reply(db, admin, other, "Ответ").notified


def test_no_reply_to_a_closed_or_unknown_thread(db: Session) -> None:
    admin = make_admin(db)
    thread_id = support.ask(db, fs.user(db), "Вопрос").thread_id
    close(db, db.get(SupportThread, thread_id))  # type: ignore[arg-type]
    for target, code in ((thread_id, "closed"), (2**31 - 1, "not_found")):
        with pytest.raises(SupportError) as exc:
            support.reply(db, admin, target, "Ответ")
        assert exc.value.code == code


def test_a_question_alerts_the_admins_at_most_once_per_thread_in_10_minutes(db: Session) -> None:
    user = fs.user(db)
    first = support.ask(db, user, "Раз")
    support.ask(db, user, "Два")
    other = support.ask(db, fs.user(db), "Другой")
    assert jobs_of(db, "admin_alert")[-2:] == [
        {"support_message_id": first.id, "support_thread_id": first.thread_id},
        {"support_message_id": other.id, "support_thread_id": other.thread_id},
    ]


def test_the_admin_alert_names_nobody_and_quotes_nothing(db: Session, tg: FakeTelegram) -> None:
    admin = make_admin(db)
    email = guest_email()
    guest_ask(db, email, "Секретный вопрос")
    payload = jobs_of(db, "admin_alert")[-1]
    notifications.fan_out_admin_alert(db, payload)
    sends = [
        j.payload
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload.get("support_message_id") == payload["support_message_id"]
        and j.payload["user_id"] == admin.id
    ]
    assert [s["channel"] for s in sends] == ["telegram"]
    notifications.handle_notify(db, sends[0])
    [(_, sent)] = tg.sent
    assert "/admin/support" in sent["text"]
    assert "Секретный" not in sent["text"] and email not in sent["text"]
    # Once the thread is closed the alert no longer fits.
    close(db, threads_of(db, guest_email=email)[0])
    tg.sent.clear()
    notifications.handle_notify(db, sends[0])
    assert tg.sent == []


# --- reply notifications: never another thread, never another person -------------------------


def test_a_guest_gets_one_email_with_the_reply_and_nothing_else(db: Session, mail: Mailbox) -> None:
    admin = make_admin(db)
    a_email, b_email = guest_email(), guest_email()
    guest_ask(db, a_email, "Вопрос гостя А")
    guest_ask(db, b_email, "Вопрос гостя Б")
    a = threads_of(db, guest_email=a_email)[0]
    b = threads_of(db, guest_email=b_email)[0]
    support.reply(db, admin, b.id, "Ответ для Б")
    outcome = support.reply(db, admin, a.id, "Ответ для А")
    notifications.fan_out_support_reply(db, {"message_id": outcome.message_id})
    [email] = mail.sent
    assert email.to == a_email
    assert "Ответ для А" in email.body
    for leak in ("Вопрос гостя А", "Вопрос гостя Б", "Ответ для Б", b_email, admin.email):
        assert leak not in email.body and leak not in email.subject
    assert "/support" in email.body


def test_a_reply_on_thread_a_never_notifies_thread_bs_owner(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    admin = make_admin(db)
    owner_a, owner_b = reachable(fs.user(db)), reachable(fs.user(db))
    a = support.ask(db, owner_a, "Вопрос А").thread_id
    support.ask(db, owner_b, "Вопрос Б")
    outcome = support.reply(db, admin, a, "Ответ А")
    notifications.fan_out_support_reply(db, {"message_id": outcome.message_id})
    sends = [
        j.payload
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload["event"] == "support_reply"
    ]
    assert sorted((s["user_id"], s["channel"]) for s in sends) == [
        (owner_a.id, "email"),
        (owner_a.id, "telegram"),
    ]
    for send in sends:
        notifications.handle_notify(db, send)
        # A forged recipient gets nothing.
        notifications.handle_notify(db, {**send, "user_id": owner_b.id})
    [(_, sent)] = tg.sent
    [email] = mail.sent
    assert email.to == owner_a.email
    for body in (sent["text"], email.body):
        assert f"/support/{a}" in body
        assert "Ответ А" not in body and "Вопрос Б" not in body  # a link, never the text


def test_a_question_is_never_a_reply_notice(db: Session, mail: Mailbox) -> None:
    message = support.ask(db, reachable(fs.user(db)), "Вопрос")
    notifications.fan_out_support_reply(db, {"message_id": message.id})
    assert mail.sent == []
    assert not [
        j
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload["event"] == "support_reply"
    ]


def test_the_reply_notice_respects_the_prefs(db: Session, mail: Mailbox) -> None:
    admin = make_admin(db)
    user = reachable(fs.user(db))
    notifications.save_prefs(db, user.id, {("support_reply", "telegram")})
    thread_id = support.ask(db, user, "Вопрос").thread_id
    outcome = support.reply(db, admin, thread_id, "Ответ")
    notifications.fan_out_support_reply(db, {"message_id": outcome.message_id})
    channels = [
        j.payload["channel"]
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload["event"] == "support_reply"
    ]
    assert channels == ["telegram"]


def test_the_handlers_are_registered() -> None:
    from app.services import jobs

    notifications.install()
    periodic.install()
    assert jobs.HANDLERS["support_reply"] is notifications.fan_out_support_reply
    assert periodic.SUPPORT_CLOSE in jobs.HANDLERS


# --- the 7-day close --------------------------------------------------------------------------


def test_a_thread_closes_7_days_after_its_last_message(db: Session) -> None:
    user = fs.user(db)
    thread = db.get(SupportThread, support.ask(db, user, "Вопрос").thread_id)
    assert thread is not None
    db.execute(
        text(
            "UPDATE support_threads SET status = 'closed', closed_at = now() "
            "WHERE status = 'open' AND id <> :i"
        ),
        {"i": thread.id},
    )
    thread.last_message_at = T
    db.flush()
    assert periodic.close_support_threads(db, T + 7 * DAY - SECOND) == []
    db.refresh(thread)
    assert thread.status == "open" and thread.closed_at is None
    now = T + 7 * DAY + SECOND
    assert periodic.close_support_threads(db, now) == [thread.id]
    db.refresh(thread)
    assert (thread.status, thread.closed_at) == ("closed", now)


def test_any_message_restarts_the_7_days(db: Session) -> None:
    admin = make_admin(db)
    user = fs.user(db)
    thread_id = support.ask(db, user, "Вопрос").thread_id
    db.execute(
        text("UPDATE support_threads SET last_message_at = :t WHERE id = :i"),
        {"t": T, "i": thread_id},
    )
    support.reply(db, admin, thread_id, "Ответ")  # now: long after T
    assert thread_id not in periodic.close_support_threads(db, T + 8 * DAY)


# --- account deletion (builder answer 1, PR A review M2) --------------------------------------


def test_deleting_an_account_deletes_its_threads_and_its_guest_threads(db: Session) -> None:
    p = person(db)
    own = support.ask(db, p.user, "Мой вопрос").thread_id
    guest_ask(db, p.email.upper(), "Вопрос гостем")
    as_guest = threads_of(db, guest_email=p.email)[0].id
    stranger = guest_email()
    guest_ask(db, stranger, "Чужой вопрос")
    delete_account(db, p.user)
    assert db.get(SupportThread, own) is None and db.get(SupportThread, as_guest) is None
    gone = select(func.count()).where(SupportMessage.thread_id.in_([own, as_guest]))
    assert db.scalar(gone) == 0
    assert len(threads_of(db, guest_email=stranger)) == 1


# --- pages ------------------------------------------------------------------------------------


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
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


def test_every_page_links_ask_a_question(web: TestClient) -> None:
    for path in ("/", "/signin", "/support"):
        assert 'href="/support"' in web.get(path).text, path


def test_a_guest_asks_by_email_and_never_reads_a_thread(web: TestClient, db: Session) -> None:
    as_user(web, db, None)
    page = web.get("/support")
    assert page.status_code == 200 and 'name="email"' in page.text
    email = guest_email()
    r = web.post("/support", data=form(email=email, text="Вопрос гостя"))
    assert r.status_code == 303 and r.headers["location"] == "/support?sent=1"
    assert 'id="support-sent"' in web.get(r.headers["location"]).text
    [thread] = threads_of(db, guest_email=email)
    r = web.get(f"/support/{thread.id}")
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")
    assert web.get(f"/support/{thread.id}/messages").status_code == 404
    r = web.post(f"/support/{thread.id}/send", data=form(text="Ещё"))
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")
    assert bodies(db, thread.id) == ["Вопрос гостя"]
    # Nothing on the guest's page tells whether that email already had a thread.
    again = web.post("/support", data=form(email=email, text="Ещё вопрос"))
    assert again.headers["location"] == "/support?sent=1"


def test_guest_form_errors_are_friendly(web: TestClient, db: Session) -> None:
    as_user(web, db, None)
    r = web.post("/support", data=form(email="nope", text="Вопрос"))
    assert r.status_code == 422 and "Проверьте email" in r.text
    r = web.post("/support", data=form(email=guest_email(), text="x" * 2001))
    assert r.status_code == 422 and "от 1 до 2000" in r.text
    for _ in range(10):
        assert web.post("/support", data=form(email=guest_email(), text="В")).status_code == 303
    r = web.post("/support", data=form(email=guest_email(), text="В"))
    assert r.status_code == 429 and "Попробуйте завтра" in r.text


def test_the_per_email_limit_holds_across_ips_on_the_site(
    web: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused hits must persist between requests (the route does not roll them back)."""
    from app.core.config import get_settings

    monkeypatch.setenv("CLIENT_IP_HEADER", "X-Test-IP")
    get_settings.cache_clear()
    as_user(web, db, None)
    victim = guest_email()
    for n, ip in enumerate(("10.0.0.1", "10.0.0.2", "10.0.0.1")):
        r = web.post("/support", data=form(email=victim, text=f"В {n}"), headers={"X-Test-IP": ip})
        assert r.status_code == 303
    r = web.post("/support", data=form(email=victim, text="Ещё"), headers={"X-Test-IP": "10.0.0.2"})
    assert r.status_code == 429
    r = web.post(
        "/support", data=form(email=victim.upper(), text="Ещё"), headers={"X-Test-IP": "10.9.9.9"}
    )
    assert r.status_code == 429
    [thread] = threads_of(db, guest_email=victim)
    assert len(bodies(db, thread.id)) == 3


def test_a_user_asks_and_lands_on_their_thread(web: TestClient, db: Session) -> None:
    user = fs.user(db)
    as_user(web, db, user)
    page = web.get("/support")
    assert 'name="email"' not in page.text
    r = web.post("/support", data=form(text="Мой <b>вопрос</b>"))
    [thread] = threads_of(db, user_id=user.id)
    assert r.status_code == 303 and r.headers["location"] == f"/support/{thread.id}#support-end"
    html = web.get(f"/support/{thread.id}").text
    assert "Мой &lt;b&gt;вопрос&lt;/b&gt;" in html
    assert html.index("/static/js/htmx.min.js") < html.index("/static/js/support-poll.js")
    assert f'data-poll-url="/support/{thread.id}/messages"' in html
    assert f"/support/{thread.id}" in web.get("/support").text
    r = web.post(f"/support/{thread.id}/send", data=form(text="Дополнение"))
    assert r.status_code == 303
    assert bodies(db, thread.id) == ["Мой <b>вопрос</b>", "Дополнение"]


def test_polling_returns_only_new_messages(web: TestClient, db: Session) -> None:
    admin = make_admin(db)
    user = fs.user(db)
    first = support.ask(db, user, "Вопрос")
    as_user(web, db, user)
    url = f"/support/{first.thread_id}/messages"
    assert web.get(f"{url}?after={first.id}").status_code == 204
    reply = support.reply(db, admin, first.thread_id, "Ответ поддержки")
    db.commit()
    r = web.get(f"{url}?after={first.id}")
    assert r.status_code == 200 and f'data-message-id="{reply.message_id}"' in r.text
    assert "Ответ поддержки" in r.text and "Вопрос" not in r.text
    assert "no-store" in r.headers["cache-control"]
    assert admin.name not in r.text  # the admin is never named


def test_someone_else_gets_404_for_every_thread_route(web: TestClient, db: Session) -> None:
    owner, other = fs.user(db), fs.user(db)
    thread_id = support.ask(db, owner, "Личный вопрос").thread_id
    guest_ask(db, guest_email(), "Вопрос гостя")
    guest_thread = db.scalar(select(func.max(SupportThread.id)))
    as_user(web, db, other)
    for tid in (thread_id, guest_thread, 2**31 - 1):
        for r in (
            web.get(f"/support/{tid}"),
            web.get(f"/support/{tid}/messages"),
            web.post(f"/support/{tid}/send", data=form(text="Чужое")),
        ):
            assert r.status_code == 404, (tid, r.request.url)
            assert "Личный вопрос" not in r.text and "Вопрос гостя" not in r.text
    assert bodies(db, thread_id) == ["Личный вопрос"]
    assert "Личный вопрос" not in web.get("/support").text


def test_sending_to_a_closed_thread_is_a_friendly_409(web: TestClient, db: Session) -> None:
    user = fs.user(db)
    thread_id = support.ask(db, user, "Вопрос").thread_id
    close(db, db.get(SupportThread, thread_id))  # type: ignore[arg-type]
    as_user(web, db, user)
    page = web.get(f"/support/{thread_id}")
    assert page.status_code == 200 and 'action="/support/' not in page.text
    assert "data-poll-url" not in page.text  # M1: nothing to poll for on a closed thread
    r = web.post(f"/support/{thread_id}/send", data=form(text="Ещё"))
    assert r.status_code == 409 and "уже закрыт" in r.text
    assert bodies(db, thread_id) == ["Вопрос"]


def test_every_post_needs_the_csrf_token(web: TestClient, db: Session) -> None:
    user = fs.user(db)
    thread_id = support.ask(db, user, "Вопрос").thread_id
    admin = make_admin(db)
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, admin, kind="admin"))
    as_user(web, db, user)
    posts = ("/support", f"/support/{thread_id}/send", f"/admin/support/{thread_id}/reply")
    for url in posts:
        for data in ({"text": "x", "email": guest_email()}, {"text": "x", "csrf_token": "bad"}):
            assert web.post(url, data=data).status_code == 403, url
    web.cookies.delete(SITE_COOKIE)
    assert web.post("/support", data={"email": guest_email(), "text": "x"}).status_code == 403
    assert bodies(db, thread_id) == ["Вопрос"]


# --- admin pages ------------------------------------------------------------------------------


@pytest.fixture
def admin(web: TestClient, db: Session) -> User:
    user = make_admin(db)
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, user, kind="admin"))
    db.commit()
    return user


def test_non_admins_never_reach_admin_support(web: TestClient, db: Session) -> None:
    thread_id = support.ask(db, fs.user(db), "Вопрос").thread_id
    site_user, admin_user = fs.user(db), make_admin(db)
    for cookie in (None, auth.open_session(db, site_user), auth.open_session(db, admin_user)):
        web.cookies.delete(SITE_COOKIE)
        if cookie:
            web.cookies.set(SITE_COOKIE, cookie)
        db.commit()
        for path in ("/admin/support", f"/admin/support/{thread_id}"):
            assert web.get(path).status_code == 404, path
        r = web.post(f"/admin/support/{thread_id}/reply", data=form(text="Ответ"))
        assert r.status_code == 404
    assert bodies(db, thread_id) == ["Вопрос"]


def test_the_admin_list_is_open_threads_newest_activity_first(
    web: TestClient, db: Session, admin: User
) -> None:
    db.execute(
        text(
            "UPDATE support_threads SET status = 'closed', closed_at = now() WHERE status = 'open'"
        )
    )
    old = support.ask(db, fs.user(db), "Старый").thread_id
    email = guest_email()
    guest_ask(db, email, "Гостевой")
    new = threads_of(db, guest_email=email)[0].id
    closed = support.ask(db, fs.user(db), "Закрытый").thread_id
    db.execute(
        text(
            "UPDATE support_threads SET last_message_at = now() - interval '1 hour' WHERE id = :i"
        ),
        {"i": old},
    )
    close(db, db.get(SupportThread, closed))  # type: ignore[arg-type]
    db.commit()
    html = web.get("/admin/support").text
    assert html.index(f'id="support-{new}"') < html.index(f'id="support-{old}"')
    assert f'id="support-{closed}"' not in html
    assert email in html  # the guest's email, to admins only


def test_the_admin_replies_and_sees_the_limit_notice(
    web: TestClient, db: Session, admin: User
) -> None:
    email = guest_email()
    guest_ask(db, email, "Вопрос")
    thread_id = threads_of(db, guest_email=email)[0].id
    db.commit()
    page = web.get(f"/admin/support/{thread_id}")
    assert page.status_code == 200 and email in page.text and "Вопрос" in page.text
    for i in range(10):
        r = web.post(f"/admin/support/{thread_id}/reply", data=form(text=f"Ответ {i}"))
        assert r.status_code == 303
        assert r.headers["location"] == f"/admin/support/{thread_id}?done=support_replied"
    r = web.post(f"/admin/support/{thread_id}/reply", data=form(text="Ответ 10"))
    assert r.headers["location"].endswith("done=support_reply_not_sent")
    assert "уведомление не отправлено" in web.get(r.headers["location"]).text
    assert len(bodies(db, thread_id)) == 12
    r = web.post(f"/admin/support/{thread_id}/reply", data=form(text=""))
    assert r.status_code == 422 and "от 1 до 2000" in r.text
    assert web.post("/admin/support/999999999/reply", data=form(text="x")).status_code == 404
    assert web.get("/admin/support/999999999").status_code == 404


def test_the_guest_email_is_never_on_a_site_page(web: TestClient, db: Session) -> None:
    email = guest_email()
    guest_ask(db, email, "Вопрос")
    as_user(web, db, fs.user(db))
    for path in ("/", "/support"):
        assert email not in web.get(path).text


def test_a_guest_reply_without_an_email_provider_says_so(
    web: TestClient, db: Session, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: before a provider exists (PRODUCT_RULES A4) the admin is not told "sent"."""
    from app.services import email as email_svc

    email = guest_email()
    guest_ask(db, email, "Вопрос")
    thread_id = threads_of(db, guest_email=email)[0].id
    user_thread = support.ask(db, fs.user(db), "Вопрос").thread_id
    db.commit()
    monkeypatch.setattr(email_svc, "get_email_sender", email_svc.UnconfiguredEmailSender)
    r = web.post(f"/admin/support/{thread_id}/reply", data=form(text="Ответ"))
    assert r.headers["location"].endswith("done=support_reply_no_mail")
    page = web.get(r.headers["location"]).text
    assert "почта не настроена" in page and "Ответ отправлен" not in page
    # A signed-in user sees the reply on the site: the usual banner.
    r = web.post(f"/admin/support/{user_thread}/reply", data=form(text="Ответ"))
    assert r.headers["location"].endswith("done=support_replied")


# --- lock order against account deletion (PR B review I1) -------------------------------------


def _waiting_on_a_lock(factory, pid: int) -> bool:  # type: ignore[no-untyped-def]
    with factory() as s:
        return bool(
            s.scalar(
                text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :p"),
                {"p": pid},
            )
        )


def test_a_stale_user_object_cannot_ask_after_the_account_is_deleted(db: Session) -> None:
    """`ask` and `send` re-read the account under the lock, not the object of the request."""
    user = fs.user(db)
    thread_id = support.ask(db, user, "Вопрос").thread_id
    db.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": user.id})
    assert user.deleted_at is None  # the request's stale object
    for call in (
        lambda: support.ask(db, user, "Ещё"),
        lambda: support.send(db, user, thread_id, "Ещё"),
    ):
        with pytest.raises(SupportError) as exc:
            call()
        assert exc.value.code == "not_found"
    assert bodies(db, thread_id) == ["Вопрос"]


def _cleanup(factory, user_id: int, thread_ids: list[int]) -> None:  # type: ignore[no-untyped-def]
    with factory() as s:
        s.execute(text("DELETE FROM support_threads WHERE user_id = :u"), {"u": user_id})
        for tid in thread_ids:
            s.execute(
                text(
                    "DELETE FROM jobs WHERE kind = 'admin_alert' AND "
                    "(payload->>'support_thread_id')::int = :t"
                ),
                {"t": tid},
            )
        s.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
        s.commit()


def _wait_until_blocked(factory, t, pids: list[int]) -> None:  # type: ignore[no-untyped-def]
    for _ in range(200):
        if pids and _waiting_on_a_lock(factory, pids[0]):
            return
        t.join(timeout=0.05)
    raise AssertionError("the second session never waited on a lock")


def test_a_deletion_waits_for_a_question_in_flight_and_removes_it() -> None:
    """The review's deadlock case: the user has an open thread; a question is in flight (user
    FOR SHARE, thread FOR UPDATE, message added) when the deletion starts. The deletion must
    wait for it, then delete the thread; `lock_timeout` turns a deadlock into an error."""
    import threading

    from app.core.db import get_sessionmaker
    from app.services import accounts
    from app.services.storage import get_storage

    factory = get_sessionmaker()
    with factory() as s:
        user = fs.user(s)
        s.commit()
        user_id = user.id
    with factory() as s:
        old = support.ask(s, s.get(User, user_id), "Старый вопрос").thread_id  # type: ignore[arg-type]
        s.commit()
    out: list[str] = []
    pids: list[int] = []

    def deleting() -> None:
        try:
            with factory() as s:
                pids.append(s.scalar(text("SELECT pg_backend_pid()")))  # type: ignore[arg-type]
                s.execute(text("SET LOCAL lock_timeout = '20s'"))
                accounts.delete_account(s, get_storage(), s.get(User, user_id))  # type: ignore[arg-type]
                s.commit()
            out.append("ok")
        except Exception as exc:
            out.append(type(exc).__name__)

    asking = factory()
    try:
        asking.execute(text("SET LOCAL lock_timeout = '20s'"))
        message = support.ask(asking, asking.get(User, user_id), "Новый вопрос")  # type: ignore[arg-type]
        assert message.thread_id == old
        t = threading.Thread(target=deleting)
        t.start()
        _wait_until_blocked(factory, t, pids)
        asking.commit()
        t.join(timeout=30)
        assert out == ["ok"]
        with factory() as s:
            assert s.get(SupportThread, old) is None
            assert s.scalar(select(func.count()).where(SupportMessage.thread_id == old)) == 0
            assert s.get(User, user_id).deleted_at is not None  # type: ignore[union-attr]
    finally:
        asking.close()
        _cleanup(factory, user_id, [old])


@pytest.mark.parametrize("has_open_thread", [False, True])
def test_a_question_racing_a_deletion_is_refused_and_leaves_nothing(has_open_thread: bool) -> None:
    """The review's two cases. The deletion holds the user row FOR UPDATE (as
    `accounts.delete_account`) when a question from another tab, with a stale user object,
    starts; the question must wait on the user row before touching any thread. Then the
    deletion deletes the threads and commits: no deadlock (with an open thread) and no thread
    left behind (without one); the question is refused."""
    import threading

    from app.core.db import get_sessionmaker

    factory = get_sessionmaker()
    with factory() as s:
        user = fs.user(s)
        s.commit()
        user_id = user.id
    threads: list[int] = []
    if has_open_thread:
        with factory() as s:
            threads.append(support.ask(s, s.get(User, user_id), "Старый").thread_id)  # type: ignore[arg-type]
            s.commit()
    out: list[str] = []
    pids: list[int] = []
    asking = factory()
    stale = asking.get(User, user_id)
    assert stale is not None and stale.deleted_at is None
    asking.commit()  # the request loaded its user before the deletion

    def ask() -> None:
        try:
            pids.append(asking.scalar(text("SELECT pg_backend_pid()")))  # type: ignore[arg-type]
            asking.execute(text("SET LOCAL lock_timeout = '20s'"))
            support.ask(asking, stale, "Вопрос")
            asking.commit()
            out.append("ok")
        except SupportError as exc:
            asking.rollback()
            out.append(exc.code)
        except Exception as exc:
            asking.rollback()
            out.append(type(exc).__name__)

    deleting = factory()
    try:
        deleting.execute(text("SET LOCAL lock_timeout = '20s'"))
        deleting.execute(text("SELECT id FROM users WHERE id = :u FOR UPDATE"), {"u": user_id})
        t = threading.Thread(target=ask)
        t.start()
        _wait_until_blocked(factory, t, pids)
        # The deletion's next steps: the user's threads, then the account row.
        deleting.execute(text("DELETE FROM support_threads WHERE user_id = :u"), {"u": user_id})
        deleting.execute(
            text("UPDATE users SET deleted_at = now(), email = NULL, name = NULL WHERE id = :u"),
            {"u": user_id},
        )
        deleting.commit()
        t.join(timeout=30)
        assert out == ["not_found"]
        with factory() as s:
            left = s.scalar(select(func.count()).where(SupportThread.user_id == user_id))
            assert left == 0
    finally:
        deleting.close()
        asking.close()
        _cleanup(factory, user_id, threads)
