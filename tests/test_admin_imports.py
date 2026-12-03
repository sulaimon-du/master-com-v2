"""Task 10 (spec Part 4, R-015, R-016, R-029): "Remove my data" decided by the admin, and the
admin screens for CSV imports and removal requests.

The app runs on the rolled-back test session; the admin session is opened directly (the sign-in
flow is covered by tests/test_admin_auth.py).
"""

import re
import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.time import utcnow
from app.models import (
    AdminAction,
    Complaint,
    DataRemovalRequest,
    ImportBatch,
    ImportBlocklist,
    ImportRow,
    Job,
    MasterArea,
    MasterProfile,
    MasterSearch,
    MasterSpecialty,
    ProfileClaim,
    User,
)
from app.models.jobs import NOTIFY
from app.services import auth, complaints, imports, moderation, notifications, rate_limit
from app.services.imports import RemovalError
from app.services.moderation import ModerationError
from tests import feed_support as fs
from tests.test_admin_pages import (
    ADMIN_COOKIE,
    HTMX,
    SITE_COOKIE,
    TOKEN,
    assert_clean,
    form,
    make_admin,
)
from tests.test_admin_pages import web as web
from tests.test_imports_service import a_phone, a_url, admin_user, csv_bytes, line
from tests.test_notifications import FakeTelegram, Mailbox

IP = "203.0.113.7"
SITE = "https://ustoiman.example"
SECRET = "КОНТАКТ-ЗАЯВИТЕЛЯ"


def imported(db: Session, *, phone: str | None = None, url: str | None = None) -> MasterProfile:
    """An unclaimed, published profile made by a real import."""
    admin = admin_user(db)
    body = csv_bytes(line(name="Импортный Мастер", phone=phone, url=url))
    batch = imports.preview(db, admin, "m.csv", body)
    assert imports.confirm(db, admin, batch.id).created == 1
    return db.scalars(
        select(MasterProfile)
        .where(MasterProfile.origin == "import")
        .order_by(MasterProfile.id.desc())
    ).first()  # type: ignore[return-value]


def pending(db: Session, profile: MasterProfile) -> list[DataRemovalRequest]:
    return list(
        db.scalars(
            select(DataRemovalRequest)
            .where(
                DataRemovalRequest.master_id == profile.id,
                DataRemovalRequest.status == "pending",
            )
            .execution_options(populate_existing=True)
        )
    )


def alert_jobs(db: Session) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.kind == "admin_alert").order_by(Job.id)))


def actions(db: Session) -> list[tuple[str, int | None]]:
    rows = db.execute(select(AdminAction.action, AdminAction.admin_id).order_by(AdminAction.id))
    return [(a, i) for a, i in rows]


def ask(db: Session, profile: MasterProfile, **kw: str | None) -> DataRemovalRequest:
    kw.setdefault("contact", None)
    kw.setdefault("message", None)
    return imports.request_removal(db, profile.slug, ip=kw.pop("ip", None) or IP, **kw)  # type: ignore[arg-type]


# --- the request ------------------------------------------------------------------------------


def test_a_request_hides_the_profile_at_once_and_alerts(db: Session) -> None:
    profile = imported(db)
    row = ask(db, profile, contact="  +992 90 000 00 00 ", message="Уберите\x00 меня")
    assert row.status == "pending"
    assert (row.contact, row.message) == ("+992 90 000 00 00", "Уберите меня")
    db.refresh(profile)
    assert profile.hidden_at is not None
    assert ("auto_hide_removal_request", None) in actions(db)
    [job] = alert_jobs(db)
    assert job.payload == {"removal_id": row.id}


def test_a_second_request_merges_into_the_first(db: Session) -> None:
    profile = imported(db)
    first = ask(db, profile, message="Первое")
    second = ask(db, profile, contact="mail@example.com", message="Второе")
    assert second.id == first.id
    [row] = pending(db, profile)
    assert row.contact == "mail@example.com"
    assert row.message is not None and "Первое" in row.message and "Второе" in row.message
    assert len(alert_jobs(db)) == 1
    hides = [a for a, _ in actions(db) if a == "auto_hide_removal_request"]
    assert hides == ["auto_hide_removal_request"]


def test_a_merged_message_never_grows_past_the_cap(db: Session) -> None:
    profile = imported(db)
    for n in range(imports.REMOVAL_DAILY_LIMIT):
        ask(db, profile, message=str(n) * imports.REMOVAL_MESSAGE_MAX)
    [row] = pending(db, profile)
    assert row.message is not None and len(row.message) <= imports.REMOVAL_MERGED_MAX


def test_contact_and_message_are_optional_and_checked(db: Session) -> None:
    profile = imported(db)
    for kw, code in (
        ({"contact": "x" * (imports.REMOVAL_CONTACT_MAX + 1)}, "contact"),
        ({"contact": "a\nb"}, "contact"),
        ({"message": "x" * (imports.REMOVAL_MESSAGE_MAX + 1)}, "message"),
    ):
        with pytest.raises(RemovalError) as exc:
            ask(db, profile, **kw)
        assert exc.value.code == code
    assert pending(db, profile) == []
    row = ask(db, profile, contact="", message="   ")
    assert (row.contact, row.message) == (None, None)


def test_only_unclaimed_imports_take_a_request(db: Session) -> None:
    _, own = fs.master(db, cities=("dushanbe",))
    for slug in (own.slug, "no-such-profile"):
        with pytest.raises(RemovalError) as exc:
            imports.request_removal(db, slug, ip=IP, contact=None, message=None)
        assert exc.value.code == "not_found"
    assert alert_jobs(db) == []


def test_requests_are_limited_per_address(db: Session) -> None:
    profiles = [imported(db) for _ in range(imports.REMOVAL_DAILY_LIMIT + 1)]
    for p in profiles[:-1]:
        ask(db, p)
    with pytest.raises(RemovalError) as exc:
        ask(db, profiles[-1])
    assert exc.value.code == "rate_limited"
    assert pending(db, profiles[-1]) == []
    ask(db, profiles[-1], ip="198.51.100.1")  # another address


def test_a_request_on_a_profile_an_admin_already_hid_is_taken(db: Session) -> None:
    profile = imported(db)
    moderation.hide_profile(db, admin_user(db), profile.id, "по жалобе")
    ask(db, profile)
    assert len(pending(db, profile)) == 1


# --- approve and reject -----------------------------------------------------------------------


def test_approve_deletes_the_profile_and_blocks_a_reimport(db: Session) -> None:
    phone, url = a_phone(), a_url()
    profile = imported(db, phone=phone, url=url)
    profile_id = profile.id
    complaint = Complaint(
        reporter_id=fs.user(db).id, master_profile_id=profile_id, reason="wrong_number"
    )
    db.add(complaint)
    db.flush()
    complaint_id = complaint.id
    claimer = fs.user(db)
    db.add(ProfileClaim(master_id=profile_id, user_id=claimer.id, phone=phone))
    db.flush()
    [import_row] = db.scalars(select(ImportRow).where(ImportRow.master_id == profile_id)).all()
    import_row_id = import_row.id
    for model in (MasterSearch, MasterSpecialty, MasterArea):
        assert db.scalar(
            select(func.count()).select_from(model).where(model.master_id == profile_id)
        )
    row = ask(db, profile, contact="+992 90 000 00 00", message="Удалите меня")
    admin = admin_user(db)
    imports.approve_removal(db, admin, row.id, "просьба человека")
    db.expire_all()
    assert db.get(MasterProfile, profile_id) is None
    for model in (MasterSearch, MasterSpecialty, MasterArea, ProfileClaim):
        left = select(func.count()).select_from(model).where(model.master_id == profile_id)
        assert db.scalar(left) == 0, model
    assert db.get(ImportRow, import_row_id).master_id is None  # type: ignore[union-attr]
    assert db.get(Complaint, complaint_id) is None  # R-018: deleted with the profile
    done = db.get(DataRemovalRequest, row.id)
    assert done is not None
    assert (done.status, done.resolved_by_id, done.resolution_note) == (
        "done",
        admin.id,
        "просьба человека",
    )
    assert done.resolved_at is not None and done.master_id is None
    assert (done.contact, done.message) == (None, None)  # the person's data goes too
    logged = db.execute(
        select(AdminAction.action, AdminAction.target_type, AdminAction.target_id)
        .where(AdminAction.action.in_(("approve_removal", "delete_profile")))
        .order_by(AdminAction.id)
    ).all()
    assert [tuple(r) for r in logged] == [
        ("approve_removal", "removal_request", row.id),
        ("delete_profile", "master_profile", profile_id),
    ]
    stored = set(db.scalars(select(ImportBlocklist.value_sha256)))
    assert imports.blocklist_hmac("phone", phone) in stored
    assert imports.blocklist_hmac("source_url", url) in stored
    assert ("approve_removal", admin.id) in actions(db)
    # The same person in a later file: blocked by phone, and by page with another phone.
    again = imports.preview(
        db,
        admin,
        "m.csv",
        csv_bytes(
            line(phone=phone), line(url=url.replace("https://", "https://WWW.") + "/?utm_source=x")
        ),
    )
    statuses = [(r.status, r.data) for r in imports.batch_view(db, again.id).rows]  # type: ignore[union-attr]
    assert statuses == [("blocked", None), ("blocked", None)]


def test_approve_and_reject_twice_are_stale(db: Session) -> None:
    admin = admin_user(db)
    row = ask(db, imported(db))
    imports.approve_removal(db, admin, row.id, None)
    for act in (imports.approve_removal, imports.reject_removal):
        with pytest.raises(ModerationError) as exc:
            act(db, admin, row.id, None)
        assert exc.value.code == "stale"
    with pytest.raises(ModerationError) as exc:
        imports.approve_removal(db, admin, 2**62, None)
    assert exc.value.code == "not_found"


def test_a_profile_claimed_meanwhile_is_never_deleted(db: Session) -> None:
    profile = imported(db)
    row = ask(db, profile)
    owner = fs.user(db)
    profile.user_id, profile.claimed_at = owner.id, utcnow()
    db.flush()
    with pytest.raises(ModerationError) as exc:
        imports.approve_removal(db, admin_user(db), row.id, None)
    assert exc.value.code == "claimed"
    assert db.get(MasterProfile, profile.id) is not None


def test_approve_fails_closed_without_the_blocklist_secret(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = imported(db)
    row = ask(db, profile)
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    with pytest.raises(imports.BlocklistSecretMissing):
        imports.approve_removal(db, admin_user(db), row.id, None)
    db.expire_all()
    assert db.get(MasterProfile, profile.id) is not None
    assert db.get(DataRemovalRequest, row.id).status == "pending"  # type: ignore[union-attr]


def test_reject_lifts_the_automatic_hide(db: Session) -> None:
    profile = imported(db)
    row = ask(db, profile)
    admin = admin_user(db)
    imports.reject_removal(db, admin, row.id, "не тот человек")
    db.refresh(profile)
    assert profile.hidden_at is None
    done = db.get(DataRemovalRequest, row.id)
    assert done is not None and (done.status, done.resolution_note) == (
        "rejected",
        "не тот человек",
    )
    assert [a for a, _ in actions(db)][-2:] == ["reject_removal", "unhide_profile"]


def test_reject_keeps_a_hide_made_by_an_admin_or_a_wrong_number(db: Session) -> None:
    admin = admin_user(db)
    by_hand = imported(db)
    moderation.hide_profile(db, admin, by_hand.id, "фейк")
    row = ask(db, by_hand)
    imports.reject_removal(db, admin, row.id, None)
    db.refresh(by_hand)
    assert by_hand.hidden_at is not None

    reported = imported(db)
    row = ask(db, reported)
    db.add(
        Complaint(reporter_id=fs.user(db).id, master_profile_id=reported.id, reason="wrong_number")
    )
    db.flush()
    imports.reject_removal(db, admin, row.id, None)
    db.refresh(reported)
    assert reported.hidden_at is not None


# Both automatic reasons on one profile: the second finds it hidden already and logs nothing,
# yet deciding both, in either order, must show the profile again (an admin's hide still wins).


def _wrong_number(db: Session, profile: MasterProfile) -> Complaint:
    return complaints.file(db, fs.user(db), "master_profile", profile.id, "wrong_number", None)


def _dismiss(db: Session, admin: User, complaint: Complaint) -> None:
    moderation.resolve_complaint(db, admin, complaint.id, "dismissed", None, None)


@pytest.mark.parametrize("first", ["removal", "wrong_number"])
@pytest.mark.parametrize("decide_first", ["removal", "wrong_number"])
def test_two_automatic_hides_are_lifted_once_both_are_decided(
    db: Session, first: str, decide_first: str
) -> None:
    admin = admin_user(db)
    profile = imported(db)
    if first == "removal":
        removal = ask(db, profile)
        # The profile is hidden now, so the form would refuse; a complaint filed from a page
        # opened just before lands like this (its hide is stale and logs nothing).
        complaint = Complaint(
            reporter_id=fs.user(db).id, master_profile_id=profile.id, reason="wrong_number"
        )
        db.add(complaint)
        db.flush()
    else:
        complaint = _wrong_number(db, profile)
        removal = ask(db, profile)
    deciders = {
        "removal": lambda: imports.reject_removal(db, admin, removal.id, None),
        "wrong_number": lambda: _dismiss(db, admin, complaint),
    }
    deciders[decide_first]()
    db.refresh(profile)
    assert profile.hidden_at is not None  # the other reason still waits
    deciders["wrong_number" if decide_first == "removal" else "removal"]()
    db.refresh(profile)
    assert profile.hidden_at is None


def test_an_admin_hide_after_an_automatic_one_still_wins(db: Session) -> None:
    admin = admin_user(db)
    profile = imported(db)
    removal = ask(db, profile)
    moderation.unhide_profile(db, admin, profile.id, None)
    moderation.hide_profile(db, admin, profile.id, "фейк")
    removal_two = ask(db, profile)  # merges into the pending one
    assert removal_two.id == removal.id
    imports.reject_removal(db, admin, removal.id, None)
    db.refresh(profile)
    assert profile.hidden_at is not None


def test_the_message_is_cleaned_like_review_text(db: Session) -> None:
    profile = imported(db)
    row = ask(db, profile, message="Уберите\r\nменя\u200b \u202eпожалуйста\u202c\x00")
    assert row.message == "Уберите\nменя пожалуйста"
    with pytest.raises(RemovalError) as exc:
        ask(db, profile, message="звонок\x07")
    assert exc.value.code == "message"
    assert ask(db, profile, message="\u200b\u2066").message == "Уберите\nменя пожалуйста"


def test_notes_are_checked(db: Session) -> None:
    row = ask(db, imported(db))
    with pytest.raises(ModerationError) as exc:
        imports.reject_removal(db, admin_user(db), row.id, "x" * 1001)
    assert exc.value.code == "bad_input"


# --- the alert --------------------------------------------------------------------------------


@pytest.fixture
def tg(monkeypatch: pytest.MonkeyPatch) -> FakeTelegram:
    from app.services import telegram_send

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


def an_admin(db: Session) -> User:
    admin = make_admin(db)
    admin.email_verified_at = utcnow()
    db.flush()
    return admin


def notify_jobs(db: Session) -> list[Job]:
    return list(
        db.scalars(
            select(Job)
            .where(Job.kind == NOTIFY, Job.payload["event"].as_string() == "admin_alert")
            .order_by(Job.id)
        )
    )


def test_removal_alert_names_no_one_and_links_the_queue(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    db.execute(text("UPDATE users SET is_admin = false WHERE is_admin"))
    an_admin(db)
    row = ask(db, imported(db), contact=SECRET, message=SECRET)
    [job] = alert_jobs(db)
    notifications.fan_out_admin_alert(db, job.payload)
    sent = notify_jobs(db)
    assert {j.payload["removal_id"] for j in sent} == {row.id}
    for j in sent:
        notifications.handle_notify(db, j.payload)
    assert len(tg.sent) == 1 and len(mail.sent) == 1
    for body in (tg.sent[0][1]["text"], mail.sent[0].body, mail.sent[0].subject):
        assert SECRET not in body and "Импортный" not in body
    assert f"{SITE}/admin/removals" in tg.sent[0][1]["text"]
    assert "удален" in mail.sent[0].subject.lower()


def test_removal_alert_is_dropped_once_decided(db: Session, tg: FakeTelegram) -> None:
    db.execute(text("UPDATE users SET is_admin = false WHERE is_admin"))
    admin = an_admin(db)
    row = ask(db, imported(db))
    [job] = alert_jobs(db)
    notifications.fan_out_admin_alert(db, job.payload)
    imports.reject_removal(db, admin, row.id, None)
    for j in notify_jobs(db):
        notifications.handle_notify(db, j.payload)
    assert tg.sent == []
    before = len(notify_jobs(db))
    notifications.fan_out_admin_alert(db, job.payload)
    assert len(notify_jobs(db)) == before


# --- admin screens ----------------------------------------------------------------------------

CSV = "text/csv"


@pytest.fixture
def admin(web: TestClient, db: Session) -> User:
    user = make_admin(db)
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, user, kind="admin"))
    db.commit()  # a savepoint: a route's rollback after a refused action keeps it
    return user


def upload(web: TestClient, body: bytes, name: str = "masters.csv", **kw):  # type: ignore[no-untyped-def]
    return web.post(
        "/admin/imports",
        data={"csrf_token": TOKEN},
        files={"file": (name, body, CSV)},
        **kw,
    )


def a_batch(db: Session) -> ImportBatch:
    batch = imports.preview(db, admin_user(db), "m.csv", csv_bytes(line()))
    db.commit()
    return batch


def a_removal(db: Session) -> DataRemovalRequest:
    row = ask(db, imported(db), contact="<b>" + SECRET + "</b>", message="<script>x</script>")
    db.commit()
    return row


def paths(db: Session) -> tuple[list[str], list[str]]:
    batch, removal = a_batch(db), a_removal(db)
    gets = ["/admin/imports", f"/admin/imports/{batch.id}", "/admin/removals"]
    posts = [
        f"/admin/imports/{batch.id}/confirm",
        f"/admin/imports/{batch.id}/discard",
        f"/admin/removals/{removal.id}/approve",
        f"/admin/removals/{removal.id}/reject",
    ]
    return gets, posts


def test_screens_are_404_for_everyone_but_an_admin(web: TestClient, db: Session) -> None:
    gets, posts = paths(db)
    site_user, admin_user_ = fs.user(db), make_admin(db)
    for cookie in (None, auth.open_session(db, site_user), auth.open_session(db, admin_user_)):
        web.cookies.delete(SITE_COOKIE)
        if cookie:
            web.cookies.set(SITE_COOKIE, cookie)
        for path in gets:
            assert web.get(path).status_code == 404, path
        for path in posts:
            assert web.post(path, data=form()).status_code == 404, path
            assert web.post(path, data=form(), headers=HTMX).status_code == 404, path
        assert upload(web, csv_bytes(line())).status_code == 404
    batch_id = int(posts[0].split("/")[3])
    assert db.get(ImportBatch, batch_id).status == "preview"  # type: ignore[union-attr]
    assert [a for a, _ in actions(db) if a in ("discard_import", "approve_removal")] == []
    assert [a for a, _ in actions(db)].count("confirm_import") == 1  # a_removal's own import


def test_posts_need_the_csrf_token(web: TestClient, db: Session, admin: User) -> None:
    _, posts = paths(db)
    before = actions(db)
    for path in posts:
        assert web.post(path, data={}).status_code == 403, path
        assert web.post(path, data={"csrf_token": "wrong"}).status_code == 403, path
    r = web.post("/admin/imports", files={"file": ("m.csv", csv_bytes(line()), CSV)})
    assert r.status_code == 403
    assert actions(db) == before


def test_every_screen_renders_clean(web: TestClient, db: Session, admin: User) -> None:
    gets, _ = paths(db)
    for path in gets:
        r = web.get(path)
        assert r.status_code == 200, path
        assert_clean(r.text)
    r = web.get("/admin")
    assert 'href="/admin/removals"' in r.text and 'href="/admin/imports"' in r.text


def test_upload_preview_and_confirm(web: TestClient, db: Session, admin: User) -> None:
    db.execute(text("DELETE FROM master_search"))
    phone = a_phone()
    body = csv_bytes(line(name="Новый Мастер", phone=phone), line(name="X"))
    r = upload(web, body, follow_redirects=False)
    assert r.status_code == 303
    url = r.headers["location"]
    batch_id = int(re.fullmatch(r"/admin/imports/([0-9]+)", url).group(1))  # type: ignore[union-attr]
    page = web.get(url).text
    assert "Новый Мастер" in page and phone in page
    assert "masters.csv" in page
    assert page.count("<tr") >= 3  # header and two rows
    assert 'class="overflow-x-auto' in page  # the table scrolls on a phone, not the page
    r = web.post(f"{url}/confirm", data=form(), follow_redirects=False)
    assert r.status_code == 303
    done = web.get(r.headers["location"]).text
    assert "Создано профилей: 1" in done
    assert db.get(ImportBatch, batch_id).status == "confirmed"  # type: ignore[union-attr]
    assert "Новый Мастер" in web.get("/search?c=dushanbe").text
    # The same click again: a friendly 409, nothing more created.
    r = web.post(f"{url}/confirm", data=form())
    assert r.status_code == 409
    assert "уже" in r.text


def test_discard(web: TestClient, db: Session, admin: User) -> None:
    batch = a_batch(db)
    r = web.post(f"/admin/imports/{batch.id}/discard", data=form(), follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(ImportBatch, batch.id).status == "discarded"  # type: ignore[union-attr]
    assert web.post(f"/admin/imports/{batch.id}/discard", data=form()).status_code == 409
    assert web.post(f"/admin/imports/{2**62}/confirm", data=form()).status_code == 404
    assert web.get(f"/admin/imports/{2**62}").status_code == 404


@pytest.mark.parametrize(
    ("body", "status", "words"),
    [
        (b"\xff\xfe not utf-8", 422, "UTF-8"),
        (b"a,b,c\n1,2,3\n", 422, "name, specialty, city, district, phone, source_url"),
        (b"name,specialty,city,district,phone,source_url\n", 422, "500"),
        (b"", 422, "Первая строка"),
    ],
)
def test_a_bad_file_gets_a_friendly_error(
    web: TestClient,
    db: Session,
    admin: User,
    body: bytes,
    status: int,
    words: str,
) -> None:
    r = upload(web, body)
    assert r.status_code == status
    alert = re.search(r'<p role="alert"[^>]*>(.*?)</p>', r.text, re.S)
    assert alert is not None and words in alert.group(1)


def test_a_file_over_2_mb_gets_a_friendly_error(web: TestClient, admin: User) -> None:
    body = csv_bytes(line()) + b"#" * imports.MAX_BYTES
    r = upload(web, body)
    assert r.status_code == 413
    assert "2 МБ" in r.text and 'role="alert"' in r.text


def test_the_body_cap_is_raised_on_the_upload_path_only() -> None:
    from app.core import body_limit

    assert body_limit.IMPORT_CSV_BYTES == imports.MAX_BYTES
    admin = {"admin": "x"}
    assert body_limit.request_cap("/admin/imports", admin) > 2 * imports.MAX_BYTES
    assert body_limit.request_cap("/admin/imports/1/confirm", admin) == body_limit.DEFAULT_CAP
    assert body_limit.request_cap("/admin/importsx", admin) == body_limit.DEFAULT_CAP


def test_a_missing_file_field_is_a_friendly_error(web: TestClient, admin: User) -> None:
    r = web.post("/admin/imports", data=form())
    assert r.status_code == 422
    assert 'role="alert"' in r.text


def test_upload_without_the_secret_is_refused_in_words(
    web: TestClient,
    db: Session,
    admin: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    r = upload(web, csv_bytes(line()))
    assert r.status_code == 503
    assert "BLOCKLIST_SECRET" in r.text


def test_removal_queue_approve_and_reject(web: TestClient, db: Session, admin: User) -> None:
    first, second = a_removal(db), a_removal(db)
    page = web.get("/admin/removals").text
    assert f'id="removal-{first.id}"' in page and f'id="removal-{second.id}"' in page
    assert "&lt;script&gt;" in page and "<script>x</script>" not in page
    assert page.index(f"removal-{first.id}") < page.index(f"removal-{second.id}")  # oldest first
    profile_id = first.master_id
    r = web.post(
        f"/admin/removals/{first.id}/approve", data=form(note="ок"), follow_redirects=False
    )
    assert r.status_code == 303
    db.expire_all()
    assert db.get(MasterProfile, profile_id) is None
    r = web.post(
        f"/admin/removals/{second.id}/reject", data=form(note="нет"), follow_redirects=True
    )
    assert r.status_code == 200
    assert "Запрос отклонён" in r.text
    assert web.post(f"/admin/removals/{second.id}/reject", data=form()).status_code == 409
    assert web.post(f"/admin/removals/{2**62}/approve", data=form()).status_code == 404
    assert f'id="removal-{second.id}"' not in web.get("/admin/removals").text
    assert ("approve_removal", admin.id) in actions(db)


def test_admin_import_texts_exist_in_both_languages() -> None:
    import json
    from pathlib import Path

    locales = Path(__file__).resolve().parents[1] / "app" / "locales"
    ru = json.loads((locales / "ru.json").read_text(encoding="utf-8"))
    tg = json.loads((locales / "tg.json").read_text(encoding="utf-8"))
    from app.web.admin.imports import FILE_ERRORS

    for key in [
        *FILE_ERRORS.values(),
        "admin.action.approve_removal",
        "admin.action.reject_removal",
        "admin.error_claimed",
        "notify.admin_alert.removal",
        "notify.admin_alert.removal.subject",
    ]:
        assert key in ru and key in tg, key


# --- races: an admin's decision and a guest's request, two real sessions ----------------------


@pytest.fixture
def committed():  # type: ignore[no-untyped-def]
    """An imported profile with a pending removal, committed for real; removed afterwards."""
    from app.core.db import get_sessionmaker

    factory = get_sessionmaker()
    ip = f"192.0.2.{uuid.uuid4().int % 250 + 1}"
    with factory() as s:
        phone, url = a_phone(), a_url()
        profile = imported(s, phone=phone, url=url)
        removal = imports.request_removal(s, profile.slug, ip=ip, contact=None, message=None)
        admin = admin_user(s)
        s.commit()
        ids = {"profile": profile.id, "slug": profile.slug, "removal": removal.id}
        ids |= {"admin": admin.id, "ip": ip, "phone": phone, "url": url}
        batch_admin = s.scalar(
            select(ImportBatch.admin_id)
            .join(ImportRow, ImportRow.batch_id == ImportBatch.id)
            .where(ImportRow.master_id == profile.id)
        )
        ids["batch_admin"] = batch_admin
    yield factory, ids
    with factory() as s:
        removal_ids = list(
            s.scalars(
                select(DataRemovalRequest.id).where(
                    (DataRemovalRequest.master_id == ids["profile"])
                    | (DataRemovalRequest.id == ids["removal"])
                    | (DataRemovalRequest.resolved_by_id == ids["admin"])
                )
            )
        )
        s.execute(delete(Job).where(Job.payload["removal_id"].as_integer().in_(removal_ids)))
        s.execute(delete(DataRemovalRequest).where(DataRemovalRequest.id.in_(removal_ids)))
        s.execute(delete(MasterProfile).where(MasterProfile.id == ids["profile"]))
        s.execute(
            delete(ImportBlocklist).where(
                ImportBlocklist.value_sha256.in_(
                    [
                        imports.blocklist_hmac("phone", ids["phone"]),
                        imports.blocklist_hmac("source_url", ids["url"]),
                    ]
                )
            )
        )
        s.execute(
            delete(AdminAction).where(
                (AdminAction.admin_id.in_([ids["admin"], ids["batch_admin"]]))
                | (
                    (AdminAction.target_type == "master_profile")
                    & (AdminAction.target_id == ids["profile"])
                )
            )
        )
        s.execute(delete(ImportBatch).where(ImportBatch.admin_id == ids["batch_admin"]))
        rate_limit.forget(s, "removal_request", ids["ip"])
        s.execute(delete(User).where(User.id.in_([ids["admin"], ids["batch_admin"]])))
        s.commit()


def _guest_files(factory, ids) -> tuple[threading.Thread, list[str]]:  # type: ignore[no-untyped-def]
    out: list[str] = []

    def run() -> None:
        try:
            with factory() as s:
                imports.request_removal(
                    s, ids["slug"], ip=ids["ip"], contact="guest@example.com", message="Ещё"
                )
                s.commit()
            out.append("ok")
        except RemovalError as exc:
            out.append(exc.code)
        except Exception as exc:
            out.append(type(exc).__name__)

    t = threading.Thread(target=run)
    t.start()
    return t, out


def test_a_guest_request_waits_for_an_approve_in_flight(committed) -> None:  # type: ignore[no-untyped-def]
    factory, ids = committed
    deciding = factory()
    try:
        imports.approve_removal(deciding, deciding.get(User, ids["admin"]), ids["removal"], None)
        t, out = _guest_files(factory, ids)
        t.join(timeout=1)
        assert t.is_alive()  # waits on the import lock the approve holds
        deciding.commit()
        t.join(timeout=30)
        assert out == ["not_found"]  # the profile is gone; no deadlock, no 500
    finally:
        deciding.close()
    with factory() as s:
        assert s.get(MasterProfile, ids["profile"]) is None


def test_a_guest_request_waits_for_a_reject_in_flight(committed) -> None:  # type: ignore[no-untyped-def]
    factory, ids = committed
    deciding = factory()
    try:
        imports.reject_removal(deciding, deciding.get(User, ids["admin"]), ids["removal"], None)
        t, out = _guest_files(factory, ids)
        t.join(timeout=1)
        assert t.is_alive()
        deciding.commit()
        t.join(timeout=30)
        assert out == ["ok"]  # a fresh request after the reject: hidden again, one pending
    finally:
        deciding.close()
    with factory() as s:
        profile = s.get(MasterProfile, ids["profile"])
        assert profile is not None and profile.hidden_at is not None
        pending_ids = s.scalars(
            select(DataRemovalRequest.id).where(
                DataRemovalRequest.master_id == ids["profile"],
                DataRemovalRequest.status == "pending",
            )
        ).all()
        assert len(pending_ids) == 1 and pending_ids[0] != ids["removal"]


def test_duplicates_say_what_is_already_there(web: TestClient, db: Session, admin: User) -> None:
    phone = a_phone()
    imported(db, phone=phone)
    url = a_url()
    body = csv_bytes(line(phone=phone), line(url=url), line(url=url))
    batch = imports.preview(db, admin_user(db), "m.csv", body)
    db.commit()
    page = web.get(f"/admin/imports/{batch.id}").text
    assert "номер уже есть на сайте" in page
    assert "повтор в этом же файле" in page


def test_the_row_limit_message_follows_the_cap(
    web: TestClient, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imports, "MAX_ROWS", 3)
    r = upload(web, csv_bytes(*[line() for _ in range(4)]))
    alert = re.search(r'<p role="alert"[^>]*>(.*?)</p>', r.text, re.S)
    assert alert is not None and "до 3 строк" in alert.group(1)
